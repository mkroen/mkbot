"""按页调用本机文字识别引擎。原页像素通过标准输入交给子进程。"""

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from mkbot.assets.text import ReadingSection


class OcrUnavailable(ValueError):
    """本机缺少识读此页所需的引擎或语言。"""


def _run(args, data=None, *, timeout=20, unavailable_exit=None):
    try:
        result = subprocess.run(
            args,
            input=data,
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise ValueError("本页文字识别超时，可稍后重试") from None
    except FileNotFoundError:
        raise OcrUnavailable("未找到本机文字识别程序") from None
    except OSError:
        raise ValueError("本机文字识别引擎无法启动") from None
    if result.returncode == unavailable_exit:
        raise OcrUnavailable("Windows OCR 未安装可用的识别语言或运行组件")
    if result.returncode:
        raise ValueError("本机 OCR 未能识别这一页，请检查识别语言是否已安装")
    return result.stdout.decode("utf-8-sig", errors="strict")


def _tesseract(executable, data, language):
    languages = set(_run([executable, "--list-langs"], timeout=4).splitlines()[1:])
    if not language:
        language = "+".join(tag for tag in ("chi_sim", "eng") if tag in languages)
        if not language:
            language = next(iter(sorted(languages - {"osd", "equ"})), "")
    if not language or not set(language.split("+")) <= languages:
        raise OcrUnavailable(
            "Tesseract 缺少指定的识别语言，请检查 MKBOT_TESSERACT_LANG 和本机语言包"
        )
    text = _run([executable, "stdin", "stdout", "-l", language], data)
    return "Tesseract", language, text


def recognize(data):
    language = os.environ.get("MKBOT_TESSERACT_LANG", "").strip()
    executable = shutil.which("tesseract")
    if os.name == "nt" and not language:
        powershell = (
            Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        )
        script = Path(__file__).with_name("windows_ocr.ps1").read_text("utf-8")
        try:
            output = _run(
                [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
                data,
                unavailable_exit=3,
            )
            result = json.loads(output)
            engine, language, text = "Windows OCR", result["language"], result["text"]
        except ValueError:
            if not executable:
                raise
            engine, language, text = _tesseract(executable, data, "")
    elif executable:
        engine, language, text = _tesseract(executable, data, language)
    else:
        raise OcrUnavailable("本机没有可用的 PDF 文字识别引擎，请安装 Tesseract 及相应语言包")
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    # 部分引擎在相邻汉字之间插入分词空格。保留行界和拉丁词之间的空格。
    text = re.sub(r"(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])", "", text)
    if len(text) > 100_000:
        raise ValueError("单页 OCR 文字超过十万字符")
    return engine, language, text


def save_in(tx, asset_id, number, observation):
    engine, language, text = observation
    tx.execute(
        "INSERT INTO pdf_transcripts(asset_id,page,engine,language,body,sha256) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(asset_id,page) DO NOTHING",
        (asset_id, number, engine, language, text, hashlib.sha256(text.encode()).hexdigest()),
    )


def section_in(tx, asset_id, number, count):
    row = tx.execute(
        "SELECT engine,language,body,sha256 FROM pdf_transcripts WHERE asset_id=? AND page=?",
        (asset_id, number),
    ).fetchone()
    if row is None:
        return None
    body = row["body"]
    if not 1 <= number <= count or hashlib.sha256(body.encode()).hexdigest() != row["sha256"]:
        raise ValueError("原页和保存的 OCR 转写无法核对")
    return ReadingSection(
        body,
        "pdf-ocr",
        0,
        len(body),
        pdf_page={"number": number, "count": count, "start": 0},
        ocr={"engine": row["engine"], "language": row["language"], "sha256": row["sha256"]},
    )
