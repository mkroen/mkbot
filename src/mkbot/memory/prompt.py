"""为一次实际请求分配话题、自我近况和人物画像共用的记忆名额。"""

from collections import Counter, defaultdict
from itertools import zip_longest

from mkbot.memory.retrieval import fact_signature, restates, terms
from mkbot.storage.database import encode

RECALL_HEADER = "本轮记忆选入范围（按原始来源合并）：\n"


def recollections_in(tx, items, query):
    """原记录全部入选时可省略纯复述。不同陈述者、有效期、新依据及独立推断另算。"""
    parents = defaultdict(list)
    for row in tx.execute(
        "SELECT child_id,parent_id FROM memory_derivations WHERE kind='content' "
        "AND child_id IN (SELECT value FROM json_each(?))",
        (encode(list(items)),),
    ):
        parents[row["child_id"]].append(row["parent_id"])
    links = {}
    words = terms(query)
    for child_id, parent_ids in parents.items():
        if not all(key in items for key in parent_ids):
            continue
        records = [items[key] for key in parent_ids]
        if restates(items[child_id], records, words):
            links[child_id] = parent_ids
    return links


class PromptMemories:
    def __init__(self, k, own, own_candidates, profiles, profile_candidates):
        self.k, self.own = k, own
        self.memory_limits = k.memory.settings()
        self.self_limits = k.self_context.settings()
        self.person_limits = k.relationships.settings()
        self.own_candidates = own_candidates
        self.own_ids = {r["id"] for r in own_candidates}
        self.profiles = {row["subject_id"]: row for row in profiles}
        self.profile_candidates = profile_candidates
        self.destinations = defaultdict(list)
        for subject, item, reason in profile_candidates:
            self.destinations[item["id"]].append((subject, reason))
        self.profile_counts = Counter()
        self.profile_room = self.person_limits.context_chars - min(
            2400, self.person_limits.context_chars // 3
        )
        self.own_chars = self.used_chars = 0
        self.selected = {}
        self.topic = []
        if own is not None:
            own["memories"] = []

    def _fits(self, size):
        return size + self.used_chars <= self.memory_limits.context_max_chars

    def _place(self, item, in_topic):
        key, size = item["id"], len(encode(item))
        if key in self.own_ids and self._fits(size):
            maximum = min(self.self_limits.max_memories, self.memory_limits.context_max_items - 1)
            chars = (
                min(self.memory_limits.context_max_chars, self.self_limits.max_context_chars) // 2
            )
            if len(self.own["memories"]) < maximum and self.own_chars + size <= chars:
                self.own["memories"].append(item)
                if len(encode(self.own)) <= self.self_limits.max_context_chars:
                    self.own_chars += size
                    return item
                self.own["memories"].pop()
        if in_topic and self._fits(size):
            self.topic.append(item)
            return item
        for subject, reason in self.destinations[key]:
            if self.profile_counts[subject, reason] >= (
                3 if reason else self.person_limits.profile_items
            ):
                continue
            width = min(self.profile_room, 1500)
            if width <= 0:
                continue
            snippet = item
            if len(item["content"]) > width:
                snippet = item | {"content": item["content"][:width], "truncated": True}
            if not self._fits(len(encode(snippet))):
                continue
            self.profiles[subject]["profile_and_reasons"].append(snippet)
            self.profile_counts[subject, reason] += 1
            self.profile_room -= len(snippet["content"])
            return snippet
        return None

    def select_in(self, tx, activity, query):
        memory, aid = self.k.memory, activity["id"]
        self.k.lifecycle.check_admission(tx, aid)
        memory._assert_context(tx, aid)
        topics = memory.ranked_in(
            tx,
            memory._audience(tx, aid),
            query,
            activity_id=aid,
            refresh_ids=activity["checkpoint"].get("agent", {}).get("refresh_memory_ids"),
        )
        topic_ids = {r["id"] for r in topics}
        refresh = {r["id"] for r in topics if r["recall_explanation"]["mode"] == "refresh"}
        ordered = [
            row
            for pair in zip_longest([memory.context_item(r) for r in topics], self.own_candidates)
            for row in pair
            if row is not None
        ]
        ordered.extend(item for _, item, _ in self.profile_candidates)
        items = {row["id"]: row for row in ordered}
        # 一个人物对同一记录的多次命中只保留一个名额，优先完整的原记录和有效边界。
        copies = recollections_in(tx, items, query)
        keys = sorted(
            items,
            key=lambda key: (
                items[key]["kind"] != "boundary",
                key not in refresh,
                key in copies,
            ),
        )
        refs = {ref for item in items.values() for ref in item["source_refs"]}
        source_roots = {
            s["id"]: memory.independent_key(s)
            for s in tx.execute(
                "SELECT id,kind,actor_id FROM memory_sources WHERE independent AND id IN "
                "(SELECT value FROM json_each(?))",
                (encode(sorted(refs)),),
            )
        }
        roots = {
            key: {source_roots[ref] for ref in item["source_refs"] if ref in source_roots}
            for key, item in items.items()
        }
        signatures = {key: fact_signature(item) for key, item in items.items()}
        # 同样的陈述若另有独立佐证，优先采用原先就登记了较全依据的那条记录。
        same_statement = defaultdict(list)
        for key in keys:
            same_statement[(key in refresh, key in copies, signatures[key])].append(key)
        order = {
            sig: iter(sorted(group, key=lambda key: -len(roots[key])))
            for sig, group in same_statement.items()
            if len(group) > 1
        }
        for index, key in enumerate(keys):
            siblings = order.get((key in refresh, key in copies, signatures[key]))
            if siblings is not None:
                keys[index] = next(siblings)
        seen_roots, evidence = set(), defaultdict(set)
        covered = set()
        equivalents = defaultdict(list)
        for key, signature in signatures.items():
            equivalents[signature].append(key)
        children = defaultdict(list)
        for child, parents in copies.items():
            for parent in parents:
                children[parent].append(child)

        def cover(key):
            signature = signatures[key]
            evidence[signature].update(roots[key])
            pending = [
                other for other in equivalents[signature] if roots[other] <= evidence[signature]
            ]
            pending.append(key)
            while pending:
                parent = pending.pop()
                if parent in covered:
                    continue
                covered.add(parent)
                pending.extend(
                    child
                    for child in children[parent]
                    if all(ref in covered for ref in copies[child])
                )

        # 先为独立来源留位置，再补同一原文中的其他事实。每份来源的分段回执仍各自可追溯。
        for additional in (False, True):
            for key in keys:
                if len(self.selected) >= self.memory_limits.context_max_items:
                    break
                if key in self.selected or key in covered:
                    continue
                if not additional and roots[key] <= seen_roots and items[key]["kind"] != "boundary":
                    continue
                placed = self._place(items[key], key in topic_ids)
                if placed is not None:
                    self.selected[key] = placed
                    self.used_chars += len(encode(placed))
                    seen_roots.update(roots[key])
                    # 节选之外可能正是摘要提供的细节，只有完整正文能代表其复述。
                    if not placed.get("truncated"):
                        cover(key)
        if self.own is not None and len(self.own_ids) > len(self.own["memories"]):
            self.own["more_memories_available"] = True
        memory._select_refs_in(
            tx,
            aid,
            [{"id": key, "revision": item["revision"]} for key, item in self.selected.items()],
        )
        omitted = len(items.keys() - covered - self.selected.keys())
        return {
            "selected": len(self.selected),
            "independent_sources": len(seen_roots),
            "merged_hits": len(ordered) - len(self.selected) - omitted,
            "omitted": omitted,
            "characters": self.used_chars,
        }
