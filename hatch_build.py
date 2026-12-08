"""
hatchling build hooks for ffbridge: the native ffmpeg shim (Windows).

On Windows x64, when a wheel is built (regular or editable, `pip install -e .`),
native/ffbridge_shim.c is compiled (MSVC, native/build.cmd) and put into the
wheel as the scripts ffmpeg.exe and ffb.exe - pip copies them into the Scripts
folder as is. Then calling ffmpeg does not start python at all.

If the native shim cannot be built (not Windows, no MSVC, the
FFBRIDGE_NO_NATIVE=1 variable), the ffmpeg/ffb commands are installed as regular
pip launchers of python (ffbridge._cli:ffmpeg_main / ffb_main).

The "native or python" decision is made in one place (native_exe) and is the
same for the metadata (which entry points to declare) and for the wheel
(which files to add), so that pip never gets two commands with the same name.

ver. 26.12.8.1
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface
from hatchling.metadata.plugin.interface import MetadataHookInterface

ROOT = Path(__file__).resolve().parent
NATIVE = ROOT / "native"
SOURCE = NATIVE / "ffbridge_shim.c"
BUILD_SCRIPT = NATIVE / "build.cmd"
OUT_DIR = NATIVE / "build"
EXE = OUT_DIR / "ffmpeg.exe"
EXE_FFB = OUT_DIR / "ffb.exe"

PY_SCRIPTS = {
    "ffbridge": "ffbridge._cli:manage_main",
}
PY_SHIMS = {
    "ffmpeg": "ffbridge._cli:ffmpeg_main",
    "ffb": "ffbridge._cli:ffb_main",
}

_cached: "Path | None | bool" = False  # False - not decided yet


def _log(text: str) -> None:
    sys.stderr.write(f"[ffbridge build] {text}\n")


def _native_supported() -> bool:
    if os.environ.get("FFBRIDGE_NO_NATIVE"):
        _log("FFBRIDGE_NO_NATIVE is set - ffmpeg/ffb will be python launchers")
        return False
    if os.name != "nt":
        return False
    if platform.machine().lower() not in ("amd64", "x86_64"):
        _log(f"platform {platform.machine()} - the native shim is built for x64 only")
        return False
    return SOURCE.is_file() and BUILD_SCRIPT.is_file()


def _up_to_date() -> bool:
    if not EXE.is_file():
        return False
    built = EXE.stat().st_mtime
    return all(built >= p.stat().st_mtime for p in (SOURCE, BUILD_SCRIPT))


def _compile() -> bool:
    _log(f"compiling {SOURCE.name} (MSVC)...")
    try:
        result = subprocess.run(
            ["cmd", "/c", str(BUILD_SCRIPT)],
            cwd=str(NATIVE), capture_output=True, text=True, errors="replace",
        )
    except OSError as e:
        _log(f"could not start the build: {e}")
        return False
    if result.returncode != 0 or not EXE.is_file():
        _log("build failed:\n" + (result.stdout + result.stderr).strip())
        return False
    return True


def native_exe() -> "Path | None":
    """Path to the built (up to date) shim, or None - then python launchers."""
    global _cached
    if _cached is not False:
        return _cached  # type: ignore[return-value]

    exe = None
    if _native_supported():
        if _up_to_date() or _compile():
            shutil.copyfile(EXE, EXE_FFB)
            exe = EXE
        elif EXE.is_file():
            _log("WARNING: the source is newer than the built shim and rebuilding failed - "
                 "using the previous build native/build/ffmpeg.exe")
            shutil.copyfile(EXE, EXE_FFB)
            exe = EXE
        else:
            _log("MSVC not found - ffmpeg/ffb will be python launchers")
    _cached = exe
    return exe


class CustomMetadataHook(MetadataHookInterface):
    """[project.scripts] computed dynamically: ffmpeg/ffb only without the native shim."""

    def update(self, metadata: dict) -> None:
        scripts = dict(PY_SCRIPTS)
        if native_exe() is None:
            scripts.update(PY_SHIMS)
        metadata["scripts"] = scripts


class CustomBuildHook(BuildHookInterface):
    """Puts the native ffmpeg.exe / ffb.exe into the wheel (scripts section)."""

    def initialize(self, version: str, build_data: dict) -> None:
        if self.target_name != "wheel":
            return
        exe = native_exe()
        if exe is None:
            return
        build_data["shared_scripts"][str(EXE)] = "ffmpeg.exe"
        build_data["shared_scripts"][str(EXE_FFB)] = "ffb.exe"
        if version == "standard":
            # Windows x64 binary - the wheel is not universal
            build_data["pure_python"] = False
            build_data["tag"] = "py3-none-win_amd64"
        _log(f"native shim: {exe} -> Scripts\\ffmpeg.exe, Scripts\\ffb.exe")
