"""
Download of a private ffmpeg copy into <app_dir>/bin.

Source: static builds of BtbN/FFmpeg-Builds (GitHub, release "latest"):
the newest stable branch is used (ffmpeg-nX.Y-latest-<platform>-gpl),
the checksum is verified against the published checksums.sha256.
The gpl build includes libx264/libx265, NVENC/QSV/AMF, etc.
Downloaded automatically when ffmpeg is not in PATH (_core.require_ffmpeg).

ver. 26.12.6
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Optional, Tuple

from . import _locate

BASE_URL = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
TOOLS = ("ffmpeg", "ffprobe")


def platform_tag() -> Optional[str]:
    machine = platform.machine().lower()
    if os.name == "nt":
        if machine in ("amd64", "x86_64"):
            return "win64"
        if machine in ("arm64", "aarch64"):
            return "winarm64"
        return None
    if platform.system() == "Linux":
        if machine in ("x86_64", "amd64"):
            return "linux64"
        if machine in ("aarch64", "arm64"):
            return "linuxarm64"
    return None


def manual_install_hint() -> str:
    if platform.system() == "Darwin":
        return "Install ffmpeg (brew install ffmpeg) - ffbridge will find it by itself."
    return "Install ffmpeg on the system (in PATH) - ffbridge will find it by itself."


def _fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "ffbridge"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def pick_asset(checksums: str, tag: str) -> Tuple[str, str]:
    """(file name, sha256) of the newest stable build; otherwise master."""
    entries = {}
    for line in checksums.splitlines():
        parts = line.split()
        if len(parts) == 2:
            entries[parts[1].lstrip("*")] = parts[0]

    release_re = re.compile(
        rf"^ffmpeg-n(\d+)\.(\d+)-latest-{re.escape(tag)}-gpl-[\d.]+\.(zip|tar\.xz)$"
    )
    releases = []
    for name in entries:
        m = release_re.match(name)
        if m:
            releases.append(((int(m.group(1)), int(m.group(2))), name))
    if releases:
        name = max(releases)[1]
        return name, entries[name]

    for ext in ("zip", "tar.xz"):
        name = f"ffmpeg-master-latest-{tag}-gpl.{ext}"
        if name in entries:
            return name, entries[name]
    raise RuntimeError(f"The BtbN release has no build for platform {tag}")


def _download(url: str, dest: Path) -> str:
    """Downloads with a rich progress bar, returns sha256."""
    from rich.console import Console
    from rich.progress import (
        BarColumn, DownloadColumn, Progress, TextColumn,
        TimeRemainingColumn, TransferSpeedColumn,
    )

    sha = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": "ffbridge"})
    with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0) or None
        with Progress(
            TextColumn("[progress.description]{task.description}"),
            BarColumn(), DownloadColumn(), TransferSpeedColumn(), TimeRemainingColumn(),
            console=Console(stderr=True),
        ) as progress:
            task = progress.add_task(dest.name, total=total)
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
                sha.update(chunk)
                progress.update(task, advance=len(chunk))
    return sha.hexdigest()


def _extract_tools(archive: Path, target: Path) -> list:
    """Extracts ffmpeg/ffprobe from */bin/ of the archive into target."""
    wanted = {f"{t}{_locate.EXE}" for t in TOOLS}
    extracted = []
    target.mkdir(parents=True, exist_ok=True)

    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                base = info.filename.rsplit("/", 1)[-1]
                if base in wanted and "/bin/" in info.filename:
                    with zf.open(info) as src, open(target / base, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    extracted.append(base)
    else:
        with tarfile.open(archive, "r:xz") as tf:
            for member in tf.getmembers():
                base = member.name.rsplit("/", 1)[-1]
                if member.isfile() and base in wanted and "/bin/" in member.name:
                    src = tf.extractfile(member)
                    with src, open(target / base, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    extracted.append(base)

    if os.name != "nt":
        for base in extracted:
            p = target / base
            p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return extracted


def install_ffmpeg() -> Path:
    """Downloads and unpacks ffmpeg into <app_dir>/bin. Returns the path to ffmpeg."""
    tag = platform_tag()
    if tag is None:
        raise RuntimeError("No prebuilt ffmpeg for this platform. " + manual_install_hint())

    checksums = _fetch(BASE_URL + "checksums.sha256").decode("utf-8", "replace")
    name, expected_sha = pick_asset(checksums, tag)
    print(f"Downloading {name} ...", file=sys.stderr)

    target = _locate.bin_dir()
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix="download-") as tmp:
        archive = Path(tmp) / name
        actual_sha = _download(BASE_URL + name, archive)
        if actual_sha.lower() != expected_sha.lower():
            raise RuntimeError(
                f"Checksum mismatch for {name}: the file is damaged or tampered with."
            )
        staging = Path(tmp) / "bin"
        extracted = _extract_tools(archive, staging)
        if f"ffmpeg{_locate.EXE}" not in extracted:
            raise RuntimeError(f"ffmpeg{_locate.EXE} not found in the archive {name}")
        (staging / "SOURCE.txt").write_text(
            f"{BASE_URL}{name}\nsha256 {actual_sha}\n", encoding="utf-8"
        )
        if target.exists():
            shutil.rmtree(target)
        shutil.move(str(staging), str(target))

    exe = target / f"ffmpeg{_locate.EXE}"
    print(f"ffmpeg installed: {exe}", file=sys.stderr)
    return exe

