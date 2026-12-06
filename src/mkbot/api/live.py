"""只读实时状态、浏览器浏览镜像与统一时间线接口（绝不修改状态或抢占控制权）。"""

import json
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Query, Response

from mkbot.domain.errors import NotFound
from mkbot.runtime.kernel import Kernel

BROWSER_READ_TOOLS = (
    "browser__goto",
    "browser__search",
    "browser__scroll",
    "browser__back",
    "browser__observe",
    "browser__capture",
)

BROWSER_ALL_TOOLS = BROWSER_READ_TOOLS + (
    "browser__click",
    "browser__type",
    "browser__screenshot",
)


def _loads(raw: Any, default: Any = None) -> Any:
    if raw is None:
        return default
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


def _clean_excerpt(text: str, limit: int = 1200) -> str:
    if not text:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    joined = "\n".join(lines)
    if len(joined) > limit:
        return joined[:limit].rstrip() + "…"
    return joined


def _host(url: str | None) -> str:
    if not url:
        return ""
    try:
        return urlsplit(url).netloc or url
    except Exception:
        return url


def _channel_label(conversation_id: str | None, source: str | None = None) -> str:
    cid = conversation_id or ""
    if cid.startswith("tencent:") or (source or "").startswith("tencent"):
        return "QQ 群聊" if ":group:" in cid else "QQ 私聊"
    if cid.startswith("onebot:"):
        return "OneBot"
    if cid.startswith("chat:"):
        return "工作台私聊"
    return source or cid or "对话"


def _summarize_tool(row: dict) -> dict | None:
    tool = row["tool"]
    status = row["status"]
    ts = row["finished_at"] or row["started_at"]
    args = _loads(row["arguments"], {}) or {}
    res = _loads(row["result"], {}) or {}
    data = res.get("data") if isinstance(res, dict) and isinstance(res.get("data"), dict) else {}
    err = res.get("error") if isinstance(res, dict) else None

    if tool in BROWSER_ALL_TOOLS:
        url = data.get("url") or args.get("url")
        title = (data.get("title") or "").strip()
        excerpt = _clean_excerpt(data.get("text") or "", 900)
        query = (args.get("query") or "").strip()
        if tool == "browser__search":
            headline = f"搜索「{query}」" if query else "网页搜索"
            if title:
                headline += f" · {title}"
        elif tool == "browser__goto":
            headline = f"浏览 {title or _host(url) or '网页'}"
        elif tool == "browser__scroll":
            scroll_y = data.get("scroll_y")
            scroll_h = data.get("scroll_height")
            pct = (
                f" ({min(100, round(scroll_y / scroll_h * 100))}%)" if scroll_y and scroll_h else ""
            )
            headline = f"向下翻阅 {title or _host(url) or '页面'}{pct}"
        elif tool == "browser__click":
            headline = f"点击页面元素 #{args.get('control', '?')}"
        elif tool == "browser__type":
            headline = f"在输入框 #{args.get('control', '?')} 输入内容"
        elif tool == "browser__back":
            headline = f"返回上一页 · {title or _host(url)}"
        elif tool == "browser__screenshot":
            headline = f"截取网页画面 · {title or _host(url)}"
        else:
            headline = f"查看网页 · {title or _host(url)}"
        detail = str(err) if status != "succeeded" and err else excerpt
        return {
            "id": f"tool:{row['id']}",
            "timestamp": ts,
            "category": "browse",
            "icon": "🌐",
            "title": headline,
            "detail": detail,
            "url": url,
            "status": status,
            "meta": {"tool": tool, "page_title": title, "query": query},
        }

    if tool == "life__wait_until":
        reason = (args.get("reason") or "短暂休息一会儿").strip()
        until = args.get("until") or ""
        return {
            "id": f"tool:{row['id']}",
            "timestamp": ts,
            "category": "activity",
            "icon": "🧋",
            "title": "歇息发呆",
            "detail": reason,
            "url": None,
            "status": status,
            "meta": {"tool": tool, "until": until},
        }

    if tool == "life__sleep":
        reason = (args.get("reason") or "准备睡觉").strip()
        return {
            "id": f"tool:{row['id']}",
            "timestamp": ts,
            "category": "activity",
            "icon": "🌙",
            "title": "进入休息睡眠",
            "detail": reason,
            "url": None,
            "status": status,
            "meta": {"tool": tool},
        }

    if tool.startswith("mcp_"):
        short = tool.split("__", 1)[-1]
        cmd = args.get("command") or args.get("path") or args.get("action") or ""
        return {
            "id": f"tool:{row['id']}",
            "timestamp": ts,
            "category": "activity",
            "icon": "💻",
            "title": f"小电脑 · {short}",
            "detail": str(cmd)[:240] if cmd else (str(err)[:240] if err else ""),
            "url": None,
            "status": status,
            "meta": {"tool": tool},
        }

    return None


def _build_live_snapshot(k: Kernel, limit: int, category: str) -> dict:
    try:
        persona = k.config.get("persona")["content"]
    except NotFound:
        persona = {}

    preview_meta = k.browser.preview_meta()
    channels_info = []
    for cid, adapter in k.channels.adapters.items():
        try:
            st = adapter.status()
            conn = st.get("connection") or {}
            gw = conn.get("gateway") or {}
            channels_info.append(
                {
                    "id": cid,
                    "title": getattr(adapter, "title", cid),
                    "transport": conn.get("transport"),
                    "state": gw.get("state") or ("ready" if conn.get("secret_ready") else "idle"),
                    "allow_outreach": bool(conn.get("allow_outreach")),
                }
            )
        except Exception:
            continue

    with k.db.read() as tx:
        char_row = dict(
            tx.execute(
                "SELECT name, phase, paused, wake_at, health FROM characters WHERE id='main'"
            ).fetchone()
        )
        body_raw = tx.execute("SELECT state FROM body_state WHERE id='main'").fetchone()
        body_state = _loads(body_raw["state"], {}) if body_raw else {}

        sched_raw = tx.execute(
            "SELECT next_idle_at, idle_day, idle_started, last_reason, updated_at "
            "FROM scheduler_state WHERE id='main'"
        ).fetchone()
        sched = dict(sched_raw) if sched_raw else {}

        bw_raw = tx.execute(
            "SELECT state, page_state, url, owner, detail, revision "
            "FROM browser_workspace WHERE id=1"
        ).fetchone()
        bw = dict(bw_raw) if bw_raw else {}

        running_raw = tx.execute(
            "SELECT id, kind, origin, conversation_id, status, steps, created_at, updated_at "
            "FROM activities WHERE status='running' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        running = dict(running_raw) if running_raw else None

        latest_tool_rows = [
            dict(r)
            for r in tx.execute(
                "SELECT id, activity_id, tool, status, arguments, result, started_at, finished_at "
                "FROM tool_calls ORDER BY rowid DESC LIMIT 120"
            )
        ]

        # Extract recent browsed pages (deduplicated consecutive same URL+title)
        recent_pages: list[dict] = []
        seen_recent: set[tuple[str, str]] = set()
        latest_page_info: dict = {}
        last_wait_reason = ""
        last_wait_until = ""

        for row in latest_tool_rows:
            tool = row["tool"]
            args = _loads(row["arguments"], {}) or {}
            if not last_wait_reason and tool == "life__wait_until" and row["status"] == "succeeded":
                last_wait_reason = (args.get("reason") or "").strip()
                last_wait_until = args.get("until") or ""
            if tool in BROWSER_READ_TOOLS and row["status"] == "succeeded":
                res = _loads(row["result"], {}) or {}
                data = (
                    res.get("data")
                    if isinstance(res, dict) and isinstance(res.get("data"), dict)
                    else {}
                )
                url = data.get("url") or args.get("url")
                title = (data.get("title") or "").strip()
                excerpt = _clean_excerpt(data.get("text") or "", 1800)
                if url:
                    page_rec = {
                        "id": row["id"],
                        "timestamp": row["finished_at"] or row["started_at"],
                        "tool": tool,
                        "url": url,
                        "host": _host(url),
                        "title": title or _host(url),
                        "query": (args.get("query") or "").strip(),
                        "excerpt": excerpt,
                        "scroll_y": data.get("scroll_y"),
                        "scroll_height": data.get("scroll_height"),
                    }
                    if not latest_page_info:
                        latest_page_info = page_rec
                    dedup_key = (url, title)
                    if dedup_key not in seen_recent and len(recent_pages) < 15:
                        seen_recent.add(dedup_key)
                        recent_pages.append(page_rec)

        # Determine active activity latest tool
        current_info = None
        if running:
            act_tool = next(
                (r for r in latest_tool_rows if r["activity_id"] == running["id"]), None
            )
            act_tool_summary = _summarize_tool(act_tool) if act_tool else None
            current_info = {
                "id": running["id"],
                "kind": running["kind"],
                "origin": running["origin"],
                "steps": running["steps"],
                "started_at": running["created_at"],
                "updated_at": running["updated_at"],
                "latest_tool": act_tool["tool"] if act_tool else None,
                "latest_title": act_tool_summary["title"] if act_tool_summary else None,
            }

        # Compose human-friendly live summary
        phase = char_row.get("phase") or "awake"
        paused = bool(char_row.get("paused"))
        if paused:
            live_state = "paused"
            summary = "已暂停全部活动"
        elif phase == "sleeping":
            live_state = "sleeping"
            summary = "正在睡眠休息中"
        elif current_info:
            live_state = "running"
            kind = current_info["kind"]
            if kind == "chat":
                summary = "正在回复好友消息…"
            elif kind == "outreach":
                summary = "正在斟酌要不要主动给朋友发消息…"
            elif current_info.get("latest_title"):
                summary = f"正在自由活动 · {current_info['latest_title']}"
            else:
                summary = "正在自由冲浪活动中…"
        else:
            live_state = "idle"
            if last_wait_reason:
                summary = f"歇息中：{last_wait_reason}"
            else:
                summary = "空闲在线，等待下一次自主冲浪或来信"

        # Build unified timeline
        timeline: list[dict] = []

        if category in ("all", "browse", "activity"):
            for row in latest_tool_rows:
                item = _summarize_tool(row)
                if item and (category == "all" or item["category"] == category):
                    timeline.append(item)

        if category in ("all", "journal"):
            for r in tx.execute(
                "SELECT id, kind, title, content, tags, created_at "
                "FROM character_journal ORDER BY rowid DESC LIMIT 40"
            ):
                tags = _loads(r["tags"], []) or []
                timeline.append(
                    {
                        "id": f"journal:{r['id']}",
                        "timestamp": r["created_at"],
                        "category": "journal",
                        "icon": "📓",
                        "title": f"手记 · {r['title'] or '无题'}",
                        "detail": r["content"],
                        "url": None,
                        "status": "succeeded",
                        "meta": {"kind": r["kind"], "tags": tags},
                    }
                )

        if category in ("all", "chat"):
            for r in tx.execute(
                "SELECT id, source, conversation_id, payload, occurred_at, received_at "
                "FROM events ORDER BY rowid DESC LIMIT 40"
            ):
                p = _loads(r["payload"], {}) or {}
                text = (p.get("text") or "").strip()
                if not text and not p.get("attachments"):
                    continue
                label = _channel_label(r["conversation_id"], r["source"])
                timeline.append(
                    {
                        "id": f"event:{r['id']}",
                        "timestamp": r["received_at"] or r["occurred_at"],
                        "category": "chat",
                        "icon": "📩",
                        "title": f"收到 {label} 来信",
                        "detail": text or "（附件消息）",
                        "url": None,
                        "status": "succeeded",
                        "meta": {"direction": "in", "channel": label},
                    }
                )
            for r in tx.execute(
                "SELECT id, conversation_id, payload, status, receipt, error, updated_at, sent_at "
                "FROM deliveries ORDER BY rowid DESC LIMIT 40"
            ):
                p = _loads(r["payload"], {}) or {}
                rec = _loads(r["receipt"], {}) or {}
                text = (p.get("text") or "").strip()
                label = _channel_label(r["conversation_id"])
                proactive = bool(rec.get("proactive"))
                timeline.append(
                    {
                        "id": f"delivery:{r['id']}",
                        "timestamp": r["sent_at"] or r["updated_at"],
                        "category": "chat",
                        "icon": "💌" if proactive else "💬",
                        "title": f"{'主动私聊' if proactive else '回复'} {label}",
                        "detail": text or (r["error"] or ""),
                        "url": None,
                        "status": r["status"],
                        "meta": {"direction": "out", "proactive": proactive, "channel": label},
                    }
                )
            for r in tx.execute(
                "SELECT id, conversation_id, kind, status, decision_reason, rationale, updated_at "
                "FROM outreach_requests WHERE status IN ('skipped', 'deferred') "
                "ORDER BY rowid DESC LIMIT 20"
            ):
                status_text = "暂不打扰" if r["status"] == "skipped" else "稍后再看"
                timeline.append(
                    {
                        "id": f"outreach:{r['id']}",
                        "timestamp": r["updated_at"],
                        "category": "chat",
                        "icon": "💭",
                        "title": f"主动联系思考（{status_text}）",
                        "detail": r["decision_reason"] or r["rationale"] or "",
                        "url": None,
                        "status": r["status"],
                        "meta": {"kind": r["kind"]},
                    }
                )

        if category in ("all", "memory"):
            for r in tx.execute(
                "SELECT id, kind, content, created_at FROM memories "
                "WHERE status='active' ORDER BY rowid DESC LIMIT 30"
            ):
                timeline.append(
                    {
                        "id": f"memory:{r['id']}",
                        "timestamp": r["created_at"],
                        "category": "memory",
                        "icon": "🧠",
                        "title": f"记下记忆（{r['kind']}）",
                        "detail": r["content"],
                        "url": None,
                        "status": "succeeded",
                        "meta": {"kind": r["kind"]},
                    }
                )

        timeline.sort(key=lambda item: item["timestamp"] or "", reverse=True)
        timeline = timeline[:limit]

        # Lightweight stats
        stats = {
            "activities": tx.execute("SELECT count(*) FROM activities").fetchone()[0],
            "pages_browsed": tx.execute(
                "SELECT count(*) FROM tool_calls "
                "WHERE tool IN ('browser__goto','browser__search') AND status='succeeded'"
            ).fetchone()[0],
            "journals": tx.execute("SELECT count(*) FROM character_journal").fetchone()[0],
            "memories": tx.execute(
                "SELECT count(*) FROM memories WHERE status='active'"
            ).fetchone()[0],
            "messages_sent": tx.execute(
                "SELECT count(*) FROM deliveries WHERE status='sent'"
            ).fetchone()[0],
        }
        in_sum = cached_sum = 0
        for r in tx.execute(
            "SELECT usage FROM model_calls WHERE usage IS NOT NULL ORDER BY rowid DESC LIMIT 30"
        ):
            u = _loads(r["usage"], {}) or {}
            in_sum += int(u.get("input_tokens") or 0)
            cached_sum += int(u.get("cached_input_tokens") or 0)
        stats["cache_hit_pct"] = round(cached_sum / in_sum * 100, 1) if in_sum else None

    live_url = preview_meta.get("url") or bw.get("url") or latest_page_info.get("url")
    live_title = preview_meta.get("title") or latest_page_info.get("title") or _host(live_url)
    has_live_page = bool(getattr(k.browser.driver, "page", None) is not None)

    return {
        "as_of": k.clock.now().isoformat(),
        "read_only": True,
        "character": {
            "name": persona.get("name") or char_row.get("name") or "mkbot",
            "phase": phase,
            "paused": paused,
            "health": char_row.get("health") or "healthy",
            "wake_at": char_row.get("wake_at"),
            "energy": round(float(body_state.get("energy", 100.0)), 1),
            "social_load": round(float(body_state.get("social_load", 0.0)), 1),
            "awake_since": body_state.get("awake_since"),
        },
        "activity": {
            "state": live_state,
            "summary": summary,
            "current": current_info,
            "next_idle_at": sched.get("next_idle_at"),
            "idle_started_today": int(sched.get("idle_started") or 0),
            "last_wait_reason": last_wait_reason,
            "last_wait_until": last_wait_until,
            "channels": channels_info,
        },
        "browser": {
            "state": bw.get("state") or "closed",
            "page_state": bw.get("page_state") or "closed",
            "url": live_url,
            "host": _host(live_url),
            "title": live_title,
            "excerpt": latest_page_info.get("excerpt") or "",
            "has_preview": bool(preview_meta.get("has_preview") or has_live_page),
            "preview_updated_at": preview_meta.get("captured_at")
            or latest_page_info.get("timestamp"),
            "recent_pages": recent_pages,
        },
        "timeline": timeline,
        "stats": stats,
    }


def create_live_router(kernel_dependency):
    router = APIRouter(prefix="/api/live")
    KernelDependency = Annotated[Kernel, Depends(kernel_dependency)]

    @router.get("")
    def live_snapshot(
        k: KernelDependency,
        response: Response,
        limit: int = Query(default=60, ge=5, le=200),
        category: Literal["all", "browse", "journal", "chat", "memory", "activity"] = "all",
    ):
        response.headers["Cache-Control"] = "private, no-store"
        return _build_live_snapshot(k, limit=limit, category=category)

    return router
