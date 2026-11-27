"""内部会话的在途文字，随尝试结束清除。预览不进入收发、记忆或检查点。"""

import asyncio
from dataclasses import dataclass, field
from io import StringIO

from mkbot.domain.errors import AdmissionDenied, ContextInvalidated, NotFound
from mkbot.storage.database import encode


@dataclass
class _Draft:
    conversation_id: str
    activity_id: str
    text: StringIO = field(default_factory=StringIO)


class ChatPreviews:
    def __init__(self, kernel):
        self.k = kernel
        self._drafts: dict[str, _Draft] = {}
        self._listeners: dict[str, set[asyncio.Event]] = {}

    def begin(self, attempt_id, activity_id):
        rows = self.k.db.rows(
            "SELECT a.conversation_id FROM activities a JOIN chat_conversations c "
            "ON c.id=a.conversation_id JOIN scheduler_jobs j ON j.activity_id=a.id "
            "WHERE a.id=? AND a.kind='chat' AND a.origin='user' AND j.lane='chat'",
            (activity_id,),
        )
        if rows:
            self._drafts[attempt_id] = _Draft(rows[0]["conversation_id"], activity_id)

    def _wake(self, conversation_id):
        for event in self._listeners.get(conversation_id, ()):
            event.set()

    def update(self, attempt_id, text):
        if text is None:
            self.end(attempt_id)
        elif text and (draft := self._drafts.get(attempt_id)):
            if draft.text.tell() + len(text) > 200_000:
                self.end(attempt_id)
                return
            draft.text.write(text)
            self._wake(draft.conversation_id)

    def end(self, attempt_id):
        draft = self._drafts.pop(attempt_id, None)
        if draft:
            draft.text.close()
            self._wake(draft.conversation_id)

    def _frame(self, conversation_id, positions):
        drafts, current = [], {}
        for key, draft in list(self._drafts.items()):
            if draft.conversation_id != conversation_id or not draft.text.tell():
                continue
            try:
                with self.k.db.read() as tx:
                    self.k.lifecycle.check_admission(tx, draft.activity_id)
                    self.k.assert_context_in(tx, draft.activity_id)
            except (AdmissionDenied, ContextInvalidated, NotFound):
                self.end(key)
                continue
            current[key] = draft.text.tell()
            draft.text.seek(positions.get(key, 0))
            drafts.append(
                {"id": key, "activity_id": draft.activity_id, "append": draft.text.read()}
            )
        return drafts, current

    async def events(self, conversation_id):
        changed = asyncio.Event()
        listeners = self._listeners.setdefault(conversation_id, set())
        listeners.add(changed)
        positions, initial = {}, True
        try:
            while True:
                changed.clear()
                drafts, current = self._frame(conversation_id, positions)
                if initial or current != positions:
                    yield "data: " + encode({"reset": initial, "drafts": drafts}) + "\n\n"
                    initial, positions = False, current
                try:
                    # 即使供应商暂时无增量，也要及时撤回已过期或已遗忘的文字。
                    await asyncio.wait_for(changed.wait(), timeout=0.35 if positions else 15)
                except TimeoutError:
                    if not positions:
                        yield ": keep-alive\n\n"
                else:
                    await asyncio.sleep(0.04)
        finally:
            listeners.discard(changed)
            if not listeners:
                self._listeners.pop(conversation_id, None)
