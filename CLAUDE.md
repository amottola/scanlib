# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Run all tests (excluding hardware tests that need a physical scanner)
pytest tests/ --ignore=tests/test_hardware.py -v

# Run a single test file
pytest tests/test_types.py -v

# Run a single test
pytest tests/test_types.py::TestScanner::test_context_manager -v

# Run hardware integration tests (requires connected scanner)
pytest tests/test_hardware.py -v

# Build Sphinx docs
pip install -e ".[docs]"
cd docs && make html

# Install for development (builds C extension)
pip install -e ".[dev]"

# Run pre-commit hooks on all files
pre-commit run --all-files

# Code is formatted with Black (runs automatically via pre-commit)
python -m black .
```

## Architecture

Scanlib is a multiplatform document scanning library. It provides a unified Python API across four backends: SANE (Linux, ctypes to libsane), ImageCaptureCore (macOS, pyobjc), WIA 2.0 (Windows, comtypes + ctypes), and eSCL/AirScan (cross-platform, direct HTTP to network scanners).

### C accelerator extension (`_scanlib_accel`)

A required CPython C extension provides pixel conversion, BMP parsing, and JPEG encoding:

- **`rgb_to_gray`** — RGB to grayscale conversion using integer luminance formula
- **`rgb_to_bgr`** — RGB to BGR channel swap (used by WIC encoder on Windows)
- **`gray_to_bw`** — grayscale to 1-bit packed conversion (configurable threshold, default 128)
- **`bw_to_gray`** — 1-bit packed to 8-bit grayscale unpacking (0→0, 1→255)
- **`trim_rows`** — removes row padding from raw scan data
- **`rotate_pixels`** — clockwise pixel rotation (90°/180°/270°) for 8-bit grayscale, RGB, and 1-bit BW
- **`bmp_to_raw`** — BMP file to raw pixel conversion (handles 1/8/24/32-bit BMPs, BGR→RGB swap, bottom-up reordering)
- **`encode_jpeg`** — JPEG encoding via libjpeg (Linux only, compiled conditionally via `#ifdef HAVE_JPEGLIB`)
- **`decode_jpeg`** — JPEG decoding via libjpeg (Linux only, `#ifdef HAVE_JPEGLIB`). Returns `(raw_pixels, width, height, components)`. Used by the eSCL backend to decode scanner responses.

The extension is built from `src/accel/_scanlib_accel.c`. Build configuration is in `setup.py`. On Linux, `setup.py` links against libjpeg and defines `HAVE_JPEGLIB` to enable the JPEG encoder/decoder. The GIL is released during computation in all functions.

### Page encoding (`_jpeg.py` and `_types.py`)

`_jpeg.py` provides unified `encode_jpeg()` and `decode_jpeg()` using platform-native codecs with no fallback chain:

- **macOS**: ImageIO framework (always available, via ctypes)
- **Windows**: WIC — Windows Imaging Component (always available, via raw COM vtable calls with ctypes). Uses `IWICImagingFactory`/`IWICBitmapEncoder`/`IWICBitmapFrameEncode`. The factory is created lazily on first encode to avoid COM apartment conflicts with comtypes (which defaults to STA). Quality is set via `IPropertyBag2::Write` with `"ImageQuality"` property. Color images require RGB→BGR conversion via `rgb_to_bgr` from `_scanlib_accel`.
- **Linux**: libjpeg, compiled into the `_scanlib_accel` C extension at build time (requires `libjpeg-dev` headers). The `_jpeg.py` Linux branch is a thin wrapper that calls `_scanlib_accel.encode_jpeg`.

The file is structured as a single `if sys.platform` block that defines `encode_jpeg()` and `decode_jpeg()` directly for each platform — no dispatch function or boolean flags. `decode_jpeg()` returns `(raw_pixels, width, height, components)` and is used by the eSCL backend to decode JPEG responses from scanners.

PNG encoding is handled in `build_pdf()` (`_types.py`) using stdlib `zlib` for deflate compression — no external dependency. Each `ScannedPage` exposes both `to_jpeg(quality)` and `to_png()` methods. When `image_format` is not specified, `build_pdf()` defaults to PNG for BW mode (1-bit packs much smaller than JPEG's 8-bit grayscale) and JPEG for color/grayscale.

### Backend selection and thread dispatch

`_get_backend()` in `__init__.py` selects the backend by `sys.platform` and caches it globally. On Linux and Windows, a `_CompositeBackend` wraps the platform backend together with the eSCL backend — `list_scanners()` runs both in parallel and deduplicates. A platform scanner and an eSCL scanner are treated as the **same physical device** when their `Scanner.uuid` values match **or** their IPs match (the eSCL IP comes from mDNS; the platform IP, when present, is parsed out of the scanner's name, e.g. a SANE `escl:` URI). `Scanner.uuid` is a public field populated on macOS (where it equals `id`), on WIA for network/WSD scanners (extracted from the WSD port name via `_extract_wsd_uuid`), and on eSCL (from the mDNS `UUID` record); it is `None` on SANE. Which duplicate survives is controlled by the composite's `prefer_escl` flag, which `_get_backend()` sets from the `SCANLIB_ESCL=1` environment variable: on **Linux/Windows** the platform driver wins by default (the eSCL duplicate is dropped), because the platform backend is always on, but setting `SCANLIB_ESCL=1` flips the preference so the eSCL entry wins there too. On macOS, only `MacOSBackend` is used by default (ImageCaptureCore already handles eSCL natively); setting `SCANLIB_ESCL=1` is what enables the composite backend there at all, and since enabling it signals a preference for eSCL the macOS composite always runs with `prefer_escl=True`. Because ImageCaptureCore delivers discovery callbacks on the main thread's run loop, the composite pumps the run loop (via `pump_run_loop` in `_macos.py`) while waiting for the discovery threads when called on the macOS main thread — otherwise the platform backend would be starved and return nothing. The UUID match is what collapses the ImageCaptureCore/eSCL duplicate for the same network scanner on macOS, and the WIA/eSCL duplicate on Windows. Each backend handles its own thread safety internally:

- **SANE**: used directly (synchronous ctypes, thread-safe)
- **macOS**: `MacOSBackend` uses a lock and main-thread dispatch — from the main thread, calls run directly; from a background thread, calls are forwarded via `performSelectorOnMainThread:withObject:waitUntilDone:modes:` with `waitUntilDone:NO` and the common run-loop modes (ImageCaptureCore delivers callbacks to the main thread — verified: a browser started on a secondary thread still calls back on the main thread, so a private worker run loop does *not* work). Background-thread usage requires the main thread to be running a run loop; every wait is bounded so that when it isn't, calls raise `MainThreadUnavailableError` instead of hanging. `_call` publishes the caller's deadline/cancel onto the worker thread via the `_dispatch_ctx` thread-local, and `_on_main` reads it back through `_dispatch_budget()` — this is why the ~20 `_on_main` call sites don't each take a timeout. The per-dispatch ceiling is `MAIN_DISPATCH_TIMEOUT` (10 s), floored at 0.25 s so the last dispatch of an operation still gets a chance once the overall budget is spent. Headless macOS callers should set `SCANLIB_ESCL=1`, which routes discovery/scanning through eSCL and needs no run loop.
- **WIA**: `WiaBackend` owns a dedicated STA worker thread with a Win32 message pump (`MsgWaitForMultipleObjects` + `PeekMessage`/`DispatchMessage`) — all calls are marshalled to the worker thread which owns the COM apartment. The message pump is required because WIA COM objects are apartment-threaded and need message processing for COM marshaling. A Win32 event is used to signal work availability to the message loop.
- **eSCL**: `EsclBackend` uses direct HTTP(S) via stdlib `http.client`. No threading requirements — all calls are synchronous on the caller's thread. Self-signed TLS certificates are accepted (common for consumer scanners).

Both macOS and WIA backends patch `scanner._backend_impl` on returned Scanner objects so subsequent calls route through the dispatch layer. The composite backend delegates each scanner's operations to whichever backend discovered it.

### Scanner lifecycle

1. `list_scanners()` returns lightweight `Scanner` objects (no device session). `str(scanner)` returns `location` if set, otherwise the backend-computed `display_name` — the label the OS shows for the scanner (`vendor model` on SANE, since its `name` is a device URI; the native device name on macOS/WIA/eSCL). It falls back to `vendor model`/`name` when no `display_name` was supplied (e.g. a scanner opened by id). Each Scanner has `id` (unique per device: device URI on SANE, UUID on macOS, WIA device ID on Windows, `escl:{ip}:{port}` on eSCL), `name` (platform-specific: device URI on SANE, display name on macOS/WIA, `ty` TXT record on eSCL), `vendor` (scanner manufacturer when available: SANE, macOS, and WIA — the WIA value is read from the PnP property store, not WIA itself; None on eSCL), `model` (SANE and WIA — likewise from the PnP store on WIA; None on macOS/eSCL), `location` (free-form string from the mDNS `note`; on macOS only the bus descriptor — e.g. "USB" — for locally attached devices, since ImageCaptureCore's `locationDescription` carries the *Bonjour name* for network scanners, which `_name_and_location` routes to `display_name` instead of `location`), and `uuid` (lower-cased device UUID used for cross-backend dedup: the device UUID on macOS, the WSD UUID on WIA network scanners, the mDNS `UUID` on eSCL; None on SANE).
2. `scanner.open()` / `with scanner:` opens a device session; the backend populates `sources` (list of `SourceInfo`) and `defaults`
3. `scanner.scan(...)` calls `scanner.scan_pages()` which yields `ScannedPage` objects (raw pixels), then `build_pdf()` converts them into a single PDF
4. `scanner.scan_pages(...)` yields individual `ScannedPage` objects for preview/reordering workflows
5. `scanner.abort()` cancels an in-progress scan from any thread; raises `ScanAborted` on the scanning thread
6. `scanner.close()` releases the session

`scanner.sources` returns `list[SourceInfo]` where each `SourceInfo` bundles `type` (ScanSource), `resolutions`, `color_modes`, and `max_scan_area` for one source. `sources` and `defaults` raise `ScannerNotOpenError` if accessed before `open()`.

### ScannedPage and build_pdf

Backends yield `ScannedPage` objects containing raw pixel data (no PNG wrapper). Each page has a `color_mode` field (`ColorMode.COLOR` for 3-byte RGB, `ColorMode.GRAY` for 1-byte grayscale, `ColorMode.BW` for 1-bit packed). Each `ScannedPage` has `to_jpeg(quality)` and `to_png()` methods for encoding and a `rotate(degrees)` method for clockwise rotation (90/180/270). The public `build_pdf()` function in `_types.py` consumes an iterable of `ScannedPage` objects, applies color mode conversion if needed (using `rgb_to_gray`/`gray_to_bw` from `_scanlib_accel`), encodes each page as JPEG or PNG, and writes a minimal PDF 1.4 file. The streaming design means only one page's raw pixels live in memory at a time.

`scanner.scan()` is a convenience that calls `scan_pages()` + `build_pdf()` internally. For page preview/rearrangement workflows, call `scan_pages()` directly, then `build_pdf()` after reordering.

### Multi-page scanning

- **Feeder**: backends loop automatically (SANE detects "no docs" error, WIA catches `WIA_ERROR_PAPER_EMPTY` exception, macOS receives all pages in one `requestScan()` with page boundaries detected by `dataStartRow` resetting to 0)
- **Flatbed multi-page**: `Scanner.scan_pages()` owns the `next_page` loop — each page is yielded before the callback is invoked, so the caller can preview/process the page before deciding whether to continue. Backends scan one flatbed round per call; `scan_pages()` calls the backend again if `next_page` returns `True`

### macOS memory-based transfer

The macOS backend uses `ICScannerTransferModeMemoryBased` with `scannerDevice:didScanToBandData:` delegate callbacks. Band data is accumulated per-page in `_ScanDelegate`, then stitched into complete raw images by `_assemble_image()`.

Key implementation details:
- **Bit depth must be set** on the functional unit before scanning — the backend queries `supportedBitDepths` (an `NSIndexSet`) and picks 1-bit for BW or 8-bit for gray/color. Without setting bit depth the scanner may complete instantly with no data
- A **fresh delegate** is created for each phase (open, scan, close) — reusing delegates across phases causes `requestScan()` to complete instantly with no data
- Session open has **retry logic** (up to 3 attempts with 2s delays) because network scanners may refuse reopening immediately after a close
- Open sessions are tracked via a simple `_open_sessions` set (no delegate caching needed)
- The scanner may return extra components (e.g. 4-component RGBX for RGB mode); `_assemble_image()` strips the extra channel

### WIA 2.0 streamed transfer

The WIA backend uses the WIA 2.0 low-level COM interfaces (`IWiaTransfer` + `IWiaTransferCallback`) for streamed, memory-based transfers with progress reporting. COM interface definitions are declared using comtypes with vtable order verified against the Windows SDK `wia_lh.h` header.

Key interfaces:
- **`IWiaDevMgr2`** — device enumeration (`EnumDeviceInfo`) and connection (`CreateDevice`)
- **`IWiaPropertyStorage`** — property access via `ReadMultiple`/`WriteMultiple`/`GetPropertyAttributes` with `PROPSPEC`/`PROPVARIANT` ctypes structures
- **`IWiaItem2`** — represents device/scan items; `EnumChildItems` to get scannable items, `GetItemCategory` to identify each (Flatbed vs Feeder vs Auto)
- **`IWiaTransfer`** — `Download()` initiates a blocking scan that invokes callbacks
- **`IWiaTransferCallback`** — implemented as a `comtypes.COMObject`; `TransferCallback` receives progress (`lPercentComplete` 0-100), `GetNextStream` is called once per page to provide a memory-backed `IStream` (via `CreateStreamOnHGlobal`)

Transfer flow: `Download()` blocks while invoking `GetNextStream` (once per page) and `TransferCallback` (progress + end-of-stream signals). On `END_OF_STREAM`, the BMP data is read from the `IStream` via `GetHGlobalFromStream` and converted to raw pixels using `_bmp_to_raw` from the C accelerator extension. BMP format is used for maximum device compatibility.

Each scan source is scanned through its **own** child item, not a single item with `WIA_DPS_DOCUMENT_HANDLING_SELECT` flipped. `_enum_scan_items` maps `ScanSource` → child item by `GetItemCategory` (`_WIA_CATEGORY_FLATBED`/`_WIA_CATEGORY_FEEDER`), and `_handles` stores `(root_item, child_map, default_child)`. This matters for empty-feeder detection: scanning the feeder through the flatbed item makes some drivers (e.g. Epson WSD) scan blank pages forever, whereas the dedicated feeder item raises `WIA_ERROR_PAPER_EMPTY` immediately (mapped to `FeederEmptyError`). The select property is still written for single-item scanners that lack per-source children (`child_map` empty → `default_child`).

Max scan area is determined via a 4-level fallback chain in `_read_wia_max_scan_area`: (1) WIA 2.0 item-level `WIA_IPS_MAX_HORIZONTAL/VERTICAL_SIZE`, (2) WIA 1.0 device-level `WIA_DPS_MAX_HORIZONTAL/VERTICAL_SIZE`, (3) derived from `XEXTENT`/`YEXTENT` property range max + current resolution, (4) fallback to the bounding box of US Letter and A4 (2159 x 2970 in 1/10 mm). This ensures `max_scan_area` is always populated.

Manufacturer and model are not exposed by WIA itself (its `WIA_DIP_VEND_DESC` reports the *driver* vendor — e.g. "Microsoft" for the generic WSD driver — and there is no model property). `_read_pnp_vendor_model` reads the real `DEVPKEY_Device_Manufacturer`/`DEVPKEY_Device_Model` from the Windows PnP property store via `cfgmgr32`: the device interface path from `WIA_DIP_PNP_ID` is resolved to a device instance id with `CM_Get_Device_Interface_PropertyW` (which handles the path→id separator quirks), then to a devnode via `CM_Locate_DevNodeW`, then read with `CM_Get_DevNode_PropertyW`. Any failure degrades silently to `(None, None)`.

The module guards all Windows-specific imports (`comtypes`, `ctypes.wintypes`, `ctypes.windll`) with try/except and provides stubs so it can be imported on non-Windows for testing.

### eSCL (AirScan) direct HTTP backend

The eSCL backend (`backends/_escl.py`) communicates directly with network scanners using the eSCL protocol over HTTP/HTTPS. No OS-level scanner drivers are required. Uses only stdlib modules (`http.client`, `xml.etree`, `ssl`).

**Discovery**: Uses `discover_escl_services()` from `_mdns.py` to browse for `_uscan._tcp` and `_uscans._tcp` mDNS services. Extracts IP, port, TLS flag, resource path (`rs` TXT record), device name (`ty`), location (`note`), and UUID for deduplication. Services discovered under `_uscans._tcp` use HTTPS.

**Capabilities**: `GET /<rs>/ScannerCapabilities` returns XML with `<scan:Platen>` and `<scan:Adf>` elements. The parser extracts discrete resolutions or normalizes resolution ranges, color modes (`BlackAndWhite1`/`Grayscale8`/`RGB24`), and max scan area. All eSCL units are 1/300 inch; conversion to scanlib's 1/10 mm: `tenths_mm = round(escl * 254 / 300)`.

**Scanning**: `POST /<rs>/ScanJobs` with XML settings creates a job (201 + Location header). `GET <job>/NextDocument` retrieves pages as JPEG. For feeder scanning, NextDocument is called in a loop until 404 (no more pages). For flatbed, one page per job. Abort sends `DELETE <job>`. Before creating a feeder job the backend reads `<scan:AdfState>` from `ScannerStatus` (`get_adf_state`) and raises `FeederEmptyError` if it is `ScannerAdfEmpty` — otherwise the scanner physically engages the (empty) ADF and some models keep producing blank pages instead of cleanly signalling end-of-feed. This is best-effort: scanners that don't report `AdfState` fall through to the job, where a zero-page result still raises `FeederEmptyError`.

**Image decoding**: Scanner JPEG responses are decoded to raw pixels using `decode_jpeg()` from `_jpeg.py` (platform-native: ImageIO on macOS, WIC on Windows, libjpeg on Linux). If BW mode was requested, the decoded grayscale is converted to 1-bit packed using `gray_to_bw` from the C extension.

### mDNS service discovery (`_mdns.py`)

Built-in multicast DNS client using only `socket` and `struct`. Sends PTR queries for `_uscan._tcp.local.` and `_uscans._tcp.local.` to `224.0.0.251:5353` and parses responses for PTR, TXT, SRV, A, and AAAA records. Because the client binds the multicast port and joins the group, it also receives unsolicited announcements for unrelated services on the LAN (screen sharing on `_rfb._tcp`, AirPlay, `_companion-link`, …); `_parse_responses` therefore keeps only PTR records whose owner name is one of the queried `_uscan`/`_uscans` service types (`_SERVICE_TYPE_SET`), so other devices (iPhones, Macs, VMs) are not misreported as scanners. The query is **retransmitted** with growing intervals (capped at 1s) until a service resolves or the timeout elapses — multicast is lossy (especially over Wi-Fi) and a single query/response can be dropped or suppressed as a duplicate, which previously made discovery flaky on macOS (where the always-running `mDNSResponder` triggers duplicate suppression). A browse is only considered "answered" once a service instance resolves to an IP (`_resolvable_instances`); `_resolve_srv_addresses` links A/AAAA records carried under the SRV target hostname to the service instance name, including across separate packets.

Two public APIs:
- `get_location_map(timeout)` → `LocationMap` with IP→note and name→note mappings (used by SANE/WIA backends for the `location` property)
- `discover_escl_services(timeout)` → `list[EsclServiceInfo]` with full service details (used by the eSCL backend)

Both share a common `_browse_mdns()` that performs the network I/O. Results from `get_location_map` are cached for 60 seconds via `browse_in_thread()`. SRV records provide both the port and the target hostname for address resolution.

## Conventions

- All scan areas are in 1/10 millimeters (e.g., full A4 = `ScanArea(0, 0, 2100, 2970)`)
- Backends implement the `ScanBackend` Protocol (5 methods: `list_scanners`, `open_scanner`, `close_scanner`, `scan_pages`, `abort_scan`)
- **Errors**: backends build every exception with `scan_failure(_log, message, code=..., detail=..., cls=...)` from `_types.py`, never with a bare `ScanError(f"...{exc}")`. The message is one short sentence for a message box (no device ids, URIs, values or raw driver text, ≤100 chars); generic failures append the native code (`WIA 0x80004005`, `SANE 4`, `HTTP 400`, `ImageCapture -9923`, or the Python exception class name). Busy/unavailable/feeder-empty/cancelled use the exception class `_DEFAULT` text; shared phrases are the `MSG_*` constants. Everything diagnostic goes in `detail` (exposed as `ScanLibError.detail`). `scan_failure` logs only at DEBUG, since backends may catch and recover; `log_failure` logs once at the real level where errors leave the library (`Scanner.open`, `Scanner.scan_pages`, `list_scanners`). Each module uses `_log = logging.getLogger(__name__)`; the package installs only a `NullHandler`
- Backend modules are prefixed with `_` (private); the public API is only what `__init__.py` exports via `__all__`
- Hardware tests use `@pytest.mark.hardware` and auto-skip when no scanner is detected
- Free-threaded Python (3.14t+) is supported: the C extension declares `Py_MOD_GIL_NOT_USED`, has no mutable global state, and only takes immutable `bytes` inputs, so it can release the GIL safely. `tests/test_free_threading.py` (runs only on GIL-disabled builds) fails if importing scanlib or a platform dependency re-enables the GIL; keep new C code and new dependencies free-threading-safe
- Page encoding supports JPEG via `_jpeg.py` (platform-native: ImageIO on macOS, WIC on Windows, libjpeg on Linux) and lossless PNG via stdlib `zlib`; pixel conversion is in `_scanlib_accel`; JPEG decoding via `decode_jpeg()` in `_jpeg.py`; PDF assembly is in `build_pdf()` (`_types.py`)
- `_types.py` contains all public types, exceptions, the `ScanBackend` protocol, `build_pdf()`, and shared utilities (`check_progress`, `MM_PER_INCH`)
