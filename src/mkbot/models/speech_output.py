"""从限长的音频聊天回执中检查原文、用量和可播放的 WAV。"""

import base64
import unicodedata

from mkbot.assets.synthesis import playable_wave
from mkbot.models.contracts import ProviderError

MAX_WAVE_BYTES = 8 * 1024 * 1024
MAX_REPLY_BYTES = (MAX_WAVE_BYTES + 2) // 3 * 4 + 64 * 1024


def _normalized(text):
    # Keep numbers, signs and internal punctuation. Final caption punctuation can differ.
    return "".join(unicodedata.normalize("NFKC", text).casefold().split()).rstrip(".。!?！？")


def check_transcript(transcript, original, usage):
    if not isinstance(transcript, str) or _normalized(transcript) != _normalized(original):
        raise ProviderError("speech_mismatch", usage=usage)


def decode_spoken_reply(message, original, usage):
    clip = message.get("audio")
    if not isinstance(clip, dict) or not clip.get("data"):
        raise ProviderError("missing_audio", usage=usage)
    transcript, encoded = clip.get("transcript"), clip["data"]
    check_transcript(transcript, original, usage)
    if not isinstance(encoded, str) or len(encoded) > (MAX_WAVE_BYTES + 2) // 3 * 4:
        raise ProviderError("invalid_response", usage=usage)
    try:
        data = base64.b64decode(encoded, validate=True)
        return validate_wave(data)
    except (ValueError, OSError, OverflowError):
        raise ProviderError("invalid_response", usage=usage) from None


def validate_wave(data: bytes) -> bytes:
    if (
        len(data) > MAX_WAVE_BYTES
        or len(data) < 44
        or int.from_bytes(data[4:8], "little") + 8 != len(data)
    ):
        raise ValueError("模型语音的 WAV 长度不符")
    return playable_wave(data, allow_streamed_length=False)
