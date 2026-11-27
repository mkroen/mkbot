"""角色手记与自我延续（Octopus 风格）：随笔、思考、待续线索与给醒后自己的留言。"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import Field, field_validator

from mkbot.domain.errors import NotFound
from mkbot.domain.models import StrictModel
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.storage.database import encode

if TYPE_CHECKING:
    from mkbot.runtime.kernel import Kernel

NoteKind = Literal["diary", "thought", "thread", "wakeup_note"]
NoteStatus = Literal["open", "done", "archived"]


class JournalWrite(StrictModel):
    kind: NoteKind = "thought"
    title: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=4000)
    mood: str = Field(default="", max_length=40)
    tags: list[str] = Field(default_factory=list, max_length=8)

    @field_validator("title", "content", "mood")
    @classmethod
    def strip_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("title", "content")
    @classmethod
    def nonempty(cls, value: str) -> str:
        if not value:
            raise ValueError("标题和正文不能为空")
        return value

    @field_validator("tags")
    @classmethod
    def clean_tags(cls, value: list[str]) -> list[str]:
        cleaned = []
        for item in value:
            tag = item.strip()[:32]
            if tag and tag not in cleaned:
                cleaned.append(tag)
        return cleaned


class JournalResolve(StrictModel):
    note_id: str = Field(min_length=1, max_length=80)
    status: Literal["done", "archived"] = "done"
    closing_note: str = Field(default="", max_length=1000)


class JournalService:
    def __init__(self, kernel: Kernel) -> None:
        self.k, self.db, self.clock = kernel, kernel.db, kernel.clock

    @staticmethod
    def _decode(row) -> dict:
        data = dict(row)
        data["tags"] = json.loads(data["tags"]) if data.get("tags") else []
        return data

    def write(self, entry: JournalWrite, *, activity_id: str | None = None) -> dict:
        note_id = str(uuid4())
        now = timestamp(self.clock.now())
        status = "open" if entry.kind in ("thread", "wakeup_note") else "done"
        with self.db.transaction() as tx:
            tx.execute(
                "INSERT INTO character_journal"
                "(id,kind,title,content,mood,tags,status,activity_id,closing_note,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,'',?,?)",
                (
                    note_id,
                    entry.kind,
                    entry.title,
                    entry.content,
                    entry.mood,
                    encode(entry.tags),
                    status,
                    activity_id,
                    now,
                    now,
                ),
            )
            audit(
                tx,
                "journal.written",
                note_id,
                {"kind": entry.kind, "title": entry.title, "activity_id": activity_id},
                now,
            )
        return self.get(note_id)

    def get(self, note_id: str) -> dict:
        rows = self.db.rows("SELECT * FROM character_journal WHERE id=?", (note_id,))
        if not rows:
            raise NotFound("手记条目不存在")
        return self._decode(rows[0])

    def list(
        self,
        *,
        kind: NoteKind | None = None,
        status: NoteStatus | None = None,
        limit: int = 20,
    ) -> list[dict]:
        clauses = []
        params: list = []
        if kind:
            clauses.append("kind=?")
            params.append(kind)
        if status:
            clauses.append("status=?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        params.append(max(1, min(limit, 100)))
        rows = self.db.rows(
            f"SELECT * FROM character_journal {where}ORDER BY updated_at DESC,rowid DESC LIMIT ?",
            tuple(params),
        )
        return [self._decode(row) for row in rows]

    def resolve(self, request: JournalResolve) -> dict:
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            changed = tx.execute(
                "UPDATE character_journal SET status=?,closing_note=?,updated_at=? WHERE id=?",
                (request.status, request.closing_note.strip(), now, request.note_id),
            ).rowcount
            if not changed:
                raise NotFound("手记条目不存在")
            audit(
                tx,
                "journal.resolved",
                request.note_id,
                {"status": request.status},
                now,
            )
        return self.get(request.note_id)

    def delete(self, note_id: str) -> dict:
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            changed = tx.execute("DELETE FROM character_journal WHERE id=?", (note_id,)).rowcount
            if not changed:
                raise NotFound("手记条目不存在")
            audit(tx, "journal.deleted", note_id, {}, now)
        return {"deleted": True, "id": note_id}

    def for_context(self, activity: dict) -> dict | None:
        """仅在角色自主活动（空闲/自主计划）中注入自己的未完线索、醒后便签和近期随笔。"""
        if activity.get("conversation_id") is not None:
            return None
        if activity.get("kind") not in ("idle", "plan_step"):
            return None
        open_notes = self.list(status="open", limit=6)
        recent_diary = [
            item for item in self.list(limit=6) if item["kind"] in ("diary", "thought")
        ][:3]
        if not open_notes and not recent_diary:
            return None
        return {
            "open_threads_and_wakeup_notes": [
                {
                    "id": item["id"],
                    "kind": item["kind"],
                    "title": item["title"],
                    "content": item["content"][:600],
                    "tags": item["tags"],
                    "updated_at": item["updated_at"],
                }
                for item in open_notes
            ],
            "recent_diary": [
                {
                    "id": item["id"],
                    "kind": item["kind"],
                    "title": item["title"],
                    "content": item["content"][:400],
                    "mood": item["mood"],
                    "created_at": item["created_at"],
                }
                for item in recent_diary
            ],
        }
