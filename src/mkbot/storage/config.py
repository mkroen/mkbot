"""配置采用显式版本更新；回滚创建新版本，保留真实历史。"""

import json
import re
from typing import Any

from mkbot.domain.errors import Conflict, NotFound
from mkbot.runtime.clock import Clock, timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.storage.database import Database, encode


def compare_versions(before, after, current_revision, *, offset=0, limit=50, normalize=None):
    """路径按 JSON Pointer 编码。缺失字段和显式 null 保持可区分。"""

    def walk(old, new, path):
        if isinstance(old, dict) and isinstance(new, dict):
            for key in sorted(old.keys() | new.keys()):
                part = key.replace("~", "~0").replace("/", "~1")
                child = f"{path}/{part}"
                if key not in old:
                    yield {"path": child, "kind": "added", "after": new[key]}
                elif key not in new:
                    yield {"path": child, "kind": "removed", "before": old[key]}
                else:
                    yield from walk(old[key], new[key], child)
        elif isinstance(old, list) and isinstance(new, list):
            for i in range(max(len(old), len(new))):
                child = f"{path}/{i}"
                if i >= len(old):
                    yield {"path": child, "kind": "added", "after": new[i]}
                elif i >= len(new):
                    yield {"path": child, "kind": "removed", "before": old[i]}
                else:
                    yield from walk(old[i], new[i], child)
        elif type(old) is not type(new) or old != new:
            yield {"path": path, "kind": "changed", "before": old, "after": new}

    target = after["content"]
    preview = {}
    if normalize:
        try:
            target = normalize(target)
        except ValueError:
            preview["can_restore"] = False
        else:
            preview["can_restore"] = True
            preview["normalized"] = encode(target) != encode(after["content"])
    changes, total = [], 0
    for change in walk(before["content"], target, ""):
        if offset <= total < offset + limit:
            changes.append(change)
        total += 1
    return {
        "from_revision": before["revision"],
        "to_revision": after["revision"],
        "current_revision": current_revision,
        "changes": changes,
        "total": total,
        "next_offset": offset + len(changes) if offset + len(changes) < total else None,
        **preview,
    }


class ConfigStore:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db, self.clock = db, clock

    def get(self, name: str, revision: int | None = None) -> dict:
        rows = self.db.rows(
            "SELECT name,revision,content,created_at FROM config_revisions WHERE name=? "
            + ("AND revision=? " if revision is not None else "")
            + "ORDER BY revision DESC LIMIT 1",
            (name, revision) if revision is not None else (name,),
        )
        if not rows:
            raise NotFound("配置版本不存在")
        return rows[0] | {"content": json.loads(rows[0]["content"])}

    def put(
        self,
        name: str,
        content: dict[str, Any],
        expected_revision: int,
        *,
        restored_from: int | None = None,
    ) -> dict:
        if not name or len(name) > 100 or expected_revision < 0:
            raise ValueError("配置名称或期望版本无效")
        payload = encode(content)
        if len(payload.encode()) > 256_000:
            raise ValueError("配置内容过大")
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            latest = tx.execute(
                "SELECT coalesce(max(revision),0) FROM config_revisions WHERE name=?", (name,)
            ).fetchone()[0]
            if latest != expected_revision:
                raise Conflict("配置已经被修改，请重新读取后合并")
            if restored_from is not None:
                current = self.get(name, latest)
                if encode(current["content"]) == payload:
                    return current
            tx.execute(
                "INSERT INTO config_revisions(name,revision,content,created_at,restored_from) "
                "VALUES(?,?,?,?,?)",
                (name, latest + 1, payload, now, restored_from),
            )
            detail = {"revision": latest + 1}
            if restored_from is not None:
                detail["restored_from"] = restored_from
            audit(tx, "config.changed", name, detail, now)
        return self.get(name, latest + 1)

    def history(self, name: str) -> list[dict]:
        return self.db.rows(
            "SELECT name,revision,created_at,restored_from FROM config_revisions WHERE name=? "
            "ORDER BY revision DESC",
            (name,),
        )

    def heads(self):
        return self.db.rows(
            "SELECT name,max(revision) AS revision FROM config_revisions "
            "GROUP BY name ORDER BY name"
        )

    def compare(self, name, source, target, offset, limit, *, normalize=None):
        return compare_versions(
            self.get(name, source),
            self.get(name, target),
            self.get(name)["revision"],
            offset=offset,
            limit=limit,
            normalize=normalize,
        )

    def restore(self, name, revision, expected_revision, validate):
        source = self.get(name, revision)
        checked = validate(name, source["content"])
        return self.put(name, checked, expected_revision, restored_from=revision)

    def for_activity(self, activity_id, name):
        rows = self.db.rows(
            "SELECT persona_revision,models_revision FROM activity_config_versions "
            "WHERE activity_id=?",
            (activity_id,),
        )
        return self.get(name, rows[0][name + "_revision"] if rows else None)

    def adopt_routes_in(self, tx, activity_id, revision):
        current = self.get("models")["revision"]
        if revision != current:
            raise Conflict("模型配置又有新版本，请刷新后核对")
        row = tx.execute(
            "SELECT a.status,b.models_revision FROM activities a "
            "LEFT JOIN activity_config_versions b "
            "ON b.activity_id=a.id WHERE a.id=?",
            (activity_id,),
        ).fetchone()
        if not row:
            raise NotFound("活动不存在")
        if (
            row["status"] not in ("queued", "waiting", "paused", "interrupted")
            or tx.execute(
                "SELECT 1 FROM work WHERE activity_id=? AND status IN ('running','unknown')",
                (activity_id,),
            ).fetchone()
        ):
            raise Conflict("请在活动暂停并核对在途工作后切换模型路由")
        if row["models_revision"] == revision:
            return
        if row["models_revision"] is None:
            self._bind_activity_in(tx, activity_id)
        previous = self.for_activity(activity_id, "models")["revision"]
        if previous != revision:
            tx.execute(
                "UPDATE activity_config_versions SET models_revision=? WHERE activity_id=?",
                (revision, activity_id),
            )
            audit(
                tx,
                "config.activity_routes_changed",
                activity_id,
                {"previous_revision": previous, "models_revision": revision},
                timestamp(self.clock.now()),
            )

    def bind_activity(self, activity_id):
        with self.db.transaction() as tx:
            self._bind_activity_in(tx, activity_id)

    def _bind_activity_in(self, tx, activity_id):
        if tx.execute(
            "SELECT 1 FROM activity_config_versions WHERE activity_id=?", (activity_id,)
        ).fetchone():
            return
        activity = tx.execute(
            "SELECT kind,checkpoint FROM activities WHERE id=?", (activity_id,)
        ).fetchone()
        messages = json.loads(activity["checkpoint"]).get("agent", {}).get("messages", [])
        persona = self._checkpoint_persona(tx, activity["kind"], messages)
        if persona is None:
            persona = self.get("persona")["revision"]
        old = tx.execute(
            "SELECT m.route_revision FROM model_calls m JOIN config_revisions c "
            "ON c.name='models' AND c.revision=m.route_revision WHERE m.activity_id=? "
            "ORDER BY m.rowid DESC LIMIT 1",
            (activity_id,),
        ).fetchone()
        models = old[0] if old else self.get("models")["revision"]
        tx.execute(
            "INSERT INTO activity_config_versions VALUES(?,?,?)", (activity_id, persona, models)
        )
        audit(
            tx,
            "config.activity_bound",
            activity_id,
            {"persona_revision": persona, "models_revision": models},
            timestamp(self.clock.now()),
        )

    @staticmethod
    def _checkpoint_persona(tx, kind, messages):
        """v28 的检查点保留了已发送的提示。仅采用能核对到历史配置正文的版本号。"""
        if not messages or messages[0].get("role") != "system":
            return None
        if kind == "memory_consolidation":
            if len(messages) < 2 or messages[1].get("role") != "user":
                return None
            try:
                snapshot = json.loads(messages[1]["content"])["persona"]
                revision = snapshot["revision"]
                content = encode(snapshot["content"])
            except (KeyError, TypeError, ValueError):
                return None
            if type(revision) is not int or not 1 <= revision <= 2**63 - 1:
                return None
        else:
            system = messages[0].get("content", "")
            match = re.search(r"\n角色配置（版本 ([1-9][0-9]{0,17})）：\n", system)
            if not match:
                return None
            revision = int(match[1])
            content = system[match.end() :].partition("\n")[0]
        saved = tx.execute(
            "SELECT content FROM config_revisions WHERE name='persona' AND revision=?", (revision,)
        ).fetchone()
        return revision if saved and saved[0] == content else None
