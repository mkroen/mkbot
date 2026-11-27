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


def fact_signature(item):
    return (
        item["kind"],
        tuple(item["subjects"]),
        normalize(item["content"]),
        item["confidence"],
        item["valid_until"],
    )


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


def restates(child, parents, query_words=()):
    """仅比较已证实内容派生的父记录，范围依赖不能证明是复述。"""
    reports = ("fact", "preference", "experience", "current_state")
    if not parents or child["kind"] not in reports:
        return False
    if set(child["source_refs"]) != {ref for parent in parents for ref in parent["source_refs"]}:
        return False
    own = child["kind"] == "experience" and child["subjects"] == ["self"]
    for parent in parents:
        same_type = (parent["kind"], parent["subjects"], parent["confidence"]) == (
            child["kind"],
            child["subjects"],
            child["confidence"],
        )
        if parent["valid_until"] != child["valid_until"] or not (
            same_type or own and parent["kind"] in reports
        ):
            return False
    original = normalize("\n".join(parent["content"] for parent in parents))
    content = normalize(child["content"])
    if any(word in content and word not in original for word in query_words):
        return False
    # 同一份材料可以谈到多件事。每个子句都应有原文线索。
    clauses = (terms(part) for part in re.split(r"[。！？!?，,；;\n]+", content))
    return all(not clause or any(word in original for word in clause) for clause in clauses)
