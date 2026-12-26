"""ffprobe verification, faststart check, thumbnails and hashing for downloaded media."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import struct
from dataclasses import dataclass, asdict
from fractions import Fraction
from typing import Any

TG_THUMB_MAX_DIM = 320
TG_THUMB_MAX_BYTES = 200 * 1024


class MediaError(RuntimeError):
    pass


@dataclass
class VideoInfo:
    path: str
    size_bytes: int
    duration: float
    width: int
    height: int
    fps: float
    vcodec: str
    acodec: str | None
    faststart: bool
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


async def _run(cmd: list[str], timeout: int = 600) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise MediaError(f"{os.path.basename(cmd[0])} timed out")
    return proc.returncode or 0, out, err


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_rate(rate: str | None) -> float:
    if not rate or rate in ("0/0", "N/A"):
        return 0.0
    try:
        return float(Fraction(rate))
    except (ValueError, ZeroDivisionError):
        return 0.0


def moov_before_mdat(path: str) -> bool:
    """True if the MP4 'moov' box precedes 'mdat' (i.e. progressive streaming works)."""
    with open(path, "rb") as fh:
        size_total = os.path.getsize(path)
        pos = 0
        while pos + 8 <= size_total:
            fh.seek(pos)
            header = fh.read(8)
            if len(header) < 8:
                break
            size, kind = struct.unpack(">I4s", header)
            if size == 1:
                ext = fh.read(8)
                if len(ext) < 8:
                    break
                size = struct.unpack(">Q", ext)[0]
            elif size == 0:
                size = size_total - pos
            if size < 8:
                break
            if kind == b"moov":
                return True
            if kind == b"mdat":
                return False
            pos += size
    return False


async def probe(path: str, ffprobe: str = "ffprobe") -> dict[str, Any]:
    code, out, err = await _run([ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path], timeout=120)
    if code != 0:
        raise MediaError("ffprobe failed: " + err.decode(errors="replace")[-300:])
    return json.loads(out.decode() or "{}")


async def verify_video(path: str, ffprobe: str = "ffprobe", expected_height: int | None = None) -> VideoInfo:
    """Verify a downloaded video with ffprobe; raises MediaError if it is not a valid playable video."""
    data = await probe(path, ffprobe)
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video is None:
        raise MediaError("no video stream")
    width, height = int(video.get("width") or 0), int(video.get("height") or 0)
    duration = float(fmt.get("duration") or video.get("duration") or 0)
    size = os.path.getsize(path)
    if width <= 0 or height <= 0:
        raise MediaError("invalid dimensions")
    if duration <= 0:
        raise MediaError("invalid duration")
    if size <= 0:
        raise MediaError("empty file")
    if expected_height and height != expected_height:
        raise MediaError(f"height {height} does not match expected {expected_height}")
    fps = _parse_rate(video.get("avg_frame_rate")) or _parse_rate(video.get("r_frame_rate"))
    return VideoInfo(
        path=path,
        size_bytes=size,
        duration=round(duration, 3),
        width=width,
        height=height,
        fps=round(fps, 3),
        vcodec=str(video.get("codec_name") or ""),
        acodec=str(audio.get("codec_name")) if audio else None,
        faststart=moov_before_mdat(path),
        sha256=sha256_file(path),
    )


async def ensure_faststart(path: str, ffmpeg: str = "ffmpeg") -> str:
    """Remux (stream copy, no re-encode) so the moov atom leads the file when it does not."""
    if moov_before_mdat(path):
        return path
    tmp = path + ".faststart.mp4"
    code, _, err = await _run([ffmpeg, "-v", "error", "-y", "-i", path, "-c", "copy", "-movflags", "+faststart", tmp])
    if code != 0:
        raise MediaError("faststart remux failed: " + err.decode(errors="replace")[-300:])
    os.replace(tmp, path)
    return path


async def make_thumbnail(video_path: str, out_path: str, duration: float, ffmpeg: str = "ffmpeg") -> str:
    """Extract a real frame from the video (not a placeholder) sized for Telegram's thumbnail limits."""
    seek = max(0.0, min(duration * 0.1, max(duration - 0.5, 0.0)))
    scale = f"scale='min({TG_THUMB_MAX_DIM},iw)':'min({TG_THUMB_MAX_DIM},ih)':force_original_aspect_ratio=decrease"
    for quality in (4, 8, 12, 16, 20):
        code, _, err = await _run([
            ffmpeg, "-v", "error", "-y", "-ss", f"{seek:.3f}", "-i", video_path,
            "-frames:v", "1", "-vf", scale, "-q:v", str(quality), out_path,
        ], timeout=120)
        if code != 0:
            raise MediaError("thumbnail extraction failed: " + err.decode(errors="replace")[-300:])
        if os.path.getsize(out_path) <= TG_THUMB_MAX_BYTES:
            return out_path
    raise MediaError("thumbnail exceeds Telegram 200 KB limit even at lowest quality")
