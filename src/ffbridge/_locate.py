"""
Where ffmpeg is and ffbridge's own paths.

ffbridge is a bridge to the ffmpeg already present on the system. Its path is
searched ONCE (first call) and saved in config.json:
  1. ffmpeg from PATH, skipping ffbridge's own wrapper commands;
  2. if it is not in PATH - a private copy in <app_dir>/bin
     (downloaded automatically, see _core.require_ffmpeg).
After that every call takes the path from the config - PATH is not scanned.
If the saved file is gone (ffmpeg removed/reinstalled), the search repeats.
One-off override: the FFBRIDGE_FFMPEG environment variable.

ver. 26.12.8.1
"""

from __future__ import annotations

import json
import os
import sys
import sysconfig
from pathlib import Path
from typing import Iterator, List, Optional

EXE = ".exe" if os.name == "nt" else ""

# Set in the environment of the child ffmpeg. If the ffbridge wrapper is started
# with this variable, we have called ourselves by mistake (recursion guard).
ACTIVE_ENV = "FFBRIDGE_ACTIVE"
FFMPEG_ENV = "FFBRIDGE_FFMPEG"

SHIM_NAMES = ("ffb", "ffmpeg", "ffbridge")


def app_dir() -> Path:
    """ffbridge data folder (private ffmpeg copy, settings)."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "ffbridge"


def bin_dir() -> Path:
    return app_dir() / "bin"


# ---------------------------------------------------------------- config ---

def config_path() -> Path:
    return app_dir() / "config.json"


def load_config() -> dict:
    try:
        return json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


# -------------------------------------------------------- user settings ---
# Both keys are also read by the native shim (native/ffbridge_shim.c): keep
# "default_flags" a JSON string and "mode" a JSON number.

FLAGS_KEY = "default_flags"
MODE_KEY = "mode"

# Flags put before the user's arguments, unless the command sets up ffmpeg's
# output itself (see uses_default_flags).
DEFAULT_FLAGS = "-stats -loglevel error"

MODE_ALL = 0       # ffb and ffmpeg both go through ffbridge (default)
MODE_FFB_ONLY = 1  # only ffb; the ffmpeg command is a plain passthrough
MODES = {
    MODE_ALL: "ffb and ffmpeg go through ffbridge",
    MODE_FFB_ONLY: "only ffb goes through ffbridge, ffmpeg runs the real ffmpeg as is",
}


def flags_to_str(args: List[str]) -> str:
    """Argument list -> one string in the platform's command-line syntax."""
    if os.name == "nt":
        import subprocess
        return subprocess.list2cmdline(args)
    import shlex
    return shlex.join(args)


def flags_from_str(text: str) -> List[str]:
    if not text.strip():
        return []
    if os.name == "nt":
        from ._core import _split_command
        return _split_command(text)
    import shlex
    return shlex.split(text)


def default_flags(cfg: Optional[dict] = None) -> str:
    cfg = load_config() if cfg is None else cfg
    value = cfg.get(FLAGS_KEY)
    return value if isinstance(value, str) else DEFAULT_FLAGS


# ffmpeg options that control what ffmpeg prints. A command with any of them
# sets up its own output (e.g. -hide_banner for cropdetect, which needs info
# level): the default flags are not added and the command runs as given.
# Keep in sync with OWN_OUTPUT_OPTIONS in native/ffbridge_shim.c.
OWN_OUTPUT_OPTIONS = frozenset({
    "-hide_banner", "-loglevel", "-v", "-stats", "-nostats", "-stats_period",
    "-progress", "-report",
})


def uses_default_flags(args: List[str]) -> bool:
    """True when the default flags go before these arguments: there are
    arguments and none of them is in OWN_OUTPUT_OPTIONS."""
    return bool(args) and not any(a in OWN_OUTPUT_OPTIONS for a in args)


def default_flag_args() -> List[str]:
    try:
        return flags_from_str(default_flags())
    except ValueError:  # broken quoting in a hand-edited config
        return []


def mode(cfg: Optional[dict] = None) -> int:
    cfg = load_config() if cfg is None else cfg
    value = cfg.get(MODE_KEY)
    return value if value in MODES and not isinstance(value, bool) else MODE_ALL


def set_setting(key: str, value) -> None:
    cfg = load_config()
    cfg[key] = value
    save_config(cfg)


def ensure_settings() -> None:
    """First initialization: write the default settings so that they are visible in the config."""
    cfg = load_config()
    changed = False
    if not isinstance(cfg.get(FLAGS_KEY), str):
        cfg[FLAGS_KEY] = DEFAULT_FLAGS
        changed = True
    if cfg.get(MODE_KEY) not in MODES or isinstance(cfg.get(MODE_KEY), bool):
        cfg[MODE_KEY] = MODE_ALL
        changed = True
    if changed:
        save_config(cfg)


# --------------------------------------------------------- own wrapper commands ---

def scripts_dirs() -> List[Path]:
    """Folders where pip puts console commands (regular and --user scheme)."""
    dirs: List[Path] = []
    schemes = [None, f"{os.name}_user"]
    if sys.platform == "darwin":
        schemes.append("osx_framework_user")
    for scheme in schemes:
        try:
            d = sysconfig.get_path("scripts", scheme) if scheme else sysconfig.get_path("scripts")
        except KeyError:
            continue
        if d and Path(d) not in dirs:
            dirs.append(Path(d))
    return dirs


def shim_path(name: str = "ffb") -> Optional[Path]:
    """Path to an installed ffbridge console command (ffb / ffmpeg)."""
    for d in scripts_dirs():
        p = d / f"{name}{EXE}"
        if p.is_file():
            return p
    return None


def _norm(p: os.PathLike | str) -> str:
    return os.path.normcase(os.path.realpath(str(p)))


def _is_ffbridge_launcher(path: Path) -> bool:
    """
    True if the file is an ffbridge console command rather than the real ffmpeg.
    Wrappers are small (pip launcher ~100 KB - script text with 'ffbridge'
    at the end; native shim ~200 KB - the 'ffbridge-native-shim' marker),
    while the real ffmpeg weighs tens of megabytes.
    """
    try:
        if path.stat().st_size > 5_000_000:
            return False
        with open(path, "rb") as f:
            data = f.read()
        return b"ffbridge" in data
    except OSError:
        return False


# ------------------------------------------------------------- ffmpeg lookup ---

CONFIG_KEY = "ffmpeg_path"


def _iter_path_candidates(name: str) -> Iterator[Path]:
    own = {_norm(d) for d in scripts_dirs()}
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        entry = entry.strip().strip('"')
        if not entry or _norm(entry) in own:
            continue
        p = Path(entry) / f"{name}{EXE}"
        if p.is_file() and not _is_ffbridge_launcher(p):
            yield p


def private_tool(name: str) -> Optional[Path]:
    p = bin_dir() / f"{name}{EXE}"
    return p if p.is_file() else None


def system_tool(name: str) -> Optional[Path]:
    return next(_iter_path_candidates(name), None)


def find_ffmpeg() -> Optional[Path]:
    """
    Fast path of every call: FFBRIDGE_FFMPEG, otherwise the path from the config.
    None - the path is not known yet or the saved file is gone (then
    discover_ffmpeg()).
    """
    explicit = os.environ.get(FFMPEG_ENV)
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
    saved = load_config().get(CONFIG_KEY)
    if saved:
        p = Path(saved)
        if p.is_file():
            return p
    return None


def remember_ffmpeg(exe: Optional[Path]) -> None:
    cfg = load_config()
    if exe is None:
        cfg.pop(CONFIG_KEY, None)
    else:
        cfg[CONFIG_KEY] = str(exe)
    save_config(cfg)


def discover_ffmpeg() -> Optional[Path]:
    """One-off search: system PATH, then the private copy. The result goes to the config."""
    exe = system_tool("ffmpeg") or private_tool("ffmpeg")
    if exe is not None:
        remember_ffmpeg(exe)
    return exe


def find_sibling(exe: Path, name: str) -> Optional[Path]:
    """ffprobe/ffplay from the same folder as ffmpeg."""
    p = exe.with_name(f"{name}{EXE}")
    if p.is_file():
        return p
    return private_tool(name)


# -------------------------------------------------------------------- dialogs ---

def interactive() -> bool:
    try:
        return bool(sys.stdin and sys.stdin.isatty() and sys.stderr.isatty())
    except (AttributeError, ValueError):
        return False

