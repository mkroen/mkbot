"""活动内的技能目录。目录回执保存选择，方法正文只出现在有效的当前页。"""

import hashlib
import json

from pydantic import Field

from mkbot.domain.models import StrictModel
from mkbot.models.contracts import MAX_LOGICAL_BYTES
from mkbot.plugins.contracts import Manifest, Plugin, PluginId, Tool, ToolResult
from mkbot.runtime.personal_plans import has_personal_plans_in
from mkbot.runtime.scheduling import ChatChoice, SingleChatChoice
from mkbot.storage.database import encode

CARD_COUNT = 8
METHOD_CHARS = 1500
TOOL_PAGE = 10
SCHEMA_BYTES = 48_000
CONTEXTUAL = {"reader", "history"}


class Search(StrictModel):
    query: str = Field(
        default="", max_length=200, description="技能标识、名称或适用条件。留空浏览目录。"
    )
    offset: int = Field(default=0, ge=0)


class Open(StrictModel):
    skill_id: PluginId
    edition: str = Field(pattern=r"^[a-f0-9]{64}$", description="能力卡上的 edition")
    offset: int = Field(default=0, ge=0, description="方法正文的字符位置")
    tool_offset: int = Field(default=0, ge=0, description="工具清单的位置")


class Close(StrictModel):
    pass


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def available(rows, loaded, tx=None, kind=None, activity_id=None):
    result = {
        pid: row
        for pid, row in rows.items()
        if row["binding"]
        and (pid in loaded or (pid not in CONTEXTUAL and row["source"] != "builtin:receipts"))
    }
    if not activity_id or not ({"plans", "curiosity"} & result.keys()):
        return result
    run = (
        kind == "plan_step"
        and tx.execute(
            "SELECT q.plan_id AS question FROM plan_runs r LEFT JOIN curiosity_questions q "
            "ON q.plan_id=r.plan_id WHERE r.activity_id=?",
            (activity_id,),
        ).fetchone()
    )
    for plugin, name, applicable in (
        ("plans", "plans__schedule", kind == "idle" and has_personal_plans_in(tx, activity_id)),
        ("plans", "plans__progress", run),
        ("curiosity", "curiosity__record", run and run["question"]),
    ):
        if plugin in result and not applicable:
            row = result[plugin]
            result[plugin] = row | {"tools": [tool for tool in row["tools"] if tool != name]}
    return result


def initial_core(catalog, rows, loaded):
    included = set()
    count = size = chars = 0
    for pid in sorted(
        rows, key=lambda key: (key != catalog.directory_id, key != catalog.receipt_reader)
    ):
        row = rows[pid]
        if pid not in catalog.core or (row["on_demand"] and pid not in loaded):
            continue
        text_size = len(row["description"]) + len(row["instructions"])
        schema_size = sum(catalog.schema_sizes[name] for name in row["tools"])
        if (
            count + len(row["tools"]) > 50 - TOOL_PAGE
            or size + schema_size > 72_000
            or text_size > 1800
            or chars + text_size > 16_000
        ):
            continue
        included.add(pid)
        count += len(row["tools"])
        size += schema_size
        chars += text_size
    return included


def usable_card(row, inline, rows, directory):
    return (
        row["id"] != directory
        and (row["id"] not in inline or row["on_demand"])
        and all(dep in rows for dep in row["binding"]["dependencies"])
    )


def search_page(rows, inline, directory, query, offset):
    words = query.casefold().split()
    matches = []
    for pid, row in rows.items():
        if not usable_card(row, inline, rows, directory):
            continue
        title = (pid + " " + row["name"]).casefold()
        body = (title + " " + row["description"] + " " + row.get("when_to_use", "")).casefold()
        if all(word in body for word in words):
            matches.append((sum(word not in title for word in words), row["name"].casefold(), pid))
    if not matches and len(words) > 1:
        fallback = []
        for pid, row in rows.items():
            if not usable_card(row, inline, rows, directory):
                continue
            title = (pid + " " + row["name"]).casefold()
            body = (title + " " + row["description"] + " " + row.get("when_to_use", "")).casefold()
            hits = sum(word in body for word in words)
            if hits:
                fallback.append(
                    (-hits, sum(word not in title for word in words), row["name"].casefold(), pid)
                )
        fallback.sort()
        return {
            "matches": [
                [pid, digest(rows[pid]["binding"])]
                for _, _, _, pid in fallback[offset : offset + CARD_COUNT]
            ],
            "next_offset": offset + CARD_COUNT if offset + CARD_COUNT < len(fallback) else None,
        }
    matches.sort()
    return {
        "matches": [
            [pid, digest(rows[pid]["binding"])]
            for _, _, pid in matches[offset : offset + CARD_COUNT]
        ],
        "next_offset": offset + CARD_COUNT if offset + CARD_COUNT < len(matches) else None,
    }


def selected_tools(catalog, row, rows, start):
    names = list(
        dict.fromkeys(
            name
            for owner in (row["id"], *row["binding"]["dependencies"])
            for name in rows[owner]["tools"]
        )
    )
    page = []
    size = 0
    for name in names[start : start + TOOL_PAGE]:
        length = catalog.schema_sizes[name]
        if page and size + length > SCHEMA_BYTES:
            break
        page.append(name)
        size += length
    end = start + len(page)
    return page, end if end < len(names) else None


def directory_plugin(catalog):
    def scoped(tx, ctx):
        item = tx.execute(
            "SELECT kind,checkpoint FROM activities WHERE id=?", (ctx.activity_id,)
        ).fetchone()
        if item["kind"] in ("outreach", "memory_consolidation"):
            return {}, set()
        loaded = json.loads(item["checkpoint"]).get("agent", {}).get("loaded_plugins", [])
        rows = available(
            catalog._states(tx, ctx.conversation_id or "@self"),
            loaded,
            tx,
            item["kind"],
            ctx.activity_id,
        )
        return rows, initial_core(catalog, rows, loaded)

    async def search(ctx, args):
        with catalog.db.read() as tx:
            rows, inline = scoped(tx, ctx)
            return ToolResult(
                data=search_page(rows, inline, ctx.plugin_id, args.query, args.offset)
            )

    async def open_method(ctx, args):
        with catalog.db.read() as tx:
            rows, inline = scoped(tx, ctx)
            row = rows.get(args.skill_id)
            if (
                not row
                or not usable_card(row, inline, rows, ctx.plugin_id)
                or digest(row["binding"]) != args.edition
            ):
                return ToolResult(ok=False, error="此能力卡已失效，请重新搜索当前目录")
            directory = rows[ctx.plugin_id]["binding"]
            controls = catalog.directory_tools
            _, found = last_receipt(tx, ctx.activity_id, [controls["search"]], directory)
            _, focus = last_receipt(
                tx, ctx.activity_id, [controls["open"], controls["close"]], directory
            )
            if [args.skill_id, args.edition] not in found.get("matches", []) and (
                args.skill_id,
                args.edition,
            ) != (focus.get("skill_id"), focus.get("edition")):
                return ToolResult(ok=False, error="请先在本活动搜索并选取这张能力卡")
            if args.offset and args.offset >= len(row["instructions"]):
                return ToolResult(ok=False, error="方法正文位置超出范围")
            page, next_tool = selected_tools(catalog, row, rows, args.tool_offset)
            if args.tool_offset and not page:
                return ToolResult(ok=False, error="工具清单位置超出范围")
            if page and catalog.schema_sizes[page[0]] >= MAX_LOGICAL_BYTES:
                return ToolResult(
                    ok=False,
                    error="该工具定义超过单次模型请求上限",
                    data={"next_tool_offset": next_tool},
                )
            return ToolResult(data=args.model_dump())

    async def close(ctx, args):
        return ToolResult()

    return Plugin(
        Manifest(
            id="skills",
            name="技能目录",
            version="1",
            description="需要专业方法时，用 search 查找能力卡，再打开方法和工具。",
        ),
        (
            Tool("search", "按名称或用途查找能力卡，每页最多八项。", Search, search),
            Tool(
                "open",
                "打开或翻到一个技能的方法页、工具页，供本活动的下一次决定使用。",
                Open,
                open_method,
            ),
            Tool("close", "关闭当前选用的方法。", Close, close),
        ),
    )


def last_receipt(tx, activity_id, names, directory_pin):
    row = tx.execute(
        "SELECT t.tool,t.result,t.plugin_binding FROM tool_calls t JOIN audit a "
        "ON a.entity_id=t.id AND a.event_type='tool.finished' WHERE t.activity_id=? "
        "AND t.status='succeeded' AND t.result IS NOT NULL "
        "AND t.tool IN (SELECT value FROM json_each(?)) "
        "ORDER BY a.seq DESC LIMIT 1",
        (activity_id, encode(names)),
    ).fetchone()
    if row and row["plugin_binding"] and json.loads(row["plugin_binding"]) == directory_pin:
        return row["tool"], json.loads(row["result"])["data"]
    return "", {}


def model_tool(catalog, name, compact, grouped_chat, internal_progress, reading_list):
    wire = catalog.schemas[name].model_dump(mode="json")
    plugin, tool = catalog.tools[name]
    arguments = tool.arguments
    if arguments is ChatChoice and not grouped_chat:
        arguments = SingleChatChoice
        wire["parameters"] = arguments.model_json_schema()
    if internal_progress and name in ("plans__progress", "curiosity__record"):
        wire["parameters"]["properties"].pop("delivery_text", None)
    if not reading_list and name in ("life__wait_until", "life__sleep"):
        wire["parameters"]["properties"].pop("read_later", None)
    if name == "plans__schedule" and "resume_from" in wire["parameters"]["properties"]:
        wire["parameters"]["properties"]["resume_from"]["description"] = (
            "本人暂缓的计划可引用本轮新观察或 observations_before_rest 中的 source_ref"
        )
    if compact and plugin.manifest.id in catalog.core:
        # 只去掉 Pydantic 从 Python 名称生成的重复显示标题。保留参数、约束和自定义标题。
        schema = wire["parameters"]
        if schema.get("title") == arguments.__name__:
            schema.pop("title")
        for field, value in schema.get("properties", {}).items():
            if value.get("title") == field.replace("_", " ").title():
                value.pop("title")
    return wire


def make_offer(
    catalog,
    tx,
    rows,
    kind,
    loaded,
    activity_id,
    grouped_chat,
    legacy_plan_tools=False,
    *,
    internal_plan=False,
):
    rows = available(rows, loaded, tx, kind, None if legacy_plan_tools else activity_id)
    bindings, methods, sections = {}, {}, []
    view = {}
    directory, controls = catalog.directory_id, catalog.directory_tools

    def add(name):
        owner = catalog.tools[name][0].manifest.id
        bindings[name] = rows[owner]["binding"]

    def include(row, names):
        sections.append(f"[{row['name']}]\n{row['description']}\n{row['instructions']}")
        if not names:
            methods[row["id"]] = row["binding"]
        for name in names:
            add(name)

    if kind == "outreach" and "outreach__decide" in rows.get("outreach", {}).get("tools", []):
        include(rows["outreach"], ["outreach__decide"])
    elif kind not in ("outreach", "memory_consolidation"):
        inline = initial_core(catalog, rows, loaded)
        for pid, row in rows.items():
            if pid in inline:
                include(row, [controls["search"]] if pid == directory else row["tools"])
        selected = set()
        if activity_id and directory in inline:
            directory_pin = rows[directory]["binding"]
            _, found = last_receipt(tx, activity_id, [controls["search"]], directory_pin)
            if found:
                cards = []
                for pid, edition in found["matches"]:
                    row = rows.get(pid)
                    if (
                        row
                        and usable_card(row, inline, rows, directory)
                        and digest(row["binding"]) == edition
                    ):
                        cards.append(
                            {
                                "id": pid,
                                "name": row["name"],
                                "version": row["version"],
                                "revision": row["revision"],
                                "edition": edition,
                                "summary": row["description"][:180],
                                "when_to_use": row.get("when_to_use", "")[:180],
                            }
                        )
                sections.append(
                    "本活动查到的能力卡\n"
                    + encode({"cards": cards, "next_offset": found["next_offset"]})
                )
                if cards:
                    add(controls["open"])
                view["cards"] = digest([cards, found["next_offset"]])
            tool, focus = last_receipt(
                tx, activity_id, [controls["open"], controls["close"]], directory_pin
            )
            row = rows.get(focus.get("skill_id")) if tool == controls["open"] else None
            if (
                row
                and usable_card(row, inline, rows, directory)
                and digest(row["binding"]) == focus["edition"]
            ):
                offset = focus["offset"]
                body = row["instructions"]
                page, next_tool = selected_tools(catalog, row, rows, focus["tool_offset"])
                sections.append(
                    "本活动选用的方法\n"
                    + encode(
                        {
                            "id": row["id"],
                            "name": row["name"],
                            "edition": focus["edition"],
                            "version": row["version"],
                            "source": row.get("source_note") or row["source"],
                            "when_to_use": row.get("when_to_use", ""),
                            "offset": offset,
                            "text": body[offset : offset + METHOD_CHARS],
                            "next_offset": offset + METHOD_CHARS
                            if offset + METHOD_CHARS < len(body)
                            else None,
                            "tools": page,
                            "next_tool_offset": next_tool,
                        }
                    )
                )
                for name in page:
                    add(name)
                add(controls["open"])
                add(controls["close"])
                selected = {row["id"], *row["binding"]["dependencies"]}
                methods.update({directory: directory_pin, row["id"]: row["binding"]})
                view["focus"] = digest([focus, directory_pin])
        # 少量短插件保留原有的直接入口。大目录整体按需提供，顺序不决定可发现性。
        eager = [
            row
            for pid, row in rows.items()
            if pid not in catalog.core | selected
            and (not row["on_demand"] or pid in loaded)
            and len(row["instructions"]) + len(row["description"]) <= 1800
        ]
        names = [name for row in eager for name in row["tools"]]
        included_eager: set[str] = set()
        if (
            len(eager) <= 12
            and len(bindings) + len(names) <= 50
            and sum(catalog.schema_sizes[n] for n in names) <= SCHEMA_BYTES
            and sum(len(r["instructions"]) + len(r["description"]) + len(r["name"]) for r in eager)
            <= 8000
        ):
            for row in eager:
                include(row, row["tools"])
                included_eager.add(row["id"])
        if directory in inline:
            already_visible = inline | selected | included_eager
            discoverable = [
                row
                for pid, row in sorted(rows.items())
                if pid not in already_visible and usable_card(row, inline, rows, directory)
            ]
            if 1 <= len(discoverable) <= 12:
                names_list = "、".join(f"{row['id']}（{row['name']}）" for row in discoverable)
                sections.append(f"按需技能（{controls['search']}）：{names_list}")
            elif len(discoverable) > 12:
                sections.append(f"按需技能共 {len(discoverable)} 项（{controls['search']}）。")
    if grouped_chat and "life__review" in bindings:
        view["grouped_review"] = True
    reading_list = (
        kind == "idle"
        and "reader__read" in bindings
        and bool({"life__wait_until", "life__sleep"} & bindings.keys())
        and not legacy_plan_tools
        and tx.execute(
            "SELECT 1 FROM scheduler_jobs j JOIN activities a ON a.id=j.activity_id "
            "WHERE j.activity_id=? AND j.lane='idle' AND a.origin='autonomous' "
            "AND a.conversation_id IS NULL",
            (activity_id,),
        ).fetchone()
        is not None
    )
    if reading_list:
        view["reading_list"] = True
        sections.append(
            "休息后想读的原件，可在 wait_until 或 sleep 的 read_later 留下文件编号。"
            "已经开始读的，也可留下本轮 reader__read 的 tool: 来源，从那段以后继续。"
            "看到待读提示中的 resume，可把里面的位置与 asset_id 一起交给 reader__read。"
        )
    if kind == "idle" and activity_id and not legacy_plan_tools and "plans__schedule" in bindings:
        sections.append(
            "personal_plans 中的 self_paused 是你亲自暂缓的计划。若有相关补件可先核对，"
            "用本轮观察的 tool: 回执或 observations_before_rest 中的 source_ref 填 resume_from。"
            "休息前的摘录够用就可直接接回。有新到的更正或撤回件，先读原件再选择依据。"
            "仍缺依据可以等。"
            "接回后默认结束本轮、保持清醒，到时执行；还想做其他事可填 finish_idle=false。"
            "其他暂停或待核对的工作保持原安排，不要换名重建。"
        )
    internal_progress = (
        internal_plan
        and not legacy_plan_tools
        and bool({"plans__progress", "curiosity__record"} & bindings.keys())
    )
    if internal_progress:
        view["internal_progress"] = True
        sections.append(
            "本轮目标属于角色自己。探索发现或待查原因写入 statement，普通计划进展写入 progress。"
        )
        if tx.execute(
            "SELECT 1 FROM personal_schedules s JOIN personal_plan_resumptions b "
            "ON b.schedule_id=s.tool_id WHERE s.run_id=?",
            (activity_id,),
        ).fetchone():
            sections.append(
                "scheduling_choice.observation 是你给这项计划选定的观察摘录。"
                "若它满足本轮核对要求，可把 resume_basis.source_ref 直接填入 "
                "plans__progress.evidence_refs。摘录不足时可用 read 回读，按原标准结项。"
            )
    return {
        "bindings": bindings,
        "methods": methods,
        "instructions": "\n\n".join(sections),
        "tools": [
            model_tool(
                catalog,
                n,
                controls.get("search") in bindings,
                grouped_chat,
                internal_progress,
                reading_list,
            )
            for n in bindings
        ],
        **view,
    }


def frozen_offer(offer):
    return {
        key: offer[key]
        for key in (
            "bindings",
            "methods",
            "cards",
            "focus",
            "grouped_review",
            "internal_progress",
            "reading_list",
        )
        if key in offer
    }


def verify_historical_offer(tx, offer, dispatch_seq):
    revisions = {}
    for pin in (*offer["bindings"].values(), *offer["methods"].values()):
        revisions[pin["id"]] = pin["revision"]
        revisions.update({pid: revision for pid, (_, revision) in pin["dependencies"].items()})
    recorded = dict(
        tx.execute(
            "SELECT entity_id,max(json_extract(data,'$.revision')) FROM audit WHERE "
            "entity_id IN (SELECT key FROM json_each(?)) AND seq<? "
            "AND event_type IN ('plugin.installed','plugin.switched') GROUP BY entity_id",
            (encode(revisions), dispatch_seq),
        )
    )
    recovered = frozen_offer(offer)
    if recorded == revisions:
        return recovered
    changed = {pid for pid, revision in revisions.items() if recorded.get(pid) != revision}

    def affected(pin):
        return pin["id"] in changed or not changed.isdisjoint(pin["dependencies"])

    if any(affected(method) for method in offer["methods"].values()):
        return None
    # 同轮可有多个独立调用，单个插件的修订失效只拦下用到它的工具。
    recovered["bindings"] = {
        name: pin for name, pin in offer["bindings"].items() if not affected(pin)
    }
    recovered["unverified_tools"] = sorted(offer["bindings"].keys() - recovered["bindings"])
    return recovered
