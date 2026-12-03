User Guide
==========

Basic Usage
-----------

List available scanners and scan a document:

.. code-block:: python

   import scanlib

   # Discover scanners
   scanners = scanlib.list_scanners()
   for s in scanners:
       print(s)  # e.g. "2nd Floor" or "HP Officejet Pro 8500"

   # Scan a document
   with scanners[0] as scanner:
       doc = scanner.scan()

   # doc.data contains PDF bytes
   with open("output.pdf", "wb") as f:
       f.write(doc.data)

Scan Options
------------

Customize the scan with keyword arguments:

.. code-block:: python

   from scanlib import ColorMode, ScanArea, ScanSource

   with scanners[0] as scanner:
       doc = scanner.scan(
           dpi=600,
           color_mode=ColorMode.GRAY,
           scan_area=ScanArea(0, 0, 2100, 2970),  # full A4 in 1/10 mm
           source=ScanSource.FLATBED,
       )

Color Modes
-----------

Three color modes are available: :attr:`ColorMode.COLOR` (24-bit RGB),
:attr:`ColorMode.GRAY` (8-bit grayscale), and :attr:`ColorMode.BW`
(1-bit black & white).

scanlib always returns pages in the mode you requested.  Some scanners
(notably over eSCL) ignore the requested mode and return a *richer* one
— for example, RGB when you asked for grayscale.  In that case scanlib
down-converts the page to the requested mode (COLOR → GRAY via
luminance, GRAY/COLOR → BW via threshold), so ``scan()`` and
``scan_pages()`` are consistent across backends.  The conversion only
runs when the scanner actually returns a richer mode than requested; a
page already at (or below) the requested mode is passed through
untouched.

Black & White Threshold
-----------------------

When scanning in BW mode, grayscale pixels are converted to 1-bit
black or white using a threshold.  Pixels with a value **≥ threshold**
become white; below become black.  The default is 128:

.. code-block:: python

   with scanners[0] as scanner:
       # Lower threshold = more white (lighter output)
       doc = scanner.scan(color_mode=ColorMode.BW, bw_threshold=100)

       # Higher threshold = more black (darker output)
       doc = scanner.scan(color_mode=ColorMode.BW, bw_threshold=180)

The threshold applies both to ``scan()``/``scan_pages()`` and to
``build_pdf()`` when converting grayscale pages to BW.

Opening a Scanner by ID
-----------------------

If you already know a scanner's ID from a previous discovery, you can
open it directly without running ``list_scanners()`` again:

.. code-block:: python

   import scanlib

   scanner = scanlib.open_scanner("escl:192.168.1.5:443")
   with scanner:
       doc = scanner.scan()

This skips the mDNS/platform discovery step and connects immediately.
On macOS with native ImageCaptureCore, a quick targeted discovery is
run behind the scenes to resolve the UUID to a device object.

Scanner Capabilities
--------------------

After opening a scanner, you can query its capabilities:

.. code-block:: python

   with scanners[0] as scanner:
       for si in scanner.sources:
           print(si.type)           # ScanSource.FLATBED
           print(si.resolutions)    # [150, 300, 600, 1200]
           print(si.color_modes)    # [ColorMode.COLOR, ColorMode.GRAY, ColorMode.BW]
           print(si.max_scan_area)  # ScanArea(x=0, y=0, width=2159, height=2972)
       print(scanner.defaults)      # ScannerDefaults(dpi=300, ...)

The first entry in ``sources`` is the scanner's primary source (typically
flatbed).  When ``scan()`` is called without an explicit ``source``, the
first entry is used for parameter validation.

Feeder Scanning
---------------

When scanning from a document feeder, all pages are scanned automatically:

.. code-block:: python

   with scanners[0] as scanner:
       doc = scanner.scan(source=ScanSource.FEEDER)
       print(doc.page_count)  # Number of pages in the feeder

If the feeder is empty, :class:`FeederEmptyError` is raised (consistently
across all backends).

Multi-Page Flatbed Scanning
---------------------------

Use the ``next_page`` callback to scan multiple pages one at a time on a
flatbed scanner. The callback receives the number of pages scanned so far
and returns ``True`` to continue or ``False`` to stop:

.. code-block:: python

   def prompt_next(pages_so_far: int) -> bool:
       return input(f"{pages_so_far} page(s) scanned. Add another? [y/n] ") == "y"

   with scanners[0] as scanner:
       doc = scanner.scan(next_page=prompt_next)
       # doc is a single multi-page PDF

Page-Level Scanning
-------------------

Use ``scan_pages()`` to receive individual pages as they arrive.
Each ``ScannedPage`` carries raw pixel data and can be encoded as
JPEG or PNG for previewing. After reviewing and reordering, assemble
a PDF with ``build_pdf()``:

.. code-block:: python

   import scanlib

   with scanners[0] as scanner:
       pages = list(scanner.scan_pages())

   # Preview each page
   for i, page in enumerate(pages):
       with open(f"page_{i}.jpg", "wb") as f:
           f.write(page.to_jpeg())

   # Rotate a page 90° clockwise
   pages[0] = pages[0].rotate(90)

   # Reorder, filter, then build the final PDF
   pages.reverse()
   doc = scanlib.build_pdf(pages, dpi=300)
   with open("output.pdf", "wb") as f:
       f.write(doc.data)

Progress Callback
-----------------

Monitor scan progress with a callback. It receives an ``int`` from 0 to 100,
or ``-1`` while the scanner is working but no percentage is yet available
(e.g. warming up or feeding a page). Return ``True`` (or ``None``) to
continue, or ``False`` to abort (which raises :class:`ScanAborted`):

.. code-block:: python

   def on_progress(percent: int) -> bool:
       if percent < 0:
           print("Scanning...")       # indeterminate
       else:
           print(f"Scanning... {percent}%")
       return True  # return False to abort

   with scanners[0] as scanner:
       doc = scanner.scan(progress=on_progress)

The same callback is accepted by :meth:`Scanner.scan_pages`. Depending on the
backend it may run on an internal worker thread, so marshal any GUI updates to
your own UI thread.

Aborting a Scan
---------------

Call ``abort()`` from any thread to cancel an in-progress scan.  The
running ``scan()`` or ``scan_pages()`` call will raise
:class:`ScanAborted` shortly after:

.. code-block:: python

   import threading

   with scanners[0] as scanner:
       # Abort after 5 seconds from another thread
       threading.Timer(5, scanner.abort).start()
       try:
           doc = scanner.scan()
       except scanlib.ScanAborted:
           print("Scan was cancelled")

``abort()`` is safe to call even when no scan is running.

Cancelling Discovery
--------------------

Pass a :class:`threading.Event` to ``list_scanners()`` to cancel a
long-running discovery from another thread:

.. code-block:: python

   import threading
   import scanlib

   cancel = threading.Event()

   # Cancel after 5 seconds from another thread
   threading.Timer(5, cancel.set).start()

   scanners = scanlib.list_scanners(timeout=120, cancel=cancel)

When the event is set, ``list_scanners()`` returns immediately with
whatever scanners have been found (or an empty list).

eSCL / AirScan Network Scanners
-------------------------------

scanlib includes a built-in eSCL (AirScan) backend that discovers
network scanners via mDNS and communicates with them directly over
HTTP — no OS-level scanner drivers are needed.

.. list-table::
   :header-rows: 1
   :widths: 15 20 65

   * - Platform
     - eSCL status
     - Notes
   * - **Linux**
     - Always enabled
     - Runs alongside SANE
   * - **Windows**
     - Always enabled
     - Runs alongside WIA
   * - **macOS**
     - Opt-in (``SCANLIB_ESCL=1``)
     - ImageCaptureCore already handles eSCL natively

To enable the eSCL backend on macOS:

.. code-block:: bash

   export SCANLIB_ESCL=1

When the eSCL backend runs alongside a platform backend, discovery runs
in parallel and the results are deduplicated: a network scanner seen by
both backends (for example a WSD scanner configured in Windows that also
advertises eSCL over mDNS) is reported only once.  Two scanners are
recognised as the same device when their :attr:`~scanlib.Scanner.uuid`
values match or their IP addresses match.

Which entry survives a duplicate depends on the platform.  On Linux and
Windows the platform driver (SANE/WIA) is preferred, since it is always
available; on macOS the eSCL entry is preferred, since enabling
``SCANLIB_ESCL=1`` signals that you want the eSCL driver.  Setting
``SCANLIB_ESCL=1`` on Linux or Windows flips the preference there too, so
the eSCL entry wins everywhere.  Each scanner's ``backend`` property
indicates which backend discovered it:

.. list-table::
   :header-rows: 1
   :widths: 25 40 35

   * - ``scanner.backend``
     - Description
     - Scanner ID format
   * - ``"sane"``
     - Linux SANE (USB)
     - SANE device URI
   * - ``"imagecapture"``
     - macOS ImageCaptureCore
     - ICC UUID
   * - ``"wia"``
     - Windows WIA 2.0 (USB + network)
     - WIA device ID
   * - ``"escl"``
     - eSCL / AirScan (network)
     - ``escl:IP:PORT``

Error Handling
--------------

All scanlib exceptions derive from :class:`ScanLibError`, so a single
``except scanlib.ScanLibError`` catches everything.  The common
subclasses are:

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Exception
     - Raised when
   * - :class:`ScannerBusyError`
     - The scanner is already in use by another session or application
       (most scanners — network ones especially — allow only one scan
       session at a time).  Subclass of :class:`ScanError`.
   * - :class:`ScannerUnavailableError`
     - The scanner could not be reached — offline, asleep, or
       disconnected — rather than held by another session.  Often
       transient (a network scanner that went to sleep) and worth
       retrying once it is reachable.  Subclass of :class:`ScanError`.
   * - :class:`FeederEmptyError`
     - A feeder scan was requested but the document feeder is empty.
       Subclass of :class:`ScanError`.
   * - :class:`ScanAborted`
     - The scan was cancelled via :meth:`Scanner.abort`, a ``progress``
       callback returning ``False``, or at the device.
   * - :class:`ScannerNotOpenError`
     - A scan/capability call was made before :meth:`Scanner.open`.
   * - :class:`MainThreadUnavailableError`
     - macOS only: the call was made from a background thread while the
       main thread was not running an ``NSRunLoop``, so ImageCaptureCore
       could never deliver its callbacks.  See :ref:`macos-run-loop`.
   * - :class:`ScanError`
     - Any other scanning failure.

.. code-block:: python

   import scanlib

   try:
       with scanners[0] as scanner:
           doc = scanner.scan()
   except scanlib.ScannerBusyError:
       print("Scanner is busy — close any other scanning app and retry.")
   except scanlib.ScannerUnavailableError:
       print("Scanner is offline or asleep — check it's on and reachable.")
   except scanlib.ScanAborted:
       print("Scan was cancelled.")
   except scanlib.ScanLibError as exc:
       print(f"Scan failed: {exc}")

Because :class:`ScannerBusyError`, :class:`ScannerUnavailableError`, and
:class:`FeederEmptyError` subclass :class:`ScanError`, existing
``except ScanError`` handlers keep working; catch them explicitly only when
you want to react differently.

Error messages and diagnostics
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``str(exc)`` is always a short English sentence meant to be shown to the
user as is, for example in a message box.  It never contains device ids,
URIs or raw driver output.  When a failure has no more specific
explanation, the native error code is appended in parentheses so support
can identify it:

.. code-block:: text

   Scan failed while setting the scan area (WIA 0x80004005).
   The scanner rejected the scan settings (HTTP 400).
   Could not apply the resolution setting (SANE 4).
   Scan failed (ImageCapture -9923).

The technical diagnostics (which device, the exact values sent to the
driver, the driver's own message, an HTTP response body) are in
:attr:`ScanLibError.detail`, which may be ``None``.  They are also logged
through the standard :mod:`logging` module under the ``scanlib`` logger.
A failure is logged once, when it leaves the library: ERROR (with
traceback) for scan failures, WARNING for busy or unreachable scanners,
and INFO for cancelled scans and empty feeders.  Opening and starting a
scan are logged at INFO with the requested settings, and backend internals
at DEBUG.  scanlib adds only a ``NullHandler``, so nothing is printed unless
the application configures logging:

.. code-block:: python

   import logging

   logging.basicConfig(filename="scan.log", level=logging.INFO)
   # or route only scanlib's records:
   logging.getLogger("scanlib").addHandler(logging.FileHandler("scan.log"))

Thread Safety
-------------

All scanlib operations can be called from any thread.  Backends whose
native API is tied to a particular thread handle that internally: macOS
ImageCaptureCore calls are dispatched to the main thread, and Windows WIA
calls run on a dedicated COM worker thread that scanlib owns.

Rules for callers
~~~~~~~~~~~~~~~~~

* **One operation per scanner at a time.**  Don't call ``open()``,
  ``scan()``/``scan_pages()`` or ``close()`` on the same :class:`Scanner`
  from two threads at once.  Use one thread per scan, or your own lock.
* **``abort()`` is the exception:** it is safe to call from any thread,
  at any time, including while another thread is inside ``scan()``.
* **Different scanners can be used from different threads.**  Whether
  they actually scan in parallel depends on the backend (see the table
  below).
* **Discovery can be cancelled** from another thread by passing a
  :class:`threading.Event` as ``cancel`` to :func:`list_scanners`.

Callbacks
~~~~~~~~~

The ``next_page`` callback always runs on the thread that called
``scan()``/``scan_pages()``.  The ``progress`` callback may run on an
internal thread.  If it updates a GUI, hand the update to your UI thread
(for example with ``QMetaObject.invokeMethod``, ``wx.CallAfter`` or
``root.after``).  Returning ``False`` from ``progress`` aborts the scan
from whatever thread it runs on.

.. list-table:: Where calls run, per backend
   :header-rows: 1
   :widths: 18 32 25 25

   * - Backend
     - Scanner operations run on
     - ``progress`` runs on
     - Two scanners at once
   * - eSCL
     - the calling thread (plain HTTP)
     - the calling thread
     - in parallel
   * - SANE
     - the calling thread (``libsane`` via ctypes)
     - the calling thread
     - in parallel, if the SANE driver allows it
   * - WIA (Windows)
     - scanlib's COM worker thread
     - the COM worker thread
     - one after the other
   * - ImageCaptureCore (macOS)
     - the main thread (dispatched)
     - mostly the main thread (scan updates); start and end on an internal
       thread
     - one after the other

Using scanlib from asyncio
~~~~~~~~~~~~~~~~~~~~~~~~~~

scanlib's API is blocking.  From async code, run each call in a worker
thread so the event loop stays responsive:

.. code-block:: python

   import asyncio
   import scanlib

   async def scan_first():
       scanners = await asyncio.to_thread(scanlib.list_scanners)
       scanner = scanners[0]
       await asyncio.to_thread(scanner.open)
       try:
           return await asyncio.to_thread(scanner.scan)
       finally:
           await asyncio.to_thread(scanner.close)

To cancel, call ``scanner.abort()`` (for example from a task's
cancellation handler); the blocked ``scan()`` raises :class:`ScanAborted`.
On macOS, the main thread must still run an ``NSRunLoop`` (see below), and
a plain ``asyncio.run()`` script doesn't.  Use ``SCANLIB_ESCL=1`` there.

Free-threaded Python
~~~~~~~~~~~~~~~~~~~~

scanlib supports the free-threaded (GIL-disabled) builds of CPython,
3.14t and later, and ships wheels for them.  Importing scanlib, and on
macOS pyobjc, does not re-enable the GIL, and CI checks this on every
platform.  The C accelerator that does pixel conversion, rotation and image
decoding releases the GIL and keeps no shared state, so pages from
different scans can be processed fully in parallel.

The rules above still apply unchanged.  Free-threading makes CPU-bound
work such as ``build_pdf()`` or encoding pages truly parallel, but it does
not make it safe to drive one :class:`Scanner` from several threads, and
it does not lift the per-backend serialization shown in the table.

.. _macos-run-loop:

macOS: the main thread must run an NSRunLoop
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

ImageCaptureCore delivers **all** of its callbacks to the process's main
thread, so the macOS backend has to dispatch its calls there and wait for
the result.  That only completes while the main thread is servicing an
``NSRunLoop``.  Calling scanlib from a background thread is fine when the
main thread runs one — a Cocoa app, or any app whose main loop is
Cocoa-backed.  It is *not* fine in a headless script, or in a GUI app
running a non-Cocoa backend (for example Qt's ``offscreen`` platform
plugin): there the dispatch can never complete, and the call fails with
:class:`MainThreadUnavailableError` once its ``timeout`` is spent.

This is a limitation of ImageCaptureCore, not something scanlib can work
around: the callbacks go to the main thread specifically, not to whichever
thread started the device browser, so running a private run loop on a
worker thread does not help.

To scan from a headless process on macOS, use the eSCL backend instead —
it talks HTTP directly to network scanners and needs no run loop:

.. code-block:: bash

   SCANLIB_ESCL=1 python my_headless_script.py

.. warning:: The backend is selected once, on first use, so
   ``SCANLIB_ESCL`` must be set before the first scanlib call (setting it
   in the environment, or via ``os.environ`` at startup, both work).
