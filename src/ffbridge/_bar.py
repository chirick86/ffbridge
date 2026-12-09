"""
Progress bar without dependencies: a Python port of the bar drawn by the
native wrapper (native/ffbridge_shim.c), which in turn replicates rich's
default look - the same characters, colours and columns:

    description ━━━━━━━━━━━━━━━━╸━━━━━━━━━━━━━━  42% 0:00:12 0:00:17

Two layouts:
  * "time"  - description, bar, percentage (magenta), elapsed (yellow),
              remaining (cyan)                     - ffmpeg encoding;
  * "bytes" - description, bar, downloaded/total (green), speed (red),
              remaining (cyan)                     - ffmpeg download.

The bar is redrawn 10 times a second by a background thread. Without a
terminal (stderr redirected) nothing is drawn. Colours are off when the
terminal has no VT support or NO_COLOR is set.

ver. 26.12.9
"""

from __future__ import annotations

import math
import os
import sys
import threading
import time
from collections import deque
from typing import Deque, Optional, Tuple

__all__ = ["ProgressBar"]

RESET = "\x1b[0m"
C_COMPLETE = "\x1b[38;2;249;38;114m"  # bar.complete        rgb(249,38,114)
C_FINISHED = "\x1b[38;2;114;156;31m"  # bar.finished        rgb(114,156,31)
C_BACK = "\x1b[38;5;237m"             # bar.back            grey23
C_PERCENT = "\x1b[35m"                # progress.percentage magenta
C_ELAPSED = "\x1b[33m"                # progress.elapsed    yellow
C_REMAIN = "\x1b[36m"                 # progress.remaining  cyan
C_DOWNLOAD = "\x1b[32m"               # progress.download   green
C_SPEED = "\x1b[31m"                  # progress.data.speed red
PULSE_FORE = (249, 38, 114)           # bar.pulse
PULSE_BACK = (58, 58, 58)             # grey23

BAR_WIDTH = 40        # BarColumn(bar_width=40)
PULSE_SIZE = 20       # rich.progress_bar.PULSE_SIZE
SPEED_PERIOD = 30.0   # Progress(speed_estimate_period=30)
MAX_SAMPLES = 1000
REFRESH = 0.1         # refresh_per_second=10

FULL, HALF_RIGHT, HALF_LEFT, ELLIPSIS = "━", "╸", "╺", "…"

_vt_checked = False
_vt = False


def _enable_vt(stream) -> bool:
    """True if the terminal understands ANSI sequences (enables them on Windows)."""
    global _vt_checked, _vt
    if _vt_checked:
        return _vt
    _vt_checked = True
    if os.name != "nt":
        _vt = os.environ.get("TERM") != "dumb"
        return _vt
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        import msvcrt

        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            _vt = False
        else:
            # ENABLE_PROCESSED_OUTPUT | ENABLE_VIRTUAL_TERMINAL_PROCESSING
            _vt = bool(kernel32.SetConsoleMode(handle, mode.value | 0x0001 | 0x0004))
    except Exception:
        _vt = False
    return _vt


def _fmt_hms(sec: Optional[float]) -> str:
    if sec is None or sec < 0:
        return "-:--:--"
    s = int(sec)
    return f"{s // 3600}:{(s // 60) % 60:02d}:{s % 60:02d}"


_UNITS = ("bytes", "kB", "MB", "GB", "TB", "PB", "EB", "ZB", "YB")


def _pick_unit(size: float) -> Tuple[int, str]:
    """(divisor, suffix) like rich.filesize.pick_unit_and_suffix, base 1000."""
    for i, suffix in enumerate(_UNITS):
        unit = 1000 ** i
        if size < unit * 1000:
            return unit, suffix
    return 1000 ** (len(_UNITS) - 1), _UNITS[-1]


def _fmt_size(size: float) -> str:
    """rich.filesize.decimal: '1 byte', '512 bytes', '1.3 MB'."""
    if size == 1:
        return "1 byte"
    if size < 1000:
        return f"{int(size):,} bytes"
    unit, suffix = _pick_unit(size)
    return f"{size / unit:,.1f} {suffix}"


def _fmt_download(completed: float, total: Optional[float]) -> str:
    """rich DownloadColumn: '97.0/243.6 kB'."""
    unit, suffix = _pick_unit(total if total else completed)
    precision = 0 if unit == 1 else 1
    done = f"{completed / unit:,.{precision}f}"
    if total:
        return f"{done}/{total / unit:,.{precision}f} {suffix}"
    return f"{done} {suffix}"


class ProgressBar:
    """
    A one-line progress bar on stderr.

        bar = ProgressBar("video.mkv", total=120.0)
        bar.start()
        bar.update(completed=30.0)
        bar.stop()

    start()/stop() may be called repeatedly: stop() leaves the current state
    on screen and moves to a new line (so that other text can be printed
    below it), start() resumes drawing on a new line.
    """

    def __init__(
        self,
        description: str,
        total: Optional[float] = None,
        kind: str = "time",
        elapsed_offset: float = 0.0,
        stream=None,
    ) -> None:
        self.description = description
        self.total = total if total and total > 0 else None
        self.kind = kind
        self.completed = 0.0
        self._stream = stream if stream is not None else sys.stderr
        self._started = time.monotonic() - elapsed_offset
        self._finished_at: Optional[float] = None
        self._samples: Deque[Tuple[float, float]] = deque(maxlen=MAX_SAMPLES)
        self._lock = threading.RLock()
        self._active = False
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._cursor_hidden = False
        try:
            self._tty = self._stream.isatty()
        except (AttributeError, ValueError):
            self._tty = False
        self._vt = self._tty and _enable_vt(self._stream)
        self._color = self._vt and "NO_COLOR" not in os.environ

    # ------------------------------------------------------------- state ---

    @property
    def finished(self) -> bool:
        return self.total is not None and self.completed >= self.total

    def update(
        self,
        completed: Optional[float] = None,
        total: Optional[float] = None,
        advance: Optional[float] = None,
    ) -> None:
        with self._lock:
            if total is not None:
                self.total = total if total > 0 else None
            old = self.completed
            if completed is not None:
                self.completed = completed
            if advance is not None:
                self.completed += advance
            if self.completed != old:
                # like rich Task: speed samples are increments over time
                now = time.monotonic()
                self._samples.append((now, self.completed - old))
                while self._samples and self._samples[0][0] < now - SPEED_PERIOD:
                    self._samples.popleft()
            if self.finished and self._finished_at is None:
                self._finished_at = time.monotonic()
            elif not self.finished:
                self._finished_at = None

    def _speed(self) -> Optional[float]:
        """Like rich Task.speed: sum of increments (except the first) / time window."""
        if len(self._samples) < 2:
            return None
        span = self._samples[-1][0] - self._samples[0][0]
        if span <= 0:
            return None
        return sum(delta for _, delta in list(self._samples)[1:]) / span

    def _remaining(self) -> Optional[float]:
        if self.total is None:
            return None
        if self.finished:
            return 0.0
        speed = self._speed()
        if not speed:
            return None
        return math.ceil((self.total - self.completed) / speed)

    # ----------------------------------------------------------- drawing ---

    def _width(self) -> int:
        try:
            return os.get_terminal_size(self._stream.fileno()).columns
        except (OSError, ValueError, AttributeError):
            return 80

    def _bar(self, width: int) -> str:
        """Replica of rich.progress_bar.ProgressBar.__rich_console__."""
        total = self.total or 0.0
        completed = min(max(self.completed, 0.0), total)
        halves = min(max(int(width * 2 * completed / total), 0), width * 2)
        full, half = divmod(halves, 2)
        out = [C_FINISHED if self.finished else C_COMPLETE] if self._color else []
        out.append(FULL * full)
        if half:
            out.append(HALF_RIGHT)
        rest = width - full - half
        if rest > 0:
            if self._color:
                out.append(C_BACK)
                if not half and full:
                    out.append(HALF_LEFT)
                    rest -= 1
                out.append(FULL * rest)
            else:
                out.append(" " * rest)
        if self._color:
            out.append(RESET)
        return "".join(out)

    def _pulse(self, width: int, t: float) -> str:
        """Running pulse while the total is unknown (rich ProgressBar, total=None)."""
        if not self._color:
            return FULL * width
        offset = int(-t * 15) % PULSE_SIZE
        out = []
        for i in range(width):
            idx = (offset + i) % PULSE_SIZE
            fade = 0.5 + math.cos(idx / PULSE_SIZE * math.pi * 2) / 2.0
            r, g, b = (int(f + (bk - f) * fade) for f, bk in zip(PULSE_FORE, PULSE_BACK))
            out.append(f"\x1b[38;2;{r};{g};{b}m{FULL}")
        out.append(RESET)
        return "".join(out)

    def _columns(self, now: float) -> list:
        """[(text, colour), ...] after the bar."""
        remaining = _fmt_hms(self._remaining())
        if self.kind == "bytes":
            speed = self._speed()
            return [
                (_fmt_download(self.completed, self.total), C_DOWNLOAD),
                (f"{_fmt_size(speed)}/s" if speed is not None else "?", C_SPEED),
                (remaining, C_REMAIN),
            ]
        end = self._finished_at if self._finished_at is not None else now
        pct = self.completed / self.total * 100.0 if self.total else 0.0
        return [
            (f"{min(pct, 100.0):3.0f}%", C_PERCENT),
            (_fmt_hms(end - self._started), C_ELAPSED),
            (remaining, C_REMAIN),
        ]

    def render(self) -> str:
        """The bar line (without the leading '\\r')."""
        now = time.monotonic()
        with self._lock:
            cols = self._columns(now)
            fixed = sum(len(text) + 1 for text, _ in cols)
            cols_n = self._width()
            barw = BAR_WIDTH
            # -1: never write to the last column, -1: space after the description
            avail = cols_n - 1 - (barw + fixed) - 1
            if avail < 8:
                barw = max(barw - (8 - avail), 10)
                avail = cols_n - 1 - (barw + fixed) - 1

            out = []
            desc = self.description
            if avail > 0 and desc:
                if len(desc) <= avail:
                    out.append(desc)
                elif avail >= 2:
                    out.append(desc[: avail - 1] + ELLIPSIS)
                out.append(" ")
            out.append(self._bar(barw) if self.total else self._pulse(barw, now - self._started))
            for text, color in cols:
                out.append(" ")
                out.append(f"{color}{text}{RESET}" if self._color else text)
            if not self._vt:
                # no "erase to end of line": pad with spaces instead
                # (without VT there are no colour codes, length == visible width)
                out.append(" " * max(cols_n - 1 - len("".join(out)), 0))
            else:
                out.append("\x1b[K")
            return "".join(out)

    def _write(self, text: str) -> None:
        try:
            self._stream.write(text)
        except UnicodeEncodeError:
            enc = getattr(self._stream, "encoding", None) or "ascii"
            self._stream.write(text.encode(enc, "replace").decode(enc, "replace"))
        self._stream.flush()

    def _draw(self) -> None:
        line = self.render()
        if self._vt and not self._cursor_hidden:
            line = "\x1b[?25l" + "\r" + line
            self._cursor_hidden = True
        else:
            line = "\r" + line
        self._write(line)

    # --------------------------------------------------------- lifecycle ---

    def _loop(self) -> None:
        while not self._wake.wait(REFRESH):
            with self._lock:
                if not self._active:
                    return
                self._draw()

    def start(self) -> None:
        with self._lock:
            if self._active or not self._tty:
                return
            self._active = True
            self._wake.clear()
            self._draw()
        self._thread = threading.Thread(target=self._loop, name="ffbridge-bar", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Draws the final state, moves to a new line and restores the cursor."""
        with self._lock:
            if not self._active:
                return
            self._active = False
            self._wake.set()
            self._draw()
            tail = "\n"
            if self._cursor_hidden:
                tail += "\x1b[?25h"
                self._cursor_hidden = False
            self._write(tail)
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1)

    def __enter__(self) -> "ProgressBar":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()
