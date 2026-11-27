"""空闲时的书架线索、上次安排，以及实际发出的输入和阅读记录。"""

import json
from datetime import timedelta

from mkbot.domain.errors import Conflict, ContextInvalidated
from mkbot.runtime import plan_observations
from mkbot.runtime.clock import timestamp

HEADER = "本次空闲机会（文件名只表示已上架）：\n"
QUESTIONS = "当前受众可用的兴趣与问题：\n"


def decision_tool_in(tx, activity_id, invocation_key, tool):
    prefix = f"{activity_id}:tool:"
    decision, separator, index = (invocation_key or "").removeprefix(prefix).partition(":")
    if not (
        (invocation_key or "").startswith(prefix)
        and separator
        and decision.isdecimal()
        and index.isdecimal()
    ):
        raise Conflict("需要本轮空闲决定的调用记录")
    receipt = tx.execute(
        """SELECT m.id,t.id AS tool_id FROM model_calls m JOIN idle_opportunity_inputs i
           ON i.call_id=m.id JOIN tool_calls t ON t.activity_id=m.activity_id
           WHERE m.activity_id=? AND m.request_key=? AND m.status='succeeded'
           AND t.invocation_key=? AND t.tool=?""",
        (activity_id, f"{activity_id}:decision:{decision}", invocation_key, tool),
    ).fetchone()
    if not receipt:
        raise Conflict("此活动没有可核对的自主选择输入")
    return receipt


def question_files(questions):
    return [
        file["asset_id"]
        for item in (questions or {}).get("items", [])
        for file in item.get("new_files_since_question", [])
    ]


def applied_choice(row):
    if row["decision_status"] != "applied" or row["kind"] not in ("wait", "sleep"):
        return None
    payload = json.loads(row["payload"])
    return {
        "activity_id": row["activity_id"],
        "kind": row["kind"],
        "at": row["decided_at"],
        "reason": payload.get("reason", ""),
        **{
            key: payload[key]
            for key in ("until", "earliest_wake_at", "latest_wake_at")
            if key in payload
        },
    }


class IdleOpportunities:
    def __init__(self, kernel):
        self.k = kernel

    def _previous_in(self, tx, activity_id, sequence):
        settings = self.k.self_context.settings()
        if not settings.enabled or not settings.max_activities:
            return None
        since = timestamp(self.k.clock.now() - timedelta(days=settings.recent_days))
        row = tx.execute(
            """SELECT j.activity_id,a.version,d.kind,d.status AS decision_status,d.payload,
                      d.created_at AS decided_at FROM scheduler_jobs j JOIN activities a
               ON a.id=j.activity_id LEFT JOIN activity_decisions d ON d.activity_id=a.id
               WHERE j.lane='idle' AND j.rowid<? AND j.created_at>=?
               AND a.conversation_id IS NULL AND j.status='done'
               ORDER BY j.rowid DESC LIMIT 1""",
            (sequence, since),
        ).fetchone()
        previous = applied_choice(row) if row else None
        if previous:
            try:
                self.k.memory._assert_context(tx, row["activity_id"])
            except ContextInvalidated:
                return None
            self.k.memory.select_activity_in(tx, row["activity_id"], activity_id, row["version"])
        return previous

    def context(self, activity, questions, plans=()):
        if (activity["kind"], activity["origin"], activity["conversation_id"]) != (
            "idle",
            "autonomous",
            None,
        ):
            return None
        with self.k.db.transaction() as tx:
            job = tx.execute(
                "SELECT rowid FROM scheduler_jobs WHERE activity_id=? AND lane='idle'",
                (activity["id"],),
            ).fetchone()
            if not job:
                return None
            pending = self.k.reading_list.pending_in(tx, activity["id"])
            inputs = {
                "previous_choice": self._previous_in(tx, activity["id"], job[0]),
                "new_shelf_files": self.k.reading.idle_files_in(
                    tx, activity["id"], question_files(questions) + [f["asset_id"] for f in pending]
                ),
            }
            if pending:
                inputs["read_later"] = pending
            options = self.k.plans.personal.options_in(tx, activity["id"], plans, questions)
            if options:
                inputs["personal_plans"] = options
            if inputs["previous_choice"] and any(p.get("status") == "self_paused" for p in options):
                observations = plan_observations.recent_in(
                    self.k, tx, inputs["previous_choice"]["activity_id"], activity["id"]
                )
                if observations:
                    inputs["observations_before_rest"] = observations
            return inputs

    def capture_in(self, tx, call_id, activity_id, context, questions):
        previous = context.get("previous_choice")
        inserted = tx.execute(
            """INSERT INTO idle_opportunity_inputs(call_id,previous_activity_id)
               SELECT m.id,? FROM model_calls m JOIN scheduler_jobs j ON j.activity_id=m.activity_id
               WHERE m.id=? AND m.activity_id=? AND m.operation='chat' AND j.lane='idle'
               AND m.request_key LIKE m.activity_id||':decision:%'""",
            (previous["activity_id"] if previous else None, call_id, activity_id),
        )
        if not inserted.rowcount:
            return
        tx.executemany(
            "INSERT INTO idle_input_plans(call_id,plan_id,version,goal,question_revision,due_at) "
            "VALUES(?,?,?,?,?,?)",
            [
                (
                    call_id,
                    p["id"],
                    p["version"],
                    p["goal"],
                    p.get("question_revision"),
                    p.get("due_at"),
                )
                for p in context.get("personal_plans", [])
            ],
        )
        self.k.plans.personal.capture_deferrals_in(tx, call_id, context.get("personal_plans", []))
        tx.executemany(
            """INSERT INTO idle_input_observations(call_id,source_tool)
               SELECT ?,t.id FROM tool_calls t JOIN activity_sources a ON a.source_id='tool:'||t.id
               WHERE t.id=? AND t.activity_id=? AND a.activity_id=?""",
            [
                (call_id, o["source_ref"][5:], previous["activity_id"], activity_id)
                for o in context.get("observations_before_rest", [])
                if previous
            ],
        )
        files = {item["asset_id"]: "shelf" for item in context["new_shelf_files"]}
        files.update(dict.fromkeys(question_files(questions), "question"))
        tx.executemany(
            """INSERT INTO idle_input_files(call_id,asset_id,via)
               SELECT ?,f.id,? FROM assets f JOIN activity_sources s ON s.source_id=f.source_ref
               WHERE f.id=? AND f.conversation_id='@self' AND s.activity_id=?""",
            [(call_id, via, aid, activity_id) for aid, via in files.items()],
        )

    def _round_in(self, tx, row):
        aid = row["activity_id"]
        item = {
            "activity_id": aid,
            "sequence": row["sequence"],
            "at": row["created_at"],
            "status": row["status"],
            "choice": None,
            "previous_choice": None,
            "files": [],
            "readings": [],
            "plans": [],
            "personal_plans": [],
            "schedules": [],
            "reminded_files": [],
            "reading_choice": None,
        }
        try:
            self.k.memory._assert_context(
                tx, aid, activity_versions=False, allow_stale_memories=True
            )
        except ContextInvalidated:
            return item | {"input_status": "redacted"}
        item["choice"] = applied_choice(row)
        item["personal_plans"], item["schedules"] = self.k.plans.personal.history_in(tx, aid)
        item["reminded_files"], item["reading_choice"] = self.k.reading_list.history_in(tx, aid)
        if seen := plan_observations.history_in(self.k, tx, aid):
            item["observations_before_rest"] = seen
        attempted = tx.execute(
            """SELECT m.id,m.status,i.call_id,i.previous_activity_id FROM model_calls m
               LEFT JOIN idle_opportunity_inputs i ON i.call_id=m.id WHERE m.activity_id=?
               AND m.operation='chat' AND m.request_key LIKE m.activity_id||':decision:%'
               ORDER BY m.rowid""",
            (aid,),
        ).fetchall()
        confirmed = next(
            (r for r in attempted if r["call_id"] and r["status"] == "succeeded"), None
        )
        item["input_status"] = (
            "confirmed"
            if confirmed
            else "unrecorded"
            if any(r["status"] == "succeeded" for r in attempted)
            else "unconfirmed"
            if attempted
            else "not_called"
        )
        if confirmed and confirmed["previous_activity_id"]:
            previous = tx.execute(
                """SELECT activity_id,kind,status AS decision_status,payload,
                          created_at AS decided_at
                   FROM activity_decisions WHERE activity_id=?""",
                (confirmed["previous_activity_id"],),
            ).fetchone()
            if previous:
                item["previous_choice"] = applied_choice(previous)
        item["files"] = [
            dict(r)
            for r in tx.execute(
                """SELECT f.id AS asset_id,substr(f.name,1,100) AS name,
                      CASE WHEN max(h.via='question') THEN 'question' ELSE 'shelf' END AS via
               FROM model_calls m JOIN idle_input_files h
               ON h.call_id=m.id JOIN assets f ON f.id=h.asset_id WHERE m.activity_id=?
               AND m.status='succeeded' AND NOT EXISTS (SELECT 1 FROM memory_suppression s
               WHERE s.source_id=f.source_ref) GROUP BY f.id ORDER BY min(h.rowid)""",
                (aid,),
            )
        ]
        item["readings"] = [
            dict(r)
            for r in tx.execute(
                """SELECT 'tool:'||t.id AS source_ref,json_extract(t.result,'$.data.name') AS name
               FROM tool_calls t JOIN work w ON w.id=t.work_id WHERE t.activity_id=?
               AND t.tool='reader__read' AND t.status='succeeded' AND w.status='succeeded'
               AND json_extract(t.result,'$.ok')=1
               AND json_extract(t.result,'$.data.name') IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM memory_suppression s WHERE s.source_id IN
                   ('tool:'||t.id,json_extract(t.result,'$.data.origin_ref')))
               ORDER BY t.rowid""",
                (aid,),
            )
        ]
        item["plans"] = [
            dict(r) | {"question": bool(r["question"])}
            for r in tx.execute(
                """SELECT a.id,a.goal,
                      CASE WHEN p.creator_id=:aid THEN 'created' ELSE 'pursued' END AS action,
                      q.plan_id IS NOT NULL AS question
               FROM activity_plans p JOIN activities a ON a.id=p.activity_id
               LEFT JOIN curiosity_questions q ON q.plan_id=a.id
               WHERE a.conversation_id IS NULL AND (p.creator_id=:aid OR a.id IN
                 (SELECT json_extract(t.result,'$.data.id') FROM tool_calls t
                  WHERE t.activity_id=:aid
                  AND t.tool='curiosity__pursue' AND t.status='succeeded'))
               AND NOT EXISTS (SELECT 1 FROM context_invalidations x WHERE x.activity_id=a.id)
               ORDER BY a.rowid""",
                {"aid": aid},
            )
        ]
        return item

    def list(self, *, before=None, limit=6):
        with self.k.db.read() as tx:
            rows = tx.execute(
                """SELECT j.rowid AS sequence,j.activity_id,j.created_at,j.status,d.kind,d.payload,
                          d.status AS decision_status,d.created_at AS decided_at
                   FROM scheduler_jobs j JOIN activities a ON a.id=j.activity_id
                   LEFT JOIN activity_decisions d ON d.activity_id=j.activity_id
                   WHERE j.lane='idle' AND a.conversation_id IS NULL AND (? IS NULL OR j.rowid<?)
                   ORDER BY j.rowid DESC LIMIT ?""",
                (before, before, limit + 1),
            ).fetchall()
            return {
                "items": [self._round_in(tx, row) for row in rows[:limit]],
                "next_before": rows[limit - 1]["sequence"] if len(rows) > limit else None,
            }
