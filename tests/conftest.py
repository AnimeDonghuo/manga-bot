import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pytest  # noqa: E402


def _find_ffmpeg():
    env = os.environ.get("FFMPEG_PATH")
    if env and os.path.exists(env):
        return env
    if shutil.which("ffmpeg"):
        return shutil.which("ffmpeg")
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return None


def _find_ffprobe():
    env = os.environ.get("FFPROBE_PATH")
    if env and os.path.exists(env):
        return env
    return shutil.which("ffprobe")


FFMPEG = _find_ffmpeg()
FFPROBE = _find_ffprobe()
needs_ffmpeg = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="ffmpeg/ffprobe not available")


@pytest.fixture
def ffmpeg_bin():
    return FFMPEG


@pytest.fixture
def ffprobe_bin():
    return FFPROBE
