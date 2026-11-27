"""按时间从本地录音解码、听写和回放。识别器只接收选定片段的单声道样本。"""

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

from mkbot.assets.text import ReadingSection

WINDOW_MS = 20_000
RATE = 16_000
BYTES_PER_MS = RATE * 2 // 1000
EXTENSIONS = {
    ".wav": "wav",
    ".wave": "wav",
    ".mp3": "mp3",
    ".m4a": "mov",
    ".aac": "aac",
    ".amr": "amr",
    ".awb": "amr",
    ".flac": "flac",
    ".ogg": "ogg",
    ".oga": "ogg",
    ".opus": "ogg",
    ".weba": "matroska",
    ".webm": "matroska",
}
MIME_TYPES = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mpeg": "mp3",
    "audio/mp4": "mov",
    "audio/aac": "aac",
    "audio/amr": "amr",
    "audio/amr-wb": "amr",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "audio/ogg": "ogg",
    "audio/opus": "ogg",
    "audio/webm": "matroska",
}


def container(name, mime):
    return EXTENSIONS.get(Path(name).suffix.lower()) or MIME_TYPES.get(mime)


class SpeechUnavailable(ValueError):
    """本机缺少听写程序或指定的语音语言包。"""


class AudioDecodeError(ValueError):
    def __init__(self, asset_id):
        super().__init__("本机未能从这份录音解码出原声")
        self.asset_id = asset_id


def _run(args, data, timeout, failure, *, unavailable_exit=None):
    try:
        result = subprocess.run(
            args,
            input=data,
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise ValueError("处理这段录音超时，可以重试") from None
    except OSError:
        raise ValueError(failure) from None
    if result.returncode == unavailable_exit:
        raise SpeechUnavailable(failure)
    if result.returncode:
        raise ValueError(failure)
    return result.stdout


def decode(raw, fmt, start_ms):
    if fmt not in EXTENSIONS.values() or type(start_ms) is not int or not 0 <= start_ms < 2**31:
        raise ValueError("录音格式或起始时间无效")
    if fmt == "wav":
        try:
            with wave.open(io.BytesIO(raw)) as stream:
                if (stream.getframerate(), stream.getnchannels(), stream.getsampwidth()) == (
                    RATE,
                    1,
                    2,
                ):
                    first = start_ms * RATE // 1000
                    if first >= stream.getnframes():
                        raise ValueError("录音起始时间已到末尾")
                    stream.setpos(first)
                    count = min(WINDOW_MS * RATE // 1000, stream.getnframes() - first)
                    pcm = stream.readframes(count)
                    if len(pcm) != count * 2:
                        raise ValueError("录音样本不完整")
                    return pcm, first + count < stream.getnframes()
        except (wave.Error, EOFError):
            pass
    from imageio_ffmpeg import get_ffmpeg_exe

    try:
        decoder = get_ffmpeg_exe()
    except RuntimeError:
        raise ValueError("本机缺少用于解码此录音格式的 FFmpeg") from None
    # 在重采样后的时间轴上按样本截取。AAC 的编码延迟会让按容器时间截取的片段缺一帧。
    first = start_ms * RATE // 1000
    after = first + (WINDOW_MS + 1) * RATE // 1000
    trim = (
        f"aformat=sample_fmts=s16:sample_rates={RATE}:channel_layouts=mono,"
        f"atrim=start_sample={first}:end_sample={after},asetpts=PTS-STARTPTS"
    )
    # 固定解复用器、限制输入协议。可寻址的本机临时文件支持索引在末尾的 M4A。
    with tempfile.NamedTemporaryFile(suffix=".media", delete_on_close=False) as media:
        media.write(raw)
        media.close()
        pcm = _run(
            [
                decoder,
                "-nostdin",
                "-loglevel",
                "error",
                "-xerror",
                "-protocol_whitelist",
                "file,pipe",
                "-threads",
                "1",
                "-f",
                fmt,
                *(["-enable_drefs", "0", "-use_absolute_path", "0"] if fmt == "mov" else []),
                "-i",
                media.name,
                "-map",
                "0:a:0",
                "-vn",
                "-sn",
                "-dn",
                "-af",
                trim,
                "-f",
                "s16le",
                "pipe:1",
            ],
            b"",
            10,
            "无法解码这份录音，请检查文件内容和格式",
        )
    if not pcm:
        raise ValueError("这份录音没有可读音轨，或起始时间已到末尾")
    limit = WINDOW_MS * BYTES_PER_MS
    return pcm[:limit], len(pcm) > limit


def wav_bytes(pcm):
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        stream.writeframes(pcm)
    return output.getvalue()


def recognize(pcm):
    model = os.environ.get("MKBOT_VOSK_MODEL", "").strip()
    if model:
        if not Path(model).is_dir():
            raise SpeechUnavailable("MKBOT_VOSK_MODEL 指定的本地模型目录不存在")
        data = _run(
            [sys.executable, "-m", "mkbot.assets.vosk_speech"],
            pcm,
            22,
            "本地 Vosk 听写失败，请核对 speech 扩展和 MKBOT_VOSK_MODEL 模型目录",
        )
    elif os.name == "nt":
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        script = Path(__file__).with_name("windows_speech.ps1").read_text("utf-8")
        data = _run(
            [str(shell), "-NoProfile", "-NonInteractive", "-Command", script],
            wav_bytes(pcm),
            22,
            "Windows 本机听写未能完成，请检查桌面语音识别语言或配置离线 Vosk 模型",
            unavailable_exit=3,
        )
    else:
        raise SpeechUnavailable(
            "本机听写需要安装 speech 扩展并用 MKBOT_VOSK_MODEL 指定离线模型目录"
        )
    return json.loads(data.decode("utf-8-sig"))


def transcribe(raw, fmt, start_ms):
    pcm, more = decode(raw, fmt, start_ms)
    duration = (len(pcm) + BYTES_PER_MS - 1) // BYTES_PER_MS
    result = recognize(pcm)
    segments = []
    for entry in result["segments"]:
        text = re.sub(r"(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])", "", entry["text"].strip())
        left = max(0, min(duration, entry["start_ms"]))
        right = max(left, min(duration, entry["end_ms"]))
        if text and right > left:
            segments.append([start_ms + left, start_ms + right, text])
    return {
        "start_ms": start_ms,
        "end_ms": start_ms + duration,
        "more": more,
        "engine": result["engine"],
        **{key: result[key] for key in ("language", "model") if result.get(key)},
        "segments": segments,
        "pcm_sha256": hashlib.sha256(pcm).hexdigest(),
    }


def save_in(tx, asset_id, observation):
    body = json.dumps(observation, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    tx.execute(
        "INSERT INTO audio_transcripts(asset_id,start_ms,body,sha256) VALUES(?,?,?,?) "
        "ON CONFLICT(asset_id,start_ms) DO NOTHING",
        (asset_id, observation["start_ms"], body, hashlib.sha256(body.encode()).hexdigest()),
    )


def model_transcript(raw, fmt, start_ms, text, model):
    pcm, more = decode(raw, fmt, start_ms)
    end_ms = start_ms + (len(pcm) + BYTES_PER_MS - 1) // BYTES_PER_MS
    # 模型听到整个窗口。没有词级校时依据时，回放原窗口。
    return {
        "start_ms": start_ms,
        "end_ms": end_ms,
        "more": more,
        "engine": "音频模型",
        "model": model,
        "segments": [[start_ms, end_ms, text]] if text else [],
        "pcm_sha256": hashlib.sha256(pcm).hexdigest(),
    }


def section_in(tx, asset_id, start_ms):
    row = tx.execute(
        "SELECT body,sha256 FROM audio_transcripts WHERE asset_id=? AND start_ms=?",
        (asset_id, start_ms),
    ).fetchone()
    if row is None:
        return None
    if hashlib.sha256(row["body"].encode()).hexdigest() != row["sha256"]:
        raise ValueError("保存的录音转写已无法核对")
    data = json.loads(row["body"])
    if data["start_ms"] != start_ms:
        raise ValueError("录音时间与转写不符")
    segments = data.pop("segments")
    body = "\n".join(segment[2] for segment in segments)
    return ReadingSection(
        body,
        "audio-transcript",
        0,
        len(body),
        audio=data | {"sha256": row["sha256"]},
        audio_segments=segments,
    )


def location(section, start, end):
    position = 0
    clips = []
    for left, right, text in section.audio_segments:
        if position < end and position + len(text) > start:
            clips.append((left, right))
        position += len(text) + 1
    audio = section.audio
    return audio | {
        "clip_start_ms": min(left for left, _ in clips) if clips else audio["start_ms"],
        "clip_end_ms": max(right for _, right in clips) if clips else audio["end_ms"],
    }


def clip(raw, fmt, location):
    start = location["start_ms"]
    pcm, _ = decode(raw, fmt, start)
    if hashlib.sha256(pcm).hexdigest() != location["pcm_sha256"]:
        raise ValueError("原录音样本与已听写的片段不符")
    left, right = location["clip_start_ms"] - start, location["clip_end_ms"] - start
    return wav_bytes(pcm[left * BYTES_PER_MS : right * BYTES_PER_MS])
