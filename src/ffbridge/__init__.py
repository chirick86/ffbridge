"""
ffbridge - a bridge between ffmpeg and python.

Lets you call ffmpeg from python exactly as from the console:

    ffmpeg(f'-i {input_file} -c:v h264_nvenc -c:a aac -b:v 5M {output_file}')

After `pip install ffbridge` the `ffmpeg` function is available in any python
console without import (via ffbridge_autoload.pth), and the terminal gets the
`ffb` / `ffmpeg` commands (wrapper with a progress bar) and `ffbridge`
(shows which ffmpeg is used; setup is automatic).
"""

__version__ = "26.12.8.1"

from ._core import FFmpegError, FFmpegNotFoundError, FFmpegResult, ffmpeg

__all__ = ["ffmpeg", "FFmpegError", "FFmpegNotFoundError", "FFmpegResult", "__version__"]
