from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Iterator

import ImageCaptureCore
import objc
from Foundation import (
    NSDate,
    NSDefaultRunLoopMode,
    NSObject,
    NSRunLoop,
    NSRunLoopCommonModes,
)

from .._types import (
    DISCOVERY_TIMEOUT,
    MM_PER_INCH,
    MSG_NO_IMAGE,
    MSG_NOT_OPEN,
    ColorMode,
    normalize_resolutions,
    FeederEmptyError,
    MainThreadUnavailableError,
    ScanArea,
    ScanAborted,
    ScanError,
    ScannerBusyError,
    ScannerUnavailableError,
    ScannedPage,
    Scanner,
    ScannerDefaults,
    ScanOptions,
    ScanSource,
    SourceInfo,
    check_progress,
    scan_failure,
    wait_or_cancel,
)

_log = logging.getLogger(__name__)


def _main_thread_unavailable(func, timeout) -> MainThreadUnavailableError:
    """Build the error for a main-thread dispatch that never completed."""
    name = getattr(func, "__qualname__", None) or repr(func)
    return scan_failure(
        _log,
        MainThreadUnavailableError._DEFAULT,
        detail=(
            f"{name} was not run by the main thread within {timeout}s. "
            f"{MainThreadUnavailableError._GUIDANCE}"
        ),
        cls=MainThreadUnavailableError,
    )


def _icc_code(code: int | None) -> str | None:
    """Short ``"ImageCapture -9923"`` code for an ICReturnCode, or None."""
    return f"ImageCapture {code}" if code is not None else None


_ICC_SOURCE_MAP = {
    ImageCaptureCore.ICScannerFunctionalUnitTypeFlatbed: ScanSource.FLATBED,
    ImageCaptureCore.ICScannerFunctionalUnitTypeDocumentFeeder: ScanSource.FEEDER,
}

_SCAN_SOURCE_TO_ICC = {v: k for k, v in _ICC_SOURCE_MAP.items()}

# ICScannerPixelDataType: 0=BW, 1=Gray, 2=RGB
_COLOR_MODE_TO_PIXEL_DATA_TYPE = {
    ColorMode.BW: 0,
    ColorMode.GRAY: 1,
    ColorMode.COLOR: 2,
}

# ICScannerTransferMode
_TRANSFER_MODE_MEMORY_BASED = 1

# ImageCaptureCore status codes (signed 32-bit), from ICReturnCodes.h.  All
# error classification is done by code, never by parsing the (localised,
# vendor-specific) NSError message string.
_FBSY_ERR = -47  # classic macOS fBsyErr (resource busy)
_IC_SCAN_OPERATION_CANCELED = -9924  # ICReturnScanOperationCanceled
_IC_SCANNER_IN_USE_BY_LOCAL_USER = -9925  # ICReturnScannerInUseByLocalUser
_IC_SCANNER_IN_USE_BY_REMOTE_USER = -9926  # ICReturnScannerInUseByRemoteUser
# Legacy ICLegacyReturnCode* communication-layer failures.
_IC_LEGACY_COMMUNICATION_ERR = -9900  # ICLegacyReturnCodeCommunicationErr
_IC_LEGACY_DEVICE_NOT_FOUND_ERR = -9901  # ICLegacyReturnCodeDeviceNotFoundErr
_IC_LEGACY_DEVICE_NOT_OPEN_ERR = -9902  # ICLegacyReturnCodeDeviceNotOpenErr

# Device is already in use by another session/application and cannot be opened.
# -47 is what real network scanners (e.g. Brother) return when another app holds
# the session; -9925/-9926 are ImageCaptureCore's documented in-use values.
_BUSY_ERROR_CODES = frozenset(
    {_FBSY_ERR, _IC_SCANNER_IN_USE_BY_LOCAL_USER, _IC_SCANNER_IN_USE_BY_REMOTE_USER}
)

# The device object exists (it was discovered) but the hardware can't be
# reached — offline, asleep, or disconnected.  Distinct from busy: the device
# isn't held by anyone, it just didn't answer.
_UNAVAILABLE_ERROR_CODES = frozenset(
    {
        _IC_LEGACY_COMMUNICATION_ERR,
        _IC_LEGACY_DEVICE_NOT_FOUND_ERR,
        _IC_LEGACY_DEVICE_NOT_OPEN_ERR,
    }
)

# Scan was cancelled (by the user at the device, or programmatically).
_CANCEL_ERROR_CODES = frozenset({_IC_SCAN_OPERATION_CANCELED})


def _normalize_error_code(code: int | None) -> int | None:
    """Normalize an NSError code to a signed 32-bit value.

    ImageCaptureCore packs its status into a 32-bit value, but pyobjc may
    surface it as an unsigned NSInteger (e.g. 4294967249 instead of -47).
    Wrap large positive values back into the signed range so they can be
    matched against the documented negative status codes.
    """
    if code is None:
        return None
    if code > 0x7FFFFFFF:
        code -= 0x100000000
    return code


def _error_code(error) -> int | None:
    """Return the normalized signed status code of an NSError, or None."""
    try:
        return _normalize_error_code(int(error.code()))
    except Exception:
        return None


def pump_run_loop(duration: float) -> None:
    """Run the current thread's run loop for up to *duration* seconds.

    ImageCaptureCore delivers browser/device callbacks on the main
    thread's run loop and ``performSelectorOnMainThread:`` work only
    executes while that loop is running.  Callers that would otherwise
    block the main thread (e.g. waiting on background discovery threads)
    must pump the loop so ICC can make progress.
    """
    NSRunLoop.currentRunLoop().runMode_beforeDate_(
        NSDefaultRunLoopMode,
        NSDate.dateWithTimeIntervalSinceNow_(duration),
    )


def await_thread(thread: threading.Thread, timeout: float) -> None:
    """Wait up to *timeout* seconds for *thread* to finish.

    When called on the main thread, pump the run loop while waiting so
    the ImageCaptureCore backend (which delivers its callbacks there) can
    make progress — a plain blocking ``join`` would starve it.  Off the
    main thread the run loop is driven by whatever owns the main thread,
    so a plain join is correct.  This is the macOS-specific wait used by
    the composite backend; other platforms just join.
    """
    if threading.current_thread() is not threading.main_thread():
        thread.join(timeout)
        return
    deadline = time.monotonic() + timeout
    while thread.is_alive():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        pump_run_loop(min(remaining, 0.05))


def _measurement_factor(unit: int) -> float | None:
    """Return factor to convert from measurement unit to 1/10 mm, or None if unknown.

    ICScannerMeasurementUnit: 0=inches, 1=centimeters, 2=picas, 3=points.
    """
    if unit == 0:  # inches
        return MM_PER_INCH * 10
    elif unit == 1:  # centimeters
        return 100.0
    elif unit == 2:  # picas (1/6 inch)
        return MM_PER_INCH * 10 / 6.0
    elif unit == 3:  # points (1/72 inch)
        return MM_PER_INCH * 10 / 72.0
    return None


class _BrowserDelegate(NSObject):
    """Delegate for ICDeviceBrowser to collect discovered scanners."""

    def init(self):
        self = objc.super(_BrowserDelegate, self).init()
        if self is None:
            return None
        self.scanners = []
        self._done = threading.Event()
        self._removed = []
        return self

    def deviceBrowser_didAddDevice_moreComing_(self, browser, device, moreComing):
        if device.type() & ImageCaptureCore.ICDeviceTypeMaskScanner:
            self.scanners.append(device)
        if not moreComing:
            self._done.set()

    def deviceBrowser_didRemoveDevice_moreGoing_(self, browser, device, moreGoing):
        self._removed.append(device)


class _ScanDelegate(NSObject):
    """Delegate for ICScannerDevice — a fresh instance is created per phase.

    Open phase uses ``_open_event``; close phase uses ``_closed_event``;
    scan phase accumulates band data via ``scannerDevice:didScanToBandData:``
    and signals completion through ``_scan_done``.
    """

    def init(self):
        self = objc.super(_ScanDelegate, self).init()
        if self is None:
            return None
        self.completed_pages: list[tuple] = []
        self._current_bands: list[tuple] = []
        self._current_width = 0
        self._current_height = 0
        self._current_bpc = 0
        self._current_nc = 0
        self._current_pdt = 0
        self._rows_received = 0
        self._expected_height = 0
        self._progress = None
        self._last_pct = 0
        self.error = None
        self.error_code = None
        self.session_open = False
        self._aborted = False
        # Threading events for cross-thread signaling
        self._open_event = threading.Event()
        self._scan_done = threading.Event()
        self._closed_event = threading.Event()
        return self

    def _finish_page(self) -> None:
        self.completed_pages.append(
            (
                self._current_bands,
                self._current_width,
                self._current_height,
                self._current_bpc,
                self._current_nc,
                self._current_pdt,
            )
        )
        self._current_bands = []

    def device_didOpenSessionWithError_(self, device, error):
        if error:
            self.error = str(error)
            self.error_code = _error_code(error)
        else:
            self.session_open = True
        self._open_event.set()

    def scannerDevice_didScanToBandData_(self, device, data):
        start_row = data.dataStartRow()
        if start_row == 0 and self._current_bands:
            self._finish_page()
            self._rows_received = 0
            self._last_pct = 0

        raw = bytes(data.dataBuffer())
        self._current_bands.append(
            (start_row, data.dataNumRows(), data.bytesPerRow(), raw)
        )
        self._rows_received += data.dataNumRows()
        self._current_width = data.fullImageWidth()
        self._current_height = data.fullImageHeight()
        self._current_bpc = data.bitsPerComponent()
        self._current_nc = data.numComponents()
        self._current_pdt = data.pixelDataType()

        # Report progress immediately as each band arrives.
        if self._expected_height > 0 and self._progress is not None:
            pct = min(self._rows_received * 99 // self._expected_height, 99)
            if pct > self._last_pct:
                try:
                    check_progress(self._progress, pct)
                except ScanAborted:
                    self._aborted = True
                    self._scan_done.set()
                    return
                self._last_pct = pct

    def scannerDevice_didCompleteScanWithError_(self, device, error):
        if error:
            self.error = str(error)
            self.error_code = _error_code(error)
        self._scan_done.set()

    def device_didCloseSessionWithError_(self, device, error):
        self._closed_event.set()

    def device_didReceiveStatusInformation_(self, device, info):
        pass

    def didRemoveDevice_(self, device):
        pass


def _assemble_image(
    bands: list[tuple[int, int, int, bytes]],
    width: int,
    height: int,
    bpc: int,
    nc: int,
    pdt: int,
) -> tuple[bytes, int, int, int, int]:
    """Assemble band data into raw pixel bytes.

    Returns (raw_pixels, width, height, color_mode) where
    *raw_pixels* contains no PNG filter-byte prefix.
    """
    from _scanlib_accel import strip_alpha, trim_rows

    if bpc == 1:
        pixel_row_bytes = (width + 7) // 8
    else:
        pixel_row_bytes = width * nc * (bpc // 8)

    # Allocate full image buffer
    full_buf = bytearray(height * pixel_row_bytes)

    # Sort bands by start row and copy into buffer
    for start_row, num_rows, bytes_per_row, raw in sorted(bands):
        for r in range(num_rows):
            row_idx = start_row + r
            if row_idx >= height:
                break
            src_off = r * bytes_per_row
            dst_off = row_idx * pixel_row_bytes
            full_buf[dst_off : dst_off + pixel_row_bytes] = raw[
                src_off : src_off + pixel_row_bytes
            ]

    # Map pixel data type to color type and extract raw pixels.
    # The scanner may return extra channels (e.g. 4-component RGBX for
    # RGB mode); strip them.
    if pdt == 0:  # BW — 1-bit grayscale
        mode = ColorMode.BW
        packed_row = (width + 7) // 8
        raw_pixels = trim_rows(bytes(full_buf), height, pixel_row_bytes, packed_row)
    elif pdt == 1:  # Gray — 8-bit grayscale
        mode = ColorMode.GRAY
        raw_pixels = trim_rows(bytes(full_buf), height, pixel_row_bytes, width)
    else:  # RGB (2) and others — 8-bit RGB
        mode = ColorMode.COLOR
        if nc > 3:
            # Strip extra channels (e.g. RGBX → RGB) via C extension
            raw_pixels = strip_alpha(bytes(full_buf), width, height, nc)
        else:
            rgb_row_bytes = width * 3
            raw_pixels = trim_rows(
                bytes(full_buf), height, pixel_row_bytes, rgb_row_bytes
            )

    return raw_pixels, width, height, mode


def _scan_area_from_fu(fu: object) -> ScanArea | None:
    """Read physical size from a functional unit, converting to 1/10 mm."""
    physical_size = fu.physicalSize()
    factor = _measurement_factor(fu.measurementUnit())
    if factor is None:
        return None
    return ScanArea(
        x=0,
        y=0,
        width=math.ceil(physical_size.width * factor),
        height=math.ceil(physical_size.height * factor),
    )


def _read_sources_from_device(device: object) -> list[ScanSource]:
    """Read sources from a device that already has an open session."""
    unit_types = device.availableFunctionalUnitTypes()
    sources = []
    if unit_types:
        for unit_type in unit_types:
            mapped = _ICC_SOURCE_MAP.get(unit_type)
            if mapped is not None:
                sources.append(mapped)
    return sources


def _read_resolutions(device: object) -> list[int]:
    """Read supported resolutions from the selected functional unit."""
    try:
        fu = device.selectedFunctionalUnit()
        if fu is None:
            return []
        supported = fu.supportedResolutions()
        if supported is None:
            return []
        resolutions: list[int] = []
        idx = supported.firstIndex()
        while idx != 2**63 - 1:  # NSNotFound
            resolutions.append(int(idx))
            idx = supported.indexGreaterThanIndex_(idx)
        return normalize_resolutions(sorted(resolutions))
    except Exception:
        return []


def _read_color_modes_from_fu(fu: object) -> list[ColorMode]:
    """Infer supported color modes from a functional unit's bit depths."""
    try:
        supported = fu.supportedBitDepths()
        if supported is not None:
            modes: list[ColorMode] = []
            if supported.containsIndex_(8):
                modes.append(ColorMode.COLOR)
                modes.append(ColorMode.GRAY)
            if supported.containsIndex_(1):
                modes.append(ColorMode.BW)
            if modes:
                return modes
    except Exception:
        pass
    return [ColorMode.COLOR, ColorMode.GRAY, ColorMode.BW]


def _read_defaults(
    device: object,
    sources: list[SourceInfo],
) -> ScannerDefaults | None:
    """Read default settings from the selected functional unit."""
    try:
        fu = device.selectedFunctionalUnit()
        if fu is None:
            return None

        try:
            dpi = int(fu.resolution())
        except Exception:
            dpi = 300

        first = sources[0] if sources else None
        src_modes = first.color_modes if first else []
        color_mode = (
            ColorMode.COLOR
            if ColorMode.COLOR in src_modes
            else (src_modes[0] if src_modes else ColorMode.COLOR)
        )

        return ScannerDefaults(
            dpi=dpi,
            color_mode=color_mode,
            source=first.type if first else None,
        )
    except Exception:
        return None


def _make_invoker_cls() -> type:
    """Create the ObjC helper class for main-thread dispatch."""

    class _Invoker(NSObject):
        def init(self):
            self = objc.super(_Invoker, self).init()
            if self is None:
                return None
            self.func = None
            self.args = ()
            self.result = None
            self.error = None
            self.done = None
            return self

        def invoke_(self, _sender: object) -> None:
            try:
                self.result = self.func(*self.args)
            except BaseException as exc:
                self.error = exc
            finally:
                # The dispatcher may have given up on us and moved on; in
                # that case it parked a reference here to keep us alive
                # until this ran.  Drop it now.
                _abandoned_invokers.discard(self)
                if self.done is not None:
                    self.done.set()

    return _Invoker


_InvokerCls: type | None = None

# Invokers whose dispatch timed out.  The main thread may still run them
# later, so they are held here (rather than being garbage-collected out
# from under ObjC) until they fire.
_abandoned_invokers: set = set()

# Upper bound on a single main-thread dispatch.  Individual
# ImageCaptureCore calls just enqueue work and return in milliseconds;
# the only reason for a longer wait is a main thread that is busy, or one
# that is not running a run loop at all.  Exceeding this raises
# MainThreadUnavailableError rather than blocking forever.
MAIN_DISPATCH_TIMEOUT = 10.0

# Smallest budget any single dispatch gets, even once the caller's
# overall deadline has been spent.  Without it the final dispatch of an
# operation (e.g. building the scanner list after discovery used up the
# whole timeout) would be refused before it ever got a chance to run.
_MIN_DISPATCH_TIMEOUT = 0.25

# Grace period added to the caller-side wait in _call, on top of the
# budget the worker itself is held to.  The worker stops on its own
# deadline; this is only a backstop.
_DISPATCH_GRACE = 5.0

# Per-thread dispatch budget, published by _call onto the worker thread
# it spawns and read back by _on_main.
_dispatch_ctx = threading.local()


def _dispatch_budget() -> tuple[float, threading.Event | None]:
    """Return the ``(timeout, cancel)`` budget for one main-thread dispatch.

    :meth:`MacOSBackend._call` publishes the caller's deadline and cancel
    event onto the worker thread it spawns; this reads them back so
    ``_on_main`` does not need them threaded through its ~20 call sites.
    Outside such a worker — ``abort_scan`` dispatches directly from the
    caller's thread — there is no ambient context and the default
    per-dispatch bound applies.
    """
    deadline = getattr(_dispatch_ctx, "deadline", None)
    cancel = getattr(_dispatch_ctx, "cancel", None)
    timeout = MAIN_DISPATCH_TIMEOUT
    if deadline is not None:
        remaining = deadline - time.monotonic()
        timeout = min(timeout, max(remaining, _MIN_DISPATCH_TIMEOUT))
    return timeout, cancel


def _safe_str(dev, attr: str) -> str | None:
    """Read an optional string attribute from an ObjC device object."""
    try:
        val = getattr(dev, attr)()
        return str(val) if val else None
    except Exception:
        return None


def _name_and_location(dev) -> tuple[str | None, str | None]:
    """Compute the (display name, location) pair for an ICDevice.

    ImageCaptureCore's ``locationDescription`` is *not* a physical location
    for network scanners: over TCP/IP it returns the device's Bonjour name —
    the label macOS itself shows (e.g. ``"PLC"``, ``"Piano 1°"``) — while
    ``name`` is only the generic model series (e.g. ``"EPSON … Series"``).
    So for network devices the location string is really the display name;
    surface it as such and leave ``location`` unset rather than echoing the
    same value in both fields.

    For USB/FireWire/etc. devices ``locationDescription`` is the standard bus
    descriptor (``"USB"``, …) — a genuine location — so keep it as the
    location and use the device name as the display name.
    """
    name = _safe_str(dev, "name")
    loc = _safe_str(dev, "locationDescription")
    try:
        transport = dev.transportType()
    except Exception:
        transport = None
    if transport is not None and transport == ImageCaptureCore.ICTransportTypeTCPIP:
        # Bonjour name: the OS-displayed name, not a location.
        return (loc or name), None
    # Bus-attached device: locationDescription is the bus type.
    return name, (loc if loc and loc != name else None)


class MacOSBackend:
    backend_name = "imagecapture"
    """macOS scanning backend using ImageCaptureCore.

    Thread-safe: a lock serialises access.  All work runs on a background
    worker thread; individual ImageCaptureCore calls are dispatched to
    the main thread via ``performSelectorOnMainThread:`` and return
    quickly.  Delegate callbacks arrive on the main thread and signal
    ``threading.Event`` objects that the worker waits on, so the main
    thread is never blocked for more than a few milliseconds at a time.
    """

    def __init__(self) -> None:
        self._devices: dict[str, object] = {}
        self._open_sessions: set[str] = set()
        self._browser = None
        self._browser_delegate = None
        self._lock = threading.Lock()

    # --- Main-thread dispatch helpers ---

    def _on_main(self, func, *args):
        """Execute *func* on the main thread and return its result.

        ImageCaptureCore delivers every callback to the main thread, so
        its API calls have to be made there.  Individual ICC calls are
        short — they just enqueue work — but the dispatch only completes
        while the main thread is servicing a run loop.  A headless
        process, or a GUI toolkit not running a Cocoa event loop, never
        does, so the wait is bounded: on expiry this raises
        :class:`MainThreadUnavailableError` rather than blocking forever.

        The budget comes from the ambient dispatch context (see
        :func:`_dispatch_budget`).
        """
        if threading.current_thread() is threading.main_thread():
            return func(*args)

        global _InvokerCls
        if _InvokerCls is None:
            _InvokerCls = _make_invoker_cls()

        done = threading.Event()
        invoker = _InvokerCls.alloc().init()
        invoker.func = func
        invoker.args = args
        invoker.done = done

        # waitUntilDone:NO — a blocking dispatch cannot be given up on,
        # which is exactly the hang being avoided here.  Queue in the
        # common run-loop modes so the call still lands while the main
        # thread sits in a modal or event-tracking loop.
        invoker.performSelectorOnMainThread_withObject_waitUntilDone_modes_(
            "invoke:",
            None,
            False,
            [NSRunLoopCommonModes],
        )

        timeout, cancel = _dispatch_budget()
        if not wait_or_cancel(done, timeout, cancel, poll_interval=0.02):
            # The main thread may still run the invocation later on, so
            # hand the invoker over to be kept alive until it fires.
            _abandoned_invokers.add(invoker)
            if cancel is not None and cancel.is_set():
                raise scan_failure(
                    _log,
                    ScanAborted._DEFAULT,
                    detail="cancelled while waiting for the main thread",
                    cls=ScanAborted,
                )
            raise _main_thread_unavailable(func, timeout)

        if invoker.error is not None:
            raise invoker.error
        return invoker.result

    def _call(
        self,
        func,
        *args,
        timeout: float | None = None,
        cancel: threading.Event | None = None,
    ):
        """Run *func* on a worker thread; block the caller until done.

        If called from the main thread, the NSRunLoop is pumped while
        waiting so that ICC delegate callbacks (and GUI events) continue
        to be processed.  Off the main thread the caller waits on an
        event, honouring *cancel* and *timeout*.

        *timeout* is the caller's overall budget; it is also published to
        the worker so the worker's individual main-thread dispatches
        cannot outlive it.  ``None`` means "as long as the operation
        legitimately takes" — a scan or a session open has no meaningful
        deadline — and is safe because each of the worker's dispatches is
        bounded in its own right by :meth:`_on_main`.  Cancellation is
        honoured either way.
        """
        box: dict = {}
        done = threading.Event()
        deadline = None if timeout is None else time.monotonic() + timeout

        def _worker():
            _dispatch_ctx.deadline = deadline
            _dispatch_ctx.cancel = cancel
            try:
                box["value"] = func(*args)
            except BaseException as exc:
                box["error"] = exc
            done.set()

        t = threading.Thread(target=_worker, daemon=True)
        t.start()

        wait_timeout = float("inf") if timeout is None else timeout + _DISPATCH_GRACE

        if threading.current_thread() is threading.main_thread():
            elapsed = 0.0
            while not done.is_set():
                if cancel is not None and cancel.is_set():
                    break
                if elapsed >= wait_timeout:
                    break
                pump_run_loop(0.05)
                elapsed += 0.05
            finished = done.is_set()
        else:
            finished = wait_or_cancel(done, wait_timeout, cancel)

        if not finished:
            if cancel is not None and cancel.is_set():
                raise scan_failure(
                    _log,
                    ScanAborted._DEFAULT,
                    detail="cancelled while waiting for a dispatched call",
                    cls=ScanAborted,
                )
            raise _main_thread_unavailable(func, wait_timeout)

        if "error" in box:
            raise box["error"]
        return box.get("value")

    # --- Polling helpers ---

    def _wait_for(self, predicate, timeout: float, interval: float = 0.1):
        """Poll *predicate* (via ``_on_main``) until truthy or *timeout*."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = self._on_main(predicate)
            if result:
                return result
            time.sleep(interval)
        return None

    # --- Browser management ---

    def _ensure_browser(self) -> _BrowserDelegate:
        """Start the device browser if not already running.  Must run on main thread."""
        if self._browser is not None:
            return self._browser_delegate

        delegate = _BrowserDelegate.alloc().init()
        browser = ImageCaptureCore.ICDeviceBrowser.alloc().init()
        browser.setDelegate_(delegate)
        browser.setBrowsedDeviceTypeMask_(
            ImageCaptureCore.ICDeviceTypeMaskScanner
            | ImageCaptureCore.ICDeviceLocationTypeMaskLocal
            | ImageCaptureCore.ICDeviceLocationTypeMaskRemote
        )
        browser.start()

        self._browser = browser
        self._browser_delegate = delegate
        return delegate

    # --- Public ScanBackend protocol ---

    def list_scanners(
        self,
        timeout: float = DISCOVERY_TIMEOUT,
        cancel: threading.Event | None = None,
    ) -> list[Scanner]:
        with self._lock:
            try:
                scanners = self._call(
                    self._list_scanners_impl,
                    timeout,
                    cancel,
                    timeout=timeout,
                    cancel=cancel,
                )
            except ScanAborted:
                # Documented contract: a cancelled discovery returns no
                # scanners rather than raising.
                return []
        for s in scanners:
            s._backend_impl = self
        return scanners

    def open_scanner(self, scanner: Scanner) -> None:
        # If the device isn't cached yet (open_scanner called without
        # prior list_scanners), run a quick targeted discovery.
        if scanner.id not in self._devices:
            self._discover_device(scanner.id)
        with self._lock:
            return self._call(self._open_scanner_impl, scanner)

    def _discover_device(self, scanner_id: str, timeout: float = 10.0) -> None:
        """Run ICC discovery until *scanner_id* appears or timeout."""

        def _discover():
            delegate = self._on_main(self._ensure_browser)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                # Check if device appeared
                for dev in delegate.scanners:
                    uid = _safe_str(dev, "UUIDString") or dev.name()
                    if uid == scanner_id:
                        self._devices[uid] = dev
                        return
                time.sleep(0.3)

        with self._lock:
            self._call(_discover, timeout=timeout)

    def close_scanner(self, scanner: Scanner) -> None:
        # Deliberately no cancel: abort() leaves _abort_event set until the
        # next scan clears it, and abort()-then-close() is the normal
        # teardown path.  Cancelling the close would leak the session.
        with self._lock:
            return self._call(self._close_scanner_impl, scanner)

    def abort_scan(self, scanner: Scanner) -> None:
        device = self._devices.get(scanner.id)
        if device is None:
            return
        try:
            self._on_main(device.cancelScan)
        except MainThreadUnavailableError:
            # The scanning thread polls ``scanner._abort_event`` itself and
            # will stop regardless, so a stuck main thread must not turn
            # abort() into an error for the caller.
            pass

    def scan_pages(
        self, scanner: Scanner, options: ScanOptions
    ) -> Iterator[ScannedPage]:
        with self._lock:
            pages = self._call(
                self._scan_pages_impl,
                scanner,
                options,
                cancel=scanner._abort_event,
            )
        yield from pages

    # --- Implementation (runs on worker thread) ---

    def _list_scanners_impl(
        self, timeout: float, cancel: threading.Event | None = None
    ) -> list[Scanner]:
        delegate = self._on_main(self._ensure_browser)

        if not delegate._done.is_set():
            if not wait_or_cancel(delegate._done, timeout, cancel):
                return []

        def _build_list():
            for removed_dev in delegate._removed:
                uid = _safe_str(removed_dev, "UUIDString") or removed_dev.name()
                self._devices.pop(uid, None)
            delegate._removed.clear()

            for dev in delegate.scanners:
                uid = _safe_str(dev, "UUIDString") or dev.name()
                if uid not in self._devices:
                    self._devices[uid] = dev

            scanners = []
            for dev in delegate.scanners:
                display_name, location = _name_and_location(dev)
                scanners.append(
                    Scanner(
                        name=dev.name(),
                        vendor=_safe_str(dev, "manufacturer"),
                        model=None,
                        backend=self.backend_name,
                        scanner_id=_safe_str(dev, "UUIDString") or dev.name(),
                        uuid=_safe_str(dev, "UUIDString") or None,
                        location=location,
                        # The label Image Capture shows (Bonjour name for
                        # network scanners, device name otherwise).
                        display_name=display_name,
                    )
                )
            return scanners

        return self._on_main(_build_list)

    def _open_scanner_impl(self, scanner: Scanner) -> None:
        device = self._devices.get(scanner.id)
        if device is None:
            raise scan_failure(
                _log,
                ScannerUnavailableError._DEFAULT,
                detail=f"device {scanner.id!r} is no longer listed by ImageCaptureCore",
                cls=ScannerUnavailableError,
            )

        # Retry opening the session.  Network scanners may refuse if the
        # previous session close hasn't fully propagated yet.
        last_error = None
        last_error_code = None
        scan_delegate = None
        for _attempt in range(3):

            def _request_open():
                d = _ScanDelegate.alloc().init()
                device.setDelegate_(d)
                device.requestOpenSession()
                return d

            scan_delegate = self._on_main(_request_open)

            if scan_delegate._open_event.wait(timeout=10.0):
                if scan_delegate.session_open:
                    last_error = None
                    break

            last_error = scan_delegate.error
            last_error_code = scan_delegate.error_code
            # A busy device won't free up within the retry window, and the
            # other holder is unlikely to release in seconds — fail fast.
            if last_error_code in _BUSY_ERROR_CODES:
                break
            time.sleep(2.0)

        if last_error:
            detail = f"requestOpenSession on {scanner.id!r} failed: {last_error}"
            if last_error_code in _BUSY_ERROR_CODES:
                raise scan_failure(
                    _log,
                    ScannerBusyError._DEFAULT,
                    detail=detail,
                    cls=ScannerBusyError,
                )
            if last_error_code in _UNAVAILABLE_ERROR_CODES:
                raise scan_failure(
                    _log,
                    ScannerUnavailableError._DEFAULT,
                    detail=detail,
                    cls=ScannerUnavailableError,
                )
            raise scan_failure(
                _log,
                "Could not open the scanner",
                code=_icc_code(last_error_code),
                detail=detail,
            )

        if scan_delegate is None or not scan_delegate.session_open:
            raise scan_failure(
                _log,
                ScannerUnavailableError._DEFAULT,
                detail=f"timed out waiting for a session on {scanner.id!r}",
                cls=ScannerUnavailableError,
            )

        # Wait for functional unit types to become available (up to 5s).
        self._wait_for(device.availableFunctionalUnitTypes, timeout=5.0)

        self._open_sessions.add(scanner.id)

        # Read per-source capabilities from each functional unit.
        def _read_capabilities():
            source_types = _read_sources_from_device(device)
            remaining_sources = set(source_types)
            source_infos: dict[ScanSource, SourceInfo] = {}

            try:
                fu = device.selectedFunctionalUnit()
                if fu is not None:
                    fu_source = _ICC_SOURCE_MAP.get(fu.type())
                    if fu_source is not None and fu_source in remaining_sources:
                        source_infos[fu_source] = SourceInfo(
                            type=fu_source,
                            resolutions=_read_resolutions(device),
                            color_modes=_read_color_modes_from_fu(fu),
                            max_scan_area=_scan_area_from_fu(fu),
                        )
                        remaining_sources.discard(fu_source)
            except Exception:
                pass

            original_fu_type = None
            try:
                fu = device.selectedFunctionalUnit()
                if fu is not None:
                    original_fu_type = fu.type()
            except Exception:
                pass

            return source_types, remaining_sources, source_infos, original_fu_type

        source_types, remaining, source_infos, original_fu_type = self._on_main(
            _read_capabilities
        )

        # Switch to remaining functional units and read their capabilities.
        for source in remaining:
            icc_type = _SCAN_SOURCE_TO_ICC.get(source)
            if icc_type is None:
                continue
            self._on_main(device.requestSelectFunctionalUnit_, icc_type)

            def _check_fu_selected(expected=icc_type):
                fu = device.selectedFunctionalUnit()
                return fu is not None and fu.type() == expected

            if not self._wait_for(_check_fu_selected, timeout=1.0):
                continue

            def _read_fu_caps(src=source):
                fu = device.selectedFunctionalUnit()
                if fu is None:
                    return None
                return SourceInfo(
                    type=src,
                    resolutions=_read_resolutions(device),
                    color_modes=_read_color_modes_from_fu(fu),
                    max_scan_area=_scan_area_from_fu(fu),
                )

            si = self._on_main(_read_fu_caps)
            if si is not None:
                source_infos[source] = si

        # Restore the original functional unit.
        if original_fu_type is not None:

            def _needs_restore():
                fu = device.selectedFunctionalUnit()
                return fu is None or fu.type() != original_fu_type

            if self._on_main(_needs_restore):
                self._on_main(device.requestSelectFunctionalUnit_, original_fu_type)

                def _check_restored():
                    fu = device.selectedFunctionalUnit()
                    return fu is not None and fu.type() == original_fu_type

                self._wait_for(_check_restored, timeout=1.0)

        # Preserve source_types ordering.
        scanner._sources = [source_infos[s] for s in source_types if s in source_infos]
        scanner._defaults = self._on_main(_read_defaults, device, scanner._sources)

    def _close_scanner_impl(self, scanner: Scanner) -> None:
        self._open_sessions.discard(scanner.id)
        device = self._devices.get(scanner.id)
        if device is None:
            return

        def _request_close():
            d = _ScanDelegate.alloc().init()
            device.setDelegate_(d)
            device.requestCloseSession()
            return d

        close_delegate = self._on_main(_request_close)
        close_delegate._closed_event.wait(timeout=5.0)

    def _scan_pages_impl(
        self, scanner: Scanner, options: ScanOptions
    ) -> list[ScannedPage]:
        device = self._devices.get(scanner.id)
        if device is None or scanner.id not in self._open_sessions:
            raise ScanError(MSG_NOT_OPEN)

        # Create a fresh delegate for each scan.
        scan_delegate = self._on_main(lambda: _ScanDelegate.alloc().init())
        self._on_main(device.setDelegate_, scan_delegate)

        try:
            self._on_main(device.setTransferMode_, _TRANSFER_MODE_MEMORY_BASED)

            # Select scan source if specified, and wait for the switch.
            if options.source is not None:
                icc_type = _SCAN_SOURCE_TO_ICC.get(options.source)
                if icc_type is not None:
                    unit_types = self._on_main(device.availableFunctionalUnitTypes)
                    if unit_types and icc_type in unit_types:
                        self._on_main(device.requestSelectFunctionalUnit_, icc_type)

                        def _check_source(expected=icc_type):
                            fu = device.selectedFunctionalUnit()
                            return fu is not None and fu.type() == expected

                        self._wait_for(_check_source, timeout=2.0)

            # Configure functional unit settings.
            def _configure_fu():
                fu = device.selectedFunctionalUnit()
                if fu is None:
                    return 0
                fu.setResolution_(options.dpi)
                pixel_type = _COLOR_MODE_TO_PIXEL_DATA_TYPE.get(options.color_mode)
                if pixel_type is not None:
                    fu.setPixelDataType_(pixel_type)

                # Pick bit depth: BW wants 1-bit, everything else 8-bit.
                preferred_bpc = 1 if options.color_mode == ColorMode.BW else 8
                supported_depths = fu.supportedBitDepths()
                if supported_depths and supported_depths.containsIndex_(preferred_bpc):
                    fu.setBitDepth_(preferred_bpc)
                elif supported_depths and supported_depths.count() > 0:
                    idx = supported_depths.indexGreaterThanOrEqualToIndex_(
                        preferred_bpc
                    )
                    if idx == 2**63 - 1:  # NSNotFound
                        idx = supported_depths.firstIndex()
                    fu.setBitDepth_(idx)
                else:
                    fu.setBitDepth_(8)

                if options.scan_area is not None:
                    factor = _measurement_factor(fu.measurementUnit())
                    if factor is None:
                        factor = MM_PER_INCH * 10
                    x_val = options.scan_area.x / factor
                    y_val = options.scan_area.y / factor
                    w_val = options.scan_area.width / factor
                    h_val = options.scan_area.height / factor
                    fu.setScanArea_(((x_val, y_val), (w_val, h_val)))
                else:
                    phys = fu.physicalSize()
                    fu.setScanArea_(((0, 0), (phys.width, phys.height)))

                # Compute expected pixel height for progress reporting.
                scan_area = fu.scanArea()
                unit_factor = _measurement_factor(fu.measurementUnit())
                if unit_factor is None:
                    unit_factor = MM_PER_INCH * 10
                area_mm = scan_area.size.height * unit_factor
                return int(area_mm / (MM_PER_INCH * 10) * options.dpi)

            expected_height = self._on_main(_configure_fu)

            check_progress(options.progress, 0)

            # Brief pause so the device can process config changes.
            time.sleep(0.5)

            is_feeder = options.source == ScanSource.FEEDER
            all_pages = self._collect_scan_rounds(
                scanner, device, scan_delegate, options, is_feeder, expected_height
            )

            check_progress(options.progress, 100)
            return all_pages
        except (ScanError, ScanAborted):
            raise
        except Exception as exc:
            raise scan_failure(
                _log,
                "Scan failed",
                code=type(exc).__name__,
                detail=f"unexpected error scanning on {scanner.id!r}: {exc!r}",
                exc_info=exc,
            ) from exc

    def _collect_scan_rounds(
        self,
        scanner: Scanner,
        device,
        scan_delegate,
        options: ScanOptions,
        is_feeder: bool,
        expected_height: int,
    ) -> list[ScannedPage]:
        """Drive ``requestScan`` rounds and gather the resulting pages.

        A flatbed scan runs exactly one round.  A feeder keeps scanning until
        a round yields no page: ImageCaptureCore signals the end of the stack
        with an empty pass — or, on some devices, a "no documents in feeder"
        completion error.  Either way that is the normal terminator once at
        least one page has been collected, so the run stops and returns the
        pages instead of surfacing the condition as an error.  Only an empty
        *first* round means the feeder was genuinely empty.
        """
        all_pages: list[ScannedPage] = []

        while True:
            scan_delegate._scan_done.clear()
            scan_delegate.error = None
            scan_delegate.error_code = None
            scan_delegate.completed_pages = []
            scan_delegate._current_bands = []
            scan_delegate._rows_received = 0
            scan_delegate._last_pct = 0
            scan_delegate._aborted = False
            scan_delegate._expected_height = expected_height
            scan_delegate._progress = options.progress

            check_progress(options.progress, -1)

            self._on_main(device.requestScan)

            # Poll with short timeouts so scanner.abort() is responsive.
            while not scan_delegate._scan_done.wait(timeout=0.25):
                if scanner._abort_event.is_set():
                    self._on_main(device.cancelScan)
                    raise ScanAborted()

            if scan_delegate._aborted:
                self._on_main(device.cancelScan)
                raise ScanAborted()

            # Flush the last (or only) page and collect this round's pages
            # *before* interpreting any completion error: a feeder's final
            # pass can deliver a sheet and then report "no documents".
            if scan_delegate._current_bands:
                scan_delegate._finish_page()

            new_pages = list(scan_delegate.completed_pages)
            for bands, w, h, bpc, nc, pdt in new_pages:
                raw, width, height, mode = _assemble_image(bands, w, h, bpc, nc, pdt)
                all_pages.append(
                    ScannedPage(
                        data=raw,
                        width=width,
                        height=height,
                        color_mode=mode,
                    )
                )

            if scan_delegate.error:
                detail = (
                    f"requestScan on {scanner.id!r} completed with error: "
                    f"{scan_delegate.error}"
                )
                if scan_delegate.error_code in _CANCEL_ERROR_CODES:
                    raise scan_failure(
                        _log, ScanAborted._DEFAULT, detail=detail, cls=ScanAborted
                    )
                # ImageCaptureCore has no "feeder empty" code, so the pass
                # after the last sheet surfaces as a generic, vendor-specific
                # scanner error.  Once we've collected at least one page that
                # is the normal end-of-feeder signal, not a failure — stop and
                # return what we scanned instead of discarding it.
                if is_feeder and all_pages:
                    _log.debug("Feeder run ended: %s", detail)
                    break
                raise scan_failure(
                    _log,
                    "Scan failed",
                    code=_icc_code(scan_delegate.error_code),
                    detail=detail,
                )

            if not new_pages:
                # An empty pass ends a feeder run once pages exist; otherwise
                # the feeder was empty to begin with.
                if is_feeder:
                    if all_pages:
                        break
                    raise scan_failure(
                        _log,
                        FeederEmptyError._DEFAULT,
                        detail="first feeder pass returned no page",
                        cls=FeederEmptyError,
                    )
                raise scan_failure(
                    _log, MSG_NO_IMAGE, detail="requestScan returned no image data"
                )

            if not is_feeder:
                break

        return all_pages
