"""角色休息时明确留下的个人书架原件，以及再次提示和实际打开的回执。"""

import json

from mkbot.assets.reading import MATERIALS, UNOPENED
from mkbot.domain.errors import Conflict, ContextInvalidated
from mkbot.runtime.chat_revisit import event_bindings
from mkbot.runtime.idle_opportunities import decision_tool_in
from mkbot.storage.database import encode

HEADER = "自己留下的待读原件（文件名只表示已上架）：\n"
SELF = event_bindings(None) | {"audience": "@self", "edge": None}


def with_position(row):
    data = dict(row)
    resume = data.pop("resume")
    if resume is not None:
        data["resume"] = json.loads(resume)
    elif "after_source" in data:
        del data["after_source"]
    return data


class ReadingList:
    def __init__(self, kernel):
        self.k = kernel

    def choose_in(self, tx, activity_id, invocation_key, kind, files):
        tool = "life__wait_until" if kind == "wait" else "life__sleep"
        receipt = decision_tool_in(tx, activity_id, invocation_key, tool)
        saved = tx.execute(
            "SELECT tool_id FROM reading_list_choices WHERE activity_id=?", (activity_id,)
        ).fetchone()
        if saved:
            if saved["tool_id"] == receipt["tool_id"]:
                return
            raise Conflict("本轮已有待读决定")
        if files and "reader" not in self.k.plugins.active_in(tx, "@self"):
            raise Conflict("资料阅读插件已停用")
        scope = self.k.reading._access(tx, activity_id)
        if scope["audience"] != "@self":
            raise Conflict("只有个人书架可以留下待读原件")
        bookmarks = {}
        for key in files:
            asset, anchor, resume = self._bookmark_in(tx, activity_id, receipt["id"], scope, key)
            if asset in bookmarks:
                raise Conflict("同一份待读文件只需要选一次")
            bookmarks[asset] = (anchor, resume)
        tx.execute(
            "INSERT INTO reading_list_choices(activity_id,call_id,tool_id) VALUES(?,?,?)",
            (activity_id, receipt["id"], receipt["tool_id"]),
        )
        tx.executemany(
            "INSERT INTO reading_list_items(activity_id,asset_id) VALUES(?,?)",
            [(activity_id, asset) for asset in bookmarks],
        )
        tx.executemany(
            "INSERT INTO reading_list_positions(activity_id,asset_id,after_tool,resume) "
            "VALUES(?,?,?,?)",
            [
                (activity_id, asset, anchor, resume)
                for asset, (anchor, resume) in bookmarks.items()
                if anchor is not None
            ],
        )

    def _bookmark_in(self, tx, activity_id, call_id, scope, key):
        by_receipt = key.startswith("tool:")
        args = scope | {
            "key": key.removeprefix("tool:"),
            "by_receipt": by_receipt,
            "call": call_id,
            "activity": activity_id,
        }
        # 只接受该模型决定之前已成功结束的阅读，或原样保留本次输入中的续读位置。
        read = tx.execute(
            """SELECT r.id,r.asset_id,r.passage FROM personal_read_receipts r
               JOIN audit done ON done.entity_id=r.id
                    AND done.event_type IN ('tool.finished','tool.reconciled')
                    AND json_extract(done.data,'$.status')='succeeded'
               JOIN audit sent ON sent.entity_id=:call AND sent.event_type='model.started'
               WHERE r.activity_id=:activity AND done.seq<sent.seq
               AND CASE WHEN :by_receipt THEN r.id ELSE r.asset_id END=:key
               AND NOT EXISTS (SELECT 1 FROM memory_suppression WHERE source_id='tool:'||r.id)
               ORDER BY done.seq DESC LIMIT 1""",
            args,
        ).fetchone()
        kept = tx.execute(
            """SELECT i.asset_id,p.after_tool,p.resume FROM reading_list_inputs input
               JOIN reading_list_items i
                    ON i.activity_id=input.choice_id AND i.asset_id=input.asset_id
               JOIN reading_list_choices c ON c.activity_id=i.activity_id AND c.current=1
               LEFT JOIN reading_list_positions p
                    ON p.activity_id=i.activity_id AND p.asset_id=i.asset_id
               WHERE input.call_id=:call AND i.opened_by IS NULL
               AND CASE WHEN :by_receipt THEN p.after_tool ELSE i.asset_id END=:key""",
            args,
        ).fetchone()
        if by_receipt and not (read or kept):
            raise Conflict("请选择本轮实际读过的原段回执")
        known = read or kept
        asset = known["asset_id"] if known else key
        item = self.k.reading._select(tx, activity_id, asset, scope)
        if item["url"]:
            raise Conflict("请选择个人书架上的原件")
        if read:
            resume = self.k.reading.resume_after(item, json.loads(read["passage"]))
            if resume:
                self.k.memory.select_sources_in(tx, activity_id, ["tool:" + read["id"]])
                return asset, read["id"], encode(resume)
            if by_receipt or not kept:
                raise Conflict("所选原段已到末尾。可以用本轮另一段的阅读回执留下续读位置")
        if kept:
            if kept["after_tool"]:
                self.k.memory.select_sources_in(tx, activity_id, ["tool:" + kept["after_tool"]])
            return asset, kept["after_tool"], kept["resume"]
        visible = tx.execute(
            "SELECT 1 FROM assets f WHERE f.id=:key "
            + UNOPENED
            + """
            AND (f.id IN (SELECT asset_id FROM idle_input_files WHERE call_id=:call)
                OR EXISTS (SELECT 1 FROM tool_calls t JOIN work w ON w.id=t.work_id
                    JOIN audit done ON done.entity_id=t.id
                        AND done.event_type IN ('tool.finished','tool.reconciled')
                        AND json_extract(done.data,'$.status')='succeeded'
                    JOIN audit sent ON sent.entity_id=:call AND sent.event_type='model.started'
                    JOIN json_each(t.result,'$.data.items') item
                    WHERE t.activity_id=:activity AND t.tool='reader__list'
                    AND t.status='succeeded' AND w.status='succeeded' AND done.seq<sent.seq
                    AND json_extract(item.value,'$.id')=f.id))""",
            args,
        ).fetchone()
        if not visible:
            raise Conflict("请选择本轮已提示、列过或实际读到的个人书架文件")
        return asset, None, None

    @staticmethod
    def apply_in(tx, activity_id):
        # 空清单也是一次明确选择。只在作息和调用回执均已确认的事务里替换上次选择。
        saved = tx.execute(
            """SELECT 1 FROM reading_list_choices c JOIN tool_calls t ON t.id=c.tool_id
               JOIN work w ON w.id=t.work_id WHERE c.activity_id=? AND t.status='succeeded'
               AND w.status='succeeded' AND json_extract(t.result,'$.ok')=1""",
            (activity_id,),
        ).fetchone()
        if saved:
            tx.execute("UPDATE reading_list_choices SET current=0 WHERE current=1")
            tx.execute(
                "UPDATE reading_list_choices SET current=1 WHERE activity_id=?", (activity_id,)
            )

    def pending_in(self, tx, activity_id):
        current = tx.execute(
            """SELECT c.activity_id,a.version FROM reading_list_choices c JOIN activities a
               ON a.id=c.activity_id WHERE c.current=1 AND EXISTS (
                   SELECT 1 FROM reading_list_items i
                   WHERE i.activity_id=c.activity_id AND i.opened_by IS NULL)"""
        ).fetchone()
        if not current or "reader" not in self.k.plugins.active_in(tx, "@self"):
            return []
        rows = tx.execute(
            """SELECT f.id AS asset_id,substr(f.name,1,100) AS name,f.source_ref,p.resume
               FROM reading_list_items i JOIN assets f ON f.id=i.asset_id
               LEFT JOIN reading_list_positions p USING(activity_id,asset_id)
               WHERE i.activity_id=:choice AND i.opened_by IS NULL AND i.asset_id IN
               (SELECT f.id """
            + MATERIALS
            + ") ORDER BY i.rowid",
            SELF | {"choice": current["activity_id"]},
        ).fetchall()
        if rows:
            try:
                self.k.memory.select_activity_in(
                    tx, current["activity_id"], activity_id, current["version"]
                )
            except ContextInvalidated:
                return []
            self.k.memory.select_sources_in(tx, activity_id, [r["source_ref"] for r in rows])
        pending = []
        for r in rows:
            item = with_position(r)
            del item["source_ref"]
            pending.append(item | {"choice_id": current["activity_id"]})
        return pending

    def for_plan(self, activity):
        if activity["kind"] != "plan_step" or activity["conversation_id"] is not None:
            return []
        with self.k.db.transaction() as tx:
            return self.pending_in(tx, activity["id"])

    @staticmethod
    def capture_in(tx, call_id, activity_id, files):
        tx.executemany(
            """INSERT INTO reading_list_inputs(call_id,choice_id,asset_id)
               SELECT ?,i.activity_id,i.asset_id FROM reading_list_items i
               JOIN assets f ON f.id=i.asset_id JOIN activity_sources s ON s.source_id=f.source_ref
               JOIN activities a ON a.id=s.activity_id
               WHERE i.activity_id=? AND i.asset_id=? AND s.activity_id=?
               AND a.conversation_id IS NULL AND a.kind IN ('idle','plan_step')""",
            [(call_id, f["choice_id"], f["asset_id"], activity_id) for f in files],
        )

    @staticmethod
    def history_in(tx, activity_id):
        shown = tx.execute(
            """SELECT DISTINCT f.id AS asset_id,substr(f.name,1,100) AS name,p.resume
               FROM reading_list_inputs i JOIN model_calls m ON m.id=i.call_id
               JOIN assets f ON f.id=i.asset_id
               LEFT JOIN reading_list_positions p
                    ON p.activity_id=i.choice_id AND p.asset_id=i.asset_id
               WHERE m.activity_id=:activity AND m.status='succeeded'
               AND f.id IN (SELECT f.id """
            + MATERIALS
            + ") ORDER BY f.rowid",
            SELF | {"activity": activity_id},
        ).fetchall()
        choice = tx.execute(
            """SELECT 1 FROM reading_list_choices c JOIN activity_decisions d
               ON d.activity_id=c.activity_id JOIN tool_calls t ON t.id=c.tool_id
               JOIN work w ON w.id=t.work_id WHERE c.activity_id=? AND d.status='applied'
               AND t.status='succeeded' AND w.status='succeeded'""",
            (activity_id,),
        ).fetchone()
        chosen = None
        if choice:
            chosen = [
                with_position(row)
                for row in tx.execute(
                    """SELECT f.id AS asset_id,substr(f.name,1,100) AS name,p.resume,
                       'tool:'||p.after_tool AS after_source,
                       CASE WHEN i.opened_by IS NOT NULL THEN 'opened'
                            WHEN EXISTS (SELECT 1 FROM reading_list_items other JOIN
                                reading_list_choices c ON c.activity_id=other.activity_id
                                LEFT JOIN reading_list_positions op
                                  ON op.activity_id=other.activity_id AND op.asset_id=other.asset_id
                                WHERE c.current=1 AND other.asset_id=f.id
                                AND other.opened_by IS NULL AND op.resume IS p.resume)
                            THEN 'pending'
                            ELSE 'released' END AS status,
                       CASE WHEN t.status='succeeded' AND w.status='succeeded'
                            AND NOT EXISTS (SELECT 1 FROM memory_suppression s
                                WHERE s.source_id='tool:'||t.id)
                            THEN 'tool:'||t.id END AS source_ref
                       FROM reading_list_items i JOIN assets f ON f.id=i.asset_id
                       LEFT JOIN reading_list_positions p USING(activity_id,asset_id)
                       LEFT JOIN tool_calls t ON t.id=i.opened_by LEFT JOIN work w ON w.id=t.work_id
                       WHERE i.activity_id=:activity AND f.id IN (SELECT f.id """
                    + MATERIALS
                    + """)
                       ORDER BY i.rowid""",
                    SELF | {"activity": activity_id},
                )
            ]
        return [with_position(r) for r in shown], chosen
