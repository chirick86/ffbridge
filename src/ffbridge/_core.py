"""
ffbridge - a bridge between ffmpeg and python.

Lets you call ffmpeg from python exactly as from the console:

    from ffbridge import ffmpeg

    ffmpeg(f'-i {input_file} -c:v h264_nvenc -c:a aac -b:v 5M {output_file}')

ver. 26.12.8.1
"""

from __future__ import annotations

import codecs
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional, Sequence, Union

# rich is NOT imported here: only "lazy" (long) tasks need it, and it is
# loaded at the moment the bar is shown - see _BAR_DELAY.

from . import _locate

# Deferred bar: for the first _BAR_DELAY seconds ffmpeg output goes to the
# console as is (its own status line). If the task is still running, it is
# "lazy": only then ffprobe (duration), the rich import and the bar start.
# Short tasks (pictures, covers, -version) pay for none of this.
_BAR_DELAY = 1.0  # seconds

__all__ = ["ffmpeg", "FFmpegError", "FFmpegNotFoundError", "FFmpegResult"]

_TIME_RE = re.compile(r"\btime=\s*(-?)(\d+):(\d+):(\d+(?:\.\d+)?)")
_DURATION_RE = re.compile(r"^\s*Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")

# The ffmpeg status line (-stats) depends on the task:
#   video:     frame= 1234 fps=500 q=28.0 size= 4096KiB time=00:01:02.03 bitrate=... speed=20x
#   audio only (-vn):            size= 4096KiB time=00:01:02.03 bitrate=... speed=20x
#   to null / no size:           size=N/A time=00:01:02.03 bitrate=N/A speed=20x
#   final:      frame=... Lsize= ...  (or just Lsize= ... for audio)
# So the start of the line (frame=/size=/Lsize=) is not a usable sign. What all
# variants share is the time= field (output position, may be N/A at first) and
# bitrate=/speed=; the pair in one line is what marks a progress line.
_STAT_TIME_RE = re.compile(r"\btime=\s*(?:-?\d+:\d+:\d+(?:\.\d+)?|N/A)")
_STAT_RATE_RE = re.compile(r"\b(?:speed|bitrate)=")


def _is_status_line(line: str) -> bool:
    """True if this is an ffmpeg progress line, whatever the task."""
    return bool(_STAT_TIME_RE.search(line) and _STAT_RATE_RE.search(line))


def _tail_lines(text: str, n: int = 5) -> str:
    """The last n non-empty lines of the text - that is where ffmpeg puts the error."""
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    return "\n".join(lines[-n:])


class FFmpegError(RuntimeError):
    """Error while running an ffmpeg command (non-zero exit code)."""

    def __init__(self, returncode: int, command: List[str], stderr: str):
        self.returncode = returncode
        self.command = command
        self.stderr = stderr
        message = f"ffmpeg exited with code {returncode}: {_format_command(command)}"
        tail = _tail_lines(stderr)
        if tail:
            message += "\n" + tail
        super().__init__(message)


class FFmpegNotFoundError(FileNotFoundError):
    """ffmpeg was not found and could not be downloaded."""


class FFmpegResult:
    """
    Result of a successful ffmpeg call.

    Unlike subprocess.CompletedProcess, repr() is short - the full
    stderr (it holds the whole ffmpeg build configuration) is not printed
    to the console automatically when ffmpeg(...) is called without assignment.
    """

    def __init__(self, args: List[str], returncode: int, stderr: str = ""):
        self.args = args
        self.returncode = returncode
        self.stderr = stderr

    def __repr__(self) -> str:
        return f"FFmpegResult(returncode={self.returncode})"


# ------------------------------------------------ raw literal from the source ---
#
# In a normal string Python itself processes escape sequences BEFORE calling
# ffmpeg(): '\500' becomes 'ŀ', '\t' a tab, '\b' a backspace.
# For Windows paths this breaks the command: 'E:\JOB\500 Miles' -> 'E:\JOBŀ Miles'.
# So if ffmpeg() is called with a plain (not r'', not f'') string
# literal, ffbridge finds the text of that literal in the caller's source
# (the 3.13+ REPL keeps typed lines in linecache, scripts have a file)
# and takes it as is - exactly as if r'...' had been written.

_OWN_FILES = {
    os.path.normcase(os.path.abspath(__file__)),
}
_LITERAL_RE = re.compile(r"([uU]?)('''|\"\"\"|'|\")(.*)\2", re.S)
_ESCAPE_CONTROL_CHARS = set("\a\b\f\v\x00")


def _caller_frame():
    frame = sys._getframe(2)
    while frame is not None:
        fn = frame.f_code.co_filename
        if (os.path.normcase(os.path.abspath(fn)) not in _OWN_FILES
                and not fn.endswith("_ffbridge_autoload.py")):
            return frame
        frame = frame.f_back
    return None


def _source_lines(frame) -> List[str]:
    import linecache
    getter = getattr(linecache, "_getlines_from_code", None)  # REPL 3.13+
    if getter is not None:
        lines = getter(frame.f_code)
        if lines:
            return lines
    return linecache.getlines(frame.f_code.co_filename, frame.f_globals)


def _call_position(frame):
    """(lineno, end_lineno, col, end_col) of the call being executed (Python 3.11+)."""
    try:
        return list(frame.f_code.co_positions())[frame.f_lasti // 2]
    except (AttributeError, IndexError):
        return None


def _plain_literal_body(source: str, node) -> Optional[str]:
    """Text of a plain '...' literal without escape processing (None - leave alone)."""
    import ast
    m = _LITERAL_RE.fullmatch(ast.get_source_segment(source, node) or "")
    if not m:
        return None  # r'', b'', concatenation "a" "b"
    quote, body = m.group(2), m.group(3)
    if quote in body or "\\\n" in body:
        return None  # escaped quotes / line continuation - ambiguous
    if "\\\\" in body:
        return None  # the author escaped by python rules (\\) - leave alone
    return body


_FSTRING_PREFIX_RE = re.compile(r"(?:[fF]|[uU][fF]|[fF][uU])(\"{3}|'{3}|'|\")")


def _fstring_raw(source: str, node, command: str) -> Optional[str]:
    """
    f-string: text parts are taken "raw" from the source, substituted
    values come from the ready command string (expressions are NOT
    evaluated again). Needs Python 3.12+: only there f-string parts have
    exact positions in the AST.
    """
    import ast
    if sys.version_info < (3, 12):
        return None
    m = _FSTRING_PREFIX_RE.match(ast.get_source_segment(source, node) or "")
    if not m:
        return None  # rf'' - already raw
    quote = m.group(1)

    out: List[str] = []
    pos = 0
    parts = node.values
    for i, part in enumerate(parts):
        if not isinstance(part, ast.Constant):
            continue
        cooked = part.value
        raw = ast.get_source_segment(source, part)
        if raw is None or quote in raw or "\\\n" in raw or "\\\\" in raw:
            return None
        raw = raw.replace("{{", "{").replace("}}", "}")
        if ast.literal_eval(quote + raw + quote) != cooked:
            return None  # part positions do not match its text
        if i == len(parts) - 1:
            idx = len(command) - len(cooked)
            if idx < pos or not command.endswith(cooked):
                return None
        else:
            idx = command.find(cooked, pos)
            if idx < 0:
                return None
        if i == 0 and idx != 0:
            return None
        out.append(command[pos:idx])  # substituted value {...}
        out.append(raw)
        pos = idx + len(cooked)
    out.append(command[pos:])
    return "".join(out)


def _recover_raw_literal(command: str) -> str:
    """Return the command as written in the source (without escapes), or as is."""
    if "\\" not in command and not any(ch > "\x7f" or ch in _ESCAPE_CONTROL_CHARS
                                       or ch in "\t\n\r" for ch in command):
        return command  # there were definitely no escape sequences
    try:
        import ast

        frame = _caller_frame()
        if frame is None:
            return command
        source = "".join(_source_lines(frame))
        if not source:
            return command
        tree = ast.parse(source)

        def first_arg_ok(n) -> bool:
            a = n.args[0]
            return ((isinstance(a, ast.Constant) and a.value == command)
                    or isinstance(a, ast.JoinedStr))

        calls = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call) and n.args and first_arg_ok(n)]
        pos = _call_position(frame)
        found = [n for n in calls
                 if pos and (n.lineno, n.end_lineno, n.col_offset, n.end_col_offset) == tuple(pos)]
        if not found:
            found = [n for n in calls if n.lineno <= frame.f_lineno <= n.end_lineno]
        if len(found) != 1:
            return command

        arg = found[0].args[0]
        if isinstance(arg, ast.JoinedStr):
            result = _fstring_raw(source, arg, command)
        else:
            result = _plain_literal_body(source, arg)
        return command if result is None else result
    except Exception:
        return command


def _split_command(command: str) -> List[str]:
    """
    Splits a command string into arguments the way a shell would:
    handles single and double quotes (grouping + removal) but does NOT
    treat '\\' as an escape character, so Windows paths are not broken
    (e.g. C:\\Users\\name\\file.mp4).
    """
    tokens: List[str] = []
    current: List[str] = []
    quote_char: Optional[str] = None

    for ch in command:
        if quote_char:
            if ch == quote_char:
                quote_char = None
            else:
                current.append(ch)
            continue

        if ch in ("'", '"'):
            quote_char = ch
        elif ch.isspace():
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(ch)

    if quote_char is not None:
        raise ValueError(f"Unclosed quote ({quote_char}) in the ffmpeg command")
    if current:
        tokens.append("".join(current))

    return tokens


def _normalize_returncode(code: int) -> int:
    """
    On Windows negative process exit codes wrap around to
    unsigned 32-bit (e.g. ffmpeg's -2 arrives as 4294967294).
    Convert them back to the usual negative form.
    """
    if code > 0x7FFFFFFF:
        return code - 0x100000000
    return code


def _find_input_file(args: List[str]) -> Optional[str]:
    """Finds the value of the first '-i' argument in the ffmpeg argument list."""
    for i, arg in enumerate(args):
        if arg == "-i" and i + 1 < len(args):
            return args[i + 1]
    return None


def _find_output_file(args: List[str]) -> Optional[str]:
    """
    Returns the ffmpeg output file - the last positional (not starting
    with '-') argument. Informational commands without output (-encoders,
    -filters, -h, ...) have no such argument.
    """
    if not args:
        return None
    last = args[-1]
    if last.startswith("-"):
        return None
    return last


def _format_command(full_cmd: List[str]) -> str:
    """Joins the argument list back into a string, as it would be typed in a console."""
    parts = []
    for arg in full_cmd:
        if not arg or any(ch.isspace() for ch in arg):
            parts.append(f'"{arg}"')
        else:
            parts.append(arg)
    return " ".join(parts)


_IDLE_TIMEOUT = 0.05  # seconds


def _reader_thread(fd: int, chunks: "queue.Queue[Optional[bytes]]") -> None:
    """
    Reads ffmpeg stderr in raw chunks via os.read() instead of a line-based
    buffered read() - otherwise Popen waits for a full line (\\n) and silently
    swallows an interactive prompt like "Overwrite? [y/N] ", which
    ffmpeg prints WITHOUT a newline before blocking on reading
    stdin.
    """
    try:
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            chunks.put(chunk)
    finally:
        chunks.put(None)


def _get_duration(ffmpeg_exe: Path, filename: str) -> Optional[float]:
    """
    File duration in seconds via ffprobe (taken next to ffmpeg),
    or None - then the duration is picked up from the "Duration:" line in stderr.
    """
    ffprobe = _locate.find_sibling(ffmpeg_exe, "ffprobe")
    if ffprobe is None:
        return None
    cmd = [
        str(ffprobe), "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        filename,
    ]
    try:
        result = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        return float(result.stdout.strip())
    except (ValueError, OSError):
        return None


def require_ffmpeg(rediscover: bool = False) -> Path:
    """
    Path to the real ffmpeg.

    Usually instant, from the config (a single check that the file exists).
    Otherwise initialization, with no questions and no commands:
      1. search for ffmpeg in the system PATH (own wrappers are skipped);
      2. not found - the private copy in <app_dir>/bin, and if there is none, download it;
      3. the path goes to the config;
      4. the very first time (no config yet) ffbridge puts itself first
         in PATH so that `ffmpeg` in the terminal goes through the wrapper.
    The same repeats if the saved ffmpeg is gone (removed,
    reinstalled) or could not be started (rediscover=True).
    To reset the setup completely, delete config.json.
    """
    if not rediscover:
        exe = _locate.find_ffmpeg()
        if exe is not None:
            return exe

    cfg = _locate.load_config()
    saved = cfg.get(_locate.CONFIG_KEY)
    if saved:
        sys.stderr.write(f"ffbridge: ffmpeg is not available at the saved path ({saved}), searching again\n")

    exe = _locate.discover_ffmpeg()
    if exe is None:
        from . import _download

        if _download.platform_tag() is None:
            raise FFmpegNotFoundError("ffmpeg not found. " + _download.manual_install_hint())
        sys.stderr.write(
            "ffbridge: ffmpeg not found on this system, downloading a private copy "
            f"(~200 MB, github.com/BtbN/FFmpeg-Builds) to {_locate.bin_dir()}\n"
        )
        try:
            exe = _download.install_ffmpeg()
        except (OSError, RuntimeError) as e:
            raise FFmpegNotFoundError(
                f"could not download ffmpeg ({e}). " + _download.manual_install_hint()
            ) from e
        _locate.remember_ffmpeg(exe)
    _locate.ensure_settings()
    sys.stderr.write(f"ffbridge: ffmpeg: {exe} (saved to {_locate.config_path()})\n")

    if not cfg.get("setup_done"):
        _first_run_setup()
    return exe


def _first_run_setup() -> None:
    """Once: put ffbridge first in PATH (the Scripts folder of this python)."""
    from . import _shell
    try:
        for line in _shell.setup():
            sys.stderr.write(f"ffbridge: {line}\n")
    except (OSError, RuntimeError) as e:
        # not critical: ffb, ffmpeg() from python and ffmpeg from Scripts work anyway;
        # setup_done is not set - the attempt repeats on the next initialization
        sys.stderr.write(f"ffbridge: could not set up PATH ({e})\n")
        return
    cfg = _locate.load_config()
    cfg["setup_done"] = True
    _locate.save_config(cfg)


def _spawn(launch, full_cmd: List[str], **kwargs):
    """
    Start ffmpeg. If the file at the saved path is gone (FileNotFoundError),
    find/download ffmpeg again automatically and retry the start once.
    """
    try:
        return launch(full_cmd, **kwargs)
    except FileNotFoundError:
        full_cmd[0] = str(require_ffmpeg(rediscover=True))
        return launch(full_cmd, **kwargs)


def _child_env() -> dict:
    env = os.environ.copy()
    env[_locate.ACTIVE_ENV] = "1"
    return env


def ffmpeg(
    command: Union[str, Sequence[str], None] = None,
    show_progress: bool = True,
    rich: bool = True,
    inprint: bool = False,
    default_flags: bool = True,
) -> FFmpegResult:
    """
    Calls ffmpeg with arguments in exactly the form they are typed in a console.

    Example:
        ffmpeg(f'-i {input_file} -c:v h264_nvenc -c:a aac -b:v 5M {output_file}')

    The progress bar is shown only when the command has both an input (-i) and
    an output file - i.e. real encoding is going on - and only if the task
    runs longer than _BAR_DELAY (1 s). Short tasks print ffmpeg's own status
    line and start neither ffprobe nor rich. For informational commands
    without output (-encoders, -decoders, -filters, -h, ...) ffmpeg output just
    goes to the console as is, without rich and without capturing.

    :param command: string of ffmpeg arguments (without the word "ffmpeg" at the start)
        or a ready list of arguments (that is how the console command passes them).
        Without an argument the command is asked for with the "ffmpeg> " prompt and
        taken as is, without python escape processing: any Windows paths,
        including C:\\Users\\..., can be pasted straight from Explorer/console.
        A plain string literal is also taken "raw" from the source (like r''),
        if it contains no '\\\\' - see _recover_raw_literal.
    :param show_progress: show execution progress (duration via ffprobe).
    :param rich: True - rich progress bar; False - ffmpeg's usual status,
        as in the console (frame=/size=... time=... speed=...), without rich.
    :param inprint: if True, print the full ffmpeg command to the console
        before running it (as it would be typed in a console), followed by an
        empty line. Handy for debugging and for seeing in scripts what exactly
        is being called.
    :param default_flags: put the default flags from the settings (initially
        "-stats -loglevel error", see `ffbridge -flags`) before the arguments.
        They are not added when the command has its own output options
        (-hide_banner, -loglevel, -v, -stats, ...; see
        _locate.OWN_OUTPUT_OPTIONS): such a command runs exactly as given.
    :raises FFmpegError: if ffmpeg exited with a non-zero code.
    :raises FFmpegNotFoundError: if ffmpeg was not found and could not be downloaded.
    """
    if command is None:
        if not _locate.interactive():
            raise TypeError("ffmpeg(): no command given (and there is no terminal to ask for one)")
        try:
            command = input("ffmpeg> ").strip()
        except EOFError:
            command = ""
        if command.lower().startswith("ffmpeg "):
            command = command[7:]  # the whole command was pasted, including the word ffmpeg
        if not command:
            return FFmpegResult(["ffmpeg"], 0)
        args = _split_command(command)
    elif isinstance(command, str):
        command = _recover_raw_literal(command)
        if any(ch in _ESCAPE_CONTROL_CHARS for ch in command):
            sys.stderr.write(
                "ffbridge: the command contains control characters - it looks like Python "
                "parsed '\\' in a path as an escape. Use r'...' or rf'...'.\n"
            )
        args = _split_command(command)
    else:
        args = [os.fspath(a) for a in command]

    # Input/output are looked up in the user's arguments only: the default
    # flags end with a value ("error") that would look like an output file.
    flags = _locate.default_flag_args() if default_flags and _locate.uses_default_flags(args) else []

    if inprint:
        print(_format_command(["ffmpeg", *flags, *args]))
        print()

    exe = require_ffmpeg()
    full_cmd = [str(exe), *flags, *args]
    env = _child_env()

    input_file = _find_input_file(args)
    output_file = _find_output_file(args)

    if not (input_file and output_file):
        result = _spawn(subprocess.run, full_cmd, env=env)
        returncode = _normalize_returncode(result.returncode)
        if returncode != 0:
            raise FFmpegError(returncode, full_cmd, "")
        return FFmpegResult(full_cmd, returncode)

    if not show_progress:
        result = _spawn(
            subprocess.run, full_cmd, capture_output=True, text=True, errors="replace", env=env
        )
        returncode = _normalize_returncode(result.returncode)
        if returncode != 0:
            raise FFmpegError(returncode, full_cmd, result.stderr)
        return FFmpegResult(full_cmd, returncode, result.stderr)

    if not rich:
        result = _spawn(subprocess.run, full_cmd, env=env)
        returncode = _normalize_returncode(result.returncode)
        if returncode != 0:
            raise FFmpegError(returncode, full_cmd, "")
        return FFmpegResult(full_cmd, returncode)

    process = _spawn(subprocess.Popen, full_cmd, stderr=subprocess.PIPE, bufsize=0, env=env)
    started = time.monotonic()

    stderr_parts: List[str] = []
    description = Path(input_file).name if input_file else "ffmpeg"

    # While there is no bar (progress is None), ffmpeg output goes to the console as is.
    progress = None
    task = None
    total_duration: Optional[float] = None
    bar_active = False      # the bar is on screen now (rich Live is running)
    status_on_screen = False  # the last thing printed is a status line without \n

    def _write(text: str) -> None:
        sys.stderr.write(text)
        sys.stderr.flush()

    def _time_of(line: str) -> Optional[float]:
        match = _TIME_RE.search(line)
        if not match:
            return None
        sign, hours, minutes, seconds = match.groups()
        return 0.0 if sign else int(hours) * 3600 + int(minutes) * 60 + float(seconds)

    def _start_bar() -> None:
        """The task turned out to be long: ffprobe, rich and the bar start only now."""
        nonlocal progress, task, total_duration, bar_active, status_on_screen
        from rich.progress import (
            BarColumn,
            Progress,
            TextColumn,
            TimeElapsedColumn,
            TimeRemainingColumn,
        )

        total_duration = _get_duration(exe, input_file)
        if not total_duration:
            dur = _DURATION_RE.search("".join(stderr_parts))
            if dur:
                h, m, sec = dur.groups()
                total_duration = int(h) * 3600 + int(m) * 60 + float(sec)

        if status_on_screen:
            # erase ffmpeg's own status line - the bar takes its place
            try:
                width = os.get_terminal_size(sys.stderr.fileno()).columns
            except (OSError, ValueError):
                width = 80
            _write("\r" + " " * max(width - 1, 0) + "\r")
            status_on_screen = False

        progress = Progress(
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            "[progress.percentage]{task.percentage:>3.0f}%",
            TimeElapsedColumn(),
            TimeRemainingColumn(),
        )
        task = progress.add_task(description, total=total_duration)
        # "elapsed" counts from the ffmpeg start, not from when the bar appeared
        for t in progress.tasks:
            if t.id == task and t.start_time is not None:
                t.start_time -= time.monotonic() - started
        progress.start()
        bar_active = True

    def _dispatch_line(line: str, term: str) -> None:
        """term - how the line ended in ffmpeg output: '\\r', '\\n' or ''
        (cut off without a line end: a prompt like 'Overwrite? [y/N] ')."""
        nonlocal bar_active, total_duration, status_on_screen
        is_status = _is_status_line(line)

        if progress is None:
            # ---- the task is short so far: behave exactly like ffmpeg ----
            if (is_status and term == "\r"
                    and time.monotonic() - started >= _BAR_DELAY):
                _start_bar()
            else:
                _write(line + term)
                status_on_screen = is_status and term == "\r"
                return

        # ---- the bar is running ----
        if is_status:
            # ffmpeg status line (video: frame=..., audio: size=..., final:
            # Lsize=...) - absorb it into the bar instead of letting it leak to the console.
            if not bar_active:
                progress.start()
                bar_active = True
            current = _time_of(line)
            if current is not None and total_duration:
                progress.update(task, completed=min(current, total_duration))
            return

        if not total_duration:
            dur = _DURATION_RE.match(line)
            if dur:
                h, m, sec = dur.groups()
                total_duration = int(h) * 3600 + int(m) * 60 + float(sec)
                progress.update(task, total=total_duration)
        # non-status output (errors, prompts) is printed as is,
        # with the bar paused so that it does not overwrite the text
        if bar_active:
            progress.stop()
            bar_active = False
        _write(line + (term if term == "" else "\n"))

    def _split_and_dispatch(buf: str, force: bool) -> str:
        """
        Extracts complete lines from the buffer and dispatches them to the bar/console.
        Returns the unprocessed rest of the buffer.

        force=True - there is definitely no more data right now (the idle
        timeout fired: either ffmpeg waits for stdin, or it is just a pause between
        status updates). Since no new bytes arrived, a "\r" hanging at the end
        of the buffer is definitely NOT the start of "\r\n" (otherwise "\n" would be here),
        so it can be treated as a line end. Without this, ffmpeg status lines
        (usually ending with a lone "\r", the next update comes ~0.5-1 s later)
        would never reach the parser and would leak through as is.
        """
        while buf:
            nl = buf.find("\n")
            cr = buf.find("\r")
            if nl == -1 and cr == -1:
                if not force:
                    break
                line, term, buf = buf, "", ""
            elif cr != -1 and (nl == -1 or cr < nl):
                if cr == len(buf) - 1 and not force:
                    break
                if cr + 1 < len(buf) and buf[cr + 1] == "\n":
                    line, term, buf = buf[:cr], "\n", buf[cr + 2 :]
                else:
                    line, term, buf = buf[:cr], "\r", buf[cr + 1 :]
            else:
                line, term, buf = buf[:nl], "\n", buf[nl + 1 :]

            _dispatch_line(line, term)

        return buf

    chunks: "queue.Queue[Optional[bytes]]" = queue.Queue()
    reader = threading.Thread(
        target=_reader_thread, args=(process.stderr.fileno(), chunks), daemon=True
    )
    reader.start()

    # incremental decoder: a multibyte UTF-8 character (e.g. Cyrillic in paths)
    # may be split at the boundary of two chunks
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buf = ""
    completed_normally = False
    try:
        while True:
            try:
                chunk = chunks.get(timeout=_IDLE_TIMEOUT)
            except queue.Empty:
                buf = _split_and_dispatch(buf, force=True)
                continue

            if chunk is None:
                break

            text = decoder.decode(chunk)
            stderr_parts.append(text)
            buf += text
            buf = _split_and_dispatch(buf, force=False)

        buf += decoder.decode(b"", final=True)
        if buf:
            _split_and_dispatch(buf, force=True)
        completed_normally = True
    finally:
        # On Ctrl+C (KeyboardInterrupt) the exception interrupts reading right
        # here - without this block the progress bar stays "alive" (rich
        # Progress has its own background auto-refresh thread) and keeps
        # redrawing over the terminal even after ffmpeg has already
        # exited.
        if completed_normally and bar_active and total_duration:
            progress.update(task, completed=total_duration)
        if bar_active:
            progress.stop()
            bar_active = False
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    process.wait()
    reader.join(timeout=1)

    returncode = _normalize_returncode(process.returncode)
    if returncode != 0:
        raise FFmpegError(returncode, full_cmd, "".join(stderr_parts))

    return FFmpegResult(full_cmd, returncode, "".join(stderr_parts))
