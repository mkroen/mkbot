"""按已登记的用途展示依赖和修改影响，不推测模型实际的语义依赖。"""

from mkbot.storage.database import encode


class MemoryDependencies:
    def __init__(self, memory):
        self.memory, self.db = memory, memory.db

    def _memories(self, tx, ids):
        return [
            dict(row)
            for row in tx.execute(
                "SELECT id,revision,kind,status,content FROM memories WHERE id IN "
                "(SELECT value FROM json_each(?)) ORDER BY updated_at DESC,id LIMIT 50",
                (encode(sorted(ids)),),
            )
        ]

    def inspect(self, memory_id):
        with self.db.read() as tx:
            record = self.memory._row(tx, memory_id)
            parents = [
                dict(row)
                for row in tx.execute(
                    "SELECT m.id,m.revision,m.kind,m.status,m.content,d.kind AS dependency_kind "
                    "FROM memory_derivations d JOIN memories m ON m.id=d.parent_id "
                    "WHERE d.child_id=? ORDER BY m.id LIMIT 50",
                    (memory_id,),
                )
            ]
            children = [
                dict(row)
                for row in tx.execute(
                    "SELECT m.id,m.revision,m.kind,m.status,m.content,d.kind AS dependency_kind "
                    "FROM memory_derivations d JOIN memories m ON m.id=d.child_id "
                    "WHERE d.parent_id=? ORDER BY m.id LIMIT 50",
                    (memory_id,),
                )
            ]
            sources = [
                dict(row)
                for row in tx.execute(
                    "SELECT e.source_id,e.role,s.kind,s.independent,"
                    "EXISTS(SELECT 1 FROM memory_suppression x WHERE x.source_id=s.id) "
                    "AS suppressed "
                    "FROM memory_evidence e JOIN memory_sources s ON s.id=e.source_id "
                    "WHERE e.memory_id=? ORDER BY e.role,e.source_id",
                    (memory_id,),
                )
            ]
            counts = {
                "parents": tx.execute(
                    "SELECT count(*) FROM memory_derivations WHERE child_id=?", (memory_id,)
                ).fetchone()[0],
                "children": tx.execute(
                    "SELECT count(*) FROM memory_derivations WHERE parent_id=?", (memory_id,)
                ).fetchone()[0],
                "content_descendants": len(
                    self.memory._descendants(tx, [memory_id], include_scope=False)
                )
                - 1,
                "all_descendants": len(self.memory._descendants(tx, [memory_id])) - 1,
                "evidence_sources": len(record["evidence_refs"]),
                "scope_sources": len(record["scope_refs"]),
                "legacy_sources": sum(s["role"] == "legacy" for s in sources),
            }
            return {
                "memory": {key: record[key] for key in ("id", "revision", "status", "content")},
                "sources": sources,
                "parents": parents,
                "children": children,
                "counts": counts,
                "related_limit": 50,
                "note": "用途来自实际写入时的引用声明，不能证明结论正确。"
                "范围依赖继续限制披露并传播遗忘；历史未分类关系保留保守处理。",
            }

    def preview_edit(self, memory_id, edit):
        with self.db.read() as tx:
            old, values, affected, sharing = self.memory._edit_plan_in(tx, memory_id, edit)
            direct = {
                row[0]
                for row in tx.execute(
                    "SELECT DISTINCT activity_id FROM memory_selections WHERE memory_id IN "
                    "(SELECT value FROM json_each(?))",
                    (encode(sorted(affected)),),
                )
            }
            activities = self.memory._activity_closure_in(tx, direct)
            rows = [
                dict(row)
                for row in tx.execute(
                    "SELECT a.id,a.kind,a.status,CASE WHEN EXISTS(SELECT 1 "
                    "FROM context_invalidations x "
                    "WHERE x.activity_id=a.id) THEN '活动依据已失效' ELSE a.goal END AS goal "
                    "FROM activities a WHERE a.id IN (SELECT value FROM json_each(?)) "
                    "ORDER BY a.updated_at DESC,a.id LIMIT 50",
                    (encode(sorted(activities)),),
                )
            ]
            return {
                "id": memory_id,
                "expected_revision": old["revision"],
                "changed_fields": sorted(values),
                "mode": "unchanged"
                if not values
                else "sharing"
                if sharing
                else "metadata"
                if set(values) <= {"tier", "importance"}
                else "content",
                "affected_memory_count": len(affected),
                "affected_activity_count": len(activities),
                "memories": self._memories(tx, affected),
                "activities": rows,
                "related_limit": 50,
                "note": "预览基于当前版本的已登记关系；保存时重新检查版本。"
                "内容/有效期变更影响内容依赖，范围变化检查全部依赖；层级与重要性不作废派生事实。"
                "当前直接读过旧版本的工作仍需重新构建，已送达消息不会撤回。",
            }
