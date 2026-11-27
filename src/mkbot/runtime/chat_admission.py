"""根据已持久化的模型状态决定何时领取下一批聊天，收件本身一直开放。"""

from datetime import timedelta

from mkbot.models.contracts import GatewaySettings, task_role
from mkbot.runtime.clock import timestamp


class ChatAdmission:
    def __init__(self, kernel):
        self.k = kernel

    def snapshot(self):
        k = self.k
        current = k.config.get("models")
        settings = GatewaySettings.model_validate(current["content"])
        now = k.clock.now()
        instant = timestamp(now)
        midnight = timestamp(
            (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        )
        day = "day:" + now.date().isoformat()
        configured = current["content"].get("roles", {})
        all_states = k.models.circuits.states(
            [r["provider"] for entries in configured.values() for r in entries],
            current["revision"],
            settings,
        )
        chat_role = task_role(current["content"], "chat")
        states = {r["provider"]: all_states[r["provider"]] for r in configured.get(chat_role, [])}
        states_by_revision = {current["revision"]: states}
        available = k.models.circuits.admission(states, instant)
        all_degraded = bool(states) and all(s["status"] != "ready" for s in states.values())
        waits = k.db.rows(
            "SELECT w.activity_id,w.kind,a.conversation_id,a.due_at,c.models_revision,"
            "b.scope,b.requested "
            "FROM scheduler_model_waits w JOIN scheduler_jobs j ON j.activity_id=w.activity_id "
            "JOIN activities a ON a.id=w.activity_id LEFT JOIN activity_config_versions c "
            "ON c.activity_id=a.id LEFT JOIN root_budget_blocks b ON b.activity_id=a.id "
            "WHERE j.status='waiting' AND a.status IN ('paused','waiting','interrupted','queued')"
        )
        due = {}
        conversations = set()
        day_wait = 0
        with k.db.read() as tx:
            remaining = (
                settings.daily_limit_micro_usd - k.budgets.spent_in(tx, day, "micro_usd")
                if waits
                else None
            )
        for row in waits:
            revision = row["models_revision"] or current["revision"]
            if row["kind"] == "daily":
                blocked = (
                    row["scope"] == day
                    and row["requested"] is not None
                    and row["requested"] > remaining
                )
                due[row["activity_id"]] = midnight if blocked else instant
                if blocked:
                    day_wait += 1
            else:
                if revision not in states_by_revision:
                    saved = k.config.get("models", revision)
                    routes = (
                        saved["content"]
                        .get("roles", {})
                        .get(task_role(saved["content"], "chat"), [])
                    )
                    states_by_revision[revision] = k.models.circuits.states(
                        [r["provider"] for r in routes], revision, settings
                    )
                available_for_job = k.models.circuits.admission(
                    states_by_revision[revision], instant
                )
                due[row["activity_id"]] = (
                    max(available_for_job, row["due_at"] or "") if available_for_job else None
                )
            if row["kind"] == "daily" or revision == current["revision"]:
                conversations.add(row["conversation_id"])
        if (
            day_wait
            and available is not None
            and (any(s["failures"] for s in states.values()) or remaining <= 0)
        ):
            available = max(available, midnight)
        zero_holds = 0
        chat_routes = settings.roles.get(chat_role, [])
        if (
            settings.daily_limit_micro_usd == 0
            and chat_routes
            and all(
                r.prices.input_usd_per_million or r.prices.output_usd_per_million
                for r in chat_routes
            )
        ):
            zero_holds = k.db.rows(
                "SELECT count(*) AS n FROM root_budget_blocks b JOIN scheduler_jobs j "
                "ON j.activity_id=b.activity_id WHERE j.lane='chat' AND j.status='held' "
                "AND b.scope LIKE 'day:%' AND b.limit_value=0 AND b.metric='micro_usd' "
                "AND j.reason=b.reason"
            )[0]["n"]
            if zero_holds:
                available = None
        providers = list(all_states.values())
        speech_group = settings.task_roles.get("speech")
        if speech_group:
            providers.extend(
                k.models.circuits.states(
                    [r.provider for r in settings.roles[speech_group] if r.supports_audio_output],
                    current["revision"],
                    settings,
                    operation="speech",
                ).values()
            )
        if settings.embedding:
            providers.append(
                k.models.embeddings.availability(
                    settings.embedding.provider, current["revision"], settings
                )
            )
        return {
            "providers": providers,
            "revision": current["revision"],
            "all_degraded": all_degraded,
            "intake_at": available,
            "waiting_for_day_budget": day_wait,
            "held_at_zero_budget": zero_holds,
            "job_due": due,
            "conversations": conversations,
        }

    @staticmethod
    def public(snapshot):
        return {
            key: snapshot[key]
            for key in (
                "providers",
                "revision",
                "all_degraded",
                "intake_at",
                "waiting_for_day_budget",
                "held_at_zero_budget",
            )
        }
