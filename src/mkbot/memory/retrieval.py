"""确定性的关键词召回。分词只跨同一文字片段，不把相关度当可信度。"""

import re
import unicodedata

PARTS = re.compile(r"[a-z0-9_]+(?:\+\+|#)?|[\u3400-\u4dbf\u4e00-\u9fff]+")
LATIN = re.compile(r"[a-z0-9_]+(?:\+\+|#)?")
STOP_WORDS = {
    "a",
    "an",
    "the",
    "and",
    "or",
    "of",
    "in",
    "to",
    "is",
    "are",
    "i",
    "you",
    "my",
    "me",
    "we",
    "can",
    "what",
    "does",
    "do",
    "how",
    "about",
    "please",
    "什么",
    "怎么",
    "请问",
    "一下",
    "这个",
    "那个",
}


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def terms(text: str) -> list[str]:
    text = normalize(text)
    if len(text) > 3000:
        text = text[:1500] + " " + text[-1500:]
    result = []
    for part in PARTS.findall(text):
        if LATIN.fullmatch(part) or len(part) == 1:
            result.append(part)
        else:
            result.extend(part[index : index + 2] for index in range(len(part) - 1))
    unique = list(dict.fromkeys(term for term in result if term not in STOP_WORDS))
    return unique if len(unique) <= 128 else unique[:64] + unique[-64:]


def match(content: str, query: str, query_terms: list[str]) -> dict:
    normalized = normalize(content)
    words = set(LATIN.findall(normalized))
    matched = [
        term
        for term in query_terms
        if (term in words if LATIN.fullmatch(term) else term in normalized)
    ]
    coverage = len(matched) / len(query_terms) if query_terms else 0.0
    phrase = bool(query_terms and normalize(query) in normalized)
    return {
        "matched_terms": matched,
        "query_term_count": len(query_terms),
        "phrase_match": phrase,
        "relevance": round(coverage * 100 + 10 * phrase, 4),
    }
