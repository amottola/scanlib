from types import SimpleNamespace
from unittest import mock

import pytest

from scanlib._types import (
    ColorMode,
    FeederEmptyError,
    ScanArea,
    ScanAborted,
    ScanError,
    Scanner,
    ScannerBusyError,
    ScannerUnavailableError,
    ScanOptions,
    ScanSource,
    SourceInfo,
)


@pytest.fixture(autouse=True)
def mock_sane():
    """Patch SANE entry-point functions so tests work on any platform."""
    import scanlib.backends._sane  # ensure module is imported before patching

    with (
        mock.patch("scanlib.backends._sane._init"),
        mock.patch("scanlib.backends._sane._get_devices") as m_get_devices,
        mock.patch("scanlib.backends._sane._open_device") as m_open,
    ):
        yield SimpleNamespace(get_devices=m_get_devices, open=m_open)


def _make_backend():
    from scanlib.backends._sane import SaneBackend

    return SaneBackend()


def _make_gray_pixel_data(width, height, value=128):
    """Create raw grayscale pixel data (1 byte per pixel)."""
    return bytes([value] * (width * height))


def _make_rgb_pixel_data(width, height, r=128, g=128, b=128):
    """Create raw RGB pixel data (3 bytes per pixel)."""
    return bytes([r, g, b] * (width * height))


def _make_mock_dev(options=None):
    """Create a mock SaneDevice with standard defaults."""
    dev = mock.MagicMock()
    dev.get_options.return_value = options or []
    return dev


def _setup_scan(dev, width, height, pixel_data, frame=1, depth=8):
    """Configure a mock device to return scan data."""
    from scanlib.backends._sane import Parameters

    dev.start.return_value = 0  # GOOD
    dev.get_parameters.return_value = Parameters(
        format=frame,
        last_frame=True,
        bytes_per_line=(
            width * (3 if frame == 1 else 1) if depth == 8 else (width + 7) // 8
        ),
        pixels_per_line=width,
        lines=height,
        depth=depth,
    )
    # Return all data in one chunk, then EOF
    dev.read.side_effect = [
        (pixel_data, 0),  # GOOD
        (b"", 5),  # EOF
    ]


def _open_scanner(backend, mock_sane, mock_dev, name="s:1"):
    """Helper: list scanners, then open the first one."""
    mock_sane.get_devices.return_value = [
        (name, "V", "M", "scanner"),
    ]
    mock_sane.open.return_value = mock_dev
    scanners = backend.list_scanners()
    scanner = scanners[0]
    backend.open_scanner(scanner)
    return scanner


class TestCheckStatus:
    def test_device_busy_raises_scanner_busy(self):
        from scanlib.backends._sane import _STATUS_DEVICE_BUSY, _check_status

        with pytest.raises(ScannerBusyError):
            _check_status(_STATUS_DEVICE_BUSY, "sane_open")

    def test_io_error_raises_scanner_unavailable(self):
        from scanlib.backends._sane import _STATUS_IO_ERROR, _check_status

        with pytest.raises(ScannerUnavailableError):
            _check_status(_STATUS_IO_ERROR, "sane_read")

    def test_other_error_raises_plain_scan_error(self):
        from scanlib.backends._sane import _STATUS_NO_MEM, _check_status

        with pytest.raises(ScanError) as exc_info:
            _check_status(_STATUS_NO_MEM, "sane_read")
        assert not isinstance(exc_info.value, ScannerBusyError)
        assert not isinstance(exc_info.value, ScannerUnavailableError)


class TestSetOptionError:
    def test_rejected_value_is_named_in_error(self):
        # A driver that rejects a value must say which option *and* value,
        # so a generic "invalid argument" points at the offending setting.
        from scanlib.backends import _sane

        dev = _sane._SaneDevice(handle=object())
        dev._option_map = {"resolution": 3}
        desc = SimpleNamespace(type=_sane._TYPE_INT, size=4)
        fake_lib = mock.MagicMock()
        fake_lib.sane_control_option.return_value = _sane._STATUS_INVAL
        with (
            mock.patch.object(dev, "_get_descriptor", return_value=desc),
            mock.patch.object(_sane, "_lib", fake_lib),
        ):
            with pytest.raises(ScanError) as exc_info:
                dev.set_option("resolution", 1200)
        # Short message for the user; the option and value go to .detail.
        assert str(exc_info.value) == (
            "Could not apply the resolution setting (SANE 4)."
        )
        assert "set_option('resolution', 1200)" in exc_info.value.detail


class TestSaneBackend:
    def test_list_scanners(self, mock_sane):
        mock_sane.get_devices.return_value = [
            ("epson:usb:001", "Epson", "GT-S50", "flatbed scanner"),
        ]

        backend = _make_backend()
        scanners = backend.list_scanners()

        assert len(scanners) == 1
        assert scanners[0].name == "epson:usb:001"
        assert scanners[0].vendor == "Epson"
        assert scanners[0].model == "GT-S50"
        assert scanners[0].backend == "sane"

    def test_list_scanners_mfp(self, mock_sane):
        """Multi-function peripherals and all-in-ones are included."""
        mock_sane.get_devices.return_value = [
            ("hp:usb:001", "HP", "M1120", "multi-function peripheral"),
            ("hp:usb:002", "HP", "M1005", "all-in-one"),
        ]

        backend = _make_backend()
        scanners = backend.list_scanners()
        assert len(scanners) == 2

    def test_list_scanners_filters_v4l(self, mock_sane):
        """v4l (webcam) devices are excluded."""
        mock_sane.get_devices.return_value = [
            ("v4l:/dev/video0", "Noname", "Webcam", "virtual device"),
            ("hp:usb:001", "HP", "M1120", "multi-function peripheral"),
        ]

        backend = _make_backend()
        scanners = backend.list_scanners()
        assert len(scanners) == 1
        assert scanners[0].name == "hp:usb:001"

    def test_list_scanners_dedup_usb(self, mock_sane):
        """Multiple backends for the same USB device are deduplicated."""
        mock_sane.get_devices.return_value = [
            ("hpljm1005:libusb:001:011", "HP", "LaserJet M1120", "mfp"),
            ("hpaio:libusb:001:011", "HP", "M1120 MFP", "all-in-one"),
        ]

        backend = _make_backend()
        scanners = backend.list_scanners()
        assert len(scanners) == 1
        # First entry wins
        assert scanners[0].name == "hpljm1005:libusb:001:011"

    def test_list_scanners_empty(self, mock_sane):
        mock_sane.get_devices.return_value = []

        backend = _make_backend()
        scanners = backend.list_scanners()
        assert scanners == []

    def test_list_scanners_cancel(self, mock_sane):
        """Setting the cancel event returns [] immediately."""
        import threading

        block = threading.Event()
        mock_sane.get_devices.side_effect = lambda: block.wait(10) or []

        backend = _make_backend()
        cancel = threading.Event()
        cancel.set()  # pre-set so it returns on first poll
        scanners = backend.list_scanners(timeout=10, cancel=cancel)
        assert scanners == []

    def test_list_scanners_cancel_during_wait(self, mock_sane):
        """Cancel set after a short delay interrupts discovery."""
        import threading
        import time

        block = threading.Event()
        mock_sane.get_devices.side_effect = lambda: block.wait(10) or []

        backend = _make_backend()
        cancel = threading.Event()

        def _set_cancel():
            time.sleep(0.3)
            cancel.set()

        threading.Thread(target=_set_cancel, daemon=True).start()
        t0 = time.monotonic()
        scanners = backend.list_scanners(timeout=10, cancel=cancel)
        elapsed = time.monotonic() - t0
        assert scanners == []
        assert elapsed < 2.0  # should return well before timeout

    def test_open_scanner_parses_sources(self, mock_sane):
        mock_dev = _make_mock_dev(
            [
                (
                    "source",
                    "Source",
                    "Scan source",
                    3,
                    0,
                    0,
                    0,
                    ["Flatbed", "Automatic Document Feeder"],
                ),
            ]
        )
        mock_sane.get_devices.return_value = [
            ("epson:usb:001", "Epson", "GT-S50", "flatbed scanner"),
        ]
        mock_sane.open.return_value = mock_dev

        backend = _make_backend()
        scanners = backend.list_scanners()
        backend.open_scanner(scanners[0])

        source_types = [si.type for si in scanners[0]._sources]
        assert ScanSource.FLATBED in source_types
        assert ScanSource.FEEDER in source_types

    def test_open_scanner_parses_max_scan_area(self, mock_sane):
        mock_dev = _make_mock_dev(
            [
                ("source", "Source", "Scan source", 3, 0, 0, 0, ["Flatbed"]),
                ("br_x", "Bottom-right x", "", 1, 3, 4, 5, (0.0, 215.9, 0.1)),
                ("br_y", "Bottom-right y", "", 1, 3, 4, 5, (0.0, 297.0, 0.1)),
            ]
        )
        mock_sane.get_devices.return_value = [
            ("epson:usb:001", "Epson", "GT-S50", "flatbed scanner"),
        ]
        mock_sane.open.return_value = mock_dev

        backend = _make_backend()
        scanners = backend.list_scanners()
        backend.open_scanner(scanners[0])

        fb = next(si for si in scanners[0]._sources if si.type == ScanSource.FLATBED)
        assert fb.max_scan_area is not None
        assert fb.max_scan_area.x == 0
        assert fb.max_scan_area.y == 0
        assert fb.max_scan_area.width == 2159
        assert fb.max_scan_area.height == 2970

    def test_open_scanner_max_scan_area_empty_without_options(self, mock_sane):
        mock_dev = _make_mock_dev()
        mock_sane.get_devices.return_value = [("s:1", "V", "M", "scanner")]
        mock_sane.open.return_value = mock_dev

        backend = _make_backend()
        scanners = backend.list_scanners()
        backend.open_scanner(scanners[0])

        assert scanners[0]._sources == []

    def test_close_scanner(self, mock_sane):
        mock_dev = _make_mock_dev()
        mock_sane.get_devices.return_value = [("s:1", "V", "M", "scanner")]
        mock_sane.open.return_value = mock_dev

        backend = _make_backend()
        scanners = backend.list_scanners()
        scanner = scanners[0]
        backend.open_scanner(scanner)
        backend.close_scanner(scanner)

        mock_dev.close.assert_called_once()

    def test_scan_pages_returns_single_page(self, mock_sane):
        mock_dev = _make_mock_dev()
        pixel_data = _make_rgb_pixel_data(100, 200)
        _setup_scan(mock_dev, 100, 200, pixel_data, frame=1)

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)

        pages = list(
            backend.scan_pages(
                scanner, ScanOptions(dpi=300, color_mode=ColorMode.COLOR)
            )
        )

        assert len(pages) == 1
        assert pages[0].width == 100
        assert pages[0].height == 200
        assert pages[0].color_mode == ColorMode.COLOR
        assert len(pages[0].data) == 100 * 200 * 3

    def test_scan_pages_not_open_raises(self, mock_sane):
        mock_sane.get_devices.return_value = [("s:1", "V", "M", "scanner")]

        backend = _make_backend()
        scanners = backend.list_scanners()

        with pytest.raises(ScanError, match="not open"):
            # Generator must be consumed to trigger the error
            list(backend.scan_pages(scanners[0], ScanOptions()))

    def test_scan_pages_sets_options(self, mock_sane):
        mock_dev = _make_mock_dev()
        pixel_data = _make_gray_pixel_data(50, 50)
        _setup_scan(mock_dev, 50, 50, pixel_data, frame=0)

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)
        list(
            backend.scan_pages(scanner, ScanOptions(dpi=600, color_mode=ColorMode.GRAY))
        )

        calls = {c.args[0]: c.args[1] for c in mock_dev.set_option.call_args_list}
        assert calls["mode"] == "gray"
        assert calls["resolution"] == 600

    def test_scan_pages_sets_scan_area(self, mock_sane):
        mock_dev = _make_mock_dev()
        pixel_data = _make_gray_pixel_data(50, 50)
        _setup_scan(mock_dev, 50, 50, pixel_data, frame=0)

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)
        list(
            backend.scan_pages(
                scanner, ScanOptions(scan_area=ScanArea(0, 0, 2100, 2970))
            )
        )

        calls = {c.args[0]: c.args[1] for c in mock_dev.set_option.call_args_list}
        assert calls["tl-x"] == 0.0
        assert calls["tl-y"] == 0.0
        assert calls["br-x"] == 210.0
        assert calls["br-y"] == 297.0

    def test_scan_pages_sets_scan_area_with_offset(self, mock_sane):
        mock_dev = _make_mock_dev()
        pixel_data = _make_gray_pixel_data(50, 50)
        _setup_scan(mock_dev, 50, 50, pixel_data, frame=0)

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)
        list(
            backend.scan_pages(
                scanner, ScanOptions(scan_area=ScanArea(100, 200, 500, 700))
            )
        )

        calls = {c.args[0]: c.args[1] for c in mock_dev.set_option.call_args_list}
        assert calls["tl-x"] == 10.0
        assert calls["tl-y"] == 20.0
        assert calls["br-x"] == 60.0
        assert calls["br-y"] == 90.0

    def test_scan_pages_sets_source(self, mock_sane):
        from scanlib.backends._sane import Parameters

        mock_dev = _make_mock_dev()
        mock_dev.start.side_effect = [0, 7]  # GOOD, NO_DOCS
        mock_dev.get_parameters.return_value = Parameters(
            format=0,
            last_frame=True,
            bytes_per_line=50,
            pixels_per_line=50,
            lines=50,
            depth=8,
        )
        pixel_data = _make_gray_pixel_data(50, 50)
        mock_dev.read.side_effect = [
            (pixel_data, 0),
            (b"", 5),  # first page
        ]

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)
        list(backend.scan_pages(scanner, ScanOptions(source=ScanSource.FEEDER)))

        calls = {c.args[0]: c.args[1] for c in mock_dev.set_option.call_args_list}
        assert calls["source"] == "Automatic Document Feeder"

    def test_scan_pages_no_scan_area_skips_setting(self, mock_sane):
        mock_dev = _make_mock_dev()
        pixel_data = _make_gray_pixel_data(50, 50)
        _setup_scan(mock_dev, 50, 50, pixel_data, frame=0)

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)
        list(backend.scan_pages(scanner, ScanOptions()))

        option_names = [c.args[0] for c in mock_dev.set_option.call_args_list]
        assert "tl-x" not in option_names
        assert "tl-y" not in option_names
        assert "br-x" not in option_names
        assert "br-y" not in option_names

    def test_scan_pages_abort_via_progress(self, mock_sane):
        mock_dev = _make_mock_dev()

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)

        with pytest.raises(ScanAborted):
            list(backend.scan_pages(scanner, ScanOptions(progress=lambda pct: False)))

        mock_dev.start.assert_not_called()
        mock_dev.cancel.assert_not_called()

    def test_scan_pages_progress_called(self, mock_sane):
        mock_dev = _make_mock_dev()
        pixel_data = _make_gray_pixel_data(50, 50)
        _setup_scan(mock_dev, 50, 50, pixel_data, frame=0)

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)

        calls = []
        list(
            backend.scan_pages(
                scanner, ScanOptions(progress=lambda pct: (calls.append(pct) or True))
            )
        )

        assert 0 in calls
        assert 100 in calls

    def test_scan_pages_progress_none_return_continues(self, mock_sane):
        mock_dev = _make_mock_dev()
        pixel_data = _make_gray_pixel_data(50, 50)
        _setup_scan(mock_dev, 50, 50, pixel_data, frame=0)

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)

        pages = list(
            backend.scan_pages(scanner, ScanOptions(progress=lambda pct: None))
        )
        assert len(pages) == 1
        assert pages[0].color_mode == ColorMode.GRAY

    def test_scan_pages_hardware_cancel_raises_scan_aborted(self, mock_sane):
        mock_dev = _make_mock_dev()
        mock_dev.start.return_value = 2  # CANCELLED

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)

        with pytest.raises(ScanAborted, match="cancelled"):
            list(backend.scan_pages(scanner, ScanOptions()))

    def test_scan_pages_feeder_multi_page(self, mock_sane):
        """Feeder scanning: returns multiple pages, stops on no_docs."""
        from scanlib.backends._sane import Parameters

        mock_dev = _make_mock_dev()
        pixel_data = _make_gray_pixel_data(50, 50)
        params = Parameters(
            format=0,
            last_frame=True,
            bytes_per_line=50,
            pixels_per_line=50,
            lines=50,
            depth=8,
        )

        mock_dev.start.side_effect = [0, 0, 0, 7]
        mock_dev.get_parameters.return_value = params
        mock_dev.read.side_effect = [
            (pixel_data, 0),
            (b"", 5),  # page 1
            (pixel_data, 0),
            (b"", 5),  # page 2
            (pixel_data, 0),
            (b"", 5),  # page 3
        ]

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)

        pages = list(backend.scan_pages(scanner, ScanOptions(source=ScanSource.FEEDER)))

        assert len(pages) == 3
        for p in pages:
            assert p.color_mode == ColorMode.GRAY
            assert p.width == 50
            assert p.height == 50

    def test_scan_pages_feeder_single_page(self, mock_sane):
        """Feeder with only one page: returns it, stops on no_docs."""
        from scanlib.backends._sane import Parameters

        mock_dev = _make_mock_dev()
        pixel_data = _make_gray_pixel_data(50, 50)
        params = Parameters(
            format=0,
            last_frame=True,
            bytes_per_line=50,
            pixels_per_line=50,
            lines=50,
            depth=8,
        )

        mock_dev.start.side_effect = [0, 7]  # GOOD, NO_DOCS
        mock_dev.get_parameters.return_value = params
        mock_dev.read.side_effect = [
            (pixel_data, 0),
            (b"", 5),  # page 1
        ]

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)

        pages = list(backend.scan_pages(scanner, ScanOptions(source=ScanSource.FEEDER)))
        assert len(pages) == 1

    def test_scan_pages_feeder_empty_raises_feeder_empty(self, mock_sane):
        """Empty feeder: first sane_start returns NO_DOCS -> FeederEmptyError."""
        mock_dev = _make_mock_dev()
        mock_dev.start.side_effect = [7]  # NO_DOCS on the very first page

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)

        with pytest.raises(FeederEmptyError):
            list(backend.scan_pages(scanner, ScanOptions(source=ScanSource.FEEDER)))

    def test_scan_pages_flatbed_no_data_raises_scan_error(self, mock_sane):
        """Flatbed with no image data is a scan error, not FeederEmptyError."""
        from scanlib.backends._sane import Parameters

        mock_dev = _make_mock_dev()
        mock_dev.start.return_value = 0  # GOOD
        mock_dev.get_parameters.return_value = Parameters(
            format=0,
            last_frame=True,
            bytes_per_line=50,
            pixels_per_line=50,
            lines=50,
            depth=8,
        )
        mock_dev.read.side_effect = [(b"", 5)]  # immediate EOF, no data

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)

        with pytest.raises(ScanError) as exc_info:
            list(backend.scan_pages(scanner, ScanOptions(source=ScanSource.FLATBED)))
        assert not isinstance(exc_info.value, FeederEmptyError)

    def test_scan_pages_rgb_returns_raw(self, mock_sane):
        """RGB scan returns raw pixel data with color_type=2."""
        mock_dev = _make_mock_dev()
        pixel_data = _make_rgb_pixel_data(4, 2, r=255, g=255, b=255)
        _setup_scan(mock_dev, 4, 2, pixel_data, frame=1)

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)

        pages = list(
            backend.scan_pages(scanner, ScanOptions(color_mode=ColorMode.COLOR))
        )
        assert len(pages) == 1
        assert pages[0].color_mode == ColorMode.COLOR
        assert pages[0].width == 4
        assert pages[0].height == 2
        assert len(pages[0].data) == 4 * 2 * 3

    def test_scan_pages_grayscale_returns_raw(self, mock_sane):
        """Grayscale scan returns raw pixel data with color_type=0."""
        mock_dev = _make_mock_dev()
        pixel_data = _make_gray_pixel_data(8, 2, value=200)
        _setup_scan(mock_dev, 8, 2, pixel_data, frame=0)

        backend = _make_backend()
        scanner = _open_scanner(backend, mock_sane, mock_dev)

        pages = list(
            backend.scan_pages(scanner, ScanOptions(color_mode=ColorMode.GRAY))
        )
        assert len(pages) == 1
        assert pages[0].color_mode == ColorMode.GRAY

    def test_open_scanner_populates_defaults(self, mock_sane):
        """Defaults are read from device options after open."""
        mock_dev = _make_mock_dev(
            [
                (
                    "source",
                    "Source",
                    "",
                    3,
                    0,
                    0,
                    0,
                    ["Flatbed", "Automatic Document Feeder"],
                ),
                ("mode", "Mode", "", 3, 0, 0, 0, ["color", "gray", "lineart"]),
                ("resolution", "Resolution", "", 1, 4, 0, 0, [75, 150, 300, 600, 1200]),
            ]
        )
        mock_dev.get_option.side_effect = lambda name: {
            "resolution": 300,
            "mode": "color",
            "source": "Flatbed",
        }[name]

        mock_sane.get_devices.return_value = [
            ("epson:usb:001", "Epson", "GT-S50", "flatbed scanner"),
        ]
        mock_sane.open.return_value = mock_dev

        backend = _make_backend()
        scanners = backend.list_scanners()
        backend.open_scanner(scanners[0])

        defaults = scanners[0]._defaults
        assert defaults is not None
        assert defaults.dpi == 300
        assert defaults.color_mode == ColorMode.COLOR
        assert defaults.source == ScanSource.FLATBED

        fb = next(si for si in scanners[0]._sources if si.type == ScanSource.FLATBED)
        assert 300 in fb.resolutions
        assert 600 in fb.resolutions
        assert ColorMode.COLOR in fb.color_modes
        assert ColorMode.GRAY in fb.color_modes
        assert ColorMode.BW in fb.color_modes

    def test_open_scanner_resolutions_from_range(self, mock_sane):
        """Resolution constraint as range tuple produces a list."""
        mock_dev = _make_mock_dev(
            [
                ("source", "Source", "", 3, 0, 0, 0, ["Flatbed"]),
                ("resolution", "Resolution", "", 1, 4, 0, 0, (75, 1200, 75)),
            ]
        )
        mock_dev.get_option.side_effect = lambda name: {
            "resolution": 300,
            "mode": "color",
            "source": "Flatbed",
        }.get(name)

        mock_sane.get_devices.return_value = [("s:1", "V", "M", "scanner")]
        mock_sane.open.return_value = mock_dev

        backend = _make_backend()
        scanners = backend.list_scanners()
        backend.open_scanner(scanners[0])

        fb = next(si for si in scanners[0]._sources if si.type == ScanSource.FLATBED)
        assert 75 in fb.resolutions
        assert 300 in fb.resolutions
        assert 1200 in fb.resolutions

    def test_open_scanner_defaults_none_on_failure(self, mock_sane):
        """Defaults gracefully return None if get_option fails entirely."""
        mock_dev = _make_mock_dev()
        mock_dev.get_option.side_effect = Exception("not supported")

        mock_sane.get_devices.return_value = [("s:1", "V", "M", "scanner")]
        mock_sane.open.return_value = mock_dev

        backend = _make_backend()
        scanners = backend.list_scanners()
        backend.open_scanner(scanners[0])

        # Should still produce defaults (with fallback values), not crash
        defaults = scanners[0]._defaults
        assert defaults is not None
        assert defaults.dpi == 300
