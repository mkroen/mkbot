"""用本机语音朗读已送达的文字，按 Unicode 字符给长回复划分连续的片段。"""

import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import wave
from pathlib import Path

CHUNK_CHARS = 240
_BREAK = re.compile(r"[。！？.!?；;\n][”’」』）)]*\s*")


class VoiceUnavailable(ValueError):
    """缺少本机合成程序或所选声音。"""


def version(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def passage(text: str, start: int) -> tuple[str, int]:
    if not 0 <= start < len(text):
        raise ValueError("朗读起点超出回复正文")
    first = start
    while first < len(text) and text[first].isspace():
        first += 1
    if first == len(text):
        raise ValueError("这段回复没有可朗读的文字")
    end = min(first + CHUNK_CHARS, len(text))
    if end < len(text):
        window = text[first:end]
        breaks = list(_BREAK.finditer(window))
        if not breaks:
            breaks = list(re.finditer(r"\s+", window))
        if breaks:
            boundary = breaks[-1].end()
            # 独占一行的 Markdown 分隔符应随正文一起读，不能占掉第一个播放片段。
            if any(char.isalnum() for char in window[:boundary]):
                end = first + boundary
    spoken = text[first:end].rstrip()
    while end < len(text) and text[end].isspace():
        end += 1
    return spoken, end


def playable_wave(data: bytes, *, allow_streamed_length=True) -> bytes:
    # eSpeak NG 的 stdout 不能回填长度。只按实际收到的 PCM 样本签发浏览器可寻址的 WAV。
    try:
        with wave.open(io.BytesIO(data)) as reader:
            channels, width, rate, count, _, _ = reader.getparams()
            if channels != 1 or width != 2 or not 8000 <= rate <= 48000:
                raise ValueError("声音返回了不支持的音频格式")
            pcm = reader.readframes(min(count, rate * 240 + 1))
    except (wave.Error, EOFError):
        raise ValueError("返回的 WAV 无法读取") from None
    if len(pcm) > rate * 240 * width or len(pcm) % width or not any(pcm):
        raise ValueError("这段文字未能生成可播放的声音")
    if len(pcm) != count * width and (not allow_streamed_length or count < 0x3FFF0000):
        raise ValueError("返回的音频不完整")
    output = io.BytesIO()
    with wave.open(output, "wb") as writer:
        writer.setparams((channels, width, rate, 0, "NONE", "not compressed"))
        writer.writeframes(pcm)
    return output.getvalue()


def synthesize(text: str) -> bytes:
    if sys.platform == "win32":
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        script = Path(__file__).with_name("windows_synthesis.ps1").read_text("utf-8")
        args = [str(shell), "-NoProfile", "-NonInteractive", "-Command", script]
        unavailable = "请检查 Windows 已安装的桌面声音及 MKBOT_TTS_VOICE 设置"
    else:
        engine = shutil.which("espeak-ng")
        if not engine:
            raise VoiceUnavailable("本机朗读需要安装 eSpeak NG")
        default = "cmn" if re.search(r"[\u3400-\u9fff]", text) else "en"
        voice = os.environ.get("MKBOT_TTS_VOICE") or default
        args = [engine, "--stdin", "--stdout", "-b", "1", "-v", voice]
        unavailable = "请检查 eSpeak NG 已安装的声音及 MKBOT_TTS_VOICE 设置"
    try:
        result = subprocess.run(
            args,
            input=text.encode("utf-8"),
            capture_output=True,
            timeout=35,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise ValueError("本机朗读超时，可以重试这段回复") from None
    except OSError:
        raise VoiceUnavailable(unavailable) from None
    if result.returncode:
        raise VoiceUnavailable(unavailable)
    return playable_wave(result.stdout)
