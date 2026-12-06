"""
Terminal integration: make a typed `ffmpeg` command run the ffbridge wrapper
rather than some ffmpeg.exe found earlier in PATH.

Windows (shells resolve commands differently, hence three layers):
  1. User PATH: the Scripts folder of this python is put FIRST. Covers ffmpeg
     installed per user (winget, scoop, manual).
  2. If ffmpeg is in the SYSTEM PATH (choco, "for all users" installers), the
     user PATH cannot override it: Windows always puts the system PATH before
     the user one. Then additionally:
       - PowerShell: Set-Alias ffmpeg -> ffb in the PowerShell 7 and 5.1 profiles
         (an alias wins over any exe from PATH);
       - cmd: a doskey macro via AutoRun (also wins over PATH).
Done automatically once, on the first ffbridge initialization.

The alias and doskey work only while the wrapper file exists: after
`pip uninstall ffbridge` the `ffmpeg` command finds the real ffmpeg again.
The Scripts folder stays in the user PATH (other python commands live there too).

ver. 26.12.6
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional

from . import _locate

MARK_BEGIN = "# >>> ffbridge >>>"
MARK_END = "# <<< ffbridge <<<"

_ENV_KEY = "Environment"
_MACHINE_ENV_KEY = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
_CMD_KEY = r"Software\Microsoft\Command Processor"


def _norm_entry(p: str) -> str:
    p = os.path.expandvars(p.strip().strip('"')).rstrip("\\/")
    return os.path.normcase(os.path.normpath(p)) if p else ""


# --------------------------------------------------------------- PATH (registry) ---

def _read_reg(root, key: str, name: str):
    import winreg
    try:
        with winreg.OpenKey(root, key, 0, winreg.KEY_READ) as k:
            return winreg.QueryValueEx(k, name)
    except OSError:
        return None, None


def _write_reg(root, key: str, name: str, value: str, typ) -> None:
    import winreg
    with winreg.CreateKeyEx(root, key, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, name, 0, typ, value)


def _broadcast_env_change() -> None:
    """Tell Explorer that environment variables changed (for new windows)."""
    import ctypes
    from ctypes import wintypes
    result = wintypes.DWORD()
    ctypes.windll.user32.SendMessageTimeoutW(
        0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, ctypes.byref(result)
    )


def _user_path_entries() -> List[str]:
    import winreg
    value, _ = _read_reg(winreg.HKEY_CURRENT_USER, _ENV_KEY, "Path")
    return [e for e in (value or "").split(";") if e.strip()]


def machine_ffmpeg_dirs() -> List[str]:
    """System PATH folders that contain ffmpeg.exe (the user PATH cannot override them)."""
    import winreg
    value, _ = _read_reg(winreg.HKEY_LOCAL_MACHINE, _MACHINE_ENV_KEY, "Path")
    own = {_norm_entry(str(d)) for d in _locate.scripts_dirs()}
    found = []
    for entry in (value or "").split(";"):
        entry = os.path.expandvars(entry.strip().strip('"'))
        if not entry or _norm_entry(entry) in own:
            continue
        exe = Path(entry) / "ffmpeg.exe"
        if exe.is_file() and not _locate._is_ffbridge_launcher(exe):
            found.append(entry)
    return found


def terminal_ffmpeg() -> Optional[Path]:
    """
    Which ffmpeg.exe a NEW terminal window finds via PATH (system PATH,
    then user PATH - the way Windows joins them), ignoring aliases.
    """
    import winreg
    machine, _ = _read_reg(winreg.HKEY_LOCAL_MACHINE, _MACHINE_ENV_KEY, "Path")
    user, _ = _read_reg(winreg.HKEY_CURRENT_USER, _ENV_KEY, "Path")
    for entry in f"{machine or ''};{user or ''}".split(";"):
        entry = os.path.expandvars(entry.strip().strip('"'))
        if entry and (Path(entry) / "ffmpeg.exe").is_file():
            return Path(entry) / "ffmpeg.exe"
    return None


def terminal_resolves_to_us() -> bool:
    exe = terminal_ffmpeg()
    return exe is not None and _locate._is_ffbridge_launcher(exe)


def _set_user_path_first(scripts: Path) -> bool:
    import winreg
    value, typ = _read_reg(winreg.HKEY_CURRENT_USER, _ENV_KEY, "Path")
    entries = [e for e in (value or "").split(";") if e.strip()]
    target = _norm_entry(str(scripts))
    rest = [e for e in entries if _norm_entry(e) != target]
    new_entries = [str(scripts)] + rest
    if new_entries == entries:
        return False
    _write_reg(winreg.HKEY_CURRENT_USER, _ENV_KEY, "Path", ";".join(new_entries),
               typ if typ is not None else winreg.REG_EXPAND_SZ)
    return True


# --------------------------------------------------------- PowerShell profiles ---

def _documents_dir() -> Path:
    import ctypes
    from ctypes import wintypes
    buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
    # CSIDL_PERSONAL = 5 - "Documents" (respects relocation to OneDrive)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0:
        return Path(buf.value)
    return Path.home() / "Documents"


def powershell_profiles() -> List[Path]:
    docs = _documents_dir()
    profiles = []
    if shutil.which("pwsh") or (docs / "PowerShell").is_dir():
        profiles.append(docs / "PowerShell" / "Microsoft.PowerShell_profile.ps1")
    if shutil.which("powershell") or (docs / "WindowsPowerShell").is_dir():
        profiles.append(docs / "WindowsPowerShell" / "Microsoft.PowerShell_profile.ps1")
    return profiles


def _read_text_keep_bom(path: Path):
    raw = path.read_bytes() if path.exists() else b""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", "replace"), "utf-8-sig"
    if not raw:
        # new file - with BOM, otherwise PowerShell 5.1 reads the path as ANSI
        return "", "utf-8-sig"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return raw.decode("mbcs", "replace"), "mbcs"


def _strip_block(text: str) -> str:
    # Normalise line endings to \n: when writing in text mode Windows turns
    # them back into \r\n (otherwise we would get \r\r\n).
    text = text.replace("\r\n", "\n")
    out, skip = [], False
    for line in text.splitlines(keepends=True):
        if line.strip() == MARK_BEGIN:
            skip = True
            continue
        if skip and line.strip() == MARK_END:
            skip = False
            continue
        if not skip:
            out.append(line)
    return "".join(out)


def _add_ps_alias(profile: Path, shim: Path) -> None:
    text, enc = _read_text_keep_bom(profile)
    text = _strip_block(text)
    if text and not text.endswith("\n"):
        text += "\n"
    q = str(shim).replace("'", "''")
    # alias only while the wrapper is installed (after pip uninstall - the real ffmpeg)
    text += (f"{MARK_BEGIN}\n"
             f"if (Test-Path -LiteralPath '{q}') {{ Set-Alias -Name ffmpeg -Value '{q}' }}\n"
             f"{MARK_END}\n")
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text(text, encoding=enc)


def windows_powershell_policy() -> Optional[str]:
    exe = shutil.which("powershell")
    if not exe:
        return None
    try:
        out = subprocess.run(
            [exe, "-NoProfile", "-Command", "Get-ExecutionPolicy"],
            capture_output=True, text=True, timeout=15,
        )
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


# ------------------------------------------------------------ cmd (doskey) ---

def _doskey_cmd(shim: Path) -> str:
    # in parentheses so that `if` does not swallow AutoRun commands that follow via &
    return f'(if exist "{shim}" doskey ffmpeg="{shim}" $*)'


def _get_autorun() -> str:
    import winreg
    value, _ = _read_reg(winreg.HKEY_CURRENT_USER, _CMD_KEY, "AutoRun")
    return value or ""


def _without_doskey(autorun: str) -> str:
    parts = [p.strip() for p in autorun.split("&")]
    kept = [p for p in parts if p and "doskey ffmpeg=" not in p]
    return " & ".join(kept)


def _set_cmd_doskey(shim: Path) -> None:
    import winreg
    base = _without_doskey(_get_autorun())
    value = f"{base} & {_doskey_cmd(shim)}" if base else _doskey_cmd(shim)
    _write_reg(winreg.HKEY_CURRENT_USER, _CMD_KEY, "AutoRun", value, winreg.REG_EXPAND_SZ)


# ------------------------------------------------------------------ API ---

def setup() -> List[str]:
    """Make `ffmpeg` in the terminal call ffbridge. Returns the list of actions."""
    if os.name != "nt":
        shim = _locate.shim_path("ffmpeg")
        return [
            "Automatic setup is available on Windows only.",
            f"Add to ~/.bashrc or ~/.zshrc: alias ffmpeg='{shim or 'ffb'}'",
        ]

    shim = _locate.shim_path("ffb")
    if shim is None:
        raise RuntimeError("The ffb command was not found - reinstall ffbridge with pip.")

    done = []
    if terminal_resolves_to_us():
        return [f"Already set up: the ffmpeg command in the terminal finds {terminal_ffmpeg()}"]

    if _set_user_path_first(shim.parent):
        done.append(f"User PATH: {shim.parent} moved to the front")
    else:
        done.append(f"User PATH: {shim.parent} is already first")

    conflicts = machine_ffmpeg_dirs()
    if conflicts:
        done.append("ffmpeg found in the SYSTEM PATH (the user PATH cannot override it): "
                    + ", ".join(conflicts))
        for profile in powershell_profiles():
            _add_ps_alias(profile, shim)
            done.append(f"PowerShell: ffmpeg alias added to {profile}")
        policy = windows_powershell_policy()
        if policy and policy.lower() in ("restricted", "allsigned"):
            done.append(
                f"Note: Windows PowerShell 5.1 execution policy is {policy}, the profile will "
                "not load there. Allow it: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned"
            )
        _set_cmd_doskey(shim)
        done.append("cmd: doskey ffmpeg macro added to AutoRun")

    _broadcast_env_change()
    done.append("Open a NEW terminal window - the current one does not see the changes.")
    return done

