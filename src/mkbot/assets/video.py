"""视频元信息探测与关键帧抽取，使用随包安装的 imageio-ffmpeg。"""

from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path

VIDEO_EXTENSIONS = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
}

MAX_VIDEO_FRAMES = 4
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_SIZE_RE = re.compile(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})(?:\s|,|\[)")


def is_video(name: str, mime: str | None = None) -> bool:
    if Path(name).suffix.lower() in VIDEO_EXTENSIONS:
        return True
    return bool(mime and mime.startswith("video/"))


def video_mime(name: str, mime: str | None = None) -> str:
    ext = Path(name).suffix.lower()
    if ext in VIDEO_EXTENSIONS:
        return VIDEO_EXTENSIONS[ext]
    if mime and mime.startswith("video/"):
        return mime
    return "video/mp4"


def _ffmpeg() -> str:
    from imageio_ffmpeg import get_ffmpeg_exe

    try:
        return get_ffmpeg_exe()
    except RuntimeError:
        raise ValueError("本机缺少用于处理视频的 FFmpeg") from None


def _suffix(name: str) -> str:
    ext = Path(name).suffix.lower()
    return ext if ext in VIDEO_EXTENSIONS else ".mp4"


def probe(data: bytes, name: str) -> dict:
    """用 FFmpeg 读取视频时长和分辨率，不依赖外部 ffprobe。"""
    decoder = _ffmpeg()
    with tempfile.NamedTemporaryFile(suffix=_suffix(name), delete=False) as tmp:
        tmp.write(data)
        path = Path(tmp.name)
    try:
        result = subprocess.run(
            [
                decoder,
                "-nostdin",
                "-protocol_whitelist",
                "file,pipe",
                "-i",
                str(path),
            ],
            capture_output=True,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise ValueError("探测视频信息超时") from None
    except OSError:
        raise ValueError("无法调用 FFmpeg 读取视频信息") from None
    finally:
        path.unlink(missing_ok=True)
    stderr = result.stderr.decode("utf-8", errors="replace")
    duration_ms = None
    if match := _DURATION_RE.search(stderr):
        hours, minutes, seconds = int(match.group(1)), int(match.group(2)), float(match.group(3))
        duration_ms = int(round((hours * 3600 + minutes * 60 + seconds) * 1000))
    width = height = None
    if size := _SIZE_RE.search(stderr):
        width, height = int(size.group(1)), int(size.group(2))
    if duration_ms is None and width is None:
        raise ValueError("无法识别该视频流")
    return {
        "duration_ms": duration_ms or 0,
        "duration_seconds": round((duration_ms or 0) / 1000.0, 2),
        "width": width,
        "height": height,
    }


def sample_timestamps(duration_ms: int, count: int = MAX_VIDEO_FRAMES) -> list[int]:
    """按视频时长均匀选取代表性关键帧时间戳（毫秒）。"""
    count = max(1, min(count, MAX_VIDEO_FRAMES))
    if duration_ms <= 0:
        return [0]
    if duration_ms < 2000:
        return [min(duration_ms // 2, 500)]
    if count == 1:
        return [duration_ms // 2]
    step = duration_ms / (count + 1)
    return list(dict.fromkeys(max(0, int(round(step * (i + 1)))) for i in range(count)))


def extract_frame(data: bytes, name: str, at_ms: int, *, max_width: int = 1024) -> bytes:
    """截取视频指定时刻的单帧 JPEG 图片，供视觉模型识读。"""
    if at_ms < 0:
        raise ValueError("视频截图时间不能为负")
    decoder = _ffmpeg()
    with tempfile.NamedTemporaryFile(suffix=_suffix(name), delete=False) as tmp:
        tmp.write(data)
        path = Path(tmp.name)
    try:
        seconds = f"{at_ms / 1000.0:.3f}"
        result = subprocess.run(
            [
                decoder,
                "-nostdin",
                "-loglevel",
                "error",
                "-protocol_whitelist",
                "file,pipe",
                "-threads",
                "1",
                "-ss",
                seconds,
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-vf",
                f"scale='min({max_width},iw)':-2",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-q:v",
                "4",
                "pipe:1",
            ],
            capture_output=True,
            timeout=12,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise ValueError("提取视频画面帧超时") from None
    except OSError:
        raise ValueError("无法调用 FFmpeg 提取视频画面帧") from None
    finally:
        path.unlink(missing_ok=True)
    if result.returncode != 0 or not result.stdout:
        raise ValueError("未能从该视频提取可读画面帧")
    return result.stdout
