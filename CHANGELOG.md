# Changelog

## Unreleased

### Bug fixes

- **WIA: errors inside the transfer callback are no longer reported as a
  scanner failure.** comtypes converts an exception raised in a COM callback
  into a bare `E_FAIL`, so a scanlib-side problem surfaced as `Scan failed
  while transferring the image (WIA 0x80004005).` The callback now records the
  exception and the scan fails with `Could not process the scanned image
  (<ExceptionType>).`, with the traceback in `detail` and the log.
- **WIA: a missing or unloadable `_scanlib_accel` extension now fails at
  import.** The WIA backend silently replaced `bmp_to_raw` with `None` when the
  extension could not be imported, so every scan failed only once the first
  page arrived. Applications that freeze scanlib (PyInstaller, py2exe, …) must
  bundle the top-level `_scanlib_accel` module alongside the `scanlib`
  package.

## 1.3.3

### New features

- **Short, consistent error messages, with diagnostics in `detail` and the
  log.** Every backend now raises errors whose message is one short sentence
  suitable for a message box, with no device ids, URIs or raw driver dumps.
  Generic failures say which step failed and end with the native code in
  parentheses, e.g. `Scan failed while setting the scan area (WIA
  0x80004005).`, `The scanner rejected the scan settings (HTTP 400).`,
  `Could not apply the resolution setting (SANE 4).` Busy, unreachable,
  empty-feeder, cancelled, paper-jam, cover-open and warming-up conditions
  use fixed, actionable sentences.
- **`ScanLibError.detail`** holds the technical diagnostics (device, exact
  values sent, driver message, HTTP response body), or `None`.
- **Logging.** scanlib logs through the standard `logging` module under the
  `scanlib` logger (with only a `NullHandler` installed by default). Each
  failure is logged once, as it leaves the library: ERROR with traceback
  for scan failures, WARNING for busy/unreachable scanners, INFO for
  cancelled scans and empty feeders. Opening a scanner and starting a scan
  are logged at INFO with the requested settings.
- **CLI `-v`/`-vv`** logs diagnostics to stderr.

### Behavior changes

- Error message texts changed (see above). Code that matched on message
  text should match on the exception class instead, or read `detail`.
- `MainThreadUnavailableError` (new in 1.3.2) now has a short message; the
  guidance about running an `NSRunLoop` or setting `SCANLIB_ESCL=1` moved to
  its `detail` and the log.
- WIA: a paper jam, open cover or warming-up scanner now raises `ScanError`
  with a specific message. Previously a jam partway through a feeder run
  ended the run quietly and returned the pages already scanned.
- macOS: opening a scanner that ImageCaptureCore no longer lists, or whose
  session never opens, now raises `ScannerUnavailableError` (a `ScanError`
  subclass) instead of a plain `ScanError`.
- eSCL: a network error while creating a scan job raises
  `ScannerUnavailableError`.

### Packaging

- **Python 3.9 is no longer supported; Python 3.15 is.** scanlib now requires
  Python 3.10 or later (3.9 reached end of life in October 2025). The stable-ABI
  wheel is now tagged `cp310-abi3`, and free-threaded wheels are built for
  3.14t and 3.15t.
- Free-threaded Python is now tested in CI on every push (3.14t and 3.15t on
  all three platforms), including a check that importing scanlib and its
  platform dependencies keeps the GIL disabled.
- License metadata now uses the SPDX form (`license = "MIT"` plus
  `license-files`), fixing setuptools' deprecation warning during builds.
  Building from source requires setuptools 77 or later.

## 1.3.2

### Bug fixes

- **macOS calls no longer hang forever when the main thread isn't running a
  run loop.** ImageCaptureCore delivers every callback to the main thread, so
  the macOS backend dispatches its calls there — but it dispatched with
  `waitUntilDone:YES` and then waited without a bound. In a process whose main
  thread never services an `NSRunLoop` (a headless script, or a GUI app not
  running a Cocoa event loop), any call made from a background thread blocked
  forever, ignoring both `timeout` and `cancel`. At interpreter exit this could
  deadlock the whole process, since a non-daemon caller (e.g. the thread behind
  `asyncio.to_thread`) is joined by `threading._shutdown`.

  Every main-thread dispatch is now asynchronous and bounded, and honours the
  caller's `timeout` and `cancel`. This covers `list_scanners`, `open_scanner`,
  `close_scanner`, `scan_pages`, `abort_scan`, and the internal device-discovery
  and polling helpers. Dispatches are also queued in the common run-loop modes,
  so they still land while the main thread sits in a modal or event-tracking loop.

### Behaviour changes

- **Calls that previously hung now raise `MainThreadUnavailableError`** (new,
  exported, a subclass of `ScanLibError`) once their wait budget is spent.
  Callers that relied on the old behaviour were relying on a hang, but code that
  catches only `ScanError` will not catch this — catch `ScanLibError`, or
  `MainThreadUnavailableError` specifically, if you call from a background thread
  on macOS. A cancelled `list_scanners()` still returns `[]` as documented, and
  `abort()` still succeeds even when the main thread is stuck.

  **This is a fast failure, not a headless fix.** ImageCaptureCore delivers its
  callbacks to the main thread specifically — not to whichever thread started the
  browser, and not to any run loop scanlib could run itself — so a library cannot
  work around an unresponsive main thread. To scan from a headless process on
  macOS, set `SCANLIB_ESCL=1` to reach network scanners through the eSCL backend,
  which needs no run loop at all.

## 1.3.1

### New features

- **`ScannerUnavailableError`** — raised when a scanner can't be reached
  (offline, asleep, or disconnected) rather than held by another session.
  Subclass of `ScanError`, mapped from each backend's native unreachable signal.

### Bug fixes

- **Empty-feeder scans now stop cleanly on every backend** — an empty feeder
  raises `FeederEmptyError` (a flatbed with no data raises `ScanError`),
  instead of the previous backend-specific failures: eSCL yielded nothing
  (a confusing `ValueError` from `build_pdf`) and now checks the ADF state
  (`ScannerStatus`) before creating a job; WIA scanned blank pages from an
  empty feeder forever (some drivers, e.g. Epson WSD) and now scans each
  source through its own WIA child item, so the feeder reports
  `WIA_ERROR_PAPER_EMPTY` immediately rather than running the scanner.
- **macOS feeder scans no longer fail at the end of the stack.** The
  end-of-feeder signal after the last sheet was raised as an error, discarding
  every page already scanned; it now ends the run normally.
- **macOS network scanners show their Bonjour name without a redundant
  location.** The Bonjour name, reported by ImageCaptureCore in
  `locationDescription`, is now the display name with `location` left unset;
  USB devices keep their bus descriptor ("USB").
- **Scan errors are classified by status code, not message text** (ICReturn /
  `SANE_Status` / WIA `HRESULT`) instead of locale-dependent substring matching.
  This also corrects the macOS busy set, which listed the *cancel* code (−9924)
  as in-use and omitted remote-in-use (−9926).

## 1.3.0

### New features

- **`ScannerBusyError`** — raised when a scanner is already in use by another
  session or application.  Subclass of `ScanError`, mapped from each backend's
  native busy signal (ImageCaptureCore in-use codes, `SANE_STATUS_DEVICE_BUSY`,
  eSCL HTTP 409/503, WIA busy/locked errors).
- **`Scanner.uuid`** — lower-cased device UUID when available (macOS, WIA
  network scanners, eSCL); `None` on SANE.  Identifies the same physical
  device across backends.

### Improvements

- **A network scanner found by both a platform backend and eSCL is now
  reported once on every platform**, matched by UUID or IP.  The platform
  driver wins the duplicate by default (eSCL on macOS, where it is opt-in);
  `SCANLIB_ESCL=1` makes eSCL win everywhere.
- **WIA now reports the real manufacturer and model**, read from the Windows
  PnP property store via `cfgmgr32` — WIA itself only exposes the driver
  vendor (e.g. "Microsoft" for WSD scanners).
- **`str(scanner)` matches the name the OS shows** — `vendor model` on SANE
  (whose `name` is a device URI), the native device name on macOS/WIA/eSCL.
  `location`, when set, still takes precedence.
- **The requested color mode is always honoured.**  Pages a scanner returns
  in a richer mode than requested (e.g. RGB for grayscale, common over eSCL)
  are down-converted consistently across all backends.
- **eSCL discovery is far more reliable.**  The mDNS query is retransmitted
  with growing intervals until a scanner resolves, and address records carried
  under the SRV target hostname are linked across packets.
- **eSCL works under the composite backend on macOS** (`SCANLIB_ESCL=1`) — the
  ImageCaptureCore run loop is pumped during discovery, which previously
  starved the platform backend.
- **SANE no longer probes the network** (passes `local_only`), leaving network
  scanners to eSCL and silencing the HTTP 404 noise its network backends
  printed during discovery.
- macOS no longer reports a redundant `location` when ImageCaptureCore echoes
  the device name as its `locationDescription`.

### Bug fixes

- **eSCL discovery no longer misreports non-scanner devices (iPhones, Macs,
  VMs) as scanners.**  The mDNS browser also receives unrelated service
  announcements on the LAN (screen sharing, AirPlay, …); it now keeps only
  PTR records for the `_uscan`/`_uscans` service types it queries.
- **eSCL discovery skips link-local (`fe80::…`) addresses** — not connectable
  without a zone scope — and prefers IPv4, avoiding unusable duplicate entries.

## 1.2.0

### New features

- **eSCL (AirScan) backend** — network scanners are discovered via mDNS
  and driven directly over HTTP/HTTPS using the eSCL protocol.  No OS-level
  scanner drivers needed for network devices.  Enabled automatically on
  Linux and Windows; opt-in on macOS via `SCANLIB_ESCL=1`.
- **Command-line interface** — `scanlib list`, `scanlib info`, and
  `scanlib scan` for listing scanners, viewing capabilities, and scanning
  from the shell.  Installed as a console script via pip.  Supports all
  scan options (DPI, color mode, source, scan area, format, quality,
  multi-page) with progress reporting.
- **JPEG decoding** — platform-native JPEG decoders added to `_jpeg.py`
  (ImageIO on macOS, WIC on Windows, libjpeg on Linux) for the eSCL
  backend.
- **`scanlib.open_scanner(id)`** — open a scanner directly by its ID
  without running discovery.  Instant for eSCL and SANE; runs quick
  targeted discovery on macOS ImageCaptureCore.
- **`scanlib reset`** — CLI command to cancel stale eSCL scan jobs.
- **Configurable BW threshold** — `bw_threshold` parameter (0–255) on
  `scan()`, `scan_pages()`, and `build_pdf()` controls the
  grayscale-to-BW cutoff.  CLI: `--bw-threshold`.  Default is 128.

### Improvements

- SANE and WIA backends no longer discover network scanners — this is
  now handled by the eSCL backend via a composite backend that runs
  both in parallel and deduplicates by IP.
- mDNS browse exits early after a 0.5s quiet period instead of waiting
  the full timeout.

## 1.1.0

### New features

- **`scanner.id`** — unique device identifier (SANE device URI, macOS UUID,
  WIA device ID).  Use this to distinguish identical scanner models on a
  network.
- **`scanner.location`** — free-form location string.  On macOS this comes
  from `ICDevice.locationDescription`; on Linux/Windows from the mDNS `note`
  TXT record via a built-in multicast DNS client (no external dependencies).
- **`scanner.abort()`** — cancel an in-progress scan from any thread.
  Triggers `ScanAborted` on the scanning thread.  Safe to call even when no
  scan is running.
- **`list_scanners(cancel=...)`** — pass a `threading.Event` to interrupt
  discovery early from another thread.

### Improvements

- **macOS backend no longer freezes GUI applications.**  All
  ImageCaptureCore work now runs on a background worker thread; the main
  thread is only used for short ICC API dispatches.  Qt, Tk, and other
  event-loop-based applications remain responsive during scanning.
- **`scan_pages()` yields each page before calling `next_page`**, so callers
  can preview or process a page before deciding whether to continue.
  Previously the callback was invoked inside the backend before the page was
  returned.
- **Resolution lists are normalized** — backends that report a continuous
  range (e.g. 75–1200 step 1) now return standard DPI values
  (75, 100, 150, 200, 300, 600, 1200, …) instead of huge lists.
- **`__str__`** returns `location` when available, falling back to
  vendor/model or name.
- **WIA `max_scan_area` always populated** via a 4-level property fallback.
- All `Scanner` properties now have docstrings for Sphinx autodoc.

### Bug fixes

- Fixed macOS `ICDevice.location` — was using the wrong property name.
- Generalized URI IP extraction to work with any SANE backend, not just HP.
- `next_page` removed from `ScanOptions` (no longer leaks into backends).
- WIA backend no longer stores a private `_device_id` attribute; uses
  `scanner.id` instead.

## 1.0.0

Initial release.

- Unified Python API for document scanning across SANE (Linux),
  ImageCaptureCore (macOS), and WIA 2.0 (Windows).
- C accelerator extension (`_scanlib_accel`) for pixel conversion, BMP
  parsing, and JPEG encoding.
- Platform-native JPEG encoding (ImageIO on macOS, WIC on Windows,
  libjpeg on Linux) and lossless PNG via stdlib zlib.
- `Scanner` class with context-manager protocol, per-source capabilities
  (`SourceInfo`), and device defaults (`ScannerDefaults`).
- `scan_pages()` for page-level access with `ScannedPage.to_jpeg()`,
  `to_png()`, and `rotate()`.
- `build_pdf()` for assembling pages into a minimal PDF 1.4 file.
- Multi-page scanning via document feeder (automatic) and flatbed
  (`next_page` callback).
- Progress reporting and abort via callback.
- Thread-safe on all platforms (macOS main-thread dispatch, WIA STA
  worker thread).
- Pre-built wheels for Python 3.9–3.14 on Linux, macOS, and Windows
  (including free-threaded builds).
