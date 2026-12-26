import asyncio
import os
import struct
import subprocess

import pytest

import media
from conftest import needs_ffmpeg


def make_video(ffmpeg, path, *, width=1280, height=720, fps=30, seconds=3, audio=True, faststart=True):
    cmd = [ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size={width}x{height}:rate={fps}:duration={seconds}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if audio:
        cmd += ["-c:a", "aac", "-shortest"]
    if faststart:
        cmd += ["-movflags", "+faststart"]
    cmd.append(path)
    subprocess.run(cmd, check=True, capture_output=True)
    return path


@needs_ffmpeg
def test_verify_reports_real_metadata(tmp_path, ffmpeg_bin, ffprobe_bin):
    path = make_video(ffmpeg_bin, str(tmp_path / "v.mp4"), width=1280, height=720, fps=30, seconds=3)
    info = asyncio.run(media.verify_video(path, ffprobe_bin, expected_height=720))
    assert (info.width, info.height) == (1280, 720)
    assert abs(info.duration - 3.0) < 0.2
    assert abs(info.fps - 30) < 0.5
    assert info.vcodec == "h264" and info.acodec == "aac"
    assert info.size_bytes == os.path.getsize(path) > 0
    assert len(info.sha256) == 64
    assert info.faststart is True


@needs_ffmpeg
def test_verify_rejects_height_mismatch_and_non_video(tmp_path, ffmpeg_bin, ffprobe_bin):
    path = make_video(ffmpeg_bin, str(tmp_path / "v.mp4"), height=480, width=854)
    with pytest.raises(media.MediaError):
        asyncio.run(media.verify_video(path, ffprobe_bin, expected_height=1080))
    bogus = tmp_path / "bogus.mp4"
    bogus.write_bytes(b"not a video at all" * 100)
    with pytest.raises(media.MediaError):
        asyncio.run(media.verify_video(str(bogus), ffprobe_bin))


@needs_ffmpeg
def test_faststart_detection_and_remux_without_reencode(tmp_path, ffmpeg_bin, ffprobe_bin):
    path = make_video(ffmpeg_bin, str(tmp_path / "slow.mp4"), faststart=False)
    assert media.moov_before_mdat(path) is False
    before = asyncio.run(media.verify_video(path, ffprobe_bin))
    asyncio.run(media.ensure_faststart(path, ffmpeg_bin))
    assert media.moov_before_mdat(path) is True
    after = asyncio.run(media.verify_video(path, ffprobe_bin))
    assert after.width == before.width and after.height == before.height
    assert abs(after.duration - before.duration) < 0.1
    assert after.vcodec == before.vcodec  # stream copy: codec unchanged


@needs_ffmpeg
def test_thumbnail_is_real_frame_within_telegram_limits(tmp_path, ffmpeg_bin, ffprobe_bin):
    path = make_video(ffmpeg_bin, str(tmp_path / "v.mp4"), width=1920, height=1080, fps=60, seconds=4)
    thumb = str(tmp_path / "t.jpg")
    asyncio.run(media.make_thumbnail(path, thumb, 4.0, ffmpeg_bin))
    assert os.path.getsize(thumb) <= media.TG_THUMB_MAX_BYTES
    with open(thumb, "rb") as fh:
        head = fh.read(3)
    assert head == b"\xff\xd8\xff"  # JPEG magic
    data = asyncio.run(media.probe(thumb, ffprobe_bin))
    v = data["streams"][0]
    assert max(int(v["width"]), int(v["height"])) <= media.TG_THUMB_MAX_DIM
    assert int(v["width"]) > 0


@needs_ffmpeg
def test_thumbnail_is_not_blank(tmp_path, ffmpeg_bin):
    """A real frame from testsrc has many colours; a blank/placeholder image would have ~1 colour."""
    path = make_video(ffmpeg_bin, str(tmp_path / "v.mp4"))
    thumb = str(tmp_path / "t.jpg")
    asyncio.run(media.make_thumbnail(path, thumb, 3.0, ffmpeg_bin))
    raw = subprocess.run([ffmpeg_bin, "-v", "error", "-i", thumb, "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                         capture_output=True, check=True).stdout
    assert len(set(raw)) > 20


def test_sha256_matches_hashlib(tmp_path):
    import hashlib
    p = tmp_path / "x.bin"
    p.write_bytes(b"abc" * 1000)
    assert media.sha256_file(str(p)) == hashlib.sha256(b"abc" * 1000).hexdigest()


def test_moov_detection_on_synthetic_boxes(tmp_path):
    def box(kind, payload=b""):
        return struct.pack(">I4s", 8 + len(payload), kind) + payload
    good = tmp_path / "good.mp4"
    good.write_bytes(box(b"ftyp", b"isom0000") + box(b"moov", b"x" * 20) + box(b"mdat", b"y" * 50))
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(box(b"ftyp", b"isom0000") + box(b"mdat", b"y" * 50) + box(b"moov", b"x" * 20))
    assert media.moov_before_mdat(str(good)) is True
    assert media.moov_before_mdat(str(bad)) is False
