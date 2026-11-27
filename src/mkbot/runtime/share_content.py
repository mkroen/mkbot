"""用已登记的记忆版本识别分享事项。频率记录只保留指纹。"""

import json
import re
from hashlib import sha256

from mkbot.domain.errors import ContextInvalidated
from mkbot.memory.retrieval import fact_signature, normalize, restates, terms
from mkbot.storage.database import encode


def fingerprint(value):
    return sha256(encode(value).encode()).hexdigest()


def fixed_details(text):
    text = re.sub(r"(?:星期|礼拜)([一二三四五六日天])", r"周\1", normalize(text))
    text = re.sub(r"(?:本|这|this\s+)(?:个)?(?:周|星期|礼拜|week\b)", "本周", text)
    return set(
        re.findall(
            r"周[一二三四五六日天]|本周|今天|明天|昨天|后天|下周|上周|\d+(?:[.:/-]\d+)*"
            r"|[一二三四五六七八九十百千万]+(?=[年月日天时点个份元])"
            r"|取消|[不未没无]|\b(?:not|never|without|cancelled|canceled)\b",
            text,
        )
    )


def adds_source_detail(tx, record, parents):
    previous = set().union(*(terms(r["content"]) for r in parents))
    extra = set(terms(record["content"])) - previous
    if not extra:
        return False
    for row in tx.execute(
        "SELECT coalesce(s.content,json_extract(e.payload,'$.text'),"
        "json_extract(t.result,'$.data.text')) "
        "FROM memory_sources s LEFT JOIN events e ON s.kind='event' AND e.id=substr(s.id,7) "
        "LEFT JOIN tool_calls t ON t.id=substr(s.id,6) AND s.kind='tool_report' "
        "AND t.tool IN ('reader__read','reader__cite') "
        "WHERE s.id IN (SELECT value FROM json_each(?)) "
        "AND NOT EXISTS(SELECT 1 FROM memory_suppression f WHERE f.source_id=s.id)",
        (encode(record["source_refs"]),),
    ):
        clauses = [
            set(terms(part))
            for part in re.split(r"[。！？!?，,；;\n]+", row[0] or "")
            if part.strip()
        ]
        if len(clauses) < 2:
            continue
        shared_words = set()
        seen = set()
        for words in clauses:
            shared_words.update(seen & words)
            seen.update(words)
        for words in clauses:
            distinctive = words - shared_words
            if distinctive & extra and not distinctive & previous:
                return True
    return False


def claims_in(tx, refs):
    """恢复创建子记忆时实际存在的父版本。相同时钟下也以版本写入顺序为准。"""
    versions = {}
    parents = {}
    pending = [(ref["id"], ref["revision"]) for ref in refs]
    while pending:
        key = pending.pop()
        if key in versions:
            continue
        row = tx.execute(
            "SELECT v.rowid,v.snapshot,first.rowid AS first_id,first.snapshot AS first_record "
            "FROM memory_versions v LEFT JOIN memory_versions first ON first.memory_id=v.memory_id "
            "AND first.revision=1 WHERE v.memory_id=? AND v.revision=?",
            key,
        ).fetchone()
        if not row:
            versions[key] = (0, None)
            continue
        snapshot = json.loads(row["snapshot"])
        snapshot["source_refs"] = snapshot.get("evidence_refs", snapshot["source_refs"])
        versions[key] = (row["rowid"], snapshot)
        if not row["first_record"] or (
            key[1] != 1
            and fact_signature(snapshot) != fact_signature(json.loads(row["first_record"]))
        ):
            continue
        ancestry = tx.execute(
            "SELECT d.parent_id,(SELECT v.revision FROM memory_versions v "
            "WHERE v.memory_id=d.parent_id "
            "AND v.rowid<? ORDER BY v.rowid DESC LIMIT 1) AS revision FROM memory_derivations d "
            "WHERE d.child_id=? AND d.kind='content'",
            (row["first_id"], key[0]),
        ).fetchall()
        if ancestry and all(r["revision"] is not None for r in ancestry):
            parents[key] = [(r["parent_id"], r["revision"]) for r in ancestry]
            pending.extend(parents[key])
    claims = {}
    for key in sorted(versions, key=lambda key: versions[key][0]):
        _, record = versions[key]
        bases = parents.get(key, [])
        records = [versions[base][1] for base in bases]
        if (
            record
            and bases
            and all(records)
            and restates(record, records)
            and (
                fixed_details(record["content"])
                == fixed_details(" ".join(r["content"] for r in records))
            )
            and not adds_source_detail(tx, record, records)
        ):
            claims[key] = set().union(*(claims[base] for base in bases))
        else:
            claims[key] = {fingerprint(fact_signature(record) if record else ("revision", *key))}
    return {r["id"]: sorted(claims[r["id"], r["revision"]]) for r in refs}


def migrate_shares(tx):
    tx.execute("ALTER TABLE outreach_requests ADD COLUMN share_claims TEXT NOT NULL DEFAULT '{}'")
    tx.execute(
        "ALTER TABLE outreach_requests ADD COLUMN merged_into TEXT REFERENCES outreach_requests(id)"
    )
    tx.execute("ALTER TABLE outreach_runs ADD COLUMN comparison_refs TEXT")
    tx.execute(
        "CREATE TABLE outreach_proposal_aliases(request_key TEXT PRIMARY KEY,"
        "fingerprint TEXT NOT NULL, request_id TEXT NOT NULL REFERENCES outreach_requests(id))"
    )
    tx.execute(
        "CREATE TABLE outreach_claim_matches(claim TEXT PRIMARY KEY, equivalent_to TEXT NOT NULL, "
        "activity_id TEXT NOT NULL REFERENCES activities(id))"
    )
    tx.execute(
        "CREATE INDEX outreach_target_time ON outreach_requests(conversation_id,kind,created_at)"
    )
    for row in tx.execute(
        "SELECT id,memories FROM outreach_requests r WHERE kind='share' AND status!='invalidated'"
    ):
        tx.execute(
            "UPDATE outreach_requests SET share_claims=? WHERE id=?",
            (encode(claims_in(tx, json.loads(row["memories"]))), row["id"]),
        )


class ShareClaims:
    """沿已确认的同义关系还原事项。等同判断只影响分享，不修改人物记忆。"""

    def __init__(self, tx):
        self.tx = tx
        self.links = {}

    def resolve(self, keys):
        result, visited = set(), set()
        pending = list(keys)
        while pending:
            key = pending.pop()
            if key in visited:
                continue
            visited.add(key)
            if key not in self.links:
                row = self.tx.execute(
                    "SELECT equivalent_to FROM outreach_claim_matches WHERE claim=?", (key,)
                ).fetchone()
                self.links[key] = json.loads(row[0]) if row else []
            if self.links[key]:
                pending.extend(self.links[key])
            else:
                result.add(key)
        return result

    def contents(self, stored):
        return self.resolve(key for keys in json.loads(stored).values() for key in keys)

    def match(self, current, earlier, activity_id):
        left = self.resolve(current)
        right = self.resolve(earlier)
        if left == right:
            return
        if set(current) != left:
            raise ValueError("此陈述已有另一份等同记录，保留先前核对结果")
        if len(left) != 1 or left & right or not right:
            raise ValueError("复合事项需要逐条核对，不能把其中的不同事实合成一条")
        (key,) = left
        self.tx.execute(
            "INSERT INTO outreach_claim_matches VALUES(?,?,?)",
            (key, encode(sorted(right)), activity_id),
        )
        self.links[key] = sorted(right)


def comparable(left, right):
    reports = {"fact", "preference", "experience", "current_state"}
    if left["valid_until"] != right["valid_until"] or (
        fixed_details(left["content"]) != fixed_details(right["content"])
    ):
        return False
    if left["kind"] == right["kind"] and left["subjects"] == right["subjects"]:
        return left["confidence"] == right["confidence"]
    return (
        left["kind"] in reports
        and right["kind"] in reports
        and "inferred" not in (left["confidence"], right["confidence"])
        and any(r["kind"] == "experience" and r["subjects"] == ["self"] for r in (left, right))
    )


def _comparison_item(record, number, possible):
    return {
        key: record[key] for key in ("kind", "subjects", "confidence", "valid_until", "content")
    } | {"number": number, "compare_with": possible}


def comparison_items(tx, memory, request, sources, since, frozen):
    """只向模型提供目标受众能使用的完整陈述。旧对象、内部理由和投递正文留在原会话。"""
    if frozen is not None:
        allowed = json.loads(frozen)
        visible = []
        for number, saved in enumerate(allowed, 1):
            record = memory._row(tx, saved["id"])
            if record["revision"] != saved["revision"] or not memory._usable(
                record, request["conversation_id"]
            ):
                raise ContextInvalidated("本轮对照资料已失效，需要重新评估")
            visible.append(_comparison_item(record, number, saved["compare_with"]))
        return visible, allowed
    claims = json.loads(request["share_claims"])
    if not claims:
        return [], []
    index = ShareClaims(tx)
    selectable = {
        s["id"]: s
        for s in sources
        if len(s["content"]) <= 1500 and len(index.resolve(claims[s["id"]])) == 1
    }
    if not selectable:
        return [], []
    incoming_terms = set().union(*(terms(s["content"]) for s in selectable.values()))
    incoming_refs = set().union(*(s["evidence_refs"] for s in selectable.values()))
    seen, choices = set(), []
    for entry in tx.execute(
        "SELECT m.id AS mid,h.share_claims FROM outreach_requests h JOIN json_each(h.memories) j "
        "JOIN memories m ON m.id=json_extract(j.value,'$.id') "
        "AND m.revision=json_extract(j.value,'$.revision') "
        "LEFT JOIN deliveries d ON d.id=h.delivery_id "
        "WHERE h.rowid<(SELECT rowid FROM outreach_requests WHERE id=?) AND h.share_claims!='{}' "
        "AND h.status NOT IN ('cancelled','expired','invalidated','merged') AND "
        "(h.created_at>? OR d.sent_at>? OR d.status IN ('sending','unknown')) "
        "AND m.status='active' AND length(m.content)<=1500 "
        "AND EXISTS(SELECT 1 FROM json_each(m.use_scope) WHERE value IN ('*',?)) "
        "AND EXISTS(SELECT 1 FROM json_each(m.disclosure_scope) WHERE value IN ('*',?)) "
        "ORDER BY h.rowid DESC",
        (request["id"], since, since, request["conversation_id"], request["conversation_id"]),
    ):
        mid = entry["mid"]
        if mid in seen or mid in claims:
            continue
        seen.add(mid)
        record = memory._row(tx, mid)
        if not memory._usable(record, request["conversation_id"]):
            continue
        earlier_keys = json.loads(entry["share_claims"])[mid]
        existing = index.resolve(earlier_keys)
        possible = [
            key
            for key, s in selectable.items()
            if index.resolve(claims[key]) != existing and comparable(s, record)
        ]
        if possible:
            words = set(terms(record["content"]))
            score = (
                bool(incoming_refs.intersection(record["evidence_refs"])),
                len(words & incoming_terms) / max(1, len(words)),
            )
            choices.append((score, record, earlier_keys, possible))
    visible, allowed = [], []
    for _, record, earlier_keys, possible in sorted(choices, key=lambda c: c[0], reverse=True):
        if len(visible) >= 6:
            break
        item = _comparison_item(record, len(visible) + 1, possible)
        if len(encode([*visible, item])) > 4800:
            continue
        visible.append(item)
        allowed.append(
            {
                "id": record["id"],
                "revision": record["revision"],
                "claims": earlier_keys,
                "compare_with": possible,
            }
        )
    return visible, allowed


def delivery_groups(tx, request, deliveries):
    """相同事项按接收对象占用额度。在途与未知回执优先于该对象较早的确认记录。"""
    index = ShareClaims(tx)
    keys = index.contents(request["share_claims"]) or {request["content_key"]}
    groups = {key: {} for key in keys}
    last_received = None
    for delivery in deliveries:
        if delivery["kind"] != "share":
            continue
        charged = index.contents(delivery["share_claims"])
        if not charged and delivery["content_key"] == request["content_key"]:
            charged = keys
        shared = keys & charged
        cid = delivery["conversation_id"]
        if shared and cid == request["conversation_id"] and delivery["status"] == "sent":
            last_received = max(last_received or "", delivery["sent_at"])
        for key in shared:
            prior = groups[key].get(cid)
            if (
                not prior
                or prior["status"] == "sent"
                and (delivery["status"] != "sent" or delivery["sent_at"] > prior["sent_at"])
            ):
                groups[key][cid] = delivery
    return [group.values() for group in groups.values() if group], last_received
