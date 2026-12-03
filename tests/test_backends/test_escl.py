"""Tests for the eSCL backend (XML parsing, unit conversion, settings generation)."""

import xml.etree.ElementTree as ET

import pytest

from scanlib._types import (
    ColorMode,
    FeederEmptyError,
    Scanner,
    ScanArea,
    ScanError,
    ScannerBusyError,
    ScannerUnavailableError,
    ScanOptions,
    ScanSource,
    SourceInfo,
)
from scanlib.backends._escl import (
    EsclBackend,
    _build_scan_settings,
    _decode_scan_response,
    _escl_to_tenths_mm,
    _EsclConnection,
    _parse_capabilities,
    _tenths_mm_to_escl,
)

# ---------------------------------------------------------------------------
# create_job busy handling
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, status, body=b""):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def getheader(self, name):
        return None


class _FakeConn:
    """Minimal stand-in for http.client.HTTPConnection."""

    def __init__(self, status, body=b""):
        self._status = status
        self._body = body
        self.requests = 0

    def request(self, *args, **kwargs):
        self.requests += 1

    def getresponse(self):
        return _FakeResponse(self._status, self._body)


class TestCreateJobBusy:
    @pytest.mark.parametrize("status", [409, 503])
    def test_persistent_busy_raises_scanner_busy(self, status, monkeypatch):
        conn = _EsclConnection("1.2.3.4", 80, tls=False, resource_path="eSCL")
        fake = _FakeConn(status)
        monkeypatch.setattr(conn, "_connect", lambda: fake)
        # 409 triggers cancel_active_jobs between attempts — stub it out.
        monkeypatch.setattr(conn, "cancel_active_jobs", lambda: None)

        with pytest.raises(ScannerBusyError):
            conn.create_job("<xml/>", retries=2, delay=0)


class TestHttpErrorDetail:
    def test_create_job_rejection_includes_scanner_reason(self, monkeypatch):
        conn = _EsclConnection("1.2.3.4", 80, tls=False, resource_path="eSCL")
        fake = _FakeConn(400, b"Unsupported\n  XResolution")
        monkeypatch.setattr(conn, "_connect", lambda: fake)

        with pytest.raises(ScanError) as exc_info:
            conn.create_job("<xml/>", retries=1, delay=0)
        assert str(exc_info.value) == (
            "The scanner rejected the scan settings (HTTP 400)."
        )
        assert "Unsupported XResolution" in exc_info.value.detail

    def test_error_detail_empty_and_truncated(self):
        from scanlib.backends._escl import _error_detail

        assert _error_detail(b"") == ""
        assert _error_detail(b"   ") == ""
        assert _error_detail(b"x" * 500) == "x" * 200
        assert _error_detail(b"\xff\xfebad") == "\ufffd\ufffdbad"


class TestOpenUnavailable:
    def test_connection_failure_raises_scanner_unavailable(self, monkeypatch):
        backend = EsclBackend()
        scanner = Scanner("Scanner", None, None, "escl", scanner_id="escl:1.2.3.4:80")
        conn = _EsclConnection("1.2.3.4", 80, tls=False, resource_path="eSCL")

        def _refuse():
            raise ConnectionRefusedError("Connection refused")

        monkeypatch.setattr(conn, "get_capabilities", _refuse)
        backend._connections[scanner.id] = conn

        with pytest.raises(ScannerUnavailableError):
            backend.open_scanner(scanner)


class _FakeScanConn:
    """Stand-in connection for EsclBackend.scan_pages.

    ``docs`` is a list of (body, content_type) tuples; get_next_document
    hands them out in order, then returns None (HTTP 404 -> no more pages).
    """

    def __init__(self, docs, adf_state=None):
        self._docs = list(docs)
        self._current_job = None
        self.deleted = False
        self.job_created = False
        self._adf_state = adf_state

    def get_adf_state(self):
        return self._adf_state

    def create_job(self, settings_xml, **kwargs):
        self.job_created = True
        self._current_job = "/eSCL/ScanJobs/1"
        return self._current_job

    def get_next_document(self, job_path):
        return self._docs.pop(0) if self._docs else None

    def delete_job(self, job_path):
        self.deleted = True
        self._current_job = None


class TestScanPagesMatrix:
    def _run(self, monkeypatch, docs, source):
        from scanlib.backends import _escl

        monkeypatch.setattr(_escl, "_decode_scan_response", lambda data, ct: object())
        backend = EsclBackend()
        scanner = Scanner("S", None, None, "escl", scanner_id="escl:1.2.3.4:80")
        backend._connections[scanner.id] = _FakeScanConn(docs)
        return list(backend.scan_pages(scanner, ScanOptions(source=source)))

    def test_feeder_with_pages(self, monkeypatch):
        docs = [(b"a", "image/jpeg"), (b"b", "image/jpeg")]
        pages = self._run(monkeypatch, docs, ScanSource.FEEDER)
        assert len(pages) == 2

    def test_feeder_empty_raises_feeder_empty(self, monkeypatch):
        with pytest.raises(FeederEmptyError):
            self._run(monkeypatch, [], ScanSource.FEEDER)

    def test_feeder_empty_adf_skips_job(self, monkeypatch):
        # When the scanner reports an empty ADF, no scan job is created —
        # otherwise the scanner physically engages the feeder for nothing.
        from scanlib.backends import _escl

        monkeypatch.setattr(_escl, "_decode_scan_response", lambda data, ct: object())
        backend = EsclBackend()
        scanner = Scanner("S", None, None, "escl", scanner_id="escl:1.2.3.4:80")
        conn = _FakeScanConn([(b"a", "image/jpeg")], adf_state="ScannerAdfEmpty")
        backend._connections[scanner.id] = conn
        with pytest.raises(FeederEmptyError):
            list(backend.scan_pages(scanner, ScanOptions(source=ScanSource.FEEDER)))
        assert not conn.job_created

    def test_flatbed_with_page(self, monkeypatch):
        pages = self._run(monkeypatch, [(b"a", "image/jpeg")], ScanSource.FLATBED)
        assert len(pages) == 1

    def test_flatbed_no_data_raises_scan_error(self, monkeypatch):
        with pytest.raises(ScanError) as exc_info:
            self._run(monkeypatch, [], ScanSource.FLATBED)
        assert not isinstance(exc_info.value, FeederEmptyError)


# ---------------------------------------------------------------------------
# Unit conversion
# ---------------------------------------------------------------------------


class TestUnitConversion:
    def test_tenths_mm_to_escl_a4_width(self):
        # A4 width = 2100 tenths of mm → ~2480 in 1/300 inch
        result = _tenths_mm_to_escl(2100)
        assert result == 2480

    def test_tenths_mm_to_escl_a4_height(self):
        result = _tenths_mm_to_escl(2970)
        assert result == 3508

    def test_escl_to_tenths_mm_roundtrip(self):
        original = 2100
        escl = _tenths_mm_to_escl(original)
        back = _escl_to_tenths_mm(escl)
        assert abs(back - original) <= 1

    def test_zero(self):
        assert _tenths_mm_to_escl(0) == 0
        assert _escl_to_tenths_mm(0) == 0


# ---------------------------------------------------------------------------
# Capabilities XML parsing
# ---------------------------------------------------------------------------

_CAPABILITIES_XML = """\
<?xml version="1.0" encoding="UTF-8"?>
<scan:ScannerCapabilities
    xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
    xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
  <scan:Platen>
    <scan:DiscreteResolutions>
      <scan:DiscreteResolution>
        <scan:XResolution>75</scan:XResolution>
        <scan:YResolution>75</scan:YResolution>
      </scan:DiscreteResolution>
      <scan:DiscreteResolution>
        <scan:XResolution>300</scan:XResolution>
        <scan:YResolution>300</scan:YResolution>
      </scan:DiscreteResolution>
      <scan:DiscreteResolution>
        <scan:XResolution>600</scan:XResolution>
        <scan:YResolution>600</scan:YResolution>
      </scan:DiscreteResolution>
    </scan:DiscreteResolutions>
    <scan:ColorModes>
      <scan:ColorMode>BlackAndWhite1</scan:ColorMode>
      <scan:ColorMode>Grayscale8</scan:ColorMode>
      <scan:ColorMode>RGB24</scan:ColorMode>
    </scan:ColorModes>
    <scan:MaxWidth>2480</scan:MaxWidth>
    <scan:MaxHeight>3508</scan:MaxHeight>
  </scan:Platen>
  <scan:Adf>
    <scan:DiscreteResolutions>
      <scan:DiscreteResolution>
        <scan:XResolution>300</scan:XResolution>
        <scan:YResolution>300</scan:YResolution>
      </scan:DiscreteResolution>
    </scan:DiscreteResolutions>
    <scan:ColorModes>
      <scan:ColorMode>Grayscale8</scan:ColorMode>
      <scan:ColorMode>RGB24</scan:ColorMode>
    </scan:ColorModes>
    <scan:MaxWidth>2480</scan:MaxWidth>
    <scan:MaxHeight>3508</scan:MaxHeight>
  </scan:Adf>
</scan:ScannerCapabilities>
"""


class TestParseCapabilities:
    def test_parses_sources(self):
        root = ET.fromstring(_CAPABILITIES_XML)
        sources, defaults, source_names = _parse_capabilities(root)
        types = [s.type for s in sources]
        assert ScanSource.FLATBED in types
        assert ScanSource.FEEDER in types

    def test_flatbed_resolutions(self):
        root = ET.fromstring(_CAPABILITIES_XML)
        sources, _, _ = _parse_capabilities(root)
        flatbed = next(s for s in sources if s.type == ScanSource.FLATBED)
        assert flatbed.resolutions == [75, 300, 600]

    def test_flatbed_color_modes(self):
        root = ET.fromstring(_CAPABILITIES_XML)
        sources, _, _ = _parse_capabilities(root)
        flatbed = next(s for s in sources if s.type == ScanSource.FLATBED)
        assert ColorMode.BW in flatbed.color_modes
        assert ColorMode.GRAY in flatbed.color_modes
        assert ColorMode.COLOR in flatbed.color_modes

    def test_max_scan_area_converted(self):
        root = ET.fromstring(_CAPABILITIES_XML)
        sources, _, _ = _parse_capabilities(root)
        flatbed = next(s for s in sources if s.type == ScanSource.FLATBED)
        area = flatbed.max_scan_area
        assert area is not None
        # 2480 escl units → ~2100 tenths mm
        assert abs(area.width - 2100) <= 1
        assert abs(area.height - 2970) <= 1

    def test_defaults(self):
        root = ET.fromstring(_CAPABILITIES_XML)
        _, defaults, _ = _parse_capabilities(root)
        assert defaults is not None
        assert defaults.dpi == 300
        assert defaults.color_mode == ColorMode.COLOR
        assert defaults.source == ScanSource.FLATBED

    def test_source_names(self):
        root = ET.fromstring(_CAPABILITIES_XML)
        _, _, source_names = _parse_capabilities(root)
        assert source_names[ScanSource.FLATBED] == "Platen"
        assert source_names[ScanSource.FEEDER] == "Adf"


class TestParseCapabilitiesMinimal:
    """Test with a minimal capabilities XML (no recognized sources)."""

    _MINIMAL = """\
<?xml version="1.0" encoding="UTF-8"?>
<scan:ScannerCapabilities
    xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03">
</scan:ScannerCapabilities>
"""

    def test_fallback_flatbed(self):
        root = ET.fromstring(self._MINIMAL)
        sources, defaults, source_names = _parse_capabilities(root)
        assert len(sources) == 1
        assert sources[0].type == ScanSource.FLATBED
        assert sources[0].resolutions == [300]


class TestParseCapabilitiesNested:
    """Test with real-world nested XML (PlatenInputCaps/SettingProfiles)."""

    _NESTED_XML = """\
<?xml version="1.0" encoding="UTF-8"?>
<scan:ScannerCapabilities
    xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
    xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
  <scan:Platen>
    <scan:PlatenInputCaps>
      <scan:MinWidth>16</scan:MinWidth>
      <scan:MaxWidth>2480</scan:MaxWidth>
      <scan:MinHeight>16</scan:MinHeight>
      <scan:MaxHeight>3508</scan:MaxHeight>
      <scan:SettingProfiles>
        <scan:SettingProfile>
          <scan:ColorModes>
            <scan:ColorMode>BlackAndWhite1</scan:ColorMode>
            <scan:ColorMode>Grayscale8</scan:ColorMode>
            <scan:ColorMode>RGB24</scan:ColorMode>
          </scan:ColorModes>
          <scan:DiscreteResolutions>
            <scan:DiscreteResolution>
              <scan:XResolution>100</scan:XResolution>
              <scan:YResolution>100</scan:YResolution>
            </scan:DiscreteResolution>
            <scan:DiscreteResolution>
              <scan:XResolution>200</scan:XResolution>
              <scan:YResolution>200</scan:YResolution>
            </scan:DiscreteResolution>
            <scan:DiscreteResolution>
              <scan:XResolution>300</scan:XResolution>
              <scan:YResolution>300</scan:YResolution>
            </scan:DiscreteResolution>
            <scan:DiscreteResolution>
              <scan:XResolution>600</scan:XResolution>
              <scan:YResolution>600</scan:YResolution>
            </scan:DiscreteResolution>
          </scan:DiscreteResolutions>
        </scan:SettingProfile>
      </scan:SettingProfiles>
    </scan:PlatenInputCaps>
  </scan:Platen>
</scan:ScannerCapabilities>
"""

    def test_resolutions_found(self):
        root = ET.fromstring(self._NESTED_XML)
        sources, _, _ = _parse_capabilities(root)
        flatbed = sources[0]
        assert flatbed.resolutions == [100, 200, 300, 600]

    def test_color_modes_found(self):
        root = ET.fromstring(self._NESTED_XML)
        sources, _, _ = _parse_capabilities(root)
        flatbed = sources[0]
        assert ColorMode.BW in flatbed.color_modes
        assert ColorMode.GRAY in flatbed.color_modes
        assert ColorMode.COLOR in flatbed.color_modes

    def test_max_scan_area_found(self):
        root = ET.fromstring(self._NESTED_XML)
        sources, _, _ = _parse_capabilities(root)
        flatbed = sources[0]
        assert flatbed.max_scan_area is not None
        assert abs(flatbed.max_scan_area.width - 2100) <= 1


class TestParseCapabilitiesResolutionRange:
    """Test resolution range parsing and normalization."""

    _RANGE_XML = """\
<?xml version="1.0" encoding="UTF-8"?>
<scan:ScannerCapabilities
    xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03">
  <scan:Platen>
    <scan:XResolutionRange>
      <scan:Min>75</scan:Min>
      <scan:Max>1200</scan:Max>
      <scan:Step>1</scan:Step>
    </scan:XResolutionRange>
    <scan:ColorModes>
      <scan:ColorMode>RGB24</scan:ColorMode>
    </scan:ColorModes>
    <scan:MaxWidth>2480</scan:MaxWidth>
    <scan:MaxHeight>3508</scan:MaxHeight>
  </scan:Platen>
</scan:ScannerCapabilities>
"""

    def test_range_normalized(self):
        root = ET.fromstring(self._RANGE_XML)
        sources, _, _ = _parse_capabilities(root)
        flatbed = sources[0]
        # Should be normalized to standard DPIs, not 75..1200 step 1
        assert len(flatbed.resolutions) < 50
        assert 300 in flatbed.resolutions
        assert 600 in flatbed.resolutions


# ---------------------------------------------------------------------------
# Scan settings XML
# ---------------------------------------------------------------------------


class TestBuildScanSettings:
    def test_basic_settings(self):
        options = ScanOptions(dpi=300, color_mode=ColorMode.COLOR)
        xml = _build_scan_settings(options, "Platen", ScanArea(0, 0, 2100, 2970))
        root = ET.fromstring(xml)
        ns = "http://schemas.hp.com/imaging/escl/2011/05/03"
        assert root.find(f"{{{ns}}}XResolution").text == "300"
        assert root.find(f"{{{ns}}}ColorMode").text == "RGB24"
        assert root.find(f"{{{ns}}}InputSource").text == "Platen"

    def test_scan_area_conversion(self):
        area = ScanArea(0, 0, 2100, 2970)
        options = ScanOptions(dpi=300, color_mode=ColorMode.COLOR, scan_area=area)
        xml = _build_scan_settings(options, "Platen", None)
        root = ET.fromstring(xml)
        ns = "http://schemas.hp.com/imaging/escl/2011/05/03"
        input_el = root.find(f"{{{ns}}}InputSize")
        assert input_el is not None
        w = int(input_el.find(f"{{{ns}}}Width").text)
        h = int(input_el.find(f"{{{ns}}}Height").text)
        assert w == _tenths_mm_to_escl(2100)
        assert h == _tenths_mm_to_escl(2970)

    def test_scan_area_with_offset(self):
        area = ScanArea(100, 200, 1000, 1500)
        options = ScanOptions(dpi=300, color_mode=ColorMode.GRAY, scan_area=area)
        xml = _build_scan_settings(options, "Platen", None)
        root = ET.fromstring(xml)
        ns = "http://schemas.hp.com/imaging/escl/2011/05/03"
        xoff = root.find(f"{{{ns}}}XOffset")
        yoff = root.find(f"{{{ns}}}YOffset")
        assert xoff is not None
        assert int(xoff.text) == _tenths_mm_to_escl(100)
        assert int(yoff.text) == _tenths_mm_to_escl(200)

    def test_bw_mode_requests_grayscale(self):
        # BW is scanned as grayscale and converted client-side,
        # because many scanners reject BlackAndWhite1 via eSCL.
        options = ScanOptions(dpi=300, color_mode=ColorMode.BW)
        xml = _build_scan_settings(options, "Platen", None)
        root = ET.fromstring(xml)
        ns = "http://schemas.hp.com/imaging/escl/2011/05/03"
        assert root.find(f"{{{ns}}}ColorMode").text == "Grayscale8"

    def test_document_format_is_jpeg(self):
        options = ScanOptions(dpi=300, color_mode=ColorMode.COLOR)
        xml = _build_scan_settings(options, "Platen", None)
        root = ET.fromstring(xml)
        ns = "http://schemas.hp.com/imaging/escl/2011/05/03"
        fmt = root.find(f"{{{ns}}}DocumentFormatExt")
        assert fmt is not None
        assert fmt.text == "image/jpeg"
