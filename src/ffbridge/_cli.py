"""
ffbridge console commands.

  ffmpeg / ffb  <ffmpeg arguments>  - run ffmpeg through ffbridge (progress bar)
  ffbridge                          - initialization: find ffmpeg (or download it),
                                      save its path to the config, go first in PATH.

There are no subcommands: everything happens automatically on the first call of
ffmpeg/ffb/ffmpeg() and repeats by itself if the saved ffmpeg disappears.
`ffbridge` without arguments is used by the native shim (it starts python only for
this step) and for a manual check: it prints which ffmpeg is used.

ver. 26.12.6
"""

from __future__ import annotations

import os
import subprocess
import sys

from . import _locate


def _ensure_utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def ffmpeg_main() -> int:
    """Entry point of the `ffmpeg` and `ffb` commands: all arguments go to ffmpeg as is."""
    _ensure_utf8_console()
    args = sys.argv[1:]

    if os.environ.get(_locate.ACTIVE_ENV):
        sys.stderr.write(
            "ffbridge: the wrapper called itself - the config points to the wrapper, not to ffmpeg.\n"
            f"Delete {_locate.config_path()} and ffbridge will set itself up again.\n"
        )
        return 1

    from ._core import FFmpegError, FFmpegNotFoundError, ffmpeg, require_ffmpeg

    try:
        # Output is captured by another program (yt-dlp, a script, a pipe): no
        # rich, behave exactly like the real ffmpeg.
        if not sys.stderr.isatty():
            env = dict(os.environ, **{_locate.ACTIVE_ENV: "1"})
            exe = require_ffmpeg()
            try:
                return subprocess.run([str(exe), *args], env=env).returncode
            except FileNotFoundError:
                exe = require_ffmpeg(rediscover=True)
                return subprocess.run([str(exe), *args], env=env).returncode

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


def manage_main() -> int:
    """Entry point of the `ffbridge` command: initialization and check, no subcommands."""
    _ensure_utf8_console()
    from . import __version__
    from ._core import FFmpegNotFoundError, require_ffmpeg

    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help", "-V", "--version"):
        print(f"ffbridge {__version__} - ffmpeg from python and the terminal with a progress bar.\n"
              "Sets itself up on the first ffmpeg call; there are no management commands.\n"
              f"Config: {_locate.config_path()}")
        return 0
    exe = _locate.find_ffmpeg()
    if exe is not None:
        print(f"ffbridge {__version__}: ffmpeg — {exe}")
        return 0
    try:
        require_ffmpeg()  # initialization reports what it found / downloaded
    except FFmpegNotFoundError as e:
        sys.stderr.write(f"ffbridge: {e}\n")
        return 1
    except KeyboardInterrupt:
        return 130
    return 0
