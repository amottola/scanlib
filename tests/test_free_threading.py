"""Free-threaded Python (PEP 703) support.

On a free-threaded build, importing an extension module that does not
declare ``Py_mod_gil = Py_MOD_GIL_NOT_USED`` silently re-enables the GIL for
the whole process (with only a RuntimeWarning).  scanlib ships free-threaded
wheels, so this guards against scanlib's own extension — or any dependency it
imports, such as pyobjc on macOS or comtypes on Windows — doing that.
"""

import subprocess
import sys
import sysconfig
import textwrap

import pytest

pytestmark = pytest.mark.skipif(
    not sysconfig.get_config_var("Py_GIL_DISABLED"),
    reason="requires a free-threaded (GIL-disabled) Python build",
)

# Everything a real application loads: the package, the C extension, the
# JPEG codec, and the backends for this platform (plus eSCL everywhere).
_PLATFORM_BACKEND = {
    "darwin": "scanlib.backends._macos",
    "win32": "scanlib.backends._wia",
}.get(sys.platform, "scanlib.backends._sane")

_IMPORTS = [
    "scanlib",
    "_scanlib_accel",
    "scanlib._jpeg",
    "scanlib.backends._escl",
    _PLATFORM_BACKEND,
]


def test_importing_scanlib_keeps_the_gil_disabled():
    # Run in a fresh interpreter: pytest and its plugins may already have
    # re-enabled the GIL in this process, which would mask a regression.
    code = textwrap.dedent(f"""
        import importlib, sys
        assert not sys._is_gil_enabled(), "GIL enabled before importing scanlib"
        for name in {_IMPORTS!r}:
            importlib.import_module(name)
            if sys._is_gil_enabled():
                sys.exit(f"importing {{name}} re-enabled the GIL")
        """)
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_accelerator_is_correct_under_concurrency():
    # The C functions release the GIL; on a free-threaded build they truly run
    # in parallel.  Every thread must get the same result as a serial call.
    import os
    import threading

    import _scanlib_accel as accel

    width, height = 640, 480
    rgb = os.urandom(width * height * 3)

    def run():
        gray = accel.rgb_to_gray(rgb, width, height)
        return (
            gray,
            accel.gray_to_bw(gray, width, height),
            accel.rgb_to_bgr(rgb, width, height),
            accel.rotate_pixels(rgb, width, height, 3, 90),
        )

    expected = run()
    mismatches = []

    def worker():
        for _ in range(20):
            if run() != expected:
                mismatches.append(1)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not mismatches
