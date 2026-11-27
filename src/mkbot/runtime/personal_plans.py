"""角色从本轮看过的个人计划中选择下一步，保留当时的理由和比较对象。"""

from datetime import timedelta

from mkbot.character.curiosity_contracts import QuestionPursuit
from mkbot.domain.errors import Conflict, ContextInvalidated, NotFound
from mkbot.runtime import plan_observations
from mkbot.runtime.clock import timestamp
from mkbot.runtime.idle_opportunities import decision_tool_in
from mkbot.runtime.planning import PlanEdit
from mkbot.storage.database import encode

# 先按计划编号查最近的状态变更。同一时刻的人工改动和首次核对也按审计顺序区分。
DEFERRED = """
    SELECT h.seq FROM audit h JOIN plan_runs r ON r.plan_id=h.entity_id
        AND r.activity_id=json_extract(h.data,'$.activity_id') AND r.applied=1
    JOIN activity_decisions decision ON decision.activity_id=r.activity_id
    JOIN activities run ON run.id=r.activity_id
    WHERE h.seq=(SELECT max(last.seq) FROM audit last WHERE last.entity_id=a.id
        AND last.event_type IN ('plan.edited','plan.held','plan.dispatched','plan.progressed'))
    AND h.event_type='plan.progressed' AND json_extract(h.data,'$.status')='paused'
    AND run.status='completed' AND decision.kind='plan' AND decision.status='applied'
    AND json_extract(decision.payload,'$.decision')='pause'
    AND EXISTS (SELECT 1 FROM tool_calls t JOIN work w ON w.id=t.work_id
        WHERE t.activity_id=r.activity_id AND t.tool='plans__progress'
        AND t.status='succeeded' AND w.status='succeeded'
        AND json_extract(t.arguments,'$.decision')='pause' AND json_extract(t.result,'$.ok')=1)
"""

ELIGIBLE = f"""
    FROM activities a JOIN activity_plans p ON p.activity_id=a.id
    LEFT JOIN curiosity_questions q ON q.plan_id=a.id
    LEFT JOIN audit d ON d.seq=CASE WHEN a.status='paused' AND q.plan_id IS NULL
        THEN ({DEFERRED}) END
    WHERE a.conversation_id IS NULL AND a.origin='autonomous' AND p.creator_id IS NOT NULL
    AND (a.status='waiting' OR d.seq IS NOT NULL)
    AND p.beneficiary_id IS NULL
    AND NOT EXISTS (SELECT 1 FROM plan_runs r WHERE r.plan_id=a.id AND r.applied=0)
    AND NOT EXISTS (SELECT 1 FROM context_invalidations i WHERE i.activity_id=a.id)
"""


def has_personal_plans_in(tx, activity_id):
    return tx.execute(
        "SELECT 1 FROM scheduler_jobs j JOIN activities who ON who.id=j.activity_id "
        "WHERE j.activity_id=? AND j.lane='idle' AND who.origin='autonomous' "
        "AND who.conversation_id IS NULL AND EXISTS (SELECT 1 " + ELIGIBLE + ")",
        (activity_id,),
    ).fetchone()


class PersonalPlans:
    def __init__(self, kernel):
        self.k = kernel

    def _resume_capacity_in(self, tx, plan_id):
        limit = self.k.root_budgets.plan_limit_in(tx, plan_id)
        return tx.execute(
            """SELECT 1 FROM activities p WHERE p.id=? AND
               (? IS NULL OR (SELECT count(*) FROM plan_runs r WHERE r.plan_id=p.id) < ?)
               AND NOT EXISTS (SELECT 1 FROM activities a JOIN work w ON w.activity_id=a.id
                   WHERE a.root_id=p.root_id AND w.status IN ('running','unknown'))""",
            (plan_id, limit, limit),
        ).fetchone()

    def rotation(self, activity):
        if (activity["kind"], activity["origin"], activity["conversation_id"]) != (
            "idle",
            "autonomous",
            None,
        ):
            return ()
        with self.k.db.read() as tx:
            if (
                not has_personal_plans_in(tx, activity["id"])
                or not self.k.plans.settings().run_plans
            ):
                return ()
            active = self.k.plugins.active_in(tx, "@self")
            if "plans" not in active:
                return ()
            questions = self.k.curiosity.settings()
            include_questions = (
                "curiosity" in active and questions.enabled and questions.context_questions
            )
            rows = tx.execute(
                "SELECT a.id,d.seq AS pause_seq "
                + ELIGIBLE
                + """
                   AND (? OR q.plan_id IS NULL)
                   ORDER BY (SELECT max(m.rowid) FROM idle_input_plans h JOIN model_calls m
                     ON m.id=h.call_id WHERE h.plan_id=a.id AND h.version=a.version
                     AND m.status='succeeded' AND m.activity_id!=?),
                     a.updated_at DESC,a.rowid DESC""",
                (bool(include_questions), activity["id"]),
            )
            preferred = []
            for row in rows:
                if row["pause_seq"] and not self._resume_capacity_in(tx, row["id"]):
                    continue
                if not self.k.plans.followup.blockers_in(tx, row["id"]):
                    preferred.append(row["id"])
                    if len(preferred) == 2:
                        break
            return preferred

    def options_in(self, tx, activity_id, plans, questions):
        if not plans or not self.k.plans.settings().run_plans:
            return []
        plugins = self.k.plugins.active_in(tx, "@self")
        if "plans" not in plugins:
            return []
        offered = {p["id"]: p for p in plans if not p["blockers"]}
        readable = {
            q["id"]
            for q in (questions or {}).get("items", [])
            if q["state"] in ("open", "scheduled")
        }
        result = []
        for r in tx.execute(
            "SELECT a.id,a.version,q.revision,d.seq AS pause_seq "
            + ELIGIBLE
            + "AND a.id IN (SELECT value FROM json_each(?)) "
            "ORDER BY a.updated_at DESC,a.rowid DESC",
            (encode(list(offered)),),
        ):
            if r["version"] != offered[r["id"]]["version"]:
                continue
            if r["revision"] and ("curiosity" not in plugins or r["id"] not in readable):
                continue
            entry = {"id": r["id"], "version": r["version"], "goal": offered[r["id"]]["goal"]}
            if r["pause_seq"]:
                if not self._resume_capacity_in(tx, r["id"]):
                    continue
                entry["status"] = "self_paused"
                if waiting := self._waiting_for_in(tx, r["pause_seq"]):
                    entry["waiting_for"] = waiting
            if offered[r["id"]]["due_at"]:
                entry["due_at"] = offered[r["id"]]["due_at"]
            if r["revision"]:
                entry["question_revision"] = r["revision"]
            if prior := self._comparison_in(tx, activity_id, r["id"], r["version"]):
                entry["last_considered"] = prior
            result.append(entry)
        return result

    def _waiting_for_in(self, tx, pause_seq):
        row = tx.execute(
            """SELECT d.activity_id,coalesce(nullif(trim(json_extract(d.payload,'$.next_step')),''),
                      json_extract(d.payload,'$.result')) AS waiting
               FROM audit h JOIN activity_decisions d
                 ON d.activity_id=json_extract(h.data,'$.activity_id')
               WHERE h.seq=? AND h.event_type='plan.progressed' AND d.kind='plan'
                 AND d.status='applied' AND json_extract(d.payload,'$.decision')='pause'
                 AND EXISTS(SELECT 1 FROM tool_calls t JOIN work w ON w.id=t.work_id
                     WHERE t.activity_id=d.activity_id AND t.tool='plans__progress'
                       AND t.status='succeeded' AND w.status='succeeded'
                       AND json_extract(t.arguments,'$.decision')='pause'
                       AND json_extract(t.result,'$.ok')=1)""",
            (pause_seq,),
        ).fetchone()
        if row and row["waiting"]:
            try:
                self.k.memory._assert_context(
                    tx, row["activity_id"], activity_versions=False, allow_stale_memories=True
                )
            except (ContextInvalidated, NotFound):
                return None
            return row["waiting"][:400]

    @staticmethod
    def capture_deferrals_in(tx, call_id, options):
        tx.executemany(
            f"""INSERT INTO idle_deferred_plans(call_id,plan_id,pause_seq)
                SELECT ?,a.id,d.seq FROM activities a JOIN audit d ON d.seq=({DEFERRED})
                WHERE a.id=? AND a.version=? AND a.status='paused'""",
            [(call_id, p["id"], p["version"]) for p in options if p.get("status") == "self_paused"],
        )

    def _comparison_in(self, tx, activity_id, plan_id, version):
        settings = self.k.self_context.settings()
        if not settings.enabled or not settings.max_activities:
            return None
        since = timestamp(self.k.clock.now() - timedelta(days=settings.recent_days))
        row = tx.execute(
            """SELECT chosen.goal,s.reason,t.finished_at,t.activity_id,a.version
               FROM personal_schedules s JOIN idle_input_plans other ON other.call_id=s.call_id
               AND other.plan_id=s.compared_plan_id JOIN idle_input_plans chosen
               ON chosen.call_id=s.call_id AND chosen.plan_id=s.plan_id
               JOIN tool_calls t ON t.id=s.tool_id JOIN work w ON w.id=t.work_id
               JOIN activities a ON a.id=t.activity_id WHERE other.plan_id=? AND other.version=?
               AND a.status='completed' AND a.id!=?
               AND t.status='succeeded' AND w.status='succeeded'
               AND t.finished_at>=? ORDER BY t.rowid DESC LIMIT 1""",
            (plan_id, version, activity_id, since),
        ).fetchone()
        if not row:
            return None
        try:
            self.k.memory.select_activity_in(tx, row["activity_id"], activity_id, row["version"])
        except ContextInvalidated:
            return None
        return {"at": row["finished_at"], "chose": row["goal"], "reason": row["reason"]}

    @staticmethod
    def _offered_in(tx, call_id, plan_id, expected=None):
        row = tx.execute(
            "SELECT h.*,a.version AS current_version,d.pause_seq FROM idle_input_plans h "
            "LEFT JOIN idle_deferred_plans d USING(call_id,plan_id) "
            "JOIN activities a ON a.id=h.plan_id WHERE h.call_id=? AND h.plan_id=?",
            (call_id, plan_id),
        ).fetchone()
        if not row or (expected is not None and row["version"] != expected):
            raise Conflict("只能选择这次模型输入实际列出的个人计划及版本")
        return row

    def _resume_in(self, tx, activity_id, chosen, source_ref):
        if not source_ref:
            raise Conflict("请先核对新资料，再用 resume_from 指出接回原计划的观察回执")
        pause = tx.execute(
            f"""SELECT json_extract(d.data,'$.activity_id') AS run_id FROM activities a
                JOIN audit d ON d.seq=({DEFERRED}) WHERE a.id=? AND d.seq=?""",
            (chosen["plan_id"], chosen["pause_seq"]),
        ).fetchone()
        if not pause or not self._resume_capacity_in(tx, chosen["plan_id"]):
            raise Conflict("原计划的暂停决定、在途执行或可用轮数已变化")
        observation = tx.execute(
            """SELECT t.id,t.activity_id FROM tool_calls t JOIN work w ON w.id=t.work_id
               JOIN audit done ON done.entity_id=t.id
                   AND done.event_type IN ('tool.finished','tool.reconciled')
                   AND json_extract(done.data,'$.status')='succeeded'
               JOIN audit sent ON sent.entity_id=? AND sent.event_type='model.started'
               WHERE t.id=? AND t.evidence_kind IN ('observation','artifact')
               AND t.status='succeeded' AND w.status='succeeded' AND json_extract(t.result,'$.ok')=1
               AND done.seq>? AND done.seq<sent.seq""",
            (chosen["call_id"], source_ref.removeprefix("tool:"), chosen["pause_seq"]),
        ).fetchone()
        if not observation:
            raise Conflict("接回计划需要本轮决定前实际取得的新观察或产物回执")
        if observation["activity_id"] != activity_id:
            if not (
                plan_observations.recalled_in(tx, chosen["call_id"], observation["id"])
                and plan_observations.available_in(self.k, tx, observation["id"], activity_id)
            ):
                raise Conflict("请使用这次决定里实际看到、仍可用的休息前回执，或重新核对原件")
            if tx.execute(
                "SELECT 1 FROM personal_plan_resumptions WHERE source_tool=?", (observation["id"],)
            ).fetchone():
                raise Conflict("这笔休息前的回执已经选给了计划")
        previous = [
            r[0]
            for r in tx.execute(
                """SELECT source_id FROM activity_sources WHERE activity_id IN (?,?)
                   AND source_id LIKE 'tool:%'
                   UNION SELECT 'tool:'||t.id FROM tool_calls t JOIN plan_runs r
                       ON r.activity_id=t.activity_id WHERE r.plan_id=? AND t.status='succeeded'
                       AND t.evidence_kind IN ('observation','artifact')""",
                (chosen["plan_id"], pause["run_id"], chosen["plan_id"]),
            )
        ]
        if not self.k.reading.has_new_sources_in(tx, [source_ref], previous):
            raise Conflict("这段原文在暂停前已经核对过，请引用有新内容的观察")
        self.k.memory.select_sources_in(tx, activity_id, [source_ref])
        return observation["id"]

    def schedule(self, activity_id, key, request):
        k = self.k
        k.assert_context(activity_id)
        # 恢复旧调用时仍须使用当次模型实际看到的计划清单。
        with k.db.read() as tx:
            receipt = decision_tool_in(tx, activity_id, key, "plans__schedule")
            chosen = self._offered_in(tx, receipt["id"], request.plan_id, request.expected_version)
            if chosen["version"] != chosen["current_version"]:
                raise Conflict("原计划已变化，请根据新的安排重新选择")
            plan = k.plans.get(request.plan_id)
            if (plan["status"] == "paused") != bool(chosen["pause_seq"]):
                raise Conflict("只能接回本次输入中由角色自己暂缓的计划")
            if not chosen["pause_seq"] and (request.resume_from or request.next_step):
                raise Conflict("等待中的计划沿用原来的下一步，只需给它排期")
            finish_idle = (
                bool(chosen["pause_seq"]) if request.finish_idle is None else request.finish_idle
            )
            requested_at = k.clock.now()
            due = request.due_at or (
                requested_at + timedelta(seconds=k.plans.settings().minimum_plan_interval_seconds)
            )
            k.plans._validate_due(due, model=True, now=requested_at)
            if plan["deadline_at"] and timestamp(due) > plan["deadline_at"]:
                raise Conflict("本次工作时间将晚于原计划的截止时间")

        def save(tx, plan_id):
            k.lifecycle.check_admission(tx, activity_id)
            if chosen["question_revision"] and "curiosity" not in k.plugins.active_in(tx, "@self"):
                raise Conflict("兴趣与问题插件已停用")
            if (
                not k.plans.settings().run_plans
                or not tx.execute("SELECT 1 " + ELIGIBLE + " AND a.id=?", (plan_id,)).fetchone()
                or k.plans.followup.blockers_in(tx, plan_id)
            ):
                raise Conflict("原计划目前不能排期，请核对执行、前置目标与回执")
            if request.compared_plan_id:
                other = self._offered_in(tx, receipt["id"], request.compared_plan_id)
                if other["version"] != other["current_version"]:
                    raise Conflict("一起考虑的另一项计划已变化，请重新核对")
            source = None
            if not chosen["question_revision"]:
                tx.execute(
                    "UPDATE activity_context_refs SET historical=1 WHERE activity_id=? "
                    "AND source_activity_id=?",
                    (activity_id, plan_id),
                )
                if chosen["pause_seq"]:
                    source = self._resume_in(tx, activity_id, chosen, request.resume_from)
                k.memory.inherit_context_in(tx, activity_id, plan_id)
                k.memory._inherit_activity_scope_in(tx, activity_id, plan_id)
            tx.execute(
                """INSERT INTO personal_schedules
                   (tool_id,call_id,plan_id,compared_plan_id,planned_version,due_at,reason)
                   VALUES(?,?,?,?,?,?,?)""",
                (
                    receipt["tool_id"],
                    receipt["id"],
                    plan_id,
                    request.compared_plan_id,
                    request.expected_version + 1,
                    timestamp(due),
                    request.reason.strip(),
                ),
            )
            if source:
                tx.execute(
                    "INSERT INTO personal_plan_resumptions(schedule_id,source_tool) VALUES(?,?)",
                    (receipt["tool_id"], source),
                )
            if finish_idle:
                k.scheduler._store_decision_in(
                    tx, activity_id, "personal_schedule", {"plan_id": plan_id}
                )

        if chosen["question_revision"]:
            k.curiosity.pursue(
                activity_id,
                QuestionPursuit(
                    question_id=plan["id"],
                    expected_revision=chosen["question_revision"],
                    expected_plan_version=request.expected_version,
                    next_step=plan["next_step"],
                    due_at=due,
                ),
                on_schedule=save,
                requested_at=requested_at,
            )
        else:
            k.plans.edit(
                plan["id"],
                PlanEdit(
                    expected_version=request.expected_version,
                    goal=plan["goal"],
                    next_step=request.next_step or plan["next_step"],
                    progress=plan["progress"],
                    completion_note=plan["completion_note"],
                    completion_receipt=plan["completion_receipt"],
                    due_at=due,
                ),
                on_edit=save,
            )
        result = {"id": plan["id"], "root_id": plan["root_id"], "due_at": timestamp(due)}
        if finish_idle:
            result.update(accepted=True, end_activity=True)
        return result

    def _with_basis(self, tx, row, viewer, *, for_model=False):
        choice = dict(row)
        schedule_id = choice.pop("schedule_id")
        cited = choice.pop("cited", False)
        tool_id = choice.pop("source_tool")
        if tool_id:
            original = plan_observations.source_in(self.k, tx, schedule_id, viewer)
            if not original:
                if for_model:
                    return None
                return choice | {"basis_unavailable": True, "reason": ""}
            choice["resume_basis"] = plan_observations.reference(original)
            if cited:
                choice["basis_cited"] = True
            if for_model:
                self.k.memory.select_sources_in(tx, viewer, ["tool:" + tool_id])
                choice["observation"] = plan_observations.excerpt(original)
        return choice

    def for_run_in(self, tx, run_id):
        row = tx.execute(
            """SELECT s.tool_id AS schedule_id,s.reason,s.due_at,
                      other.goal AS compared_goal,b.source_tool
               FROM personal_schedules s
               LEFT JOIN personal_plan_resumptions b ON b.schedule_id=s.tool_id
               LEFT JOIN idle_input_plans other ON other.call_id=s.call_id
               AND other.plan_id=s.compared_plan_id WHERE s.run_id=?""",
            (run_id,),
        ).fetchone()
        return self._with_basis(tx, row, run_id, for_model=True) if row else None

    def history_in(self, tx, activity_id):
        options = [
            dict(r)
            for r in tx.execute(
                """SELECT h.plan_id AS id,h.goal,h.version,h.question_revision,
                   d.pause_seq,d.pause_seq IS NOT NULL AS self_paused
               FROM idle_input_plans h LEFT JOIN idle_deferred_plans d USING(call_id,plan_id)
               JOIN model_calls m ON m.id=h.call_id WHERE m.activity_id=? AND m.status='succeeded'
               GROUP BY h.plan_id,h.version ORDER BY min(h.rowid)""",
                (activity_id,),
            )
        ]
        for option in options:
            pause = option.pop("pause_seq")
            if pause and (waiting := self._waiting_for_in(tx, pause)):
                option["waiting_for"] = waiting
        choices = [
            self._with_basis(tx, r, activity_id)
            for r in tx.execute(
                """SELECT s.tool_id AS schedule_id,s.plan_id,s.compared_plan_id,s.reason,s.due_at,
                      s.run_id,chosen.goal,
                      other.goal AS compared_goal,a.status AS run_status,b.source_tool,
                      EXISTS(SELECT 1 FROM activity_decisions d JOIN plan_runs r
                          ON r.activity_id=d.activity_id AND r.applied=1
                          JOIN json_each(d.payload,'$.evidence_refs') ref
                          JOIN plan_evidence e ON e.plan_id=r.plan_id AND e.source_id=ref.value
                          WHERE r.activity_id=s.run_id AND a.status='completed' AND d.kind='plan'
                            AND d.status='applied' AND ref.value='tool:'||b.source_tool) AS cited,
                      CASE WHEN s.run_id IS NOT NULL THEN 'dispatched'
                           WHEN plan.version!=s.planned_version THEN 'superseded'
                           WHEN t.status!='succeeded' OR w.status!='succeeded' THEN 'unconfirmed'
                           ELSE 'scheduled' END AS schedule_status
               FROM personal_schedules s JOIN activities plan ON plan.id=s.plan_id
               LEFT JOIN personal_plan_resumptions b ON b.schedule_id=s.tool_id
               JOIN tool_calls t ON t.id=s.tool_id JOIN work w ON w.id=t.work_id
               JOIN idle_input_plans chosen
               ON chosen.call_id=s.call_id AND chosen.plan_id=s.plan_id
               LEFT JOIN idle_input_plans other ON other.call_id=s.call_id
               AND other.plan_id=s.compared_plan_id LEFT JOIN activities a ON a.id=s.run_id
               WHERE t.activity_id=? ORDER BY t.rowid""",
                (activity_id,),
            )
        ]
        return options, choices

    def prefer_chosen(self, jobs):
        """两个新执行轮次并列时兑现角色的取舍，保留已开工、优先级和截止时间的次序。"""
        if len(jobs) < 2:
            return
        peers = {}
        for index, job in enumerate(jobs):
            if (job["lane"], job["status"], job["activity_status"], job["priority"]) != (
                "plan",
                "ready",
                "queued",
                jobs[0]["priority"],
            ):
                break
            peers[job["activity_id"]] = index
        if len(peers) < 2:
            return
        row = self.k.db.rows(
            """SELECT CASE WHEN alternative.deadline_at IS NOT NULL AND
                      (chosen.deadline_at IS NULL OR alternative.deadline_at<chosen.deadline_at)
                      THEN r.activity_id ELSE s.run_id END AS preferred
               FROM plan_runs r JOIN activities other ON other.id=r.plan_id
               JOIN personal_schedules s ON s.compared_plan_id=other.id
               JOIN idle_input_plans h ON h.call_id=s.call_id AND h.plan_id=other.id
               JOIN activity_plans alternative ON alternative.activity_id=other.id
               JOIN activity_plans chosen ON chosen.activity_id=s.plan_id
               WHERE (r.activity_id=:front OR s.run_id=:front) AND r.applied=0
               AND other.version=h.version+1 AND h.due_at=s.due_at
               AND s.run_id IN (SELECT value FROM json_each(:peers))
               AND r.activity_id IN (SELECT value FROM json_each(:peers))
               ORDER BY s.rowid DESC LIMIT 1""",
            {"front": jobs[0]["activity_id"], "peers": encode(list(peers))},
        )
        if row:
            preferred = peers[row[0]["preferred"]]
            jobs[0], jobs[preferred] = jobs[preferred], jobs[0]
