"""
ffbridge autoload: puts `ffmpeg` into python's builtins so that it can be
called in any python console without import, and teaches the python console
to understand ffmpeg as a command:

    >>> ffmpeg -i input.mp4 output.mkv

How it works: for python such a line is an error (SyntaxError, and
`ffmpeg -version` is a NameError: `ffmpeg - version`). The python console passes
errors to sys.excepthook; our hook recognises a one-line `ffmpeg -...` command
typed in the console itself (file <stdin>/<python-input-N>) and runs it.
Nothing from the line is executed as python code. Other errors are printed
as usual.

Runs from ffbridge_autoload.pth at interpreter startup, therefore:
  - ffbridge itself (and the heavy rich) is NOT imported until the first call;
  - all errors are swallowed - a broken install must not break python;
  - disabled by the FFBRIDGE_NO_BUILTIN=1 environment variable.
"""

import builtins
import os
import sys


class _LazyFFmpeg:
    """
    ffbridge: ffmpeg right from python, arguments as in the console.

        >>> ffmpeg -i input.mp4 -c:v libx264 output.mkv     # as a command
        >>> ffmpeg('-i input.mp4 -c:v libx264 output.mkv')  # as a function
        >>> ffmpeg(rf'-i "{src}" -c:a aac "{dst}"')          # in scripts
        >>> ffmpeg()   # asks for a line "ffmpeg> " - paste paths as they are

    The command without parentheses works only in the python console (not in scripts).

    Windows paths: in a normal string python mangles '\\5', '\\t', '\\n'...;
    ffbridge recovers such a literal from the source, but with '\\U', '\\N',
    '\\x', '\\u' (e.g. C:\\Users) python will not even start the code -
    use r'...' / rf'...', ffmpeg() without arguments or the command without parentheses.

    Parameters: show_progress=True, rich=True, inprint=False.
    Help: help(ffbridge.ffmpeg) after import ffbridge.
    """

    __slots__ = ()

    def __call__(self, *args, **kwargs):
        from ffbridge import ffmpeg
        return ffmpeg(*args, **kwargs)

    def __repr__(self):
        return "<ffbridge: >>> ffmpeg -i input.mp4 output.mkv  |  ffmpeg('-i input.mp4 output.mkv')>"


# ------------------------------------------------ ffmpeg as a console command ---

_prev_excepthook = None


def _is_console_file(filename):
    if not filename:
        return False
    return filename in ("<stdin>", "<console>") or (
        filename.startswith("<python-input-") and filename.endswith(">")
    )


def _console_line(exc):
    """Text of the one-line console input that raised the error, or None."""
    if isinstance(exc, SyntaxError):
        if not _is_console_file(exc.filename) or exc.lineno not in (None, 1):
            return None
        return exc.text

    # NameError / TypeError: look for the console input frame in the traceback
    tb, frame_code = exc.__traceback__, None
    while tb is not None:
        if _is_console_file(tb.tb_frame.f_code.co_filename):
            frame_code = tb.tb_frame.f_code
        tb = tb.tb_next
    if frame_code is None:
        return None
    import linecache
    getter = getattr(linecache, "_getlines_from_code", None)  # REPL 3.13+
    lines = getter(frame_code) if getter else []
    if not lines:
        lines = linecache.getlines(frame_code.co_filename)
    lines = [line for line in lines if line.strip()]
    return lines[0] if len(lines) == 1 else None


def _match_command(line):
    import re
    m = re.match(r"\s*ffmpeg\s+(-\S.*?)\s*$", line or "", re.S)
    return m.group(1) if m else None


def _run_command(text):
    from ffbridge._core import FFmpegError, FFmpegNotFoundError, _split_command, ffmpeg
    try:
        ffmpeg(_split_command(text))
    except FFmpegError as e:
        # ffmpeg has already printed its own error - no traceback
        sys.stderr.write(f"ffmpeg exited with code {e.returncode}\n")
    except FFmpegNotFoundError as e:
        sys.stderr.write(f"ffbridge: {e}\n")
    except ValueError as e:  # unclosed quote, etc.
        sys.stderr.write(f"ffbridge: {e}\n")
    except KeyboardInterrupt:
        sys.stderr.write("\nKeyboardInterrupt\n")


def _print_default(typ, value, tb):
    """Not our error - print it the same way the console would."""
    prev = _prev_excepthook or sys.__excepthook__
    if prev is not sys.__excepthook__ or not _is_console_error(value):
        prev(typ, value, tb)
        return
    try:
        # the same way as _pyrepl.console.InteractiveColoredConsole._excepthook (3.13+)
        import traceback
        import _colorize
        text = "".join(traceback.format_exception(
            typ, value, tb,
            colorize=_colorize.can_colorize(),
            limit=traceback.BUILTIN_EXCEPTION_LIMIT,
        ))
        sys.stderr.write(text)
    except Exception:
        prev(typ, value, tb)


def _is_console_error(value):
    if isinstance(value, SyntaxError):
        return _is_console_file(value.filename)
    tb = getattr(value, "__traceback__", None)
    while tb is not None:
        if _is_console_file(tb.tb_frame.f_code.co_filename):
            return True
        tb = tb.tb_next
    return False


def _excepthook(typ, value, tb):
    try:
        if issubclass(typ, (SyntaxError, NameError, TypeError)):
            command = _match_command(_console_line(value))
            if command is not None:
                _run_command(command)
                return
    except Exception:
        pass
    _print_default(typ, value, tb)


def install():
    global _prev_excepthook
    try:
        if os.environ.get("FFBRIDGE_NO_BUILTIN"):
            return
        if not hasattr(builtins, "ffmpeg"):
            builtins.ffmpeg = _LazyFFmpeg()
        if sys.excepthook is not _excepthook:
            _prev_excepthook = sys.excepthook
            sys.excepthook = _excepthook
    except Exception:
        pass
