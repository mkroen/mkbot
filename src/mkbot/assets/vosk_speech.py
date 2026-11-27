"""在独立进程中用操作员指定的本机 Vosk 模型听写一段 PCM。"""

import json
import os
import sys
from pathlib import Path


def main():
    from vosk import KaldiRecognizer, Model

    model = Path(os.environ["MKBOT_VOSK_MODEL"].strip()).resolve(strict=True)
    recognizer = KaldiRecognizer(Model(model_path=str(model)), 16000)
    recognizer.SetWords(True)
    segments = []

    def add(result):
        line = json.loads(result)
        if words := line.get("result"):
            segments.append(
                {
                    "start_ms": round(words[0]["start"] * 1000),
                    "end_ms": round(words[-1]["end"] * 1000),
                    "text": line["text"],
                }
            )

    while chunk := sys.stdin.buffer.read(8000):
        if recognizer.AcceptWaveform(chunk):
            add(recognizer.Result())
    add(recognizer.FinalResult())
    print(json.dumps({"engine": "Vosk", "model": model.name, "segments": segments}))


if __name__ == "__main__":
    main()
