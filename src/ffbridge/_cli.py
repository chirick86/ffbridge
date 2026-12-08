"""
ffbridge console commands.

  ffb    <ffmpeg arguments>   - run ffmpeg through ffbridge (default flags, progress bar)
  ffmpeg <ffmpeg arguments>   - the same in mode 0; in mode 1 the real ffmpeg as is
  ffbridge                    - initialization: find ffmpeg (or download it), save
                                its path to the config, go first in PATH; then
                                print the current settings.
  ffbridge -flags <flags...>  - default flags put before the arguments of every call
                                (initially: -stats -loglevel error); not added when
                                the call has -hide_banner, -loglevel, -v, -stats, ...
  ffbridge -mode <0|1>        - 0: ffb and ffmpeg go through ffbridge (default),
                                1: only ffb, ffmpeg runs the real ffmpeg as is

ffb / ffmpeg never interpret these options: everything after them goes to
ffmpeg as is (`ffb -flags ...` runs `ffmpeg -stats -loglevel error -flags ...`).
Everything else happens automatically on the first call of ffmpeg/ffb/ffmpeg()
and repeats by itself if the saved ffmpeg disappears.

ver. 26.12.8.1
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import List

from . import _locate


def _ensure_utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def _run_plain(args: List[str]) -> int:
    """Real ffmpeg with our stdin/stdout/stderr, no rich (pipes, mode 1)."""
    from ._core import require_ffmpeg

    env = dict(os.environ, **{_locate.ACTIVE_ENV: "1"})
    exe = require_ffmpeg()
    try:
        return subprocess.run([str(exe), *args], env=env).returncode
    except FileNotFoundError:
        exe = require_ffmpeg(rediscover=True)
        return subprocess.run([str(exe), *args], env=env).returncode


def _wrapper_main(as_ffmpeg: bool) -> int:
    _ensure_utf8_console()
    args = sys.argv[1:]

    if os.environ.get(_locate.ACTIVE_ENV):
        sys.stderr.write(
            "ffbridge: the wrapper called itself - the config points to the wrapper, not to ffmpeg.\n"
            f"Delete {_locate.config_path()} and ffbridge will set itself up again.\n"
        )
        return 1

    from ._core import FFmpegError, FFmpegNotFoundError, ffmpeg

    try:
        # Mode 1: the ffmpeg command is not replaced - plain passthrough.
        if as_ffmpeg and _locate.mode() == _locate.MODE_FFB_ONLY:
            return _run_plain(args)
        # Output is captured by another program (yt-dlp, a script, a pipe): no
        # rich, otherwise behave like ffmpeg (with the default flags).
        if not sys.stderr.isatty():
            flags = _locate.default_flag_args() if _locate.uses_default_flags(args) else []
            return _run_plain([*flags, *args])

        ffmpeg(args)
        return 0
    except FFmpegError as e:
        # ffmpeg has already printed its error to the console - no traceback needed
        return e.returncode & 0xFF if os.name != "nt" else e.returncode
    except FFmpegNotFoundError as e:
        sys.stderr.write(f"ffbridge: {e}\n")
        return 1
    except KeyboardInterrupt:
        return 130


def ffmpeg_main() -> int:
    """Entry point of the `ffmpeg` command (python launcher, no native shim)."""
    return _wrapper_main(as_ffmpeg=True)


def ffb_main() -> int:
    """Entry point of the `ffb` command (python launcher, no native shim)."""
    return _wrapper_main(as_ffmpeg=False)


# ------------------------------------------------------------------ ffbridge ---

_USAGE = """\
usage: ffbridge                     initialize (find/download ffmpeg) and show the settings
       ffbridge -flags [flags...]   set the default flags put before ffmpeg arguments
                                    (no flags: show them; -flags "": no default flags)
       ffbridge -mode [0|1]         0 - ffb and ffmpeg go through ffbridge (default)
                                    1 - only ffb; ffmpeg runs the real ffmpeg as is
       ffbridge -h | -V
"""


def _show_settings() -> None:
    cfg = _locate.load_config()
    flags = _locate.default_flags(cfg)
    m = _locate.mode(cfg)
    print(f"flags:  {flags if flags else '(none)'}")
    print(f"mode:   {m} - {_locate.MODES[m]}")
    print(f"config: {_locate.config_path()}")


def _cmd_flags(values: List[str]) -> int:
    if not values:
        flags = _locate.default_flags()
        print(flags if flags else "(none)")
        return 0
    if all(not v.strip() for v in values):  # ffbridge -flags ""
        text = ""
    else:
        text = _locate.flags_to_str(values)
    _locate.set_setting(_locate.FLAGS_KEY, text)
    print(f"ffbridge: default flags: {text if text else '(none)'}")
    return 0


def _cmd_mode(values: List[str]) -> int:
    if not values:
        m = _locate.mode()
        print(f"{m} - {_locate.MODES[m]}")
        return 0
    try:
        m = int(values[0])
    except ValueError:
        m = -1
    if len(values) != 1 or m not in _locate.MODES:
        sys.stderr.write("ffbridge: -mode expects 0 or 1\n" + _USAGE)
        return 2
    _locate.set_setting(_locate.MODE_KEY, m)
    print(f"ffbridge: mode {m} - {_locate.MODES[m]}")
    return 0


def manage_main() -> int:
    """Entry point of the `ffbridge` command: initialization, settings."""
    _ensure_utf8_console()
    from . import __version__
    from ._core import FFmpegNotFoundError, require_ffmpeg

    argv = sys.argv[1:]
    if argv:
        opt, values = argv[0].lower(), argv[1:]
        if opt in ("-h", "--help", "/?"):
            print(f"ffbridge {__version__} - ffmpeg from python and the terminal with a progress bar.\n")
            print(_USAGE)
            return 0
        if opt in ("-v", "--version"):
            print(f"ffbridge {__version__}")
            return 0
        if opt in ("-flags", "--flags"):
            return _cmd_flags(values)
        if opt in ("-mode", "--mode"):
            return _cmd_mode(values)
        sys.stderr.write(f"ffbridge: unknown option {argv[0]}\n" + _USAGE)
        return 2

    # No arguments: initialization (the native shim calls exactly this) and status.
    exe = _locate.find_ffmpeg()
    if exe is None:
        try:
            exe = require_ffmpeg()  # initialization reports what it found / downloaded
        except FFmpegNotFoundError as e:
            sys.stderr.write(f"ffbridge: {e}\n")
            return 1
        except KeyboardInterrupt:
            return 130
    else:
        _locate.ensure_settings()
    print(f"ffbridge {__version__}: ffmpeg: {exe}")
    _show_settings()
    return 0
