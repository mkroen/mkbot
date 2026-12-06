"""同一供应商同类接口共享熔断。冷却后的探测由下一次有预算的实际请求承担。"""

from datetime import timedelta

from mkbot.domain.errors import Conflict, NotFound
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.storage.database import encode


def _cooldown(settings, probes):
    return min(3600, settings.circuit_cooldown_seconds * 2 ** min(probes, 12))


class ModelCircuits:
    def __init__(self, db, clock):
        self.db, self.clock = db, clock

    def states(self, providers, revision, settings, *, operation="chat"):
        names = list(dict.fromkeys(providers))
        rows = self.db.rows(
            "SELECT c.*,m.error_kind,m.route_revision,EXISTS(SELECT 1 FROM model_calls a "
            "WHERE a.provider=c.provider AND a.operation=c.operation AND a.status='running') "
            "AS active FROM model_circuits c "
            "LEFT JOIN model_calls m ON m.rowid=(SELECT max(x.rowid) FROM model_calls x "
            "WHERE x.provider=c.provider AND x.operation=c.operation) "
            "WHERE c.operation=? AND c.provider IN (SELECT value FROM json_each(?))",
            (operation, encode(names)),
        )
        records = {r["provider"]: r for r in rows}
        now = timestamp(self.clock.now())
        result = {}
        for name in names:
            row = records.get(name, {})
            probes = row.get("probes", 0)
            limit = settings.circuit_probe_limit + row.get("extra_probes", 0)
            until = row.get("open_until")
            status = "ready"
            if row.get("error_kind") == "auth":
                if row["route_revision"] == revision:
                    status = "auth"
            elif until:
                if row["active"]:
                    status = "probing"
                elif probes >= limit:
                    status = "exhausted"
                elif until > now:
                    status = "cooldown"
                else:
                    status = "probe"
            result[name] = {
                "provider": name,
                "operation": operation,
                "status": status,
                "incident": row.get("incident"),
                "failures": row.get("failures", 0),
                "probes": probes,
                "limit": limit,
                "open_until": until,
            }
        return result

    @staticmethod
    def admission(states, now):
        """返回可以接取真实请求的最早时刻，空值表示等待运行回执或管理操作。"""
        if not states or any(s["status"] in ("ready", "probe") for s in states.values()):
            return now
        return min(
            (s["open_until"] for s in states.values() if s["status"] == "cooldown"), default=None
        )

    @staticmethod
    def start_probe_in(tx, provider, settings, now, *, operation="chat"):
        count = (
            tx.execute(
                "SELECT probes FROM model_circuits WHERE provider=? AND operation=?",
                (provider, operation),
            ).fetchone()[0]
            + 1
        )
        until = timestamp(now + timedelta(seconds=_cooldown(settings, count)))
        tx.execute(
            "UPDATE model_circuits SET probes=?,open_until=max(open_until,?) "
            "WHERE provider=? AND operation=?",
            (count, until, provider, operation),
        )

    @staticmethod
    def finish_in(
        tx, provider, attempt_id, status, error, settings, now, retry_after, *, operation
    ):
        if status == "succeeded":
            tx.execute(
                "UPDATE model_circuits SET failures=0,open_until=NULL,incident=NULL,probes=0,"
                "extra_probes=0 WHERE provider=? AND operation=?",
                (provider, operation),
            )
            return
        if error in ("invalid_request", "context_invalidated", "output_truncated"):
            return
        tx.execute(
            "INSERT INTO model_circuits(provider,operation,failures) VALUES(?,?,1) "
            "ON CONFLICT(provider,operation) DO UPDATE SET failures=failures+1",
            (provider, operation),
        )
        row = tx.execute(
            "SELECT * FROM model_circuits WHERE provider=? AND operation=?", (provider, operation)
        ).fetchone()
        if (
            row["incident"]
            or row["failures"] >= settings.circuit_threshold
            or error in ("auth", "quota", "rate_limit")
        ):
            delay = _cooldown(settings, row["probes"])
            until = timestamp(now + timedelta(seconds=max(delay, retry_after or 0)))
            tx.execute(
                "UPDATE model_circuits SET incident=coalesce(incident,?),open_until=max("
                "coalesce(open_until,''),?) WHERE provider=? AND operation=?",
                (attempt_id, until, provider, operation),
            )

    def allow_one(self, provider, incident, probes, settings, *, operation="chat"):
        with self.db.transaction() as tx:
            row = tx.execute(
                "SELECT * FROM model_circuits WHERE provider=? AND operation=?",
                (provider, operation),
            ).fetchone()
            if not row:
                raise NotFound("供应商没有故障记录")
            if row["incident"] != incident or row["probes"] != probes or not row["open_until"]:
                raise Conflict("供应商状态已经变化，请刷新后核对")
            if probes < settings.circuit_probe_limit:
                raise Conflict("供应商仍有自动探测机会")
            # 同一故障、同一次数的重复点击最多开放一次。
            extra = probes - settings.circuit_probe_limit + 1
            if extra > row["extra_probes"]:
                if tx.execute(
                    "SELECT 1 FROM model_calls WHERE provider=? AND operation=? "
                    "AND status='running' LIMIT 1",
                    (provider, operation),
                ).fetchone():
                    raise Conflict("请等当前请求返回后再核对是否增加探测")
                tx.execute(
                    "UPDATE model_circuits SET extra_probes=? WHERE provider=? AND operation=?",
                    (extra, provider, operation),
                )
                audit(
                    tx,
                    "model.probe_allowed",
                    provider,
                    {"incident": incident, "after_probes": probes, "operation": operation},
                    timestamp(self.clock.now()),
                )
