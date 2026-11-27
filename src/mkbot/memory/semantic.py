"""按当前活动的受众增量索引。索引是原记录的派生数据，检索仍通过原有来源和权限检查。"""

import asyncio
import math

from mkbot.domain.errors import BudgetExceeded, NotFound
from mkbot.models.contracts import ModelUnavailable
from mkbot.models.embedding_gateway import fingerprint
from mkbot.models.embeddings import unpack_vector

MAX_INPUT_BYTES = 64_000


class SemanticMemory:
    def __init__(self, kernel):
        self.k = kernel
        self.gateway = kernel.models.embeddings
        self.lock = asyncio.Lock()

    def _guard(self, tx, aid, check):
        self.k.lifecycle.check_admission(tx, aid)
        self.k.assert_context_in(tx, aid)
        activity = tx.execute(
            "SELECT pause_requested,root_id FROM activities WHERE id=?", (aid,)
        ).fetchone()
        if (
            activity["pause_requested"]
            or tx.execute("SELECT phase FROM characters WHERE id='main'").fetchone()[0]
            == "winding_down"
        ):
            raise ModelUnavailable("活动正在让出前台，使用关键词", wait_for_routes=True)
        remaining = None
        if tx.execute(
            "SELECT 1 FROM run_guards WHERE root_id=? AND paused_at IS NULL", (activity["root_id"],)
        ).fetchone():
            root = activity["root_id"]
            limits = self.k.root_budgets.limits_in(tx, root)
            remaining = self.k.root_budgets.seconds_left_in(tx, root, limits["seconds"])
        if check:
            check(tx)
        return remaining

    def query_in(self, tx, aid, query, subjects=None, *, audience=None):
        if not aid or not query.strip():
            return None
        if audience is not None and self.k.memory._audience(tx, aid) != audience:
            return None
        binding = self.gateway.binding(aid)
        if not binding or not self.gateway.current(binding):
            return None
        found = tx.execute(
            "SELECT vector FROM memory_query_vectors "
            "WHERE activity_id=? AND query_hash=? AND space=?",
            (aid, fingerprint([query, sorted(subjects or [])]), binding.space),
        ).fetchone()
        return (binding, unpack_vector(found[0])) if found else None

    @staticmethod
    def similarity_in(tx, prepared, item):
        binding, query = prepared
        row = tx.execute(
            "SELECT vector FROM memory_vectors WHERE memory_id=? AND revision=? AND space=?",
            (item["id"], item["revision"], binding.space),
        ).fetchone()
        if not row:
            return None
        cosine = max(-1.0, min(1.0, math.sumprod(query, unpack_vector(row[0]))))
        return round(cosine, 6) if cosine >= binding.route.min_similarity else None

    async def prepare(self, aid, query, *, subjects=None, check=None, leave_attempt=True):
        binding = self.gateway.binding(aid)
        if not binding or not query.strip():
            return "未启用" if not binding else "没有查询词"
        if len(query.encode("utf-8")) > MAX_INPUT_BYTES:
            return "查询超过向量请求大小，使用关键词"
        if not self.gateway.current(binding):
            return "向量配置已变化，使用关键词"
        if self.lock.locked():
            return "向量服务正处理其他检索，使用关键词"
        async with self.lock:
            try:
                return await self._prepare(aid, query, subjects, binding, check, leave_attempt)
            except (ModelUnavailable, BudgetExceeded) as exc:
                return str(exc)

    async def _prepare(self, aid, query, subjects, binding, check, leave_attempt):
        k, qhash = self.k, fingerprint([query, sorted(subjects or [])])
        with k.db.read() as tx:
            self._guard(tx, aid, check)
            if self.query_in(tx, aid, query, subjects):
                return "已复用本活动的查询向量"
            audience = k.memory._audience(tx, aid)
            refresh = tx.execute(
                "SELECT g.context_refreshes FROM run_guards g JOIN activities a "
                "ON a.root_id=g.root_id WHERE a.id=?",
                (aid,),
            ).fetchone()
            records = k.memory.ranked_in(tx, audience, "", subjects=subjects)
            if not records:
                return "当前受众没有可索引记忆"
            batch = []
            total = len(query.encode("utf-8"))
            for row in records:
                if tx.execute(
                    "SELECT 1 FROM memory_vectors WHERE memory_id=? AND revision=? AND space=?",
                    (row["id"], row["revision"], binding.space),
                ).fetchone():
                    continue
                size = len(row["content"].encode("utf-8"))
                if total + size > MAX_INPUT_BYTES:
                    continue
                batch.append(row)
                total += size
                if len(batch) == binding.route.batch_size:
                    break
        refs = [(row["id"], row["revision"]) for row in batch]
        identity = [binding.space, qhash, refs]
        if refresh and refresh[0]:
            identity.append(refresh[0])
        key = "memory-vector:" + fingerprint(identity)
        await self.encode(
            aid,
            binding,
            audience,
            batch,
            key,
            query=query,
            qhash=qhash,
            check=check,
            leave_attempt=leave_attempt,
        )
        return "已使用语义检索"

    def record_in(self, tx, audience, memory_id, revision):
        try:
            row = self.k.memory._row(tx, memory_id)
        except NotFound:
            return None
        if (
            row["revision"] == revision
            and row["tier"] in ("recent", "long")
            and self.k.memory._usable(row, audience)
        ):
            return row
        return None

    async def encode(
        self,
        aid,
        binding,
        audience,
        batch,
        key,
        *,
        query=None,
        qhash=None,
        check=None,
        dispatch_check=None,
        indexed=None,
        leave_attempt=False,
        retry_receipt=None,
    ):
        refs = [(row["id"], row["revision"]) for row in batch]
        texts = [row["content"] for row in batch]
        if query is not None:
            texts.insert(0, query)

        def guard(tx):
            remaining = self._guard(tx, aid, check)
            if dispatch_check:
                dispatch_check(tx)
            if not self.gateway.current(binding) or any(
                not self.record_in(tx, audience, mid, rev) for mid, rev in refs
            ):
                raise ModelUnavailable("待索引记忆或路由已变更")
            return remaining

        def store(tx, result):
            if query is not None:
                self._guard(tx, aid, check)
            else:
                # 已经收件的后台请求可在准备入睡或让出执行槽时结算。
                self.k.assert_context_in(tx, aid)
                if check:
                    check(tx)
            sizes = {len(v) for v in result.vectors}
            if len(result.vectors) != len(texts) or len(sizes) != 1:
                raise ValueError("向量数量或维数不符")
            dimensions = len(result.vectors[0]) // 4
            tx.execute(
                "INSERT OR IGNORE INTO memory_vector_spaces VALUES(?,?,?)",
                (binding.space, result.served_model, dimensions),
            )
            existing = tx.execute(
                "SELECT served_model,dimensions FROM memory_vector_spaces WHERE space=?",
                (binding.space,),
            ).fetchone()
            if tuple(existing) != (result.served_model, dimensions):
                raise ValueError("同一索引版本的返回模型或维数已变")
            count = 0
            vectors = result.vectors[1:] if query is not None else result.vectors
            for (mid, revision), value in zip(refs, vectors, strict=True):
                if self.record_in(tx, audience, mid, revision):
                    tx.execute(
                        "INSERT INTO memory_vectors VALUES(?,?,?,?) ON CONFLICT(memory_id) "
                        "DO UPDATE SET revision=excluded.revision,space=excluded.space,"
                        "vector=excluded.vector",
                        (mid, revision, binding.space, value),
                    )
                    count += 1
            if indexed:
                indexed(tx, count)
            if query is not None and count == len(refs):
                tx.execute(
                    "INSERT OR REPLACE INTO memory_query_vectors VALUES(?,?,?,?)",
                    (aid, qhash, binding.space, result.vectors[0]),
                )

        await self.gateway.run(
            aid,
            key,
            binding,
            texts,
            guard=guard,
            store=store,
            leave_attempt=leave_attempt,
            retry_receipt=retry_receipt,
        )
