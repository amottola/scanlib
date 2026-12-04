from __future__ import annotations

import ctypes
import logging
import math
import queue
import re
import threading
from collections.abc import Iterator
from ctypes import HRESULT, POINTER, Structure, Union, byref, c_long, c_ulong
from ctypes import c_ulonglong, c_ushort, c_void_p

try:
    import comtypes
    from comtypes import COMMETHOD, GUID, COMObject, IUnknown
except ImportError:
    # Stubs so the module can be imported on non-Windows for testing
    class GUID:  # type: ignore[no-redef]
        def __init__(self, s: str = "") -> None:
            pass

    class IUnknown:  # type: ignore[no-redef]
        _iid_ = None

    class COMObject:  # type: ignore[no-redef]
        pass

    def COMMETHOD(*args, **kwargs):  # type: ignore[no-redef]
        return None

    class _ComtypesStub:
        GUID = GUID
        IUnknown = IUnknown
        COMObject = COMObject
        COMMETHOD = staticmethod(COMMETHOD)
        BSTR = c_void_p
        CLSCTX_LOCAL_SERVER = 4

        @staticmethod
        def CoInitialize() -> None:
            pass

        @staticmethod
        def CoCreateInstance(*a: object, **kw: object) -> None:
            pass

    comtypes = _ComtypesStub()  # type: ignore[assignment]

try:
    import ctypes.wintypes as wt

    _HAS_WIN32 = True
except (ImportError, ValueError):
    _HAS_WIN32 = False

# Required C extension (built on every platform).  Never guard this import:
# a missing or broken extension must fail loudly here, not later inside a COM
# callback where comtypes would turn the error into an anonymous E_FAIL.
from _scanlib_accel import bmp_to_raw as _bmp_to_raw

from .._types import (
    DISCOVERY_TIMEOUT,
    MM_PER_INCH,
    MSG_COVER_OPEN,
    MSG_NO_IMAGE,
    MSG_NOT_OPEN,
    MSG_PAPER_JAM,
    MSG_WARMING_UP,
    ColorMode,
    FeederEmptyError,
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

# ---------------------------------------------------------------------------
# WIA property IDs
# ---------------------------------------------------------------------------

_WIA_DIP_DEV_ID = 2
_WIA_DIP_DEV_NAME = 7
_WIA_DIP_DEV_TYPE = 5
_WIA_DIP_PORT_NAME = 6
_WIA_DIP_PNP_ID = 16

_WIA_DPS_DOCUMENT_HANDLING_CAPABILITIES = 3086
_WIA_DPS_DOCUMENT_HANDLING_SELECT = 3088
_WIA_DPS_MAX_HORIZONTAL_SIZE = 3074
_WIA_DPS_MAX_VERTICAL_SIZE = 3075

_WIA_IPS_MAX_HORIZONTAL_SIZE = 6165
_WIA_IPS_MAX_VERTICAL_SIZE = 6166

_WIA_IPS_XRES = 6147
_WIA_IPS_YRES = 6148
_WIA_IPS_XPOS = 6149
_WIA_IPS_YPOS = 6150
_WIA_IPS_XEXTENT = 6151
_WIA_IPS_YEXTENT = 6152
_WIA_IPA_DATATYPE = 4103
_WIA_IPA_FORMAT = 4106
_WIA_IPS_PAGES = 3096

_WIA_DATA_BW = 0
_WIA_DATA_GRAY = 2
_WIA_DATA_COLOR = 3

_FLAT = 0x001
_FEED = 0x002
_FLATBED = 1
_FEEDER = 2

_WIA_FORMAT_BMP = GUID("{B96B3CAB-0728-11D3-9D7B-0000F81EF32E}")

# WIA item categories (wiadef.h).  A WIA 2.0 scanner exposes one child
# item per source; scanning the *wrong* item (e.g. the flatbed item with
# the feeder selected) makes some drivers scan blank pages from an empty
# feeder forever instead of reporting WIA_ERROR_PAPER_EMPTY.
_WIA_CATEGORY_FLATBED = GUID("{FB607B1F-43F3-488B-855B-FB703EC342A6}")
_WIA_CATEGORY_FEEDER = GUID("{FE131934-F84C-42AD-8DA4-6129CDDD7288}")

_WIA_ERROR_PAPER_EMPTY = -2145320957  # 0x80210003
# HRESULTs that mean the device is in use / unavailable to this session.
_WIA_ERROR_BUSY = -2145320954  # 0x80210006
_WIA_ERROR_DEVICE_LOCKED = -2145320947  # 0x8021000D
_WIA_BUSY_ERRORS = frozenset({_WIA_ERROR_BUSY, _WIA_ERROR_DEVICE_LOCKED})
# HRESULTs that mean the device couldn't be reached — offline, asleep, or
# disconnected — rather than held by another session.
_WIA_ERROR_OFFLINE = -2145320955  # 0x80210005
_WIA_ERROR_DEVICE_COMM = -2145320950  # 0x8021000A (DEVICE_COMMUNICATION)
_WIA_UNAVAILABLE_ERRORS = frozenset({_WIA_ERROR_OFFLINE, _WIA_ERROR_DEVICE_COMM})
# Generic Windows cancellation HRESULTs (a device-initiated cancel; a
# caller-initiated abort is detected separately via the callback).
_E_ABORT = -2147467260  # 0x80004004
_WIA_ERROR_CANCELLED = -2147023673  # 0x800704C7 HRESULT_FROM_WIN32(ERROR_CANCELLED)
_WIA_CANCEL_ERRORS = frozenset({_E_ABORT, _WIA_ERROR_CANCELLED})
# Device conditions the user can fix, with a specific message instead of a
# bare HRESULT (wia_lh.h / wiadef.h).
_WIA_ERROR_WARMING_UP = -2145320953  # 0x80210007
_WIA_ERROR_PAPER_JAM = -2145320958  # 0x80210002
_WIA_ERROR_COVER_OPEN = -2145320938  # 0x80210016
_WIA_USER_MESSAGES = {
    _WIA_ERROR_PAPER_JAM: MSG_PAPER_JAM,
    _WIA_ERROR_COVER_OPEN: MSG_COVER_OPEN,
    _WIA_ERROR_WARMING_UP: MSG_WARMING_UP,
}

# Property attribute flags (from WiaDef.h)
_WIA_PROP_RANGE = 0x10
_WIA_PROP_LIST = 0x20

# WIA transfer message constants
_WIA_TRANSFER_MSG_STATUS = 0x00001
_WIA_TRANSFER_MSG_END_OF_STREAM = 0x00002
_WIA_TRANSFER_MSG_DEVICE_STATUS = 0x00005

# Device type
_StiDeviceTypeScanner = 1

# Enumeration flags
_WIA_DEVINFO_ENUM_LOCAL = 0x10

_S_OK = 0
_E_FAIL = -2147467259  # 0x80004005, signed as comtypes expects

# PROPVARIANT type tags
_VT_EMPTY = 0
_VT_I2 = 2
_VT_I4 = 3
_VT_BSTR = 8
_VT_UI2 = 18
_VT_UI4 = 19
_VT_VECTOR = 0x1000

# PROPSPEC kind
_PRSPEC_PROPID = 1

# Mappings
_WIA_DATATYPE_TO_COLOR = {
    _WIA_DATA_BW: ColorMode.BW,
    _WIA_DATA_GRAY: ColorMode.GRAY,
    _WIA_DATA_COLOR: ColorMode.COLOR,
}
_COLOR_TO_WIA_DATATYPE = {v: k for k, v in _WIA_DATATYPE_TO_COLOR.items()}

# Map bmp_to_raw's (color_type, bit_depth) return to ColorMode
_BMP_COLOR_MODE = {
    (0, 1): ColorMode.BW,
    (0, 8): ColorMode.GRAY,
    (2, 8): ColorMode.COLOR,
    (6, 8): ColorMode.COLOR,  # RGBA → treated as COLOR
}

_MM10_PER_THOUSANDTH_INCH = 0.254

# Fallback max scan area: bounding box of US Letter (2159 x 2794) and A4
# (2100 x 2970) in 1/10 mm, so it covers either paper size.
_FALLBACK_MAX_SCAN_AREA = ScanArea(x=0, y=0, width=2159, height=2970)

# ---------------------------------------------------------------------------
# ctypes structures for OLE property access
# ---------------------------------------------------------------------------


class _PROPSPEC_UNION(Union):
    _fields_ = [("propid", c_ulong), ("lpwstr", c_void_p)]


class _PROPSPEC(Structure):
    _fields_ = [("ulKind", c_ulong), ("u", _PROPSPEC_UNION)]


class _CAL(Structure):
    """Counted array of LONGs (VT_VECTOR|VT_I4)."""

    _fields_ = [("cElems", c_ulong), ("pElems", POINTER(c_long))]


class _CAUL(Structure):
    """Counted array of ULONGs (VT_VECTOR|VT_UI4)."""

    _fields_ = [("cElems", c_ulong), ("pElems", POINTER(c_ulong))]


class _PV_Union(Union):
    _fields_ = [
        ("lVal", c_long),
        ("ulVal", c_ulong),
        ("iVal", ctypes.c_short),
        ("uiVal", ctypes.c_ushort),
        ("bstrVal", c_void_p),
        ("cal", _CAL),
        ("caul", _CAUL),
    ]


class _PROPVARIANT(Structure):
    _fields_ = [
        ("vt", c_ushort),
        ("wReserved1", c_ushort),
        ("wReserved2", c_ushort),
        ("wReserved3", c_ushort),
        ("_value", _PV_Union),
    ]


class _WiaTransferParams(Structure):
    _fields_ = [
        ("lMessage", c_long),
        ("lPercentComplete", c_long),
        ("ulTransferredBytes", c_ulonglong),
        ("hrErrorStatus", HRESULT),
    ]


# ---------------------------------------------------------------------------
# COM interface definitions (vtable order from wia_lh.h)
# ---------------------------------------------------------------------------


# Forward declarations
class IWiaPropertyStorage(IUnknown):
    _iid_ = GUID("{98B5E8A0-29CC-491a-AAC0-E6DB4FDCCEB6}")


class IEnumWIA_DEV_INFO(IUnknown):
    _iid_ = GUID("{5e38b83c-8cf1-11d1-bf92-0060081ed811}")


class IEnumWiaItem2(IUnknown):
    _iid_ = GUID("{59970AF4-CD0D-44d9-AB24-52295630E582}")


class IWiaItem2(IUnknown):
    _iid_ = GUID("{6CBA0075-1287-407d-9B77-CF0E030435CC}")


class IWiaTransferCallback(IUnknown):
    _iid_ = GUID("{27d4eaaf-28a6-4ca5-9aab-e678168b9527}")


class IStream(IUnknown):
    _iid_ = GUID("{0000000C-0000-0000-C000-000000000046}")


class IWiaTransfer(IUnknown):
    _iid_ = GUID("{c39d6942-2f4e-4d04-92fe-4ef4d3a1de5a}")


class IWiaDevMgr2(IUnknown):
    _iid_ = GUID("{79C07CF1-CBDD-41ee-8EC3-F00080CADA7A}")


_CLSID_WiaDevMgr2 = GUID("{B6C292BC-7C88-41ee-8B54-8EC92617E599}")

# --- IEnumWIA_DEV_INFO methods (vtable slots 3-7) ---
IEnumWIA_DEV_INFO._methods_ = [
    COMMETHOD(
        [],
        HRESULT,
        "Next",
        (["in"], c_ulong, "celt"),
        (["out"], POINTER(POINTER(IWiaPropertyStorage)), "rgelt"),
        (["out"], POINTER(c_ulong), "pceltFetched"),
    ),
    COMMETHOD([], HRESULT, "Skip", (["in"], c_ulong, "celt")),
    COMMETHOD([], HRESULT, "Reset"),
    COMMETHOD(
        [], HRESULT, "Clone", (["out"], POINTER(POINTER(IEnumWIA_DEV_INFO)), "ppIEnum")
    ),
    COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(c_ulong), "celt")),
]

# --- IWiaPropertyStorage methods (vtable slots 3-17) ---
# Extends IUnknown directly in WIA (not IPropertyStorage, despite similar API)
IWiaPropertyStorage._methods_ = [
    # [3] ReadMultiple
    COMMETHOD(
        [],
        HRESULT,
        "ReadMultiple",
        (["in"], c_ulong, "cpspec"),
        (["in"], POINTER(_PROPSPEC), "rgpspec"),
        (["out"], POINTER(_PROPVARIANT), "rgpropvar"),
    ),
    # [4] WriteMultiple
    COMMETHOD(
        [],
        HRESULT,
        "WriteMultiple",
        (["in"], c_ulong, "cpspec"),
        (["in"], POINTER(_PROPSPEC), "rgpspec"),
        (["in"], POINTER(_PROPVARIANT), "rgpropvar"),
        (["in"], c_ulong, "propidNameFirst"),
    ),
    # [5] DeleteMultiple
    COMMETHOD(
        [],
        HRESULT,
        "DeleteMultiple",
        (["in"], c_ulong, "cpspec"),
        (["in"], POINTER(_PROPSPEC), "rgpspec"),
    ),
    # [6] ReadPropertyNames
    COMMETHOD(
        [],
        HRESULT,
        "ReadPropertyNames",
        (["in"], c_ulong, "cpropid"),
        (["in"], POINTER(c_ulong), "rgpropid"),
        (["out"], POINTER(c_void_p), "rglpwstrName"),
    ),
    # [7] WritePropertyNames
    COMMETHOD(
        [],
        HRESULT,
        "WritePropertyNames",
        (["in"], c_ulong, "cpropid"),
        (["in"], POINTER(c_ulong), "rgpropid"),
        (["in"], POINTER(c_void_p), "rglpwstrName"),
    ),
    # [8] DeletePropertyNames
    COMMETHOD(
        [],
        HRESULT,
        "DeletePropertyNames",
        (["in"], c_ulong, "cpropid"),
        (["in"], POINTER(c_ulong), "rgpropid"),
    ),
    # [9] Commit
    COMMETHOD([], HRESULT, "Commit", (["in"], c_ulong, "grfCommitFlags")),
    # [10] Revert
    COMMETHOD([], HRESULT, "Revert"),
    # [11] Enum
    COMMETHOD([], HRESULT, "Enum", (["out"], POINTER(c_void_p), "ppenum")),
    # [12] SetTimes
    COMMETHOD(
        [],
        HRESULT,
        "SetTimes",
        (["in"], c_void_p, "pctime"),
        (["in"], c_void_p, "patime"),
        (["in"], c_void_p, "pmtime"),
    ),
    # [13] SetClass
    COMMETHOD([], HRESULT, "SetClass", (["in"], POINTER(GUID), "clsid")),
    # [14] Stat
    COMMETHOD([], HRESULT, "Stat", (["out"], c_void_p, "pstatpsstg")),
    # [15] GetPropertyAttributes (WIA extension)
    COMMETHOD(
        [],
        HRESULT,
        "GetPropertyAttributes",
        (["in"], c_ulong, "cpspec"),
        (["in"], POINTER(_PROPSPEC), "rgpspec"),
        (["out"], POINTER(c_ulong), "rgflags"),
        (["out"], POINTER(_PROPVARIANT), "rgpropvar"),
    ),
    # [16] GetCount (WIA extension)
    COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(c_ulong), "pulNumProps")),
    # [17] GetPropertyStream
    COMMETHOD(
        [],
        HRESULT,
        "GetPropertyStream",
        (["out"], POINTER(GUID), "pCompatibilityId"),
        (["out"], POINTER(POINTER(IStream)), "ppIStream"),
    ),
    # [18] SetPropertyStream
    COMMETHOD(
        [],
        HRESULT,
        "SetPropertyStream",
        (["in"], POINTER(GUID), "pCompatibilityId"),
        (["in"], POINTER(IStream), "pIStream"),
    ),
]

# --- IEnumWiaItem2 methods (vtable slots 3-7) ---
IEnumWiaItem2._methods_ = [
    COMMETHOD(
        [],
        HRESULT,
        "Next",
        (["in"], c_ulong, "cElt"),
        (["out"], POINTER(POINTER(IWiaItem2)), "ppIWiaItem2"),
        (["out"], POINTER(c_ulong), "pcEltFetched"),
    ),
    COMMETHOD([], HRESULT, "Skip", (["in"], c_ulong, "cElt")),
    COMMETHOD([], HRESULT, "Reset"),
    COMMETHOD(
        [], HRESULT, "Clone", (["out"], POINTER(POINTER(IEnumWiaItem2)), "ppIEnum")
    ),
    COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(c_ulong), "cElt")),
]

# --- IWiaItem2 methods (vtable slots 3-18+) ---
IWiaItem2._methods_ = [
    # [3] CreateChildItem
    COMMETHOD(
        [],
        HRESULT,
        "CreateChildItem",
        (["in"], c_long, "lItemFlags"),
        (["in"], c_long, "lCreationFlags"),
        (["in"], comtypes.BSTR, "bstrItemName"),
        (["out"], POINTER(POINTER(IWiaItem2)), "ppIWiaItem2"),
    ),
    # [4] DeleteItem
    COMMETHOD([], HRESULT, "DeleteItem", (["in"], c_long, "lFlags")),
    # [5] EnumChildItems
    COMMETHOD(
        [],
        HRESULT,
        "EnumChildItems",
        (["in"], POINTER(GUID), "pCategoryGUID"),
        (["out"], POINTER(POINTER(IEnumWiaItem2)), "ppIEnumWiaItem2"),
    ),
    # [6] FindItemByName
    COMMETHOD(
        [],
        HRESULT,
        "FindItemByName",
        (["in"], c_long, "lFlags"),
        (["in"], comtypes.BSTR, "bstrFullItemName"),
        (["out"], POINTER(POINTER(IWiaItem2)), "ppIWiaItem2"),
    ),
    # [7] GetItemCategory
    COMMETHOD(
        [], HRESULT, "GetItemCategory", (["out"], POINTER(GUID), "pItemCategoryGUID")
    ),
    # [8] GetItemType
    COMMETHOD([], HRESULT, "GetItemType", (["out"], POINTER(c_long), "pItemType")),
]

# --- IWiaTransfer methods (vtable slots 3-6) ---
IWiaTransfer._methods_ = [
    COMMETHOD(
        [],
        HRESULT,
        "Download",
        (["in"], c_long, "lFlags"),
        (["in"], POINTER(IWiaTransferCallback), "pIWiaTransferCallback"),
    ),
    COMMETHOD(
        [],
        HRESULT,
        "Upload",
        (["in"], c_long, "lFlags"),
        (["in"], POINTER(IStream), "pSource"),
        (["in"], POINTER(IWiaTransferCallback), "pIWiaTransferCallback"),
    ),
    COMMETHOD([], HRESULT, "Cancel"),
    COMMETHOD(
        [], HRESULT, "EnumWIA_FORMAT_INFO", (["out"], POINTER(c_void_p), "ppEnum")
    ),
]

# --- IWiaTransferCallback methods (vtable slots 3-4) ---
IWiaTransferCallback._methods_ = [
    COMMETHOD(
        [],
        HRESULT,
        "TransferCallback",
        (["in"], c_long, "lFlags"),
        (["in"], POINTER(_WiaTransferParams), "pWiaTransferParams"),
    ),
    COMMETHOD(
        [],
        HRESULT,
        "GetNextStream",
        (["in"], c_long, "lFlags"),
        (["in"], comtypes.BSTR, "bstrItemName"),
        (["in"], comtypes.BSTR, "bstrFullItemName"),
        (["out"], POINTER(POINTER(IStream)), "ppDestination"),
    ),
]

# --- IWiaDevMgr2 methods (vtable slots 3+) ---
IWiaDevMgr2._methods_ = [
    # [3] EnumDeviceInfo
    COMMETHOD(
        [],
        HRESULT,
        "EnumDeviceInfo",
        (["in"], c_long, "lFlags"),
        (["out"], POINTER(POINTER(IEnumWIA_DEV_INFO)), "ppIEnum"),
    ),
    # [4] CreateDevice
    COMMETHOD(
        [],
        HRESULT,
        "CreateDevice",
        (["in"], c_long, "lFlags"),
        (["in"], comtypes.BSTR, "bstrDeviceID"),
        (["out"], POINTER(POINTER(IWiaItem2)), "ppWiaItem2Root"),
    ),
]


# ---------------------------------------------------------------------------
# Property helpers
# ---------------------------------------------------------------------------

if _HAS_WIN32:
    _ole32 = ctypes.windll.ole32
    _oleaut32 = ctypes.windll.oleaut32
    _kernel32 = ctypes.windll.kernel32

    _ole32.CoTaskMemFree.argtypes = [c_void_p]
    _ole32.CoTaskMemFree.restype = None
    _ole32.PropVariantClear.argtypes = [ctypes.POINTER(_PROPVARIANT)]
    _ole32.PropVariantClear.restype = HRESULT
    _oleaut32.SysFreeString.argtypes = [c_void_p]
    _oleaut32.SysFreeString.restype = None

    _ole32.CreateStreamOnHGlobal.restype = HRESULT
    _ole32.GetHGlobalFromStream.restype = HRESULT
    _kernel32.GlobalSize.restype = ctypes.c_size_t
    _kernel32.GlobalSize.argtypes = [c_void_p]
    _kernel32.GlobalLock.restype = c_void_p
    _kernel32.GlobalLock.argtypes = [c_void_p]
    _kernel32.GlobalUnlock.argtypes = [c_void_p]


# ---------------------------------------------------------------------------
# PnP property store (cfgmgr32) — real manufacturer / model
#
# WIA only exposes the *driver* vendor (e.g. "Microsoft" for the generic WSD
# driver), not the hardware maker.  The real manufacturer and model live in
# the Windows PnP property store under DEVPKEY_Device_Manufacturer/Model.
# WIA_DIP_PNP_ID is the device interface path, which resolves to the device
# instance id (CM_Get_Device_Interface_PropertyW handles the path→id
# separator quirks), then to a devnode whose properties we read.
# ---------------------------------------------------------------------------

if _HAS_WIN32:

    class _DEVPROPKEY(Structure):
        _fields_ = [("fmtid", GUID), ("pid", c_ulong)]

    def _devpropkey(guid: str, pid: int) -> "_DEVPROPKEY":
        return _DEVPROPKEY(GUID(guid), c_ulong(pid))

    # devpkey.h
    _DEVPKEY_Device_InstanceId = _devpropkey(
        "{78C34FC8-104A-4ACA-9EA4-524D52996E57}", 256
    )
    _DEVPKEY_Device_Manufacturer = _devpropkey(
        "{A45C254E-DF1C-4EFD-8020-67D146A850E0}", 13
    )
    _DEVPKEY_Device_Model = _devpropkey("{78C34FC8-104A-4ACA-9EA4-524D52996E57}", 39)

    _cfgmgr32 = ctypes.windll.cfgmgr32
    _DEVINST = wt.DWORD
    _PKEY_P = ctypes.POINTER(_DEVPROPKEY)
    _ULONG_P = ctypes.POINTER(c_ulong)
    _cfgmgr32.CM_Get_Device_Interface_PropertyW.restype = c_ulong
    _cfgmgr32.CM_Get_Device_Interface_PropertyW.argtypes = [
        wt.LPCWSTR,
        _PKEY_P,
        _ULONG_P,
        c_void_p,
        _ULONG_P,
        c_ulong,
    ]
    _cfgmgr32.CM_Locate_DevNodeW.restype = c_ulong
    _cfgmgr32.CM_Locate_DevNodeW.argtypes = [
        ctypes.POINTER(_DEVINST),
        wt.LPCWSTR,
        c_ulong,
    ]
    _cfgmgr32.CM_Get_DevNode_PropertyW.restype = c_ulong
    _cfgmgr32.CM_Get_DevNode_PropertyW.argtypes = [
        _DEVINST,
        _PKEY_P,
        _ULONG_P,
        c_void_p,
        _ULONG_P,
        c_ulong,
    ]

    def _cm_string(read, key: "_DEVPROPKEY") -> str | None:
        """Two-call (size then data) read of a string DEVPKEY; None on miss."""
        size = c_ulong(0)
        ptype = c_ulong(0)
        read(byref(key), byref(ptype), None, byref(size))
        if size.value == 0:
            return None
        buf = ctypes.create_unicode_buffer(size.value // 2)
        if read(byref(key), byref(ptype), ctypes.cast(buf, c_void_p), byref(size)):
            return None  # non-zero CONFIGRET == failure
        return buf.value or None

    def _read_pnp_vendor_model(pnp_path: str) -> tuple[str | None, str | None]:
        """Return (manufacturer, model) from the PnP store, or (None, None).

        *pnp_path* is the device interface path from WIA_DIP_PNP_ID.  Any
        failure (USB scanners lacking these props, access errors, an
        unexpected path) degrades silently to (None, None).
        """
        if not pnp_path:
            return (None, None)
        try:
            instance_id = _cm_string(
                lambda *a: _cfgmgr32.CM_Get_Device_Interface_PropertyW(pnp_path, *a, 0),
                _DEVPKEY_Device_InstanceId,
            )
            if not instance_id:
                return (None, None)
            devinst = _DEVINST(0)
            if _cfgmgr32.CM_Locate_DevNodeW(byref(devinst), instance_id, 0):
                return (None, None)
            vendor = _cm_string(
                lambda *a: _cfgmgr32.CM_Get_DevNode_PropertyW(devinst, *a, 0),
                _DEVPKEY_Device_Manufacturer,
            )
            model = _cm_string(
                lambda *a: _cfgmgr32.CM_Get_DevNode_PropertyW(devinst, *a, 0),
                _DEVPKEY_Device_Model,
            )
            return (vendor, model)
        except Exception:
            return (None, None)

else:

    def _read_pnp_vendor_model(pnp_path: str) -> tuple[str | None, str | None]:
        return (None, None)


def _hr_code(exc: BaseException) -> str | None:
    """Short ``"WIA 0xHHHHHHHH"`` code for a COM error, or None.

    comtypes' ``COMError`` carries a signed decimal HRESULT; the unsigned hex
    form is what Microsoft documents and what support can search for.
    """
    hr = getattr(exc, "hresult", None)
    if not isinstance(hr, int):
        return None
    return f"WIA 0x{hr & 0xFFFFFFFF:08X}"


def _callback_failure(scanner, error: BaseException) -> ScanError:
    """Error for an exception raised inside our IWiaTransferCallback.

    This is a scanlib bug or a broken installation, not a scanner fault, so it
    is named after the Python exception rather than the HRESULT WIA reports.
    """
    return scan_failure(
        _log,
        "Could not process the scanned image",
        code=type(error).__name__,
        detail=f"transfer callback failed on {scanner.id!r}: {error!r}",
        exc_info=error,
    )


def _make_propspec(prop_id: int) -> _PROPSPEC:
    ps = _PROPSPEC()
    ps.ulKind = _PRSPEC_PROPID
    ps.u.propid = prop_id
    return ps


_UUID_RE = re.compile(
    r"urn:uuid:([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)


def _extract_wsd_uuid(*values: object) -> str | None:
    """Pull the device UUID out of WSD port-name / PnP-id strings.

    Network (WSD) scanners report a ``urn:uuid:<UUID>`` in their port name
    and PnP id (e.g. ``urn:uuid:cfe92100-...-9caed3b19c8b/uri:...``).  This
    is the same UUID the scanner publishes over mDNS for eSCL, so it lets
    the composite backend dedup the WIA entry against the eSCL one.
    """
    for value in values:
        if isinstance(value, str):
            m = _UUID_RE.search(value)
            if m:
                return m.group(1).lower()
    return None


def _read_prop(storage, prop_id: int, default: object = None) -> object:
    """Read a single property value (int or str)."""
    spec = _make_propspec(prop_id)
    try:
        var = storage.ReadMultiple(1, byref(spec))
    except Exception:
        return default
    vt = var.vt
    if vt in (_VT_I4, _VT_I2):
        return var._value.lVal
    if vt in (_VT_UI4, _VT_UI2):
        return var._value.ulVal
    if vt == _VT_BSTR and var._value.bstrVal:
        result = ctypes.wstring_at(var._value.bstrVal)
        _oleaut32.SysFreeString(var._value.bstrVal)
        return result
    if vt == _VT_EMPTY:
        return default
    return default


def _write_prop(storage, prop_id: int, value: int) -> None:
    """Write a single LONG property."""
    spec = _make_propspec(prop_id)
    var = _PROPVARIANT()
    var.vt = _VT_I4
    var._value.lVal = value
    storage.WriteMultiple(1, byref(spec), byref(var), 2)


def _write_prop_guid(storage, prop_id: int, value: GUID) -> None:
    """Write a GUID property (e.g. WIA_IPA_FORMAT) as a CLSID PROPVARIANT."""
    # VT_CLSID = 72; the value is a pointer to a GUID
    spec = _make_propspec(prop_id)
    var = _PROPVARIANT()
    var.vt = 72  # VT_CLSID
    guid_copy = GUID()
    ctypes.memmove(byref(guid_copy), byref(value), ctypes.sizeof(GUID))
    var._value.bstrVal = ctypes.cast(ctypes.pointer(guid_copy), c_void_p).value
    storage.WriteMultiple(1, byref(spec), byref(var), 2)


def _read_prop_attributes(storage, prop_id: int) -> tuple[int, list[int]]:
    """Read property attributes (flags and valid values).

    Returns (flags, values) where values is a list of ints for
    WIA_PROP_LIST or [min, max, step] for WIA_PROP_RANGE.
    """
    spec = _make_propspec(prop_id)
    try:
        flags_val, var = storage.GetPropertyAttributes(1, byref(spec))
    except Exception:
        return (0, [])

    result: list[int] = []
    flags_int = int(flags_val)
    vt = var.vt
    if vt == (_VT_VECTOR | _VT_I4) and var._value.cal.cElems > 0:
        n = var._value.cal.cElems
        result = [var._value.cal.pElems[i] for i in range(n)]
    elif vt == (_VT_VECTOR | _VT_UI4) and var._value.caul.cElems > 0:
        n = var._value.caul.cElems
        result = [var._value.caul.pElems[i] for i in range(n)]
    # Free the PROPVARIANT's allocated memory (vector arrays, etc.)
    _ole32.PropVariantClear(byref(var))
    return (flags_int, result)


# ---------------------------------------------------------------------------
# Capability readers
# ---------------------------------------------------------------------------


def _read_wia_resolutions(storage) -> list[int]:
    """Read supported DPI values."""
    from .._types import normalize_resolutions

    flags, values = _read_prop_attributes(storage, _WIA_IPS_XRES)
    if flags & _WIA_PROP_RANGE and len(values) >= 3:
        lo, hi, step = values[0], values[1], max(1, values[2])
        return normalize_resolutions(list(range(lo, hi + 1, step)))
    if flags & _WIA_PROP_LIST and len(values) > 2:
        # WIA list format: [count, nominal, value1, value2, ...]
        return sorted(values[2:])
    # Fallback: return current value
    val = _read_prop(storage, _WIA_IPS_XRES)
    return [int(val)] if val is not None else []


def _read_wia_color_modes(storage) -> list[ColorMode]:
    """Read supported color modes."""
    flags, values = _read_prop_attributes(storage, _WIA_IPA_DATATYPE)
    if flags & _WIA_PROP_LIST and len(values) > 2:
        # WIA list format: [count, nominal, value1, value2, ...]
        modes: list[ColorMode] = []
        for v in values[2:]:
            mapped = _WIA_DATATYPE_TO_COLOR.get(int(v))
            if mapped is not None and mapped not in modes:
                modes.append(mapped)
        return modes
    val = _read_prop(storage, _WIA_IPA_DATATYPE)
    if val is not None:
        mapped = _WIA_DATATYPE_TO_COLOR.get(int(val))
        return [mapped] if mapped else []
    return []


def _enum_scan_items(root_item):
    """Map scan sources to their dedicated WIA child items.

    Returns ``(child_map, default_child)`` where *child_map* maps
    :class:`ScanSource` to the child item whose WIA category matches that
    source, and *default_child* is the first child item (a fallback for
    scanners that expose a single generic item).  Scanning a source through
    its own child item is what makes the driver report
    ``WIA_ERROR_PAPER_EMPTY`` for an empty feeder instead of scanning blanks.
    """
    child_map: dict[ScanSource, object] = {}
    default_child = None
    try:
        enum_items = root_item.EnumChildItems(None)
    except Exception:
        return child_map, default_child
    while True:
        try:
            child, fetched = enum_items.Next(1)
        except Exception:
            break
        if not fetched:
            break
        if default_child is None:
            default_child = child
        try:
            category = child.GetItemCategory()
        except Exception:
            continue
        if category == _WIA_CATEGORY_FEEDER:
            child_map[ScanSource.FEEDER] = child
        elif category == _WIA_CATEGORY_FLATBED:
            child_map[ScanSource.FLATBED] = child
    return child_map, default_child


def _read_wia_sources(storage) -> list[ScanSource]:
    """Determine available scan sources from device capabilities."""
    caps = _read_prop(storage, _WIA_DPS_DOCUMENT_HANDLING_CAPABILITIES, 0)
    sources: list[ScanSource] = []
    if caps & _FLAT:
        sources.append(ScanSource.FLATBED)
    if caps & _FEED:
        sources.append(ScanSource.FEEDER)
    if not sources:
        sources.append(ScanSource.FLATBED)
    return sources


def _read_wia_max_scan_area(root_storage, item_storage=None) -> ScanArea:
    """Read max scan area (thousandths of inch -> 1/10mm).

    Tries four sources in order:
    1. Item-level WIA_IPS_MAX_HORIZONTAL/VERTICAL_SIZE (WIA 2.0)
    2. Device-level WIA_DPS_MAX_HORIZONTAL/VERTICAL_SIZE (WIA 1.0)
    3. Derived from XEXTENT/YEXTENT range max + current resolution
    4. Fallback: bounding box of US Letter and A4
    """
    # 1. Item-level max size properties (WIA 2.0)
    if item_storage is not None:
        max_h = _read_prop(item_storage, _WIA_IPS_MAX_HORIZONTAL_SIZE)
        max_v = _read_prop(item_storage, _WIA_IPS_MAX_VERTICAL_SIZE)
        if max_h is not None and max_v is not None:
            width = math.ceil(int(max_h) * _MM10_PER_THOUSANDTH_INCH)
            height = math.ceil(int(max_v) * _MM10_PER_THOUSANDTH_INCH)
            return ScanArea(x=0, y=0, width=width, height=height)

    # 2. Device-level max size properties (WIA 1.0)
    if root_storage is not None:
        max_h = _read_prop(root_storage, _WIA_DPS_MAX_HORIZONTAL_SIZE)
        max_v = _read_prop(root_storage, _WIA_DPS_MAX_VERTICAL_SIZE)
        if max_h is not None and max_v is not None:
            width = math.ceil(int(max_h) * _MM10_PER_THOUSANDTH_INCH)
            height = math.ceil(int(max_v) * _MM10_PER_THOUSANDTH_INCH)
            return ScanArea(x=0, y=0, width=width, height=height)

    # 3. Derive from XEXTENT/YEXTENT range max + resolution
    if item_storage is not None:
        try:
            xres = _read_prop(item_storage, _WIA_IPS_XRES)
            yres = _read_prop(item_storage, _WIA_IPS_YRES)
            if xres is not None and yres is not None:
                xres, yres = int(xres), int(yres)
                if xres > 0 and yres > 0:
                    x_flags, x_vals = _read_prop_attributes(
                        item_storage, _WIA_IPS_XEXTENT
                    )
                    y_flags, y_vals = _read_prop_attributes(
                        item_storage, _WIA_IPS_YEXTENT
                    )
                    x_max = None
                    y_max = None
                    if x_flags & _WIA_PROP_RANGE and len(x_vals) >= 2:
                        x_max = x_vals[1]  # [min, max, step]
                    elif x_flags & _WIA_PROP_LIST and len(x_vals) > 2:
                        x_max = max(x_vals[2:])
                    if y_flags & _WIA_PROP_RANGE and len(y_vals) >= 2:
                        y_max = y_vals[1]
                    elif y_flags & _WIA_PROP_LIST and len(y_vals) > 2:
                        y_max = max(y_vals[2:])
                    if x_max is not None and y_max is not None:
                        # Convert pixels to 1/10mm: pixels / dpi * 25.4 * 10
                        width = math.ceil(x_max / xres * 254)
                        height = math.ceil(y_max / yres * 254)
                        return ScanArea(x=0, y=0, width=width, height=height)
        except Exception:
            pass

    # 4. Fallback: bounding box of US Letter and A4
    return _FALLBACK_MAX_SCAN_AREA


def _read_wia_defaults(storage, sources: list[ScanSource]) -> ScannerDefaults | None:
    """Read default settings from WIA item properties."""
    try:
        dpi = int(_read_prop(storage, _WIA_IPS_XRES, 300))
        dt = _read_prop(storage, _WIA_IPA_DATATYPE, _WIA_DATA_COLOR)
        color_mode = _WIA_DATATYPE_TO_COLOR.get(int(dt), ColorMode.COLOR)
        source = sources[0] if sources else None
        return ScannerDefaults(dpi=dpi, color_mode=color_mode, source=source)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Transfer callback
# ---------------------------------------------------------------------------


_ADDREF_TYPE = ctypes.CFUNCTYPE(c_ulong, c_void_p)


def _com_addref(ptr: int) -> None:
    """Call IUnknown::AddRef on a raw COM pointer."""
    vtbl = ctypes.cast(ptr, POINTER(c_void_p))[0]
    fn = _ADDREF_TYPE(ctypes.cast(vtbl, POINTER(c_void_p))[1])
    fn(ptr)


def _com_release(ptr: int) -> None:
    """Call IUnknown::Release on a raw COM pointer."""
    vtbl = ctypes.cast(ptr, POINTER(c_void_p))[0]
    fn = _ADDREF_TYPE(ctypes.cast(vtbl, POINTER(c_void_p))[2])
    fn(ptr)


def _read_stream_data(stream_ptr: int) -> bytes:
    """Read all data from a memory-backed IStream and release it."""
    hglobal = c_void_p()
    _ole32.GetHGlobalFromStream(c_void_p(stream_ptr), byref(hglobal))
    size = _kernel32.GlobalSize(hglobal)
    if size == 0:
        _com_release(stream_ptr)
        return b""
    ptr = _kernel32.GlobalLock(hglobal)
    try:
        return ctypes.string_at(ptr, size)
    finally:
        _kernel32.GlobalUnlock(hglobal)
        _com_release(stream_ptr)


class _TransferCallback(COMObject):
    """IWiaTransferCallback implementation for streamed page transfers."""

    _com_interfaces_ = [IWiaTransferCallback]

    def __init__(self, progress_fn, abort_event=None):
        super().__init__()
        self.pages: list[ScannedPage] = []
        self._progress = progress_fn
        self._abort_event = abort_event
        self._current_stream: int | None = None
        self._aborted = False
        # First exception raised by our own callback code.  comtypes would
        # log it and hand WIA a bare E_FAIL, which then surfaces from
        # Download() indistinguishable from a driver failure.
        self.error: BaseException | None = None

    def IWiaTransferCallback_TransferCallback(self, this, lFlags, pWiaTransferParams):
        try:
            return self._on_transfer(pWiaTransferParams[0])
        except Exception as exc:
            if self.error is None:
                self.error = exc
            return _E_FAIL

    def _on_transfer(self, params) -> int:
        msg = params.lMessage

        if msg == _WIA_TRANSFER_MSG_STATUS:
            if self._abort_event is not None and self._abort_event.is_set():
                self._aborted = True
                return _WIA_ERROR_PAPER_EMPTY
            try:
                check_progress(self._progress, params.lPercentComplete)
            except ScanAborted:
                self._aborted = True
                return _WIA_ERROR_PAPER_EMPTY  # signal abort to WIA
        elif msg == _WIA_TRANSFER_MSG_END_OF_STREAM:
            if self._current_stream is not None:
                bmp_data = _read_stream_data(self._current_stream)
                if bmp_data:
                    raw, w, h, ct, bd = _bmp_to_raw(bmp_data)
                    mode = _BMP_COLOR_MODE.get((ct, bd), ColorMode.COLOR)
                    self.pages.append(
                        ScannedPage(
                            data=raw,
                            width=w,
                            height=h,
                            color_mode=mode,
                        )
                    )
                self._current_stream = None
        elif msg == _WIA_TRANSFER_MSG_DEVICE_STATUS:
            hr = params.hrErrorStatus
            if hr == _WIA_ERROR_PAPER_EMPTY:
                pass  # feeder empty — handled after Download returns
        return _S_OK

    def IWiaTransferCallback_GetNextStream(
        self, this, lFlags, bstrItemName, bstrFullItemName, ppDestination
    ):
        try:
            return self._next_stream(ppDestination)
        except Exception as exc:
            if self.error is None:
                self.error = exc
            return _E_FAIL

    def _next_stream(self, ppDestination) -> int:
        stream = c_void_p()
        hr = _ole32.CreateStreamOnHGlobal(None, True, byref(stream))
        if hr != _S_OK:
            return hr
        self._current_stream = stream.value
        # AddRef so the stream survives WIA's Release; our _read_stream_data
        # will call Release when it's done reading.
        _com_addref(stream.value)
        ctypes.cast(ppDestination, POINTER(c_void_p))[0] = stream.value
        return _S_OK


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------


class WiaBackend:
    backend_name = "wia"
    """Windows scanning backend using WIA 2.0 low-level COM interfaces.

    Thread-safe: all operations execute on a dedicated STA worker thread
    with a Win32 message pump for COM apartment marshaling.
    """

    def __init__(self) -> None:
        self._handles: dict[str, tuple] = {}  # name -> (root_item, child_item)
        self._queue: queue.Queue = queue.Queue()
        self._ready = threading.Event()
        self._work_event = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait()

    def _run(self) -> None:
        comtypes.CoInitialize()  # STA for apartment-threaded COM objects
        try:
            kernel32 = ctypes.windll.kernel32
            user32 = ctypes.windll.user32
        except (ImportError, AttributeError):
            self._ready.set()
            self._run_simple()
            return

        kernel32.CreateEventW.restype = c_void_p
        work_event = kernel32.CreateEventW(None, False, False, None)
        self._work_event = work_event
        self._ready.set()

        handles = (wt.HANDLE * 1)(work_event)
        msg = wt.MSG()

        while True:
            user32.MsgWaitForMultipleObjects(1, handles, False, 0xFFFFFFFF, 0x04FF)
            while user32.PeekMessageW(byref(msg), None, 0, 0, 0x0001):
                user32.TranslateMessage(byref(msg))
                user32.DispatchMessageW(byref(msg))
            while True:
                try:
                    func, args, event, box = self._queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    box["value"] = func(*args)
                except BaseException as exc:
                    box["error"] = exc
                event.set()

    def _run_simple(self) -> None:
        """Simple event loop without Win32 message pump (test fallback)."""
        while True:
            func, args, event, box = self._queue.get()
            try:
                box["value"] = func(*args)
            except BaseException as exc:
                box["error"] = exc
            event.set()

    def _signal_work(self) -> None:
        evt = self._work_event
        if evt is not None:
            ctypes.windll.kernel32.SetEvent(evt)

    def _dispatch(self, func, *args):
        event = threading.Event()
        box: dict = {}
        self._queue.put((func, args, event, box))
        self._signal_work()
        event.wait()
        if "error" in box:
            raise box["error"]
        return box.get("value")

    # --- Public ScanBackend protocol ---

    def list_scanners(
        self,
        timeout: float = DISCOVERY_TIMEOUT,
        cancel: threading.Event | None = None,
    ) -> list[Scanner]:
        event = threading.Event()
        box: dict = {}
        self._queue.put((self._list_scanners_impl, (), event, box))
        self._signal_work()
        if not wait_or_cancel(event, timeout, cancel):
            return []
        if "error" in box:
            raise box["error"]
        scanners = box.get("value", [])

        for s in scanners:
            s._backend_impl = self
        return scanners

    def open_scanner(self, scanner: Scanner) -> None:
        return self._dispatch(self._open_scanner_impl, scanner)

    def close_scanner(self, scanner: Scanner) -> None:
        return self._dispatch(self._close_scanner_impl, scanner)

    def abort_scan(self, scanner: Scanner) -> None:
        # Set the abort event; the transfer callback checks it and
        # signals WIA to stop the transfer on the next progress tick.
        scanner._abort_event.set()

    def scan_pages(
        self, scanner: Scanner, options: ScanOptions
    ) -> Iterator[ScannedPage]:
        pages = self._dispatch(self._scan_pages_impl, scanner, options)
        yield from pages

    # --- Implementation (runs on worker thread) ---

    def _create_device_manager(self) -> IWiaDevMgr2:
        return comtypes.CoCreateInstance(
            _CLSID_WiaDevMgr2,
            interface=IWiaDevMgr2,
            clsctx=comtypes.CLSCTX_LOCAL_SERVER,
        )

    def _list_scanners_impl(self) -> list[Scanner]:
        dm = self._create_device_manager()
        enum = dm.EnumDeviceInfo(_WIA_DEVINFO_ENUM_LOCAL)

        scanners: list[Scanner] = []
        count = enum.GetCount()

        for _ in range(count):
            try:
                storage, fetched = enum.Next(1)
            except Exception:
                break
            if not fetched:
                break

            dev_type = _read_prop(storage, _WIA_DIP_DEV_TYPE, 0)
            # WIA device type is encoded: low word is STI type
            if (int(dev_type) & 0xFFFF) != _StiDeviceTypeScanner:
                continue

            dev_id = _read_prop(storage, _WIA_DIP_DEV_ID, "")
            name = _read_prop(storage, _WIA_DIP_DEV_NAME, "Unknown Scanner")

            # Network (WSD) scanners carry a urn:uuid in their port name /
            # PnP id that matches the eSCL mDNS UUID — expose it so the
            # composite backend can dedup against the eSCL entry.
            port_name = _read_prop(storage, _WIA_DIP_PORT_NAME, "")
            pnp_id = str(_read_prop(storage, _WIA_DIP_PNP_ID, ""))
            uuid = _extract_wsd_uuid(port_name, pnp_id)

            # WIA reports only the driver vendor; read the real manufacturer
            # and model from the PnP store via the device's interface path.
            vendor, model = _read_pnp_vendor_model(pnp_id)

            scanner = Scanner(
                name=str(name),
                vendor=vendor,
                model=model,
                backend=self.backend_name,
                scanner_id=str(dev_id),
                uuid=uuid,
                # WIA scan dialogs show the WIA device name; vendor/model
                # come from the PnP store and would not match.
                display_name=str(name),
            )
            scanners.append(scanner)
        return scanners

    def _open_scanner_impl(self, scanner: Scanner) -> None:
        try:
            dm = self._create_device_manager()
            root_item = dm.CreateDevice(0, scanner.id)
        except Exception as exc:
            hr = getattr(exc, "hresult", None)
            detail = f"CreateDevice({scanner.id!r}) failed: {exc!r}"
            if hr in _WIA_BUSY_ERRORS:
                raise scan_failure(
                    _log,
                    ScannerBusyError._DEFAULT,
                    detail=detail,
                    cls=ScannerBusyError,
                ) from exc
            if hr in _WIA_UNAVAILABLE_ERRORS:
                raise scan_failure(
                    _log,
                    ScannerUnavailableError._DEFAULT,
                    detail=detail,
                    cls=ScannerUnavailableError,
                ) from exc
            raise scan_failure(
                _log,
                "Could not open the scanner",
                code=_hr_code(exc) or type(exc).__name__,
                detail=detail,
                exc_info=exc,
            ) from exc

        # Read device-level properties from root item
        try:
            root_storage = root_item.QueryInterface(IWiaPropertyStorage)
        except Exception:
            root_storage = None

        source_types: list[ScanSource] = []
        if root_storage is not None:
            source_types = _read_wia_sources(root_storage)
        if not source_types:
            source_types = [ScanSource.FLATBED]

        # Map each source to its dedicated child item (Flatbed/Feeder),
        # falling back to the first item for single-item scanners.
        child_map, default_child = _enum_scan_items(root_item)

        source_infos: list[SourceInfo] = []
        if default_child is not None:
            try:
                # Read each source's resolutions/color modes from its own
                # child item (the feeder may differ from the flatbed).
                for source in source_types:
                    src_item = child_map.get(source, default_child)
                    item_storage = src_item.QueryInterface(IWiaPropertyStorage)
                    source_infos.append(
                        SourceInfo(
                            type=source,
                            resolutions=_read_wia_resolutions(item_storage),
                            color_modes=_read_wia_color_modes(item_storage),
                            max_scan_area=_read_wia_max_scan_area(
                                root_storage, item_storage
                            ),
                        )
                    )

                default_storage = default_child.QueryInterface(IWiaPropertyStorage)
                scanner._defaults = _read_wia_defaults(default_storage, source_types)
            except Exception:
                scanner._defaults = None
        else:
            # No child item — build SourceInfo with device-level area only
            device_area = _read_wia_max_scan_area(root_storage)
            for source in source_types:
                source_infos.append(
                    SourceInfo(
                        type=source,
                        resolutions=[],
                        color_modes=[],
                        max_scan_area=device_area,
                    )
                )
            scanner._defaults = None

        scanner._sources = source_infos
        self._handles[scanner.id] = (root_item, child_map, default_child)

    def _close_scanner_impl(self, scanner: Scanner) -> None:
        self._handles.pop(scanner.id, None)

    def _scan_pages_impl(
        self, scanner: Scanner, options: ScanOptions
    ) -> list[ScannedPage]:
        items = self._handles.get(scanner.id)
        if items is None:
            raise ScanError(MSG_NOT_OPEN)

        root_item, child_map, default_child = items
        source = options.source or ScanSource.FLATBED
        # Scan from the source's own child item — using the flatbed item for
        # a feeder scan makes some drivers scan blanks from an empty feeder.
        child_item = child_map.get(source, default_child)
        if child_item is None:
            raise scan_failure(
                _log,
                "The scanner does not offer any scan source",
                detail=f"device {scanner.id!r} exposes no WIA child items",
            )

        # Which step is running, so a generic HRESULT (e.g. E_FAIL) in the
        # error message says whether the driver rejected a setting or the
        # transfer itself failed.  *stage* is the short user-facing phrase;
        # *stage_detail* records the exact values sent, for the log.
        stage = "preparing the scanner"
        stage_detail = f"source={source.value}"
        try:
            # Get property storage for the child item
            item_storage = child_item.QueryInterface(IWiaPropertyStorage)

            # Set source on root item
            if options.source is not None:
                try:
                    root_storage = root_item.QueryInterface(IWiaPropertyStorage)
                    if options.source == ScanSource.FEEDER:
                        _write_prop(
                            root_storage, _WIA_DPS_DOCUMENT_HANDLING_SELECT, _FEEDER
                        )
                    elif options.source == ScanSource.FLATBED:
                        _write_prop(
                            root_storage, _WIA_DPS_DOCUMENT_HANDLING_SELECT, _FLATBED
                        )
                except Exception:
                    pass

            # Set resolution
            stage = "setting the resolution"
            stage_detail = f"XRES/YRES={options.dpi}"
            _write_prop(item_storage, _WIA_IPS_XRES, options.dpi)
            _write_prop(item_storage, _WIA_IPS_YRES, options.dpi)

            # Set color mode
            wia_dt = _COLOR_TO_WIA_DATATYPE.get(options.color_mode)
            if wia_dt is not None:
                stage = "setting the color mode"
                stage_detail = f"DATATYPE={wia_dt} ({options.color_mode.value})"
                _write_prop(item_storage, _WIA_IPA_DATATYPE, wia_dt)

            # Set scan area (convert 1/10mm to pixels)
            if options.scan_area is not None:
                sa = options.scan_area
                px_per_mm10 = options.dpi / (MM_PER_INCH * 10)
                x_px = int(sa.x * px_per_mm10)
                y_px = int(sa.y * px_per_mm10)
                width_px = int(sa.width * px_per_mm10)
                height_px = int(sa.height * px_per_mm10)
                stage = "setting the scan area"
                stage_detail = (
                    f"XPOS={x_px} YPOS={y_px} XEXTENT={width_px} "
                    f"YEXTENT={height_px} at {options.dpi} dpi "
                    f"(requested {sa})"
                )
                _write_prop(item_storage, _WIA_IPS_XPOS, x_px)
                _write_prop(item_storage, _WIA_IPS_YPOS, y_px)
                _write_prop(item_storage, _WIA_IPS_XEXTENT, width_px)
                _write_prop(item_storage, _WIA_IPS_YEXTENT, height_px)

            # Set format to BMP
            stage = "setting the image format"
            stage_detail = "FORMAT=WiaImgFmt_BMP"
            _write_prop_guid(item_storage, _WIA_IPA_FORMAT, _WIA_FORMAT_BMP)

            is_feeder = options.source == ScanSource.FEEDER

            # For feeder: scan all pages
            if is_feeder:
                stage = "setting the page count"
                stage_detail = "PAGES=0 (all)"
                _write_prop(item_storage, _WIA_IPS_PAGES, 0)

            stage = "transferring the image"
            stage_detail = f"IWiaTransfer::Download, source={source.value}"
            check_progress(options.progress, 0)

            # Get IWiaTransfer and run download
            transfer = child_item.QueryInterface(IWiaTransfer)
            all_pages: list[ScannedPage] = []

            while True:
                callback = _TransferCallback(options.progress, scanner._abort_event)
                end_of_feeder = False
                try:
                    transfer.Download(0, callback)
                except Exception as exc:
                    if callback.error is not None:
                        raise _callback_failure(scanner, callback.error) from exc
                    # Classify by HRESULT, never by message text.
                    hr = getattr(exc, "hresult", None)
                    detail = f"Download failed on {scanner.id!r}: {exc!r}"
                    if callback._aborted or hr in _WIA_CANCEL_ERRORS:
                        raise scan_failure(
                            _log,
                            ScanAborted._DEFAULT,
                            detail=detail,
                            cls=ScanAborted,
                        ) from exc
                    if hr in _WIA_BUSY_ERRORS:
                        raise scan_failure(
                            _log,
                            ScannerBusyError._DEFAULT,
                            detail=detail,
                            cls=ScannerBusyError,
                        ) from exc
                    if hr in _WIA_UNAVAILABLE_ERRORS:
                        raise scan_failure(
                            _log,
                            ScannerUnavailableError._DEFAULT,
                            detail=detail,
                            cls=ScannerUnavailableError,
                        ) from exc
                    if hr == _WIA_ERROR_PAPER_EMPTY:
                        # Feeder ran dry: empty from the start if nothing was
                        # scanned, otherwise the normal end of a feeder run.
                        if is_feeder and not all_pages and not callback.pages:
                            raise scan_failure(
                                _log,
                                FeederEmptyError._DEFAULT,
                                detail=detail,
                                cls=FeederEmptyError,
                            ) from exc
                        end_of_feeder = True
                    elif hr in _WIA_USER_MESSAGES:
                        raise scan_failure(
                            _log, _WIA_USER_MESSAGES[hr], detail=detail
                        ) from exc
                    elif not all_pages and not callback.pages:
                        # Unrecognised failure with nothing scanned — a real error.
                        raise scan_failure(
                            _log,
                            f"Scan failed while {stage}",
                            code=_hr_code(exc) or type(exc).__name__,
                            detail=f"{stage_detail}; {detail}",
                            exc_info=exc,
                        ) from exc
                    else:
                        # Unrecognised error after pages on a feeder — stop the
                        # run rather than risk looping on a repeating failure.
                        _log.warning(
                            "Feeder run stopped after %d page(s) by %r",
                            len(all_pages) + len(callback.pages),
                            exc,
                        )
                        end_of_feeder = True

                if callback.error is not None:
                    # The driver ignored our failure HRESULT and carried on.
                    raise _callback_failure(scanner, callback.error)
                all_pages.extend(callback.pages)

                if not is_feeder or end_of_feeder:
                    break
                if not callback.pages:
                    # Feeder Download returned successfully but produced no
                    # page and didn't raise WIA_ERROR_PAPER_EMPTY — some
                    # scanners (e.g. Epson WSD) signal an empty feeder this
                    # way.  Stop instead of calling Download again, which
                    # would re-run the scanner on an empty feeder forever.
                    break

            if not all_pages:
                if is_feeder:
                    raise scan_failure(
                        _log,
                        FeederEmptyError._DEFAULT,
                        detail="feeder Download returned no page",
                        cls=FeederEmptyError,
                    )
                raise scan_failure(
                    _log, MSG_NO_IMAGE, detail="flatbed Download returned no page"
                )

            check_progress(options.progress, 100)
            return all_pages

        except (ScanAborted, ScanError, FeederEmptyError):
            raise
        except Exception as exc:
            raise scan_failure(
                _log,
                f"Scan failed while {stage}",
                code=_hr_code(exc) or type(exc).__name__,
                detail=f"{stage_detail} on {scanner.id!r}: {exc!r}",
                exc_info=exc,
            ) from exc
