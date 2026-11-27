"""持久启停与版本，按同一份有效依赖图生成说明、工具和执行凭据。"""

import hashlib
import json
import re
from dataclasses import replace
from importlib.metadata import entry_points

from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from mkbot.domain.errors import Conflict, NotFound
from mkbot.models.contracts import ToolDefinition
from mkbot.plugins.contracts import MethodDefinition, Plugin, PluginOfferChanged
from mkbot.plugins.discovery import frozen_offer, make_offer
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit
from mkbot.storage.config import compare_versions
from mkbot.storage.database import encode


class PluginCatalog:
    def __init__(self, db, clock):
        self.db, self.clock = db, clock
        self.plugins: dict[str, Plugin] = {}
        self.tools = {}
        self.schemas = {}
        self.schema_sizes = {}
        self.core = frozenset()
        self.directory_id = None
        self.directory_tools = {}
        self.receipt_reader = None
        self.packages = {}
        self.load_errors = {}

    @staticmethod
    def _validate(plugin):
        schemas = {}
        for tool in plugin.tools:
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", tool.name):
                raise ValueError("工具名必须使用小写字母、数字或下划线")
            name = f"{plugin.manifest.id}__{tool.name}"
            if name in schemas:
                raise ValueError("插件内存在重复工具名")
            if not 0 < tool.timeout_seconds <= 600:
                raise ValueError("工具超时必须在 0 至 600 秒之间")
            if tool.remote_job and (
                tool.effect != "external"
                or type(tool.remote_job.reserve_micro_usd) is not int
                or not 0 <= tool.remote_job.reserve_micro_usd <= 2**53 - 1
            ):
                raise ValueError("远端作业需要外部工具和非负整数费用预估")
            if tool.remote_job:
                options = tool.remote_job
                if options.cancel is not None and not callable(options.cancel):
                    raise ValueError("远端取消需要可调用的处理函数")
                if options.defer is not None and not callable(options.defer):
                    raise ValueError("远端延期需要可调用的处理函数")
                if options.service_scope is not None and not (
                    isinstance(options.service_scope, str) and options.service_scope.strip()
                ):
                    raise ValueError("远端服务标识应为非空字符串")
            schemas[name] = ToolDefinition(
                name=name,
                description=tool.description,
                parameters=(
                    tool.raw_schema
                    if tool.raw_schema is not None
                    else tool.arguments.model_json_schema()
                ),
            )
        return schemas

    def register(self, plugin, *, source="runtime"):
        self._install(plugin, source)

    def register_dynamic(self, plugin, *, source="mcp"):
        """注册或热更新动态扩展插件（如 MCP 服务器同步的工具）。"""
        self._install(plugin, source, replace=True, activate=True)

    def register_feature(self, plugin):
        """为新内置技能保留稳定标识，保留用户原先安装的同名包。"""
        base = plugin.manifest.id
        source = "builtin:" + base
        existing = self.db.rows("SELECT id,source FROM plugin_installations")
        pid = next((r["id"] for r in existing if r["source"] == source), None)
        if pid is None:
            occupied = {r["id"] for r in existing} | {
                e.name for e in entry_points(group="mkbot.plugins")
            }
            pid = base
            suffix = 1
            while pid in occupied:
                pid = f"mkbot_{base}" if suffix == 1 else f"mkbot_{base}_{suffix}"
                suffix += 1
        self.register(
            replace(plugin, manifest=plugin.manifest.model_copy(update={"id": pid})), source=source
        )
        return pid

    def _install(
        self,
        plugin,
        source,
        *,
        expected_revision=None,
        activate=False,
        replace=False,
        method=None,
        restored_from=None,
    ):
        pid = plugin.manifest.id
        schemas = self._validate(plugin)
        descriptor = plugin.manifest.model_dump() | {
            "on_demand": plugin.on_demand,
            "tools": list(schemas),
        }
        if plugin.read_aloud is not None:
            descriptor["read_aloud"] = True
        # 保留 v23 清单原有的签名；可选字段只有实际使用时才属于版本契约。
        for name, default in (("when_to_use", ""), ("audience", "*"), ("source_note", "")):
            if descriptor[name] == default:
                del descriptor[name]
        sizes = {name: len(schema.model_dump_json().encode()) for name, schema in schemas.items()}
        if pid in self.packages:
            descriptor["entry_point"] = self.packages[pid].value
            record = self.packages[pid].dist.read_text("RECORD")
            if record:
                descriptor["wheel_record_sha256"] = hashlib.sha256(record.encode()).hexdigest()
        contract = [
            descriptor,
            [s.model_dump() for s in schemas.values()],
            [(t.effect, t.evidence_kind, t.timeout_seconds) for t in plugin.tools],
        ]
        jobs = {
            t.name: [t.remote_job.poll is not None, t.remote_job.reserve_micro_usd]
            for t in plugin.tools
            if t.remote_job
        }
        if jobs:
            contract.append(jobs)
        cancellable = [t.name for t in plugin.tools if t.remote_job and t.remote_job.cancel]
        if cancellable:
            contract.append({"cancel": cancellable})
        services = {
            t.name: t.remote_job.service_scope
            for t in plugin.tools
            if t.remote_job and t.remote_job.service_scope is not None
        }
        if services:
            contract.append({"services": services})
        deferrable = [t.name for t in plugin.tools if t.remote_job and t.remote_job.defer]
        if deferrable:
            contract.append({"defer": deferrable})
        signature = hashlib.sha256(encode(contract).encode()).hexdigest()
        with self.db.read():
            if pid in self.plugins and expected_revision is None and not replace:
                raise Conflict("插件已经注册")
            if any(
                name in self.tools and self.tools[name][0].manifest.id != pid for name in schemas
            ):
                raise Conflict("工具全名已被其他插件注册")
            with self.db.transaction() as tx:
                row = tx.execute("SELECT * FROM plugin_installations WHERE id=?", (pid,)).fetchone()
                if (
                    expected_revision is not None
                    and (row["revision"] if row else 0) != expected_revision
                ):
                    raise Conflict("插件修订已变化，请刷新后重试")
                if row and row["source"] != source:
                    raise Conflict("同一插件标识已绑定其他来源")
                enabled = bool(activate or row is None or row["enabled"])
                changed = (
                    replace
                    or not row
                    or row["signature"] != signature
                    or not row["present"]
                    or bool(row["enabled"]) != enabled
                )
                if changed:
                    revision = row["revision"] + 1 if row else 1
                    tx.execute(
                        "INSERT INTO plugin_installations VALUES(?,?,?,?,?,1,?) ON CONFLICT(id) "
                        "DO UPDATE SET descriptor=excluded.descriptor,signature=excluded.signature,"
                        "enabled=excluded.enabled,revision=excluded.revision,present=1",
                        (pid, encode(descriptor), signature, int(enabled), revision, source),
                    )
                    audit(
                        tx,
                        "plugin.installed",
                        pid,
                        {
                            "version": descriptor["version"],
                            "revision": revision,
                            "enabled": enabled,
                            **(
                                {"restored_from": restored_from}
                                if restored_from is not None
                                else {}
                            ),
                        },
                        timestamp(self.clock.now()),
                    )
                    if method:
                        tx.execute(
                            "INSERT INTO skill_method_versions(plugin_id,revision,definition,"
                            "updated_at,restored_from) VALUES(?,?,?,?,?)",
                            (
                                pid,
                                revision,
                                method.model_dump_json(),
                                timestamp(self.clock.now()),
                                restored_from,
                            ),
                        )
            for name in [n for n, (p, _) in self.tools.items() if p.manifest.id == pid]:
                self.tools.pop(name)
                self.schemas.pop(name)
                self.schema_sizes.pop(name)
            self.plugins[pid] = plugin
            for tool in plugin.tools:
                self.tools[f"{pid}__{tool.name}"] = plugin, tool
            self.schemas.update(schemas)
            self.schema_sizes.update(sizes)
            self.load_errors.pop(pid, None)

    def save_method(self, method, expected_revision, *, restored_from=None):
        with self.db.read():
            self._install(
                Plugin(method, (), on_demand=True),
                "operator",
                expected_revision=expected_revision,
                method=method,
                restored_from=restored_from,
            )
            return next(row for row in self.catalog() if row["id"] == method.id)

    def method_versions(self, pid, *, summary=False):
        rows = self.db.rows(
            "SELECT revision,updated_at,restored_from"
            + ("" if summary else ",definition")
            + " FROM skill_method_versions WHERE plugin_id=? "
            "ORDER BY revision DESC",
            (pid,),
        )
        if not rows:
            raise NotFound("未找到人工编写的方法")
        return (
            rows
            if summary
            else [row | {"definition": json.loads(row["definition"])} for row in rows]
        )

    def method_heads(self):
        return self.db.rows(
            "SELECT p.id,json_extract(p.descriptor,'$.name') AS name,p.revision "
            "FROM plugin_installations p WHERE p.source='operator' AND EXISTS "
            "(SELECT 1 FROM skill_method_versions v WHERE v.plugin_id=p.id) ORDER BY name,p.id"
        )

    def _method_version(self, pid, revision):
        rows = self.db.rows(
            "SELECT definition FROM skill_method_versions WHERE plugin_id=? AND revision=?",
            (pid, revision),
        )
        if not rows:
            raise NotFound("没有这个方法内容版本")
        return {"revision": revision, "content": json.loads(rows[0]["definition"])}

    def compare_method(self, pid, source, target, offset, limit, *, for_restore=False):
        with self.db.read():
            before, after = self._method_version(pid, source), self._method_version(pid, target)
            head = self.db.rows(
                "SELECT revision,(SELECT max(v.revision) FROM skill_method_versions v "
                "WHERE v.plugin_id=p.id) AS content_revision "
                "FROM plugin_installations p WHERE id=?",
                (pid,),
            )[0]
            return compare_versions(
                before,
                after,
                head["revision"],
                offset=offset,
                limit=limit,
                normalize=(
                    lambda body: MethodDefinition.model_validate(body).model_dump(mode="json")
                )
                if for_restore
                else None,
            ) | {"current_content_revision": head["content_revision"]}

    def restore_method(self, pid, revision, expected_revision):
        saved = self._method_version(pid, revision)
        return self.save_method(
            MethodDefinition.model_validate(saved["content"]),
            expected_revision,
            restored_from=revision,
        )

    def restore_methods(self):
        rows = self.db.rows(
            "SELECT definition FROM skill_method_versions AS v WHERE revision=("
            "SELECT MAX(revision) FROM skill_method_versions WHERE plugin_id=v.plugin_id)"
        )
        for row in rows:
            method = MethodDefinition.model_validate_json(row["definition"])
            self._install(Plugin(method, (), on_demand=True), "operator")

    def upgrade(self, plugin: Plugin, expected_revision: int):
        with self.db.read():
            row = self.db.rows(
                "SELECT source FROM plugin_installations WHERE id=?", (plugin.manifest.id,)
            )
            if not row:
                raise NotFound("插件尚未安装")
            if row[0]["source"] == "operator":
                raise Conflict("请通过方法修订入口更新人工编写的方法")
            self._install(
                plugin, row[0]["source"], expected_revision=expected_revision, replace=True
            )

    def discover_local(self, plugins_dir, skills_dir):
        """加载实例目录中的本地 Python 插件 (plugins/*.py) 与 Markdown 技能卡 (skills/*.md)。"""
        from pathlib import Path

        from mkbot.plugins.local_loader import load_python_plugins, parse_markdown_skill

        pdir = Path(plugins_dir)
        if pdir.is_dir():
            for path in sorted(pdir.glob("*.py")):
                if path.name.startswith("_"):
                    continue
                try:
                    for plugin in load_python_plugins(path):
                        if plugin.manifest.id not in self.plugins:
                            self._install(plugin, f"local:{path.stem}", replace=True)
                except Exception as exc:
                    self.load_errors[f"local_{path.stem}"] = f"加载本地插件 {path.name} 失败：{exc}"
        sdir = Path(skills_dir)
        if sdir.is_dir():
            for path in sorted(sdir.glob("*.md")):
                if path.name.startswith("_"):
                    continue
                try:
                    plugin = parse_markdown_skill(path)
                    if plugin.manifest.id not in self.plugins:
                        self._install(plugin, f"skill:{path.stem}", replace=True)
                except Exception as exc:
                    self.load_errors[f"skill_{path.stem}"] = (
                        f"加载 Markdown 技能卡 {path.name} 失败：{exc}"
                    )

    def discover_installed(self):
        """内置插件注册后核对当前 Python 环境。首次发现仅记录发行包元数据。"""
        grouped = {}
        for entry in entry_points(group="mkbot.plugins"):
            if re.fullmatch(r"[a-z][a-z0-9_]{1,39}", entry.name):
                grouped.setdefault(entry.name, []).append(entry)
        for pid, candidates in grouped.items():
            if pid in self.plugins:
                continue
            if len(candidates) > 1:
                self.load_errors[pid] = "多个发行包声明同一插件标识，请核对已安装的包"
                continue
            entry = candidates[0]
            if not entry.dist or not entry.dist.metadata.get("Name") or not entry.dist.version:
                self.load_errors[pid] = "发行包缺少名称或版本，请核对安装记录"
                continue
            source = "package:" + canonicalize_name(entry.dist.metadata["Name"])
            with self.db.transaction() as tx:
                row = tx.execute("SELECT * FROM plugin_installations WHERE id=?", (pid,)).fetchone()
                if row and row["source"] != source:
                    self.load_errors[pid] = "插件标识已绑定其他来源"
                    continue
                self.packages[pid] = entry
                previous = json.loads(row["descriptor"]) if row else {}
                if (
                    not row
                    or not row["present"]
                    or previous.get("entry_point") != entry.value
                    or previous["version"] != entry.dist.version
                ):
                    descriptor = {
                        "id": pid,
                        "name": pid,
                        "version": entry.dist.version,
                        "description": entry.dist.metadata.get("Summary")
                        or entry.dist.metadata["Name"],
                        "instructions": "",
                        "requires": {},
                        "tools": [],
                        "on_demand": False,
                        "entry_point": entry.value,
                    }
                    tx.execute(
                        "INSERT INTO plugin_installations VALUES(?,?,'',0,1,1,?) ON CONFLICT(id) "
                        "DO UPDATE SET descriptor=excluded.descriptor,signature='',"
                        "revision=revision+1,present=1",
                        (pid, encode(descriptor), source),
                    )
            if row and row["enabled"]:
                try:
                    self.load_package(pid)
                except Conflict:
                    pass  # 单个已安装包的故障保留在管理页，其他能力仍可启动。
        present = set(self.plugins) | set(self.packages)
        with self.db.transaction() as tx:
            removed = tx.execute(
                "SELECT id FROM plugin_installations WHERE present=1 AND id NOT IN "
                "(SELECT value FROM json_each(?))",
                (encode(sorted(present)),),
            ).fetchall()
            for row in removed:
                tx.execute(
                    "UPDATE plugin_installations SET present=0,revision=revision+1 WHERE id=?",
                    (row["id"],),
                )
                audit(tx, "plugin.missing", row["id"], {}, timestamp(self.clock.now()))

    def load_package(self, pid, expected_revision=None):
        entry = self.packages[pid]
        try:
            plugin = entry.load()()
            if not isinstance(plugin, Plugin) or (plugin.manifest.id, plugin.manifest.version) != (
                pid,
                entry.dist.version,
            ):
                raise ValueError("发行包和插件清单中的标识或版本不一致")
            self._install(
                plugin,
                "package:" + canonicalize_name(entry.dist.metadata["Name"]),
                expected_revision=expected_revision,
                activate=True,
            )
        except Exception as exc:
            self.load_errors[pid] = f"加载 {pid} {entry.dist.version} 失败（{type(exc).__name__}）"
            raise Conflict(self.load_errors[pid]) from exc

    def set_enabled(self, pid, enabled, expected_revision):
        with self.db.read():
            row = self.db.rows("SELECT * FROM plugin_installations WHERE id=?", (pid,))
            if not row:
                raise NotFound("插件不存在")
            row = row[0]
            if row["revision"] != expected_revision:
                raise Conflict("插件修订已变化，请刷新后重试")
            if enabled and pid not in self.plugins:
                if pid not in self.packages:
                    raise Conflict(self.load_errors.get(pid, "当前环境缺少此插件"))
                self.load_package(pid, expected_revision)
            elif bool(row["enabled"]) != enabled:
                with self.db.transaction() as tx:
                    tx.execute(
                        "UPDATE plugin_installations SET enabled=?,revision=revision+1 WHERE id=?",
                        (int(enabled), pid),
                    )
                    audit(
                        tx,
                        "plugin.switched",
                        pid,
                        {"enabled": enabled, "revision": expected_revision + 1},
                        timestamp(self.clock.now()),
                    )
            return next(r for r in self.catalog() if r["id"] == pid)

    def _states(self, tx, audience=None):
        rows = {
            r["id"]: json.loads(r["descriptor"])
            | {
                "revision": r["revision"],
                "enabled": bool(r["enabled"]),
                "present": bool(r["present"]),
                "source": r["source"],
            }
            for r in tx.execute("SELECT * FROM plugin_installations ORDER BY rowid")
        }
        if audience is not None:
            rows = {
                pid: row for pid, row in rows.items() if row.get("audience", "*") in ("*", audience)
            }
        resolved = {}

        def resolve(pid, trail):
            if pid in resolved:
                return resolved[pid]
            if pid in trail:
                return None, "依赖形成循环：" + " → ".join((*trail, pid))
            row = rows.get(pid)
            if not row or not row["present"]:
                return None, f"环境中缺少 {pid}"
            if not row["enabled"]:
                return None, f"{pid} 已停用"
            if pid not in self.plugins:
                return None, self.load_errors.get(pid, f"{pid} 尚未加载")
            closure = {pid: [row["version"], row["revision"]]}
            for dep, spec in row["requires"].items():
                deps, reason = resolve(dep, (*trail, pid))
                if deps is None:
                    return None, reason
                if spec:
                    try:
                        matches = Version(rows[dep]["version"]) in SpecifierSet(spec)
                    except InvalidVersion:
                        matches = False
                    if not matches:
                        return None, f"需要 {dep}{spec}，当前版本为 {rows[dep]['version']}"
                closure.update(deps)
            resolved[pid] = closure, ""
            return resolved[pid]

        for pid, row in rows.items():
            closure, reason = resolve(pid, ())
            row["status"] = (
                "missing"
                if not row["present"]
                else "disabled"
                if not row["enabled"]
                else "blocked"
                if closure is None
                else "active"
            )
            row["reason"] = self.load_errors.get(pid, "" if row["status"] == "disabled" else reason)
            row["binding"] = (
                None
                if closure is None
                else {
                    "id": pid,
                    "version": row["version"],
                    "revision": row["revision"],
                    "dependencies": {key: value for key, value in closure.items() if key != pid},
                }
            )
        return rows

    def active_in(self, tx, audience):
        return {
            pid: (self.plugins[pid], info["binding"])
            for pid, info in self._states(tx, audience).items()
            if info["status"] == "active"
        }

    def catalog(self):
        with self.db.read() as tx:
            rows = self._states(tx)
            work = tx.execute(
                "SELECT t.id,t.tool,t.work_id,t.status,t.plugin_binding,j.state AS remote_state "
                "FROM tool_calls t LEFT JOIN remote_jobs j ON j.call_id=t.id "
                "WHERE t.status IN ('running','unknown') ORDER BY t.rowid"
            ).fetchall()
            for row in rows.values():
                row.pop("binding")
                row["work"] = []
            for call in work:
                binding = json.loads(call["plugin_binding"]) if call["plugin_binding"] else None
                owners = (
                    [binding["id"]]
                    if binding
                    else [pid for pid, row in rows.items() if call["tool"] in row["tools"]]
                )
                for pid in owners:
                    if pid in rows:
                        rows[pid]["work"].append(
                            {
                                "work_id": call["work_id"],
                                "tool": call["tool"],
                                "status": call["status"],
                                "binding": binding,
                                "remote_state": call["remote_state"],
                            }
                        )
            for pid, reason in self.load_errors.items():
                if pid not in rows:
                    rows[pid] = {
                        "id": pid,
                        "name": pid,
                        "version": None,
                        "revision": None,
                        "description": "",
                        "instructions": "",
                        "on_demand": False,
                        "requires": {},
                        "tools": [],
                        "work": [],
                        "present": False,
                        "enabled": False,
                        "status": "blocked",
                        "source": "discovery",
                        "reason": reason,
                    }
            return list(rows.values())

    def offer(
        self,
        activity_kind=None,
        *,
        loaded=(),
        activity_id=None,
        grouped_review=None,
        legacy_plan_tools=False,
    ):
        with self.db.read() as tx:
            audience = "@self"
            grouped_chat = False
            if activity_id:
                row = tx.execute(
                    "SELECT kind,conversation_id,json_array_length(trigger_event_ids) AS events "
                    "FROM activities WHERE id=?",
                    (activity_id,),
                ).fetchone()
                if not row:
                    raise NotFound("活动不存在")
                activity_kind, audience = row["kind"], row["conversation_id"] or "@self"
                grouped_chat = activity_kind == "chat" and row["events"] > 1
            return make_offer(
                self,
                tx,
                self._states(tx, audience),
                activity_kind,
                loaded,
                activity_id,
                grouped_chat if grouped_review is None else grouped_review,
                legacy_plan_tools,
                internal_plan=bool(
                    activity_id and activity_kind == "plan_step" and audience == "@self"
                ),
            )

    def definitions(self, activity_kind=None, *, loaded=(), activity_id=None):
        return [
            ToolDefinition.model_validate(s)
            for s in self.offer(activity_kind, loaded=loaded, activity_id=activity_id)["tools"]
        ]

    def assert_offer(self, kind, loaded, frozen, activity_id=None):
        current = self.offer(kind, loaded=loaded, activity_id=activity_id)
        if frozen_offer(current) != frozen:
            raise PluginOfferChanged("模型请求发出前能力已变化")
        return frozen

    def assert_caller(self, pin, audience="@self", methods=None):
        with self.db.read() as tx:
            rows = self._states(tx, audience)
            if any(
                rows.get(p["id"], {}).get("binding") != p for p in [pin, *(methods or {}).values()]
            ):
                raise PluginOfferChanged("原插件或依赖已变更，本次调用无法继续")
        return {"bindings": {}, "methods": {}}

    def instructions(self, *, loaded=(), activity_kind=None, activity_id=None):
        return self.offer(activity_kind, loaded=loaded, activity_id=activity_id)["instructions"]
