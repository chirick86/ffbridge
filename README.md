# ffbridge

A simple bridge between ffmpeg and Python: call ffmpeg from Python exactly as
you would from the console, with a colour [rich](https://github.com/Textualize/rich)-style
progress bar and time remaining. No dependencies: the bar is ffbridge's own.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=flat-square)](https://github.com/chirick86/ffbridge/blob/main/LICENSE)
[![Patreon](https://img.shields.io/badge/Support-Patreon-orange?style=flat-square)](https://patreon.com/chirick)
[![Ko-fi](https://img.shields.io/badge/Support-Ko--fi-red?style=flat-square)](https://ko-fi.com/chirick)
[![YouTube](https://img.shields.io/badge/YouTube-Channel-red?style=flat-square)](https://www.youtube.com/chirick86)
[![Twitch](https://img.shields.io/badge/Twitch-Channel-9146FF?style=flat-square)](https://www.twitch.tv/chirick86)

```
pip install ffbridge
```

## In the Python console: no import needed

As a command, exactly like in a terminal:

```
>>> ffmpeg -i input.mp4 -c:v libx264 output.mkv
>>> ffmpeg -i "C:\Users\me\Videos\in.mp4" out.mp4
>>> ffmpeg -encoders
```

This works only when typed in the Python console (as a single line), and
Python variables are not substituted in such a command. For variables, and in
scripts, use the function:

```python
>>> ffmpeg('-i input.mp4 -c:v libx264 -c:a aac output.mkv')
>>> ffmpeg(rf'-i "{src}" -c:v h264_nvenc -b:v 5M "{dst}"', inprint=True)
>>> ffmpeg('-encoders')
```

The string is everything that follows the word `ffmpeg` in a console. While
encoding, a colour progress bar with the remaining time is shown; informational
commands (`-encoders`, `-h`, …) print their output as is.

### Windows paths

In a normal string Python processes `\` itself: `'\500'` becomes `ŀ`, `'\t'`
becomes a tab. ffbridge fixes this: it finds the call in the source code (the
3.13+ REPL or the script file) and takes the string as written, as if it were
`r'...'`. This also works for f-strings (Python 3.12+). If the string already
contains `\\`, it is considered written by Python rules and is left alone.

However, `\U`, `\N`, `\x`, `\u` followed by unsuitable characters, such as
`C:\Users\...`, are rejected by Python before the code even runs
(`SyntaxError`). For those:

```python
>>> ffmpeg(r'-i "C:\Users\me\in.mp4" out.mp4')      # r-string
>>> ffmpeg(rf'-i "{folder}\in.mp4" out.mp4')         # rf-string
>>> ffmpeg()                                         # asks for the command
ffmpeg> -i "C:\Users\me\in.mp4" out.mp4
```

`ffmpeg()` without arguments takes the line as is, without any Python rules;
you can also paste the whole command, including the word `ffmpeg`.

In scripts it works the same, or explicitly:
`from ffbridge import ffmpeg, FFmpegError`.

Parameters: `show_progress=True`, `rich=True` (False: ffmpeg's usual status
line instead of the bar), `inprint=False` (True: print the command before running it),
`default_flags=True` (False: do not add the default flags, see below). On
failure `FFmpegError` is raised with the last lines of ffmpeg output.

## In the terminal (cmd / PowerShell)

- `ffb -i input.mp4 output.mkv` works right after installation.
- `ffmpeg -i input.mp4 output.mkv` also goes through ffbridge: on the first
  call the Python commands folder is put first in the user PATH, and if
  ffmpeg is in the system PATH, a PowerShell alias and a cmd doskey macro are
  added. The alias and the macro are active only while ffbridge is installed:
  after `pip uninstall ffbridge` the `ffmpeg` command runs the real ffmpeg
  again.

If the output is captured by another program (yt-dlp, a pipe, a script), the
wrapper behaves like plain ffmpeg, without a progress bar (the default flags
are still added).

## Settings: default flags and mode

Every ffbridge call (`ffb`, `ffmpeg`, `ffmpeg()` from Python) puts the default
flags before your arguments. Initially they are `-stats -loglevel error`, so

```
ffb -i input.mp4 output.mkv
```

runs `ffmpeg -stats -loglevel error -i input.mp4 output.mkv`: only errors and
the progress. A command that sets up ffmpeg's output itself gets no default
flags and runs exactly as given: when it has any of `-hide_banner`,
`-loglevel`, `-v`, `-stats`, `-nostats`, `-stats_period`, `-progress`,
`-report`. So `ffmpeg -hide_banner -i in.mp4 -vf cropdetect -f null -` prints
the cropdetect lines as plain ffmpeg does. A call without arguments gets no
flags either.

The settings are changed only with the `ffbridge` command:

```
ffbridge                                 # show ffmpeg path, flags, mode
ffbridge -flags -stats -loglevel error   # set the default flags
ffbridge -flags                          # show them
ffbridge -flags ""                       # no default flags
ffbridge -mode 0                         # ffb and ffmpeg go through ffbridge (default)
ffbridge -mode 1                         # only ffb; ffmpeg runs the real ffmpeg as is
```

`ffb` and `ffmpeg` never treat `-flags`/`-mode` as settings: all arguments go
to ffmpeg as is (`ffb -flags +bitexact ...` runs
`ffmpeg -stats -loglevel error -flags +bitexact ...`). In mode 1 the `ffmpeg`
command adds neither flags nor a progress bar.

The settings are stored in `config.json` (`default_flags`, `mode`) and are
written there with the default values on the first initialization.

## Where ffmpeg comes from: fully automatic

No setup is needed. On the first call (`ffmpeg`, `ffb`, `ffmpeg()`
from Python or just `ffbridge`) ffbridge:

1. looks for ffmpeg in PATH (its own wrapper commands are skipped);
2. if it is not in PATH, uses its private copy in `%LOCALAPPDATA%\ffbridge\bin`,
   and if there is none, downloads a
   [BtbN/FFmpeg-Builds](https://github.com/BtbN/FFmpeg-Builds) build with a
   sha256 check;
3. saves the path to `%LOCALAPPDATA%\ffbridge\config.json`;
4. puts itself first in PATH (see "In the terminal").

After that every call takes the path from the config and only checks that the
file exists; PATH is not scanned. If ffmpeg disappears (removed,
reinstalled) or fails to start ("file not found"), steps 1–3 repeat
automatically and the task runs.

To start the setup from scratch, delete `config.json`. One-off override: the
`FFBRIDGE_FFMPEG` environment variable (path to ffmpeg).

pip cannot run code while installing a package, so this step happens on the
first call rather than during `pip install`.

## Native wrapper (Windows x64)

On Windows x64 the `ffmpeg` and `ffb` commands are a small native program
(`native/ffbridge_shim.c`); Python is not started when they are called, and
the wrapper adds about 5–10 ms to a task. It draws a rich-style progress bar
itself (the same characters and colours), with percentage and time remaining,
for any task. The duration for the percentage comes from ffprobe, run in
parallel with ffmpeg and only for tasks longer than 0.25 s.

Wheels from PyPI already contain the compiled wrapper. When installing from
source (`pip install .`, `pip install -e .`) it is compiled with MSVC
(Visual Studio / Build Tools with the C++ workload). If it cannot be built
(another OS, no MSVC, `FFBRIDGE_NO_NATIVE=1`), `ffmpeg`/`ffb` are installed as
Python commands with the same progress bar.

After changing `native/ffbridge_shim.c`, reinstall the package
(`pip install -e .`): editable mode is "live" only for Python code.

`ffmpeg()` from Python and the Python commands draw the same bar
(`src/ffbridge/_bar.py`, a port of the wrapper's one, no third-party
packages); they do not start ffprobe or the bar while a task is shorter than
a second.

## Uninstalling

`pip uninstall ffbridge` removes the commands. The config and the downloaded
ffmpeg copy (if any) stay in `%LOCALAPPDATA%\ffbridge`; you can delete that
folder manually. The Python Scripts folder stays in the user PATH (other
Python commands live there too); the PowerShell alias and the cmd macro do
nothing without ffbridge.

To remove `ffmpeg` from Python's builtins: `FFBRIDGE_NO_BUILTIN=1`.

## License

MIT, see [LICENSE](LICENSE). ffmpeg is not included in the package: the one
already installed on the system is used, and if there is none, a
BtbN/FFmpeg-Builds build is downloaded under its own license (GPL).

## Author

chirick: https://github.com/chirick86/ffbridge
