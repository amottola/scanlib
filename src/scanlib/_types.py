from __future__ import annotations

import enum
import logging
import struct
import threading
import zlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Protocol

# --- Exceptions ---


_log = logging.getLogger("scanlib")


class ScanLibError(Exception):
    """Base exception for scanlib.

    ``str(exc)`` is a short, user-facing sentence suitable for a message box.
    :attr:`detail` holds the technical diagnostics (device ids, values sent,
    raw driver messages) when available; it is also written to the
    ``scanlib`` logger.
    """

    #: Technical diagnostics for logs and "show details" UIs, or ``None``.
    detail: str | None = None


class NoScannerFoundError(ScanLibError):
    """No scanner device was found."""


class ScanError(ScanLibError):
    """An error occurred during scanning."""


class ScanAborted(ScanLibError):
    """The scan was aborted before completion."""

    _DEFAULT = "The scan was cancelled."

    def __init__(self, message: str = _DEFAULT) -> None:
        super().__init__(message)


class BackendNotAvailableError(ScanLibError):
    """The scanning backend for this platform is not installed."""


class FeederEmptyError(ScanError):
    """The document feeder has no pages to scan."""

    _DEFAULT = "The document feeder is empty. Load the pages and try again."

    def __init__(self, message: str = _DEFAULT) -> None:
        super().__init__(message)


class ScannerBusyError(ScanError):
    """The scanner is in use by another session or application."""

    _DEFAULT = "The scanner is in use by another application. Close it and try again."

    def __init__(self, message: str = _DEFAULT) -> None:
        super().__init__(message)


class ScannerUnavailableError(ScanError):
    """The scanner could not be reached (offline, asleep, or disconnected).

    Unlike :class:`ScannerBusyError`, the device is not held by another
    session — it simply did not respond.  This is often transient (a network
    scanner that has gone to sleep) and worth retrying once the device is
    reachable again.
    """

    _DEFAULT = (
        "The scanner is not responding. Check that it is turned on and "
        "connected, then try again."
    )

    def __init__(self, message: str = _DEFAULT) -> None:
        super().__init__(message)


class ScannerNotOpenError(ScanLibError):
    """Operation requires an open scanner session."""


class MainThreadUnavailableError(ScanLibError):
    """The main thread never serviced its run loop, so a call could not complete.

    macOS only.  ImageCaptureCore delivers every one of its callbacks to
    the main thread, so scanlib has to dispatch its calls there and wait
    for the result.  That dispatch only completes while the main thread
    is running an ``NSRunLoop`` — which a headless process, or a GUI
    toolkit not running a Cocoa event loop, never does.

    Such calls used to block forever; they now raise this error once the
    wait budget is spent.  Either run an ``NSRunLoop`` on the main
    thread, or set ``SCANLIB_ESCL=1`` to reach network scanners over the
    eSCL backend, which needs no run loop at all.
    """

    _DEFAULT = "Timed out waiting for the macOS main thread to respond."

    #: Developer guidance attached as :attr:`detail` when raised.
    _GUIDANCE = (
        "ImageCaptureCore delivers its callbacks to the main thread, so the "
        "main thread must be running an NSRunLoop. Run one, or set "
        "SCANLIB_ESCL=1 to use the eSCL backend, which does not need a run loop."
    )

    def __init__(self, message: str = _DEFAULT) -> None:
        super().__init__(message)


# --- Enums ---


class ColorMode(enum.Enum):
    """Color mode for scanning."""

    COLOR = "color"
    GRAY = "gray"
    BW = "bw"


class ScanSource(enum.Enum):
    """Scan source type."""

    FLATBED = "flatbed"
    FEEDER = "feeder"


class ImageFormat(enum.Enum):
    """Image encoding format used inside the PDF."""

    PNG = "png"
    JPEG = "jpeg"


# --- Data classes ---


@dataclass(frozen=True)
class ScanArea:
    """Scan region in 1/10 millimeters.

    *x* and *y* are offsets from the top-left corner of the scanner bed.
    *width* and *height* are the dimensions of the region to scan.
    """

    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True)
class ScannerDefaults:
    """Default settings detected from the device after opening."""

    dpi: int
    color_mode: ColorMode
    source: ScanSource | None


@dataclass(frozen=True)
class SourceInfo:
    """Capabilities of a single scan source.

    Each :class:`SourceInfo` bundles the supported resolutions, color
    modes, and maximum scan area for one scan source (flatbed or feeder).
    Access via :attr:`Scanner.sources` after opening the device.
    """

    type: ScanSource
    resolutions: list[int]
    color_modes: list[ColorMode]
    max_scan_area: ScanArea | None


@dataclass(frozen=True)
class ScanOptions:
    """Options for a scan operation."""

    dpi: int = 300
    color_mode: ColorMode = ColorMode.COLOR
    scan_area: ScanArea | None = None
    source: ScanSource | None = None
    progress: Callable[[int], bool] | None = None
    bw_threshold: int = 128


@dataclass(frozen=True)
class ScannedPage:
    """A single scanned page with raw pixel data.

    *data* contains raw pixel bytes with no header or wrapper —
    1 byte per pixel for grayscale (:attr:`ColorMode.GRAY`),
    3 bytes per pixel (R, G, B) for color (:attr:`ColorMode.COLOR`),
    or 1-bit packed (MSB first) for black & white (:attr:`ColorMode.BW`).
    """

    data: bytes
    width: int
    height: int
    color_mode: ColorMode

    def rotate(self, degrees: int) -> ScannedPage:
        """Rotate the page clockwise by 90, 180, or 270 degrees.

        Returns a new :class:`ScannedPage` with the rotated pixel data.
        For 90° and 270° rotations, width and height are swapped.
        """
        if degrees not in (90, 180, 270):
            raise ValueError(f"degrees must be 90, 180, or 270, got {degrees}")
        from _scanlib_accel import rotate_pixels

        rotated = rotate_pixels(
            self.data,
            self.width,
            self.height,
            _BPP[self.color_mode],
            degrees,
        )
        if degrees == 180:
            new_w, new_h = self.width, self.height
        else:
            new_w, new_h = self.height, self.width
        return ScannedPage(
            data=rotated,
            width=new_w,
            height=new_h,
            color_mode=self.color_mode,
        )

    def to_jpeg(self, quality: int = 85) -> bytes:
        """Encode the page as JPEG and return the bytes.

        Uses a platform-native encoder (ImageIO on macOS, WIC on
        Windows, libjpeg on Linux).  *quality* ranges from
        1 (smallest) to 100 (best).  1-bit BW pages are unpacked to
        8-bit grayscale before encoding.
        """
        from ._jpeg import encode_jpeg

        data = self.data
        mode = self.color_mode
        if mode == ColorMode.BW:
            from _scanlib_accel import bw_to_gray

            data = bw_to_gray(self.data, self.width, self.height)
            mode = ColorMode.GRAY
        return encode_jpeg(data, self.width, self.height, mode, quality)

    def to_png(self) -> bytes:
        """Encode the page as lossless PNG and return the bytes.

        Uses stdlib ``zlib`` for compression — no external dependency.
        """
        w, h = self.width, self.height
        png_ct, png_bd = _PNG_MODE[self.color_mode]

        if self.color_mode == ColorMode.BW:
            row_bytes = (w + 7) // 8
        elif self.color_mode == ColorMode.COLOR:
            row_bytes = w * 3
        else:
            row_bytes = w

        # Prepend filter byte 0 (None) to each row, then zlib compress.
        filtered = bytearray()
        for y in range(h):
            filtered.append(0)
            src = y * row_bytes
            filtered.extend(self.data[src : src + row_bytes])
        compressed = zlib.compress(bytes(filtered))

        def _chunk(tag: bytes, data: bytes) -> bytes:
            crc = zlib.crc32(tag + data) & 0xFFFFFFFF
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

        ihdr_data = struct.pack(">IIBBBBB", w, h, png_bd, png_ct, 0, 0, 0)
        return (
            b"\x89PNG\r\n\x1a\n"
            + _chunk(b"IHDR", ihdr_data)
            + _chunk(b"IDAT", compressed)
            + _chunk(b"IEND", b"")
        )


# Lookup tables for ColorMode → internal format details.
_BPP: dict[ColorMode, int] = {
    ColorMode.BW: 0,  # 1-bit packed
    ColorMode.GRAY: 1,
    ColorMode.COLOR: 3,
}
_PNG_MODE: dict[ColorMode, tuple[int, int]] = {
    ColorMode.BW: (0, 1),  # grayscale, 1-bit
    ColorMode.GRAY: (0, 8),  # grayscale, 8-bit
    ColorMode.COLOR: (2, 8),  # RGB, 8-bit
}


@dataclass(frozen=True)
class ScannedDocument:
    """Result of a scan operation.

    ``data`` contains PDF file bytes (one or more pages).
    ``width`` and ``height`` reflect the dimensions of the first page
    in pixels.  Individual pages in the PDF may differ (e.g. after
    rotation).
    """

    data: bytes
    page_count: int
    width: int
    """Width of the first page in pixels."""
    height: int
    """Height of the first page in pixels."""
    dpi: int
    color_mode: ColorMode


# --- Scanner ---


class Scanner:
    """Represents a discovered scanner device.

    Use :meth:`open` / :meth:`close` (or the context-manager protocol) to
    start a session before calling :meth:`scan`.
    """

    def __init__(
        self,
        name: str,
        vendor: str | None,
        model: str | None,
        backend: str,
        *,
        scanner_id: str | None = None,
        location: str | None = None,
        uuid: str | None = None,
        display_name: str | None = None,
        _backend_impl: ScanBackend | None = None,
    ) -> None:
        self._name = name
        self._vendor = vendor
        self._model = model
        self._backend = backend
        self._id = scanner_id if scanner_id is not None else name
        self._location = location
        self._uuid = uuid.lower() if uuid else None
        # OS-matching display label computed by the discovering backend
        # (e.g. "vendor model" on SANE, the native device name elsewhere).
        # str(scanner) uses it; None falls back to the generic logic below.
        self._display_name = display_name
        self._backend_impl = _backend_impl
        self._sources: list[SourceInfo] = []
        self._defaults: ScannerDefaults | None = None
        self._is_open = False
        self._abort_event = threading.Event()

    # --- Read-only properties (always available) ---

    @property
    def name(self) -> str:
        """Platform-specific device name.

        On SANE this is the device URI (e.g.
        ``escl:http://192.168.1.5:443/eSCL``), on macOS and WIA it is
        a human-readable display name.  Always populated.
        """
        return self._name

    @property
    def id(self) -> str:
        """Platform-opaque string that uniquely identifies this device.

        Guaranteed unique across all scanners returned by a single
        :func:`list_scanners` call.  On SANE this is the device URI,
        on WIA the device ID, on macOS the device UUID.
        """
        return self._id

    @property
    def uuid(self) -> str | None:
        """Lower-cased device UUID, or ``None`` when not available.

        Populated on macOS (where it equals :attr:`id`), on WIA for
        network/WSD scanners (extracted from the WSD port name), and on
        eSCL (from the mDNS ``UUID`` record).  ``None`` on SANE.  Used by
        the composite backend to recognise that a platform scanner and an
        eSCL scanner are the same physical device.
        """
        return self._uuid

    def __str__(self) -> str:
        """Human-readable scanner label suitable for UI display.

        Returns the device's ``location`` when one is set; otherwise the
        backend-computed ``display_name``, which matches what the OS shows
        as the scanner's name (``vendor model`` on SANE, the native device
        name on macOS/WIA/eSCL).  Falls back to a generic best-effort label
        when no ``display_name`` was supplied (e.g. a scanner opened by id).
        """
        if self._location:
            return self._location
        if self._display_name:
            return self._display_name
        if self._vendor and self._model:
            return f"{self._vendor} {self._model}"
        return self._name or self._vendor or self._model

    @property
    def vendor(self) -> str | None:
        """Scanner manufacturer, or ``None`` when not available.

        Populated on SANE and macOS; ``None`` on WIA where WSD reports
        the driver vendor rather than the hardware manufacturer.
        """
        return self._vendor

    @property
    def model(self) -> str | None:
        """Scanner model string, or ``None`` when not available.

        Populated on SANE only; ``None`` on macOS and WIA.
        """
        return self._model

    @property
    def location(self) -> str | None:
        """Free-form location string associated with the device.

        Populated from ``ICDevice.locationDescription`` on macOS, or
        from the mDNS ``note`` TXT record on Linux/Windows.  Returns
        ``None`` when no location is available.
        """
        return self._location

    @property
    def backend(self) -> str:
        """Backend identifier: ``"sane"``, ``"imagecapture"``, ``"wia"``, or ``"escl"``."""
        return self._backend

    @property
    def is_open(self) -> bool:
        """Whether a device session is currently open."""
        return self._is_open

    @property
    def sources(self) -> list[SourceInfo]:
        """Available scan sources and their capabilities.

        Each entry is a :class:`SourceInfo` with ``type``,
        ``resolutions``, ``color_modes``, and ``max_scan_area``.
        Only populated after :meth:`open`.

        The first entry is the scanner's primary source (typically
        flatbed).  When :meth:`scan` or :meth:`scan_pages` is called
        without an explicit *source*, the first entry is used for
        parameter validation.
        """
        if not self._is_open:
            raise ScannerNotOpenError("Scanner must be opened before querying sources")
        return self._sources

    @property
    def defaults(self) -> ScannerDefaults | None:
        """Default settings and supported values detected from the device.

        Returns ``None`` if the backend could not determine defaults.
        Only available after :meth:`open`.
        """
        if not self._is_open:
            raise ScannerNotOpenError("Scanner must be opened before querying defaults")
        return self._defaults

    # --- Session management ---

    def open(self) -> Scanner:
        """Open a session on the scanner device. Returns *self*."""
        if self._is_open:
            return self
        if self._backend_impl is None:
            raise ScanLibError("Scanner has no backend")
        _log.info(
            "Opening scanner %r (id=%r, backend=%s)", self.name, self.id, self.backend
        )
        try:
            self._backend_impl.open_scanner(self)
        except Exception as exc:
            log_failure(exc, f"Opening scanner {self.id!r}")
            raise
        self._is_open = True
        return self

    def close(self) -> None:
        """Close the scanner session."""
        if self._is_open and self._backend_impl is not None:
            self._backend_impl.close_scanner(self)
        self._is_open = False

    def abort(self) -> None:
        """Abort an in-progress scan.

        Safe to call from any thread, even when no scan is running.
        The running :meth:`scan` or :meth:`scan_pages` call will raise
        :class:`ScanAborted` shortly after this is called.  The event
        is cleared automatically at the start of the next scan.
        """
        self._abort_event.set()
        if self._backend_impl is not None:
            self._backend_impl.abort_scan(self)

    def __enter__(self) -> Scanner:
        return self.open()

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- Scanning ---

    def scan_pages(
        self,
        *,
        dpi: int = 300,
        color_mode: ColorMode = ColorMode.COLOR,
        scan_area: ScanArea | None = None,
        source: ScanSource | None = None,
        progress: Callable[[int], bool] | None = None,
        next_page: Callable[[int], bool] | None = None,
        bw_threshold: int = 128,
    ) -> Iterator[ScannedPage]:
        """Scan and yield individual :class:`ScannedPage` objects.

        Each page carries raw pixel data that can be inspected, encoded
        (via :meth:`ScannedPage.to_jpeg` / :meth:`ScannedPage.to_png`),
        reordered, or later assembled into a PDF with :func:`build_pdf`.

        When *next_page* is provided and the source is not a feeder,
        each page is **yielded before** the callback is invoked, so the
        caller can preview or process the page before deciding whether
        to continue scanning.

        :param progress: Optional callback invoked repeatedly while
            scanning with an ``int`` percentage from 0 to 100, or ``-1``
            while the scanner is working but no percentage is yet
            available (e.g. warming up or feeding a page).  Return
            ``True`` (or ``None``) to continue; returning ``False``
            aborts the scan and raises :class:`ScanAborted`.  Depending
            on the backend the callback may run on an internal worker
            thread, so marshal any GUI updates to your own UI thread.
        :param next_page: Optional callback for flatbed multi-page scans;
            called with the number of pages scanned so far after each
            page.  Return ``True`` to scan another page or ``False`` to
            stop.  Ignored for feeder sources (which scan every sheet
            automatically).
        :param bw_threshold: Grayscale-to-BW cutoff (0–255) used when
            *color_mode* is :attr:`ColorMode.BW`.  Pixels with a value
            **≥ threshold** become white; below become black.  Default
            is 128.

        Other parameters are the same as :meth:`scan` except that
        *image_format* and *jpeg_quality* are not applicable here.
        """
        if not self._is_open:
            raise ScannerNotOpenError("Scanner must be opened before scanning")
        # Find the matching SourceInfo for validation.
        source_types = [si.type for si in self._sources]
        if source is None and self._defaults and self._defaults.source is not None:
            source = self._defaults.source
        if source is not None and self._sources and source not in source_types:
            raise ValueError(
                f"Unsupported source {source.value!r}; "
                f"scanner supports {[s.value for s in source_types]}"
            )
        resolved: SourceInfo | None = None
        if self._sources:
            if source is not None:
                resolved = next((si for si in self._sources if si.type == source), None)
            else:
                resolved = self._sources[0]
        if resolved is not None:
            if resolved.resolutions and dpi not in resolved.resolutions:
                raise ValueError(
                    f"Unsupported DPI {dpi}; source {resolved.type.value!r} "
                    f"supports {resolved.resolutions}"
                )
            if resolved.color_modes and color_mode not in resolved.color_modes:
                raise ValueError(
                    f"Unsupported color mode {color_mode.value!r}; "
                    f"source {resolved.type.value!r} supports "
                    f"{[m.value for m in resolved.color_modes]}"
                )
            if scan_area is not None and resolved.max_scan_area is not None:
                max_area = resolved.max_scan_area
                if scan_area.x + scan_area.width > max_area.width:
                    raise ValueError(
                        f"scan_area extends beyond scanner width: "
                        f"x={scan_area.x} + width={scan_area.width} > "
                        f"max={max_area.width}"
                    )
                if scan_area.y + scan_area.height > max_area.height:
                    raise ValueError(
                        f"scan_area extends beyond scanner height: "
                        f"y={scan_area.y} + height={scan_area.height} > "
                        f"max={max_area.height}"
                    )
        options = ScanOptions(
            dpi=dpi,
            color_mode=color_mode,
            scan_area=scan_area,
            source=source,
            progress=progress,
            bw_threshold=bw_threshold,
        )
        return self._scan_pages_iter(options, source, next_page)

    def _scan_pages_iter(
        self,
        options: ScanOptions,
        source: ScanSource | None,
        next_page: Callable[[int], bool] | None,
    ) -> Iterator[ScannedPage]:
        """Generator that drives the backend and handles next_page."""
        self._abort_event.clear()
        _log.info(
            "Scanning on %r (id=%r, backend=%s): source=%s dpi=%d color=%s area=%s",
            self.name,
            self.id,
            self.backend,
            source.value if source is not None else None,
            options.dpi,
            options.color_mode.value,
            options.scan_area,
        )
        try:
            yield from self._drive_backend(options, source, next_page)
        except Exception as exc:
            log_failure(exc, f"Scanning on {self.id!r}")
            raise

    def _drive_backend(
        self,
        options: ScanOptions,
        source: ScanSource | None,
        next_page: Callable[[int], bool] | None,
    ) -> Iterator[ScannedPage]:
        """Drive the backend's scan rounds and handle *next_page*."""
        is_feeder = source == ScanSource.FEEDER
        page_count = 0
        while True:
            for page in self._backend_impl.scan_pages(self, options):
                if self._abort_event.is_set():
                    raise ScanAborted()
                # Normalise to the requested color mode: scanners may
                # return a richer mode than asked for (e.g. RGB when
                # grayscale was requested), so down-convert here once for
                # every backend rather than relying on each one.
                yield _coerce_color_mode(page, options.color_mode, options.bw_threshold)
                page_count += 1
            # Feeder: backend loops internally until empty; one call is enough.
            # Flatbed: backend scans one round; ask next_page to continue.
            if is_feeder:
                break
            if next_page is not None and next_page(page_count):
                continue
            break

    def scan(
        self,
        *,
        dpi: int = 300,
        color_mode: ColorMode = ColorMode.COLOR,
        scan_area: ScanArea | None = None,
        source: ScanSource | None = None,
        progress: Callable[[int], bool] | None = None,
        next_page: Callable[[int], bool] | None = None,
        image_format: ImageFormat | None = None,
        jpeg_quality: int = 85,
        bw_threshold: int = 128,
    ) -> ScannedDocument:
        """Scan a document and return PDF bytes.

        When *source* is :attr:`ScanSource.FEEDER`, all pages in the
        document feeder are scanned.  Otherwise a single page is scanned.

        :param progress: Optional callback invoked repeatedly while
            scanning with an ``int`` percentage from 0 to 100, or ``-1``
            while the scanner is working but no percentage is yet
            available.  Return ``True`` (or ``None``) to continue;
            returning ``False`` aborts the scan and raises
            :class:`ScanAborted`.  May run on an internal worker thread
            depending on the backend.
        :param next_page: Optional callback for flatbed multi-page scans,
            called after each page with the number of pages scanned so
            far.  Return ``True`` to scan another page or ``False`` to
            stop.  Ignored for feeder sources, which scan every sheet
            automatically.
        :param image_format: Encoding for page images inside the PDF —
            :attr:`ImageFormat.JPEG` (smaller files) or
            :attr:`ImageFormat.PNG` (lossless).  When not specified, PNG
            is used for BW mode (1-bit packs much smaller than JPEG) and
            JPEG for everything else.
        :param jpeg_quality: JPEG compression quality (1–100); ignored
            when *image_format* is PNG.
        :param bw_threshold: Grayscale-to-BW cutoff (0–255) used when
            *color_mode* is :attr:`ColorMode.BW`.  Default is 128.
        """
        pages = self.scan_pages(
            dpi=dpi,
            color_mode=color_mode,
            scan_area=scan_area,
            source=source,
            progress=progress,
            next_page=next_page,
            bw_threshold=bw_threshold,
        )
        return build_pdf(
            pages,
            dpi=dpi,
            color_mode=color_mode,
            image_format=image_format,
            jpeg_quality=jpeg_quality,
            bw_threshold=bw_threshold,
        )

    def __repr__(self) -> str:
        state = "open" if self._is_open else "closed"
        return f"Scanner(name={self._name!r}, backend={self._backend!r}, {state})"


# --- Backend protocol ---

DISCOVERY_TIMEOUT = 15.0  # seconds for list_scanners()


class ScanBackend(Protocol):
    """Interface that all platform backends must implement."""

    def list_scanners(
        self,
        timeout: float = DISCOVERY_TIMEOUT,
        cancel: threading.Event | None = None,
    ) -> list[Scanner]: ...

    def open_scanner(self, scanner: Scanner) -> None: ...

    def close_scanner(self, scanner: Scanner) -> None: ...

    def scan_pages(
        self, scanner: Scanner, options: ScanOptions
    ) -> Iterator[ScannedPage]: ...

    def abort_scan(self, scanner: Scanner) -> None: ...


# --- Utilities ---

MM_PER_INCH = 25.4

# Standard DPI values used by virtually all scanners.
_STANDARD_DPIS = (
    50,
    75,
    100,
    150,
    200,
    240,
    300,
    400,
    480,
    600,
    800,
    1200,
    1600,
    2400,
    3200,
    4800,
    6400,
    9600,
    12800,
)


def normalize_resolutions(resolutions: list[int]) -> list[int]:
    """Reduce a resolution list to standard DPI values when it looks
    like a range expansion (many values with small increments).

    Backends that report a continuous range (e.g. 75–1200 step 1)
    produce huge lists that are unwieldy for UI display and not what
    users expect.  This keeps only the standard DPI values that fall
    within the reported range.  Short lists (≤ 30 entries) that already
    look like discrete values are returned unchanged.
    """
    if len(resolutions) <= 30:
        return resolutions
    lo, hi = resolutions[0], resolutions[-1]
    snapped = [d for d in _STANDARD_DPIS if lo <= d <= hi]
    return snapped or resolutions


def scan_failure(
    log: logging.Logger,
    message: str,
    *,
    code: str | None = None,
    detail: str | None = None,
    cls: type[ScanLibError] = ScanError,
    exc_info: BaseException | None = None,
) -> ScanLibError:
    """Build a short, user-facing exception carrying technical detail.

    Backends route every error through this helper so error messages follow
    one format and stay short enough for a message box:

    * one sentence (two at most), ending with a period;
    * no device ids, URIs, raw driver dumps, or setting values;
    * for generic failures only, the native error *code* in parentheses
      before the final period — ``"Scan failed while setting the scan area
      (WIA 0x80004005)."`` — so support can identify it.

    Everything needed to diagnose the failure (which device, the exact
    values sent, the driver's raw message, an HTTP response body) goes in
    *detail*, stored on the exception's :attr:`~ScanLibError.detail`.

    The error is logged here only at DEBUG level, because a backend may
    catch and recover from it.  It is logged at its real level (see
    :func:`log_failure`) once, when it leaves the library.  Return the
    exception so callers write ``raise scan_failure(...) from exc``.
    """
    text = message.rstrip(".")
    if code:
        text += f" ({code})"
    text += "."
    err = cls(text)
    err.detail = detail
    log.debug("%s Detail: %s", text, detail, exc_info=exc_info)
    return err


def log_failure(exc: BaseException, action: str) -> None:
    """Log *exc* as it leaves the library, at a level matching its kind.

    Routine outcomes (cancelled scan, empty feeder) are INFO, conditions the
    user can fix (busy, unreachable) are WARNING, and everything else is
    ERROR with the traceback, so the log holds the full diagnosis behind
    the short message shown to the user.
    """
    if isinstance(exc, (ScanAborted, FeederEmptyError)):
        level, exc_info = logging.INFO, None
    elif isinstance(exc, (ScannerBusyError, ScannerUnavailableError)):
        level, exc_info = logging.WARNING, None
    else:
        level, exc_info = logging.ERROR, exc
    detail = getattr(exc, "detail", None)
    if detail:
        _log.log(
            level, "%s failed: %s Detail: %s", action, exc, detail, exc_info=exc_info
        )
    else:
        _log.log(level, "%s failed: %s", action, exc, exc_info=exc_info)


# Common user-facing messages shared by the backends.
MSG_NOT_OPEN = "The scanner is not open."
MSG_NO_IMAGE = "The scanner did not return an image. Please try again."
MSG_PAPER_JAM = "The paper is jammed in the scanner. Clear the jam and try again."
MSG_COVER_OPEN = "The scanner cover is open. Close it and try again."
MSG_WARMING_UP = "The scanner is warming up. Wait a moment and try again."
MSG_ACCESS_DENIED = "Access to the scanner was denied. Check your permissions."


def check_progress(progress: Callable[[int], bool] | None, percent: int) -> None:
    """Call the progress callback; raise ScanAborted if it returns False."""
    if progress is not None and progress(percent) is False:
        raise ScanAborted()


def wait_or_cancel(
    done: threading.Event,
    timeout: float,
    cancel: threading.Event | None = None,
    poll_interval: float = 0.2,
) -> bool:
    """Wait for *done* to be set, respecting *timeout* and *cancel*.

    Returns ``True`` if *done* was set, ``False`` if the wait was
    interrupted by timeout or cancellation.
    """
    elapsed = 0.0
    while not done.is_set():
        if cancel is not None and cancel.is_set():
            return False
        if elapsed >= timeout:
            return False
        wait = min(poll_interval, timeout - elapsed)
        done.wait(wait)
        elapsed += wait
    return True


# Color-mode "richness" ordering: COLOR carries the most information,
# BW the least.  We can down-convert (drop information) but never
# up-convert (fabricate channels we were not given).
_COLOR_MODE_RANK = {ColorMode.BW: 0, ColorMode.GRAY: 1, ColorMode.COLOR: 2}


def _coerce_color_mode(
    page: ScannedPage, target: ColorMode, bw_threshold: int = 128
) -> ScannedPage:
    """Down-convert *page* to the *target* color mode if it is richer.

    Scanners do not always honour the requested color mode — some eSCL
    devices return RGB even when grayscale is requested, for example.
    This normalises a page to the mode the caller asked for: COLOR→GRAY
    via luminance, GRAY/COLOR→BW via threshold.  Pages already at (or
    below) the target richness are returned unchanged.
    """
    if _COLOR_MODE_RANK[page.color_mode] <= _COLOR_MODE_RANK[target]:
        return page

    from _scanlib_accel import gray_to_bw, rgb_to_gray

    data = page.data
    mode = page.color_mode
    if mode == ColorMode.COLOR:
        data = rgb_to_gray(data, page.width, page.height)
        mode = ColorMode.GRAY
    if target == ColorMode.BW and mode == ColorMode.GRAY:
        data = gray_to_bw(data, page.width, page.height, bw_threshold)
        mode = ColorMode.BW
    return ScannedPage(data=data, width=page.width, height=page.height, color_mode=mode)


def build_pdf(
    pages: Iterable[ScannedPage],
    *,
    dpi: int = 300,
    color_mode: ColorMode = ColorMode.COLOR,
    image_format: ImageFormat | None = None,
    jpeg_quality: int = 85,
    bw_threshold: int = 128,
) -> ScannedDocument:
    """Build a PDF from scanned pages.

    *pages* is any iterable of :class:`ScannedPage` objects — they may
    come directly from :meth:`Scanner.scan_pages` or from a list that
    has been reordered, filtered, etc.

    *image_format* selects the encoding for page images inside the PDF:
    :attr:`ImageFormat.JPEG` (smaller files) or :attr:`ImageFormat.PNG`
    (lossless).  When not specified, PNG is used for BW mode (since
    1-bit packs much smaller than JPEG) and JPEG for everything else.
    *jpeg_quality* (1–100) controls JPEG compression; it is ignored
    when the format is PNG.

    *bw_threshold* (0–255) controls the grayscale-to-BW cutoff when
    *color_mode* is :attr:`ColorMode.BW`.  Default is 128.

    Returns a :class:`ScannedDocument` containing the PDF bytes.
    """
    if image_format is None:
        image_format = (
            ImageFormat.PNG if color_mode == ColorMode.BW else ImageFormat.JPEG
        )
    from _scanlib_accel import bw_to_gray, gray_to_bw, rgb_to_gray

    from ._jpeg import encode_jpeg

    objects: list[bytes] = [b""]  # 1-indexed (objects[0] unused)
    objects.append(b"")  # catalog placeholder (object 1)
    objects.append(b"")  # pages placeholder (object 2)

    page_obj_ids: list[int] = []
    first_w = first_h = 0

    for page in pages:
        w, h = page.width, page.height
        raw_pixels = page.data
        mode = page.color_mode

        if first_w == 0:
            first_w, first_h = w, h

        # Apply color mode conversion
        if color_mode == ColorMode.GRAY:
            if mode == ColorMode.COLOR:
                raw_pixels = rgb_to_gray(raw_pixels, w, h)
            elif mode == ColorMode.BW:
                raw_pixels = bw_to_gray(raw_pixels, w, h)
            mode = ColorMode.GRAY
        elif color_mode == ColorMode.BW:
            if mode == ColorMode.COLOR:
                raw_pixels = rgb_to_gray(raw_pixels, w, h)
                mode = ColorMode.GRAY
            if image_format == ImageFormat.JPEG:
                # JPEG can't encode 1-bit; unpack to 8-bit grayscale
                if mode == ColorMode.BW:
                    raw_pixels = bw_to_gray(raw_pixels, w, h)
                mode = ColorMode.GRAY
            else:
                if mode == ColorMode.GRAY:
                    raw_pixels = gray_to_bw(raw_pixels, w, h, bw_threshold)
                mode = ColorMode.BW

        # Encode image data
        if image_format == ImageFormat.JPEG:
            img_stream = encode_jpeg(raw_pixels, w, h, mode, jpeg_quality)
            filter_name = "/DCTDecode"
            pdf_bpc = 8
        else:
            if mode == ColorMode.BW:
                row_bytes = (w + 7) // 8
            elif mode == ColorMode.COLOR:
                row_bytes = w * 3
            else:
                row_bytes = w

            img_stream = zlib.compress(raw_pixels[: row_bytes * h])
            filter_name = "/FlateDecode"
            pdf_bpc = 1 if mode == ColorMode.BW else 8

        color_space = "/DeviceRGB" if mode == ColorMode.COLOR else "/DeviceGray"

        # Image XObject
        img_obj_id = len(objects)
        img_dict = (
            f"<< /Type /XObject /Subtype /Image "
            f"/Width {w} /Height {h} "
            f"/BitsPerComponent {pdf_bpc} "
            f"/ColorSpace {color_space} "
            f"/Filter {filter_name} "
            f"/Length {len(img_stream)} >>"
        ).encode()
        objects.append(img_dict + b"\nstream\n" + img_stream + b"\nendstream")

        # Content stream
        media_w = w * 72.0 / dpi
        media_h = h * 72.0 / dpi
        content_bytes = (f"q {media_w:.4f} 0 0 {media_h:.4f} 0 0 cm /Im0 Do Q").encode()
        content_obj_id = len(objects)
        content_dict = f"<< /Length {len(content_bytes)} >>".encode()
        objects.append(content_dict + b"\nstream\n" + content_bytes + b"\nendstream")

        # Page object
        page_obj_id = len(objects)
        page_obj = (
            f"<< /Type /Page /Parent 2 0 R "
            f"/MediaBox [0 0 {media_w:.4f} {media_h:.4f}] "
            f"/Contents {content_obj_id} 0 R "
            f"/Resources << /XObject << /Im0 {img_obj_id} 0 R >> >> >>"
        ).encode()
        objects.append(page_obj)
        page_obj_ids.append(page_obj_id)

    if not page_obj_ids:
        raise ValueError("No pages to convert")

    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    kids = " ".join(f"{pid} 0 R" for pid in page_obj_ids)
    objects[2] = (
        f"<< /Type /Pages /Kids [{kids}] /Count {len(page_obj_ids)} >>"
    ).encode()

    buf = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]

    for i in range(1, len(objects)):
        offsets.append(len(buf))
        buf.extend(f"{i} 0 obj\n".encode())
        buf.extend(objects[i])
        buf.extend(b"\nendobj\n")

    xref_offset = len(buf)
    buf.extend(b"xref\n")
    buf.extend(f"0 {len(objects)}\n".encode())
    buf.extend(b"0000000000 65535 f \n")
    for i in range(1, len(objects)):
        buf.extend(f"{offsets[i]:010d} 00000 n \n".encode())

    buf.extend(b"trailer\n")
    buf.extend(f"<< /Size {len(objects)} /Root 1 0 R >>\n".encode())
    buf.extend(b"startxref\n")
    buf.extend(f"{xref_offset}\n".encode())
    buf.extend(b"%%EOF\n")

    return ScannedDocument(
        data=bytes(buf),
        page_count=len(page_obj_ids),
        width=first_w,
        height=first_h,
        dpi=dpi,
        color_mode=color_mode,
    )
