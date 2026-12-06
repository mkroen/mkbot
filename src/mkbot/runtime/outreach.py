"""有对象许可、受众资料和打扰限制的主动联系。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import uuid4
from zoneinfo import ZoneInfo

from mkbot.channels.routes import contact_targets, known_route, recipient
from mkbot.domain.errors import (
    AdmissionDenied,
    Conflict,
    ContextInvalidated,
    NotFound,
    StaleActivityContext,
)
from mkbot.domain.models import ActivityRequest
from mkbot.memory.retrieval import normalize
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.runtime.outreach_contracts import OutreachSettings
from mkbot.runtime.share_content import (
    ShareClaims,
    claims_in,
    comparison_items,
    delivery_groups,
    fingerprint,
)
from mkbot.storage.database import encode

ACTIVE = ("waiting", "reviewing", "drafted", "held")


class Outreach:
    def __init__(self, kernel):
        self.k, self.db, self.clock = kernel, kernel.db, kernel.clock

    def settings(self):
        return OutreachSettings.model_validate(self.k.config.get("outreach")["content"])

    @staticmethod
    def _request(tx, request_id):
        row = tx.execute("SELECT * FROM outreach_requests WHERE id=?", (request_id,)).fetchone()
        if not row:
            raise NotFound("主动联系候选不存在")
        return dict(row)

    @staticmethod
    def _target(tx, conversation):
        row = tx.execute(
            "SELECT * FROM outreach_targets WHERE conversation_id=?", (conversation,)
        ).fetchone()
        if not row:
            raise NotFound("此会话尚未允许主动联系")
        return dict(row) | {"policy": json.loads(row["policy"])}

    def _review_is_current(self, tx, conversation, run):
        if (
            run["event_sequence"] is None
            or self._target(tx, conversation)["revision"] != run["target_revision"]
        ):
            return False
        # 旧版同样以评估时最后一个事件的行号为界，该行可能是自身回显。
        return not tx.execute(
            "SELECT 1 FROM events e JOIN inbox i ON i.event_id=e.id "
            "WHERE e.conversation_id=? AND e.rowid>? AND i.status!='ignored' LIMIT 1",
            (conversation, run["event_sequence"]),
        ).fetchone()

    def targets(self):
        return [
            dict(row) | {"policy": json.loads(row["policy"])} for row in contact_targets(self.db)
        ]

    def edit_target(self, conversation, request):
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            if not tx.execute(
                "SELECT 1 FROM channel_routes WHERE id=?", (conversation,)
            ).fetchone():
                raise Conflict("请先建立该渠道会话，再配置主动联系")
            row = tx.execute(
                "SELECT revision FROM outreach_targets WHERE conversation_id=?", (conversation,)
            ).fetchone()
            revision = row[0] if row else 0
            if revision != request.expected_revision:
                raise Conflict("联系对象配置已变化，请刷新")
            policy = request.model_dump(exclude={"expected_revision"})
            tx.execute(
                "INSERT INTO outreach_targets VALUES(?,?,?,?) ON CONFLICT(conversation_id) "
                "DO UPDATE SET "
                "revision=excluded.revision,policy=excluded.policy,updated_at=excluded.updated_at",
                (conversation, revision + 1, encode(policy), now),
            )
            if not request.enabled:
                for item in tx.execute(
                    "SELECT id FROM outreach_requests WHERE conversation_id=? "
                    "AND status IN ('waiting','reviewing','drafted','held')",
                    (conversation,),
                ).fetchall():
                    self._close_in(
                        tx, self._request(tx, item[0]), "cancelled", "管理者关闭了此对象的主动联系"
                    )
            audit(
                tx,
                "outreach.target_updated",
                conversation,
                {"revision": revision + 1, "enabled": request.enabled},
                now,
            )
        self.k.notify()
        with self.db.read() as tx:
            return self._target(tx, conversation)

    def _sources(self, tx, memories, audience):
        result = []
        for ref in memories:
            row = self.k.memory._row(tx, ref["id"])
            if row["revision"] != ref["revision"] or not self.k.memory._usable(row, audience):
                raise ContextInvalidated("分享资料的版本、时效或披露范围不允许用于目标会话")
            result.append(row)
        return result

    def catalog(self, activity_id):
        with self.db.transaction() as tx:
            self.k.lifecycle.check_admission(tx, activity_id)
            audience = self.k.memory._audience(tx, activity_id)
            if not self.settings().enabled:
                return []
            result = []
            for row in self.targets():
                if not row["policy"]["enabled"] or (
                    audience != "@self" and audience != row["conversation_id"]
                ):
                    continue
                result.append(
                    {
                        "conversation_id": row["conversation_id"],
                        "revision": row["revision"],
                        "label": row["policy"]["label"],
                        "topics": row["policy"]["topics"],
                        "allow_shares": row["policy"]["allow_shares"],
                        "allow_check_ins": row["policy"]["allow_check_ins"],
                    }
                )
                tx.execute(
                    "INSERT INTO outreach_seen_targets VALUES(?,?,?) ON "
                    "CONFLICT(activity_id,conversation_id) "
                    "DO UPDATE SET target_revision=excluded.target_revision",
                    (activity_id, row["conversation_id"], row["revision"]),
                )
                if len(result) >= 12:
                    break
            return result

    def propose(self, request, *, activity_id=None, key=None):
        request_key = (
            activity_id + ":" + key
            if activity_id and key
            else "operator:" + getattr(request, "request_id", "")
        )
        if not request_key or request_key == "operator:" or len(request_key) > 250:
            raise ValueError("主动联系需要稳定的请求编号")
        request_hash = sha256(request.model_dump_json().encode()).hexdigest()
        settings, now = self.settings(), self.clock.now()
        if activity_id and not settings.enabled:
            raise AdmissionDenied("主动联系未启用，只可由管理者保存待办")
        with self.db.transaction() as tx:
            if activity_id:
                self.k.lifecycle.check_admission(tx, activity_id)
                self.k.memory._assert_context(tx, activity_id)
            found = tx.execute(
                "SELECT id,request_fingerprint,0 AS merged FROM outreach_requests "
                "WHERE request_key=? UNION ALL SELECT request_id,fingerprint,1 "
                "FROM outreach_proposal_aliases WHERE request_key=?",
                (request_key, request_key),
            ).fetchone()
            if found:
                if found["request_fingerprint"] != request_hash:
                    raise Conflict("同一请求编号不能改写主动联系内容")
                return self.get(found["id"]) | ({"duplicate": True} if found["merged"] else {})
            target = self._target(tx, request.conversation_id)
            policy = target["policy"]
            if (
                not policy["enabled"]
                or not policy["allow_shares" if request.kind == "share" else "allow_check_ins"]
            ):
                raise AdmissionDenied("管理者尚未允许向此对象进行这类主动联系")
            if activity_id:
                if not tx.execute(
                    "SELECT 1 FROM outreach_seen_targets WHERE activity_id=? AND conversation_id=? "
                    "AND target_revision=?",
                    (activity_id, request.conversation_id, target["revision"]),
                ).fetchone():
                    raise Conflict("只能选择本轮已提供且配置仍有效的联系对象")
                selected = {(r["id"], r["revision"]) for r in self.k.memory.references(activity_id)}
                created_here = {
                    (r[0], r[1])
                    for r in tx.execute(
                        "SELECT DISTINCT m.id, m.revision FROM memories m "
                        "JOIN memory_evidence e ON e.memory_id=m.id "
                        "JOIN tool_calls t ON e.source_id='tool:'||t.id "
                        "WHERE t.activity_id=? AND m.status='active'",
                        (activity_id,),
                    )
                }
                if not all(
                    (r.id, r.revision) in (selected | created_here) for r in request.memories
                ):
                    raise Conflict("分享只能引用本轮实际读取的资料版本")
            memories = [r.model_dump() for r in request.memories]
            sources = self._sources(tx, memories, request.conversation_id)
            claims = claims_in(tx, memories) if memories else {}
            content = sorted(normalize(r["content"]) for r in sources) or ["check_in"]
            content_key = fingerprint(content)
            window = (
                timedelta(days=settings.duplicate_days)
                if request.kind == "share"
                else timedelta(hours=policy["minimum_interval_hours"])
            )
            earlier = self._recent_target_in(
                tx, request.conversation_id, request.kind, timestamp(now - window)
            )
            duplicate = next(
                (
                    r["id"]
                    for r in earlier
                    if r["content_key"] == content_key and (not claims or r["share_claims"] == "{}")
                ),
                None,
            )
            if claims and not duplicate:
                duplicate, retained = self._remaining_in(tx, claims, earlier)
                memories = [ref for ref in memories if ref["id"] in retained]
                sources = [r for r in sources if r["id"] in retained]
                claims = {key: claims[key] for key in retained}
                content_key = fingerprint(sorted(normalize(r["content"]) for r in sources))
            if duplicate:
                tx.execute(
                    "INSERT INTO outreach_proposal_aliases VALUES(?,?,?)",
                    (request_key, request_hash, duplicate),
                )
                return self.get(duplicate) | {"duplicate": True}
            if (
                tx.execute(
                    "SELECT count(*) FROM outreach_requests WHERE status IN "
                    "('waiting','reviewing','drafted','held')"
                ).fetchone()[0]
                >= settings.max_pending
            ):
                raise AdmissionDenied("未结束的主动联系候选已达上限")
            if (
                tx.execute(
                    "SELECT count(*) FROM outreach_requests WHERE created_at>?",
                    (timestamp(now - timedelta(days=1)),),
                ).fetchone()[0]
                >= settings.max_candidates_daily
            ):
                raise AdmissionDenied("24 小时内新增候选已达上限")
            parent = activity_id
            if parent:
                root_id = tx.execute(
                    "SELECT root_id FROM activities WHERE id=?", (parent,)
                ).fetchone()[0]
                if (
                    tx.execute(
                        "SELECT count(*) FROM outreach_requests WHERE root_id=?", (root_id,)
                    ).fetchone()[0]
                    >= settings.max_candidates_per_root
                ):
                    raise AdmissionDenied("原根活动的主动联系候选额度已用完")
            earliest = max(now, request.not_before or now)
            expires = min(
                request.expires_at or now + timedelta(hours=settings.candidate_ttl_hours),
                now + timedelta(days=7),
            )
            limits = [s["valid_until"] for s in sources]
            for bound in limits:
                if bound:
                    expires = min(expires, datetime.fromisoformat(bound))
            if expires <= earliest:
                raise ValueError("候选有效期必须晚于可开始时间及当前时间")
            review_id = self._activity_in(tx, request.conversation_id, parent)
            tx.executemany(
                "INSERT INTO memory_selections(activity_id,memory_id,revision) VALUES(?,?,?)",
                [(review_id, ref["id"], ref["revision"]) for ref in memories],
            )
            root_id = tx.execute(
                "SELECT root_id FROM activities WHERE id=?", (review_id,)
            ).fetchone()[0]
            request_id = str(uuid4())
            tx.execute(
                "INSERT INTO "
                "outreach_requests(id,conversation_id,root_id,creator_id,request_key,request_fingerprint,"
                "kind,memories,content_key,rationale,activity_id,not_before,expires_at,created_at,"
                "updated_at,share_claims) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    request_id,
                    request.conversation_id,
                    root_id,
                    activity_id,
                    request_key,
                    request_hash,
                    request.kind,
                    encode(memories),
                    content_key,
                    request.rationale,
                    review_id,
                    timestamp(earliest),
                    timestamp(expires),
                    timestamp(now),
                    timestamp(now),
                    encode(claims),
                ),
            )
            tx.execute(
                "INSERT INTO outreach_runs(activity_id,request_id) VALUES(?,?)",
                (review_id, request_id),
            )
            audit(
                tx,
                "outreach.proposed",
                request_id,
                {"creator_id": activity_id, "kind": request.kind},
                timestamp(now),
            )
        self.k.notify()
        return self.get(request_id) | {"merged_memories": len(request.memories) - len(memories)}

    def _recent_target_in(self, tx, conversation, kind, since):
        return tx.execute(
            "SELECT r.id,r.content_key,r.share_claims,r.rowid AS sequence FROM outreach_requests r "
            "LEFT JOIN deliveries d ON d.id=r.delivery_id WHERE r.conversation_id=? AND r.kind=? "
            "AND r.status NOT IN ('cancelled','expired','invalidated','merged') "
            "AND (r.status IN ('sent','skipped') OR d.status IN ('sending','unknown','sent') OR "
            "(r.expires_at>? AND NOT EXISTS(SELECT 1 FROM json_each(r.memories) j "
            "LEFT JOIN memories m "
            "ON m.id=json_extract(j.value,'$.id') WHERE m.id IS NULL OR m.status!='active' OR "
            "m.revision!=json_extract(j.value,'$.revision')))) "
            "AND (r.created_at>? OR d.sent_at>? OR d.status IN ('sending','unknown')) "
            "ORDER BY r.rowid DESC",
            (conversation, kind, timestamp(self.clock.now()), since, since),
        ).fetchall()

    @staticmethod
    def _remaining_in(tx, claims, earlier):
        index = ShareClaims(tx)
        groups = {mid: index.resolve(keys) for mid, keys in claims.items()}
        covered, kept, duplicate = set(), set(), None
        for row in earlier:
            previous = index.contents(row["share_claims"])
            if not duplicate and any(group & previous for group in groups.values()):
                duplicate = row["id"]
            covered.update(previous)
        # 已经有可单独提出的新事实时，优先它，免得较长的合并摘要再次带上旧事项。
        already_shared = covered.copy()
        for mid in sorted(
            groups, key=lambda key: (bool(groups[key] & already_shared), -len(groups[key]))
        ):
            if groups[mid] - covered:
                kept.add(mid)
                covered.update(groups[mid])
        return (None if kept else duplicate), kept

    def _activity_in(self, tx, conversation, parent):
        return self.k.activities.create_in(
            tx,
            ActivityRequest(
                kind="outreach",
                goal="只依据当前会话允许使用的资料，判断现在是否适合主动分享或问候。"
                "使用 outreach__decide 明确选择发送、暂缓或放弃；无需联系时不要凑一条消息。",
                origin="autonomous",
                parent_id=parent,
                conversation_id=conversation,
                priority=-30,
            ),
        )

    def get(self, request_id):
        with self.db.read() as tx:
            row = self._request(tx, request_id)
            activity = self.k.activities.get(row["activity_id"])
            ready_at, reason = self._ready_at(tx, row)
            row.pop("share_claims")
            return row | {
                "memories": json.loads(row["memories"]),
                "activity_status": activity["status"],
                "ready_at": timestamp(ready_at) if ready_at else None,
                "waiting_reason": reason,
                "delivery": self.k.outbox.get(row["delivery_id"]) if row["delivery_id"] else None,
                "target": self._target(tx, row["conversation_id"]),
            }

    def list(self):
        return [
            self.get(r["id"])
            for r in self.db.rows("SELECT id FROM outreach_requests ORDER BY rowid DESC LIMIT 100")
        ]

    def _ready_at(self, tx, row, *, sending=False):
        now, settings = self.clock.now(), self.settings()
        if row["status"] not in ACTIVE:
            return None, "此候选已经结束"
        if row["status"] == "held":
            return None, row["last_reason"] or "需要管理者核对原活动"
        if not settings.enabled or not self.k.scheduler.settings().enabled:
            return None, "主动联系或自动调度未启用"
        route = known_route(tx, row["conversation_id"])
        if blocked := self.k.channels.outreach_block(route):
            return None, blocked
        policy = self._target(tx, row["conversation_id"])["policy"]
        if (
            not policy["enabled"]
            or not policy["allow_shares" if row["kind"] == "share" else "allow_check_ins"]
        ):
            return None, "此对象未允许该类主动联系"
        if row["creator_id"]:
            creator = tx.execute(
                "SELECT status FROM activities WHERE id=?", (row["creator_id"],)
            ).fetchone()[0]
            if creator != "completed":
                return None, "等待提出候选的活动收尾"
        if tx.execute(
            "SELECT 1 FROM events e JOIN inbox i ON i.event_id=e.id "
            "WHERE e.conversation_id=? AND i.status IN ('pending','deferred') LIMIT 1",
            (row["conversation_id"],),
        ).fetchone():
            return None, "先处理此会话尚未审阅的来信"
        ready = max(now, datetime.fromisoformat(row["not_before"]))
        last_message = tx.execute(
            "SELECT max(e.received_at) FROM events e JOIN inbox i ON i.event_id=e.id "
            "WHERE e.conversation_id=? AND i.status!='ignored'",
            (row["conversation_id"],),
        ).fetchone()[0]
        if last_message:
            ready = max(
                ready,
                datetime.fromisoformat(last_message)
                + timedelta(minutes=policy["after_message_minutes"]),
            )
        deliveries = tx.execute(
            "SELECT r.conversation_id,r.kind,r.content_key,r.share_claims,d.status,d.sent_at FROM "
            "outreach_requests r JOIN deliveries d "
            "ON d.id=r.delivery_id WHERE r.id!=? AND (d.status IN ('sending','unknown') OR "
            "(d.status='sent' AND d.sent_at>?))",
            (row["id"], timestamp(now - timedelta(days=max(30, settings.duplicate_days)))),
        ).fetchall()
        target_deliveries = [
            d for d in deliveries if d["conversation_id"] == row["conversation_id"]
        ]
        if any(d["status"] in ("sending", "unknown") for d in target_deliveries):
            return None, "此对象还有发送中或结果未知的主动联系"
        sent = [
            datetime.fromisoformat(d["sent_at"]) for d in target_deliveries if d["status"] == "sent"
        ]
        if sent:
            ready = max(ready, max(sent) + timedelta(hours=policy["minimum_interval_hours"]))
        groups = [
            (deliveries, settings.max_contacts_daily, False),
            (target_deliveries, policy["max_daily"], False),
        ]
        reason = "等待安静时段、联系间隔或24小时额度"
        if row["kind"] == "share":
            matched, last_received = delivery_groups(tx, row, deliveries)
            if last_received:
                again = datetime.fromisoformat(last_received) + timedelta(
                    days=settings.duplicate_days
                )
                if again > ready:
                    ready, reason = again, "此对象已收到同一分享事项，等待重复分享间隔"
            groups.extend((group, settings.same_content_daily_targets, True) for group in matched)
        for group, cap, content_limit in groups:
            reserved = sum(d["status"] in ("sending", "unknown") for d in group)
            if reserved >= cap:
                if content_limit:
                    return None, "同一分享事项的对象额度已由在途或未知投递占用，等待原回执"
                return None, "主动联系额度被在途或未知投递占用，需先核对"
            recent = sorted(
                datetime.fromisoformat(d["sent_at"])
                for d in group
                if d["status"] == "sent" and d["sent_at"] > timestamp(now - timedelta(days=1))
            )
            if len(recent) + reserved >= cap:
                available = recent[len(recent) + reserved - cap] + timedelta(days=1)
                if available >= ready and content_limit:
                    reason = "同一分享事项已达到24小时对象上限，等待名额恢复"
                ready = max(ready, available)
        if policy["quiet_enabled"]:
            for _ in range(26 * 60 + 1):
                local = ready.astimezone(ZoneInfo(policy["timezone"]))
                start, end = policy["quiet_start_hour"], policy["quiet_end_hour"]
                quiet = (
                    start <= local.hour < end
                    if start < end
                    else local.hour >= start or local.hour < end
                )
                if not quiet:
                    break
                ready = (ready + timedelta(minutes=1)).replace(second=0, microsecond=0)
        if ready >= datetime.fromisoformat(row["expires_at"]):
            return None, (
                reason + "；" if "同一分享" in reason else ""
            ) + "候选会先于下次可联系时间到期，暂不安排"
        return (
            ready,
            reason if ready > now else "可以重新判断是否值得联系",
        )

    def allowed(self, activity_id):
        with self.db.read() as tx:
            row = tx.execute(
                "SELECT r.* FROM outreach_requests r WHERE activity_id=?", (activity_id,)
            ).fetchone()
            if not row or row["status"] not in ("waiting", "reviewing"):
                return False
            ready, _ = self._ready_at(tx, dict(row))
            return ready is not None and ready <= self.clock.now()

    def context(self, activity_id):
        with self.db.transaction() as tx:
            run = tx.execute(
                "SELECT * FROM outreach_runs WHERE activity_id=?", (activity_id,)
            ).fetchone()
            if not run:
                return None
            row = self._request(tx, run["request_id"])
            target = self._target(tx, row["conversation_id"])
            refs = json.loads(row["memories"])
            sources = self._sources(tx, refs, row["conversation_id"])
            # 仅重新选入目标受众允许的事实；原活动的自由文字理由不跨会话注入。
            for ref in refs:
                tx.execute(
                    "INSERT OR IGNORE INTO memory_selections(activity_id,memory_id,revision) "
                    "VALUES(?,?,?)",
                    (activity_id, ref["id"], ref["revision"]),
                )
            sequence = tx.execute(
                "SELECT coalesce(max(rowid),0) FROM events WHERE conversation_id=?",
                (row["conversation_id"],),
            ).fetchone()[0]
            tx.execute(
                "UPDATE outreach_runs SET target_revision=?,event_sequence=? WHERE activity_id=?",
                (target["revision"], sequence, activity_id),
            )
            tx.execute(
                "UPDATE outreach_requests SET status='reviewing' WHERE id=? "
                "AND status IN ('waiting','held','drafted')",
                (row["id"],),
            )
            context = {
                "id": row["id"],
                "kind": row["kind"],
                "expires_at": row["expires_at"],
                "recipient_id": recipient(known_route(tx, row["conversation_id"])),
                "target_topics": target["policy"]["topics"],
                "sources": [
                    self.k.memory.context_item(
                        self.k.memory._row(tx, s["id"], audience=row["conversation_id"])
                    )
                    | {"content": s["content"][:1500], "excerpt": len(s["content"]) > 1500}
                    for s in sources
                ],
                "instruction": "根据当前对象的兴趣、边界与近期交流判断是否值得打扰。"
                "发送正文只使用本次 sources 和获准作品，不声称对方提出了请求；不合适就跳过或暂缓。"
                "本轮仅使用 outreach__decide，发送文字不等于对方已经收到或满意。",
            }
            visible, comparisons = comparison_items(
                tx,
                self.k.memory,
                row,
                sources,
                timestamp(self.clock.now() - timedelta(days=self.settings().duplicate_days)),
                run["comparison_refs"],
            )
            if visible:
                context["comparison_statements"] = visible
                context["instruction"] += (
                    "逐条比较本次资料与对照陈述。若仅是同一事项的改写或翻译，"
                    "将本次资料 ID 和对照编号填入 same_as。话题相近、条件改变或新增事实分别处理。"
                    "对照资料只用于判断重复。"
                )
                self.k.memory._select_refs_in(
                    tx,
                    activity_id,
                    [{"id": r["id"], "revision": r["revision"]} for r in comparisons],
                )
            tx.execute(
                "UPDATE outreach_runs SET comparison_refs=? WHERE activity_id=?",
                (encode(comparisons), activity_id),
            )
            return context

    def assert_in(self, tx, activity_id, *, versions=True):
        run = tx.execute(
            "SELECT u.*,r.status,r.activity_id AS current_activity,r.conversation_id,r.expires_at "
            "FROM outreach_runs u JOIN outreach_requests r ON r.id=u.request_id WHERE "
            "u.activity_id=?",
            (activity_id,),
        ).fetchone()
        if not run:
            return
        # 已结束的旧评估是历史，不因之后的联系策略变化而擦除真实交付。
        if run["applied"]:
            return
        if (
            run["status"] not in ACTIVE
            or run["current_activity"] != activity_id
            or run["expires_at"] <= timestamp(self.clock.now())
        ):
            raise ContextInvalidated("主动联系已取消、过期或由新一轮评估替代")
        if (
            versions
            and run["target_revision"] is not None
            and not self._review_is_current(tx, run["conversation_id"], run)
        ):
            raise StaleActivityContext(activity_id)

    def decide(self, activity_id, decision):
        self.k.assert_context(activity_id)
        with self.db.transaction() as tx:
            self.k.memory._assert_context(tx, activity_id)
            self.assert_in(tx, activity_id)
            run = tx.execute(
                "SELECT * FROM outreach_runs WHERE activity_id=?", (activity_id,)
            ).fetchone()
            if not run:
                raise Conflict("此决定仅用于主动联系的目标会话评估")
            row = self._request(tx, run["request_id"])
            if (
                decision.revisit_at
                and not self.clock.now() + timedelta(minutes=5) <= decision.revisit_at
            ):
                raise ValueError("暂缓至少五分钟，避免反复思考")
            if decision.revisit_at and timestamp(decision.revisit_at) >= row["expires_at"]:
                raise ValueError("再次评估必须早于候选到期")
            data = decision.model_dump(mode="json")
            claims = json.loads(row["share_claims"])
            if claims:
                self._apply_comparisons_in(tx, row, run, claims, data)
            elif data["same_as"]:
                raise ValueError("此候选没有本轮可核对的分享事项")
            self.k.scheduler._store_decision_in(tx, activity_id, "outreach", data)
        return {"accepted": True, "end_activity": True}

    def _apply_comparisons_in(self, tx, row, run, claims, data):
        offered = json.loads(run["comparison_refs"] or "[]")
        index = ShareClaims(tx)
        for mid, number in data["same_as"].items():
            if number > len(offered) or mid not in offered[number - 1]["compare_with"]:
                raise ValueError("只能核对本轮实际展示的分享事项和对照编号")
            index.match(claims[mid], offered[number - 1]["claims"], row["activity_id"])
        if data["decision"] != "send" and not data["same_as"]:
            return
        sequence = tx.execute(
            "SELECT rowid FROM outreach_requests WHERE id=?", (row["id"],)
        ).fetchone()[0]
        since = timestamp(self.clock.now() - timedelta(days=self.settings().duplicate_days))
        earlier = [
            r
            for r in self._recent_target_in(tx, row["conversation_id"], "share", since)
            if r["sequence"] < sequence
        ]
        duplicate, kept = self._remaining_in(tx, claims, earlier)
        if duplicate:
            data.update(decision="skip", text="", revisit_at=None, merged_into=duplicate)
        elif data["decision"] == "send" and len(kept) < len(claims):
            refs = [ref for ref in json.loads(row["memories"]) if ref["id"] in kept]
            content = sorted(
                normalize(s["content"]) for s in self._sources(tx, refs, row["conversation_id"])
            )
            tx.execute(
                "UPDATE outreach_requests SET memories=?,share_claims=?,content_key=? WHERE id=?",
                (
                    encode(refs),
                    encode({mid: claims[mid] for mid in kept}),
                    fingerprint(content),
                    row["id"],
                ),
            )
            data.update(
                decision="defer",
                text="",
                revisit_at=timestamp(self.clock.now()),
                remaining_items=True,
            )

    def finish_in(self, tx, activity_id):
        run = tx.execute(
            "SELECT * FROM outreach_runs WHERE activity_id=?", (activity_id,)
        ).fetchone()
        if not run or run["applied"]:
            return
        row = self._request(tx, run["request_id"])
        decision = self.k.scheduler.decision(activity_id)
        if not decision or decision["kind"] != "outreach":
            return
        data = decision["data"]
        tx.execute("UPDATE outreach_runs SET applied=1 WHERE activity_id=?", (activity_id,))
        tx.execute(
            "UPDATE outreach_requests SET decision_reason=?,revision=revision+1,updated_at=? "
            "WHERE id=?",
            (data["reason"], timestamp(self.clock.now()), row["id"]),
        )
        if data["decision"] == "skip":
            if data.get("merged_into"):
                tx.execute(
                    "UPDATE outreach_requests SET merged_into=? WHERE id=?",
                    (data["merged_into"], row["id"]),
                )
                self._close_in(tx, row, "merged", "同一对象已有相同分享事项，沿用原候选")
            else:
                self._close_in(tx, row, "skipped", "角色判断此次不宜联系")
        elif data["decision"] == "defer":
            reason = (
                "重复事项已合并，仅评估余下的新资料"
                if data.get("remaining_items")
                else "角色选择稍后再评估"
            )
            self._new_review_in(tx, row, data["revisit_at"], reason)
        else:
            delivery = tx.execute(
                "SELECT id FROM deliveries WHERE activity_id=? AND "
                "json_extract(payload,'$.outreach_id')=? "
                "ORDER BY rowid DESC LIMIT 1",
                (activity_id, row["id"]),
            ).fetchone()
            if delivery:
                tx.execute(
                    "UPDATE outreach_requests SET delivery_id=?,status='drafted' WHERE id=?",
                    (delivery[0], row["id"]),
                )

    def payload(self, activity_id, text):
        with self.db.read() as tx:
            row = tx.execute(
                "SELECT r.id,r.conversation_id FROM outreach_runs u "
                "JOIN outreach_requests r ON r.id=u.request_id WHERE u.activity_id=?",
                (activity_id,),
            ).fetchone()
            if not row:
                return None
            return {"text": text, "outreach_id": row["id"]}

    def _verify_attachments(self, tx, row, payload):
        if payload.get("attachments"):
            raise ContextInvalidated("主动联系不支持未授权的附加文件")

    def queued_in(self, tx, delivery_id):
        delivery = tx.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone()
        run = tx.execute(
            "SELECT * FROM outreach_runs WHERE activity_id=?", (delivery["activity_id"],)
        ).fetchone()
        if not run:
            return
        row = self._request(tx, run["request_id"])
        decision = self.k.scheduler.decision(delivery["activity_id"])
        payload = json.loads(delivery["payload"])
        self._verify_attachments(tx, row, payload)
        if row["status"] not in ("waiting", "reviewing", "drafted") or row[
            "expires_at"
        ] <= timestamp(self.clock.now()):
            raise AdmissionDenied("候选已结束或暂停，不能重新排队旧草稿")
        if (
            row["activity_id"] != delivery["activity_id"]
            or not decision
            or decision["kind"] != "outreach"
            or decision["data"]["decision"] != "send"
            or decision["data"]["text"] != payload.get("text")
            or payload.get("outreach_id") != row["id"]
        ):
            raise Conflict("主动联系必须使用本轮明确选择的正文与候选")
        if (
            row["delivery_id"]
            and tx.execute(
                "SELECT status FROM deliveries WHERE id=?", (row["delivery_id"],)
            ).fetchone()[0]
            != "cancelled"
        ):
            raise Conflict("此候选已有投递，不能重复排队")
        tx.execute(
            "UPDATE outreach_requests SET status='drafted',delivery_id=? WHERE id=?",
            (delivery_id, row["id"]),
        )

    def _close_in(self, tx, row, status, reason):
        now = timestamp(self.clock.now())
        if row["delivery_id"]:
            tx.execute(
                "UPDATE deliveries SET status='cancelled',error=?,updated_at=? WHERE id=? "
                "AND status='pending'",
                (reason, now, row["delivery_id"]),
            )
        tx.execute(
            "UPDATE outreach_requests SET "
            "status=?,last_reason=?,revision=revision+1,updated_at=? WHERE id=?",
            (status, reason, now, row["id"]),
        )
        if status == "invalidated":
            tx.execute(
                "UPDATE outreach_requests SET rationale='',decision_reason='' WHERE id=?",
                (row["id"],),
            )
        tx.execute(
            "UPDATE scheduler_jobs SET status='done',reason=?,updated_at=? WHERE "
            "activity_id=? AND status!='running'",
            (reason, now, row["activity_id"]),
        )
        tx.execute(
            "UPDATE activities SET status='cancelled',due_at=NULL WHERE id=? AND status IN "
            "('queued','paused','waiting','interrupted')",
            (row["activity_id"],),
        )
        audit(tx, "outreach." + status, row["id"], {}, now)

    def _new_review_in(self, tx, row, due, reason):
        if row["reviews"] >= self.settings().max_reviews:
            tx.execute(
                "UPDATE outreach_requests SET "
                "status='held',last_reason=?,revision=revision+1 WHERE id=?",
                ("评估次数已达上限，保留记录等待管理者处理", row["id"]),
            )
            return
        tx.execute("UPDATE outreach_runs SET applied=1 WHERE activity_id=?", (row["activity_id"],))
        tx.execute(
            "UPDATE scheduler_jobs SET status='done' WHERE activity_id=?", (row["activity_id"],)
        )
        tx.execute(
            "UPDATE activities SET status='cancelled' WHERE id=? AND status IN "
            "('queued','waiting','paused','interrupted')",
            (row["activity_id"],),
        )
        activity = self._activity_in(tx, row["conversation_id"], row["activity_id"])
        tx.executemany(
            "INSERT INTO memory_selections(activity_id,memory_id,revision) VALUES(?,?,?)",
            [(activity, ref["id"], ref["revision"]) for ref in json.loads(row["memories"])],
        )
        tx.execute(
            "INSERT INTO outreach_runs(activity_id,request_id) VALUES(?,?)", (activity, row["id"])
        )
        tx.execute(
            "UPDATE outreach_requests SET "
            "activity_id=?,delivery_id=NULL,status='waiting',not_before=?,reviews=reviews+1,"
            "last_reason=?,revision=revision+1,updated_at=? WHERE id=?",
            (activity, due, reason, timestamp(self.clock.now()), row["id"]),
        )

    def tick(self):
        now = timestamp(self.clock.now())
        with self.db.transaction() as tx:
            for raw in tx.execute(
                "SELECT * FROM outreach_requests WHERE status IN "
                "('waiting','reviewing','drafted','held')"
            ).fetchall():
                row = dict(raw)
                delivery = (
                    tx.execute(
                        "SELECT * FROM deliveries WHERE id=?", (row["delivery_id"],)
                    ).fetchone()
                    if row["delivery_id"]
                    else None
                )
                if delivery and delivery["status"] == "sent":
                    tx.execute(
                        "UPDATE outreach_requests SET "
                        "status='sent',revision=revision+1,updated_at=? WHERE id=?",
                        (now, row["id"]),
                    )
                    continue
                if delivery and delivery["status"] in ("sending", "unknown"):
                    continue
                if row["expires_at"] <= now:
                    self._close_in(tx, row, "expired", "候选已过期，不在醒来或重启后补发")
                    continue
                try:
                    self._sources(tx, json.loads(row["memories"]), row["conversation_id"])
                    self.k.memory._assert_context(tx, row["activity_id"], activity_versions=False)
                except ContextInvalidated:
                    self._close_in(tx, row, "invalidated", "资料或原活动依据已失效")
                    continue
                if row["creator_id"] and tx.execute(
                    "SELECT status FROM activities WHERE id=?", (row["creator_id"],)
                ).fetchone()[0] in ("cancelled", "failed"):
                    self._close_in(tx, row, "cancelled", "提出候选的活动未正常完成")
                    continue
                if delivery and delivery["status"] == "pending":
                    run = tx.execute(
                        "SELECT * FROM outreach_runs WHERE activity_id=?", (row["activity_id"],)
                    ).fetchone()
                    if not self._review_is_current(tx, row["conversation_id"], run):
                        tx.execute(
                            "UPDATE deliveries SET "
                            "status='cancelled',error='会话或联系规则有更新，旧草稿撤销',"
                            "updated_at=? WHERE "
                            "id=?",
                            (now, row["delivery_id"]),
                        )
                        self._new_review_in(tx, row, now, "会话或联系规则更新，需要重新评估")
                elif delivery and delivery["status"] in ("failed", "cancelled"):
                    tx.execute(
                        "UPDATE outreach_requests SET status='held',last_reason=? WHERE id=?",
                        ("原投递失败或取消，请先核对", row["id"]),
                    )
                elif tx.execute(
                    "SELECT 1 FROM scheduler_jobs WHERE activity_id=? AND status='held'",
                    (row["activity_id"],),
                ).fetchone():
                    tx.execute(
                        "UPDATE outreach_requests SET status='held',last_reason=? WHERE id=?",
                        ("本轮执行暂停，请查看原活动与额度", row["id"]),
                    )

    def dispatch_due(self):
        if self.k.lifecycle.state()["phase"] != "awake":
            return
        for row in self.db.rows(
            "SELECT activity_id FROM outreach_requests WHERE status IN ('waiting','reviewing')"
        ):
            if self.allowed(row["activity_id"]):
                with self.db.transaction() as tx:
                    now = timestamp(self.clock.now())
                    tx.execute(
                        "INSERT OR IGNORE INTO scheduler_jobs "
                        "VALUES(?,'outreach','ready','主动联系候选待评估',?,?)",
                        (row["activity_id"], now, now),
                    )

    def next_at(self):
        if not self.settings().enabled or not self.k.scheduler.settings().enabled:
            return None
        dates = []
        with self.db.read() as tx:
            for raw in tx.execute(
                "SELECT r.* FROM outreach_requests r LEFT JOIN deliveries d ON d.id=r.delivery_id "
                "WHERE r.status IN ('waiting','reviewing','drafted','held') AND "
                "(d.status IS NULL OR d.status NOT IN ('sending','unknown'))"
            ):
                row = dict(raw)
                ready, _ = self._ready_at(tx, row)
                dates.append(row["expires_at"])
                if ready:
                    dates.append(timestamp(ready))
        return min(dates) if dates else None

    def before_send_in(self, tx, delivery):
        row = tx.execute(
            "SELECT r.* FROM outreach_runs u JOIN outreach_requests r ON r.id=u.request_id "
            "WHERE u.activity_id=?",
            (delivery["activity_id"],),
        ).fetchone()
        if not row:
            return
        row = dict(row)
        self._verify_attachments(tx, row, json.loads(delivery["payload"]))
        self._sources(tx, json.loads(row["memories"]), row["conversation_id"])
        run = tx.execute(
            "SELECT * FROM outreach_runs WHERE activity_id=?", (delivery["activity_id"],)
        ).fetchone()
        if row["activity_id"] != delivery["activity_id"] or not self._review_is_current(
            tx, row["conversation_id"], run
        ):
            raise AdmissionDenied("来信或联系规则已变化，请先重新评估草稿")
        ready, reason = self._ready_at(tx, row, sending=True)
        if (
            ready is None
            or ready > self.clock.now()
            or row["expires_at"] <= timestamp(self.clock.now())
        ):
            raise AdmissionDenied(reason)
        claims = json.loads(row["share_claims"])
        if claims:
            # 投递占用当时已核对的事项。之后撤回对照资料仍保留这条实际回执的频率记录。
            index = ShareClaims(tx)
            frozen = {mid: sorted(index.resolve(keys)) for mid, keys in claims.items()}
            if frozen != claims:
                tx.execute(
                    "UPDATE outreach_requests SET share_claims=? WHERE id=?",
                    (encode(frozen), row["id"]),
                )

    def cancel(self, request_id, control):
        with self.db.transaction() as tx:
            row = self._request(tx, request_id)
            if row["revision"] != control.expected_revision:
                raise Conflict("候选版本已变化，请刷新")
            if row["status"] not in ACTIVE:
                raise Conflict("候选已经结束")
            self._close_in(tx, row, "cancelled", control.reason)
        self.k.notify()
        return self.get(request_id)

    def retry(self, request_id, control):
        with self.db.transaction() as tx:
            row = self._request(tx, request_id)
            if row["revision"] != control.expected_revision or row["status"] != "held":
                raise Conflict("只能处理当前版本的暂停候选")
            if tx.execute(
                "SELECT 1 FROM work WHERE activity_id IN (SELECT activity_id FROM "
                "outreach_runs WHERE request_id=?) "
                "AND status IN ('running','unknown')",
                (request_id,),
            ).fetchone():
                raise AdmissionDenied("存在运行中或结果未知的工作，请先核对")
            if row["delivery_id"]:
                delivery = tx.execute(
                    "SELECT status,attempts FROM deliveries WHERE id=?", (row["delivery_id"],)
                ).fetchone()
                if (
                    delivery["status"] == "failed"
                    and delivery["attempts"] < self.k.outbox.max_attempts
                ):
                    tx.execute(
                        "UPDATE deliveries SET status='pending' WHERE id=?", (row["delivery_id"],)
                    )
                    tx.execute(
                        "UPDATE outreach_requests SET status='drafted',revision=revision+1 "
                        "WHERE id=?",
                        (request_id,),
                    )
                else:
                    raise AdmissionDenied("请先核对原投递；不能用新的发送绕过未知结果")
            else:
                if row["reviews"] >= self.settings().max_reviews:
                    raise AdmissionDenied("候选评估次数已达上限；原记录和费用保持")
                self._new_review_in(tx, row, timestamp(self.clock.now()), control.reason)
        self.k.notify()
        return self.get(request_id)
