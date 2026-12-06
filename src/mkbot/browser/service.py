"""浏览器工作区：控制权版本、页面观察与人工接管。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from functools import partial
from typing import Literal
from uuid import uuid4

from pydantic import Field, HttpUrl, field_validator, model_validator

from mkbot.assets.web import capture_receipt
from mkbot.browser.chromium import BrowserUnavailable, Chromium
from mkbot.browser.policy import BrowserSettings, search_url, validate_url
from mkbot.domain.errors import (
    AdmissionDenied,
    BudgetExceeded,
    Conflict,
    ContextInvalidated,
    NotFound,
)
from mkbot.domain.models import StrictModel
from mkbot.plugins.contracts import PluginOfferChanged, ToolOutcomeUnknown, ToolResult
from mkbot.runtime.clock import timestamp
from mkbot.runtime.lifecycle import audit

LEASE_SECONDS = 120


class BrowserRevision(StrictModel):
    expected_revision: int = Field(ge=0)


class BrowserOpen(BrowserRevision):
    url: HttpUrl
    audience: str = Field(default="@self", min_length=1, max_length=200)
    visible: bool = False

    @field_validator("url")
    @classmethod
    def no_credentials(cls, value):
        if value and (value.username or value.password):
            raise ValueError("请使用不含账号密码的网站地址")
        return value

    @field_validator("audience")
    @classmethod
    def single_audience(cls, value):
        value = value.strip()
        if not value or value == "*":
            raise ValueError("请填写具体会话的 ID，角色自用请填写 @self")
        return value


class BrowserTransfer(BrowserRevision):
    owner: Literal["operator", "activity", "free"]
    activity_id: str | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def check_owner(self):
        if (self.owner == "activity") != bool(self.activity_id):
            raise ValueError("交给活动时须指定活动编号")
        return self


class WorkspaceObservation(StrictModel):
    revision: int = Field(ge=1)
    observation: str = Field(min_length=1, max_length=80)


class BrowserClick(WorkspaceObservation):
    control: int = Field(ge=1, le=50)


class BrowserGoto(StrictModel):
    url: str = Field(min_length=4, max_length=2048)


class BrowserSearch(StrictModel):
    query: str = Field(min_length=1, max_length=300)
    engine: Literal["bing", "duckduckgo", "google"] | None = None


class BrowserType(WorkspaceObservation):
    control: int = Field(ge=1, le=50)
    text: str = Field(max_length=4000)
    submit: bool = False


class BrowserScroll(StrictModel):
    direction: Literal["down", "up"] = "down"
    amount: int = Field(default=800, ge=100, le=5000)


class BrowserScreenshot(StrictModel):
    full_page: bool = False
    attach_to_reply: bool = False


class OperatorClick(BrowserClick):
    request_id: str = Field(min_length=1, max_length=100)


ALLOWED_OPERATOR_KEYS = frozenset(
    {
        "Enter",
        "Backspace",
        "Tab",
        "Escape",
        "Space",
        "Delete",
        "Home",
        "End",
        "PageUp",
        "PageDown",
        "ArrowUp",
        "ArrowDown",
        "ArrowLeft",
        "ArrowRight",
        "Control+a",
        "Control+c",
        "Control+v",
    }
)


class OperatorInteract(StrictModel):
    action: Literal["click", "wheel", "type", "key", "back", "forward", "reload"]
    x: float | None = Field(default=None, ge=0, le=5000)
    y: float | None = Field(default=None, ge=0, le=5000)
    button: Literal["left", "right", "middle"] = "left"
    click_count: int = Field(default=1, ge=1, le=2)
    delta_x: float = Field(default=0, ge=-5000, le=5000)
    delta_y: float = Field(default=0, ge=-5000, le=5000)
    text: str = Field(default="", max_length=2000)
    submit: bool = False
    key: str = Field(default="", max_length=40)

    @model_validator(mode="after")
    def valid_args(self):
        if self.action == "click" and (self.x is None or self.y is None):
            raise ValueError("点击操作需要提供坐标 x 和 y")
        if self.action == "key" and self.key not in ALLOWED_OPERATOR_KEYS:
            raise ValueError(f"不支持的按键：{self.key}")
        if self.action == "type" and not self.text and not self.submit:
            raise ValueError("输入内容不能为空")
        return self


class BrowserReview(StrictModel):
    detail: str = Field(min_length=1, max_length=500)
    clicked: bool

    @field_validator("detail")
    @classmethod
    def require_evidence(cls, value):
        if not value.strip():
            raise ValueError("请填写实际页面或业务回执中的核对依据")
        return value.strip()


def _actor(context):
    return context.activity_id if context else "operator"


def _click_receipt(row):
    return {"clicked": True, "receipt": row["id"]}


class BrowserWorkspace:
    def __init__(self, kernel, directory):
        self.k, self.db, self.clock = kernel, kernel.db, kernel.clock
        self.driver = Chromium(directory)
        self.worker = None
        self.closing = False
        self.observation = None
        self.capture_tool = None
        self._preview: dict | None = None
        with self.db.transaction() as tx:
            tx.execute(
                "UPDATE browser_workspace SET revision=revision+1,state='detached',"
                "page_state=CASE WHEN url IS NULL THEN 'closed' ELSE 'detached' END,"
                "detail='实例已重启，下一次观察会重新打开绑定的网站' "
                "WHERE url IS NOT NULL"
            )
            tx.execute("UPDATE browser_workspace SET state='closed' WHERE state='closing'")
            tx.execute(
                "UPDATE browser_actions SET state=CASE state WHEN 'queued' THEN 'rejected' "
                "ELSE 'unknown' END, detail='实例重启，保留原操作记录' "
                "WHERE state IN ('queued','applying')"
            )

    @staticmethod
    def _row(tx):
        return tx.execute("SELECT * FROM browser_workspace WHERE id=1").fetchone()

    def settings(self) -> BrowserSettings:
        try:
            return BrowserSettings.model_validate(self.k.config.get("browser")["content"])
        except NotFound:
            return BrowserSettings()

    def status(self):
        with self.db.read() as tx:
            row = dict(self._row(tx))
            row.pop("editor_instance", None)
            row["expired"] = bool(row["expires_at"] and row["expires_at"] <= self._now())
            row["actions"] = self.db.rows(
                "SELECT id,actor,revision,kind,control,state,detail,updated_at "
                "FROM browser_actions "
                "WHERE rowid IN (SELECT rowid FROM browser_actions ORDER BY rowid DESC LIMIT 15) "
                "OR rowid IN (SELECT rowid FROM browser_actions WHERE state='unknown' "
                "ORDER BY rowid LIMIT 15) ORDER BY rowid DESC"
            )
            row["pending_reviews"] = tx.execute(
                "SELECT count(*) FROM browser_actions WHERE state='unknown'"
            ).fetchone()[0]
            return row

    def _now(self):
        return timestamp(self.clock.now())

    def _expiry(self, owner):
        if owner and owner != "operator":
            return timestamp(self.clock.now() + timedelta(seconds=LEASE_SECONDS))
        return None

    def _submit(self, operation, *args, on_finish=None):
        if self.closing:
            raise Conflict("浏览器工作区正在关闭")
        if self.worker is None:
            self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mkbot-browser")
        future = asyncio.get_running_loop().run_in_executor(self.worker, operation, *args)

        def finished(done):
            if not done.cancelled():
                done.exception()
                if on_finish:
                    on_finish()

        future.add_done_callback(finished)
        return asyncio.shield(future)

    @staticmethod
    def _revision(row, expected):
        if row["revision"] != expected:
            raise Conflict("工作区控制权已变化，请重新观察或刷新工作区")

    async def configure(self, request: BrowserOpen):
        with self.db.transaction() as tx:
            self._revision(self._row(tx), request.expected_revision)
            tx.execute(
                "UPDATE browser_workspace SET url=?,audience=?,visible=?,"
                "owner='operator',revision=revision+1,expires_at=NULL,"
                "state='opening',detail='' WHERE id=1",
                (str(request.url), request.audience, request.visible),
            )
            audit(tx, "browser.open_requested", "main", {}, self._now())
        await self._submit(self._activate, request.expected_revision + 1)
        return self.status()

    async def transfer(self, request: BrowserTransfer):
        owner = request.activity_id if request.owner == "activity" else request.owner
        if owner == "free":
            owner = None
        with self.db.transaction() as tx:
            row = self._row(tx)
            self._revision(row, request.expected_revision)
            if not row["url"]:
                raise Conflict("请先打开浏览器工作区")
            if request.activity_id:
                activity = tx.execute(
                    "SELECT status,conversation_id FROM activities WHERE id=?", (owner,)
                ).fetchone()
                if not activity or activity["status"] in ("completed", "failed", "cancelled"):
                    raise Conflict("请选择尚未结束的活动")
                if (activity["conversation_id"] or "@self") != row["audience"]:
                    raise Conflict("活动受众与浏览器工作区不同")
            tx.execute(
                "UPDATE browser_workspace SET revision=revision+1,state='switching',owner=?,"
                "expires_at=?,detail='' WHERE id=1",
                (owner, self._expiry(owner)),
            )
            audit(tx, "browser.transfer_requested", owner or "main", {}, self._now())
        await self._submit(self._activate, request.expected_revision + 1)
        return self.status()

    async def unbind(self, request: BrowserRevision):
        with self.db.transaction() as tx:
            self._revision(self._row(tx), request.expected_revision)
            tx.execute(
                "UPDATE browser_workspace SET revision=revision+1,url=NULL,"
                "audience=NULL,page_state='closed',"
                "owner='operator',expires_at=NULL,state='closing',detail='' WHERE id=1"
            )
            audit(tx, "browser.close_requested", "main", {}, self._now())
        await self._submit(self._close_binding, request.expected_revision + 1)
        return self.status()

    def _close_binding(self, revision):
        with self.db.read() as tx:
            self._revision(self._row(tx), revision)
        self.observation = None
        self.driver.close()
        with self.db.transaction() as tx:
            self._revision(self._row(tx), revision)
            tx.execute("UPDATE browser_workspace SET state='closed' WHERE id=1")

    def _activate(self, revision):
        with self.db.read() as tx:
            row = self._row(tx)
            self._revision(row, revision)
        self.observation = None
        target = row["url"]
        if not target:
            self.driver.close()
            state, detail = "closed", ""
        else:
            binding = (target, row["audience"], bool(row["visible"]))
            try:
                if row["state"] == "opening" or self.driver.binding != binding:
                    use_cross_origin = (
                        row["state"] != "opening"
                        and getattr(self.driver, "supports_navigation", False)
                        and self.settings().allow_autonomous_navigation
                    )
                    if use_cross_origin:
                        self.driver.open(*binding, allow_cross_origin=True)
                    else:
                        self.driver.open(*binding)
                else:
                    self.driver.check()
            except BrowserUnavailable as exc:
                self.driver.close()
                state, detail = "offline", str(exc)
            else:
                state, detail = "ready", ""
                self._refresh_preview()
        with self.db.transaction() as tx:
            self._revision(self._row(tx), revision)
            tx.execute(
                "UPDATE browser_workspace SET page_state=?,state=?,detail=? WHERE id=1",
                (state, state, detail),
            )
            audit(
                tx,
                "browser.control_ready" if state == "ready" else "workspace.offline",
                row["owner"] or "main",
                {"revision": revision},
                self._now(),
            )
        if state == "offline":
            raise BrowserUnavailable(detail)

    def _offline(self, revision, message):
        self.observation = None
        self.driver.close()
        with self.db.transaction() as tx:
            tx.execute(
                "UPDATE browser_workspace SET page_state='offline',state='offline',detail=? "
                "WHERE revision=?",
                (message, revision),
            )

    def _admit(self, tx, context, row):
        if self.closing or row["state"] not in ("ready", "detached"):
            raise Conflict(row["detail"] or "浏览器工作区尚未就绪或正在交接")
        if context:
            self.k.lifecycle.check_admission(tx, context.activity_id)
            self.k.assert_context_in(tx, context.activity_id)
            if (context.conversation_id or "@self") != row["audience"]:
                raise AdmissionDenied("此工作区属于其他受众")
            if tx.execute(
                "SELECT pause_requested FROM activities WHERE id=?", (context.activity_id,)
            ).fetchone()[0]:
                raise AdmissionDenied("活动正在让出前台")
            context.assert_caller()
            if tx.execute(
                "SELECT 1 FROM run_guards WHERE root_id=? AND paused_at IS NULL", (context.root_id,)
            ).fetchone():
                limits = self.k.root_budgets.limits_in(tx, context.root_id)
                self.k.root_budgets.seconds_left_in(tx, context.root_id, limits["seconds"])

    def _guard(self, tx, context, revision):
        row = self._row(tx)
        self._revision(row, revision)
        self._admit(tx, context, row)
        if (
            row["owner"] != _actor(context)
            or row["expires_at"]
            and row["expires_at"] <= self._now()
        ):
            raise Conflict("当前操作者没有有效的工作区控制权")
        return row

    @staticmethod
    def _require_page(row):
        if not row["url"]:
            raise Conflict("请先绑定网站")
        if row["page_state"] == "offline":
            raise Conflict(row["detail"] or "浏览器离线，请重新打开工作区")

    def _claim(self, context):
        actor = _actor(context)
        with self.db.transaction() as tx:
            row = self._row(tx)
            self._admit(tx, context, row)
            self._require_page(row)
            current = row["owner"]
            expired = row["expires_at"] and row["expires_at"] <= self._now()
            if current == actor and not expired:
                if context:
                    tx.execute(
                        "UPDATE browser_workspace SET expires_at=? WHERE id=1",
                        (self._expiry(actor),),
                    )
                return row["revision"], False
            if not context or current == "operator":
                raise Conflict("请先在工作台移交控制权")
            if (
                current
                and not expired
                and tx.execute(
                    "SELECT 1 FROM activities WHERE id=? AND status IN ('queued','running') "
                    "AND pause_requested=0",
                    (current,),
                ).fetchone()
            ):
                raise Conflict("其他活动正在使用工作区")
            tx.execute(
                "UPDATE browser_workspace SET owner=?,revision=revision+1,expires_at=?,"
                "state='switching' WHERE id=1",
                (actor, self._expiry(actor)),
            )
            revision = row["revision"] + 1
            audit(tx, "browser.acquired", actor, {"revision": revision}, self._now())
            return revision, True

    async def observe(self, context=None, *, capture=False):
        revision, acquired = self._claim(context)
        if acquired:
            await self._submit(self._activate, revision)
        return await self._submit(self._observe, context, revision, capture)

    def _observe(self, context, revision, capture):
        def guard():
            with self.db.read() as tx:
                return self._guard(tx, context, revision)

        if guard()["state"] == "detached":
            self._activate(revision)
        self._require_page(guard())
        observation = str(uuid4())
        try:
            data = self.driver.perform("capture" if capture else "observe", observation, 0, guard)
        except BrowserUnavailable as exc:
            self._offline(revision, str(exc))
            raise
        if capture:
            with self.db.transaction() as tx:
                self._guard(tx, context, revision)
                return self.k.reading.capture_in(tx, context, data)
        guard()
        self.observation = (revision, observation)
        self._refresh_preview()
        return data | {"revision": revision, "observation": observation}

    async def goto(self, context, request: BrowserGoto):
        cfg = self.settings()
        url = validate_url(request.url, cfg)
        if context and not cfg.allow_autonomous_navigation:
            raise AdmissionDenied(
                "当前策略禁止角色自主打开新网页，请由操作者在浏览器工作区绑定网址"
            )
        actor = _actor(context)
        with self.db.transaction() as tx:
            row = self._row(tx)
            if self.closing or row["state"] in ("opening", "switching", "closing"):
                raise Conflict(row["detail"] or "浏览器工作区正在交接或关闭")
            if context:
                self.k.lifecycle.check_admission(tx, context.activity_id)
                self.k.assert_context_in(tx, context.activity_id)
                if tx.execute(
                    "SELECT pause_requested FROM activities WHERE id=?", (context.activity_id,)
                ).fetchone()[0]:
                    raise AdmissionDenied("活动正在让出前台")
                context.assert_caller()
                if tx.execute(
                    "SELECT 1 FROM run_guards WHERE root_id=? AND paused_at IS NULL",
                    (context.root_id,),
                ).fetchone():
                    limits = self.k.root_budgets.limits_in(tx, context.root_id)
                    self.k.root_budgets.seconds_left_in(tx, context.root_id, limits["seconds"])
            audience = (
                (context.conversation_id or "@self") if context else (row["audience"] or "@self")
            )
            current = row["owner"]
            expired = row["expires_at"] and row["expires_at"] <= self._now()
            if context and current == "operator" and row["url"] and row["state"] == "ready":
                raise Conflict("当前浏览器由人工接管，请先在工作台移交控制权")
            if (
                context
                and current
                and current not in ("operator", actor)
                and not expired
                and tx.execute(
                    "SELECT 1 FROM activities WHERE id=? AND status IN ('queued','running') "
                    "AND pause_requested=0",
                    (current,),
                ).fetchone()
            ):
                raise Conflict("其他活动正在使用工作区")
            revision = row["revision"] + 1
            visible = bool(row["visible"]) if row["url"] else (not cfg.headless)
            tx.execute(
                "UPDATE browser_workspace SET url=?,audience=?,visible=?,owner=?,"
                "revision=?,expires_at=?,state='switching',detail='' WHERE id=1",
                (url, audience, int(visible), actor, revision, self._expiry(actor)),
            )
            audit(
                tx, "browser.goto_requested", actor, {"url": url, "revision": revision}, self._now()
            )
        return await self._submit(self._goto_and_observe, context, revision, url, audience, visible)

    def _goto_and_observe(self, context, revision, url, audience, visible):
        def guard():
            with self.db.read() as tx:
                row = self._row(tx)
                self._revision(row, revision)
                return row

        self.observation = None
        try:
            supports_nav = getattr(self.driver, "supports_navigation", False)
            same_session = (
                supports_nav
                and self.driver.binding
                and self.driver.binding[1] == audience
                and self.driver.binding[2] == bool(visible)
                and getattr(self.driver, "allow_cross_origin", False)
            )
            if same_session:
                final_url = self.driver.navigate(url, guard)
            elif supports_nav:
                self.driver.open(url, audience, visible, allow_cross_origin=True)
                final_url = getattr(getattr(self.driver, "page", None), "url", None) or url
            else:
                self.driver.open(url, audience, visible)
                final_url = url
        except BrowserUnavailable as exc:
            self._offline(revision, str(exc))
            raise
        with self.db.transaction() as tx:
            self._revision(self._row(tx), revision)
            tx.execute(
                "UPDATE browser_workspace SET url=?,page_state='ready',state='ready',detail='' "
                "WHERE id=1",
                (final_url,),
            )
        return self._observe(context, revision, False)

    async def search(self, context, request: BrowserSearch):
        cfg = self.settings()
        target = search_url(request.query, request.engine or cfg.default_search_engine)
        return await self.goto(context, BrowserGoto(url=target))

    async def type_text(self, context, request: BrowserType):
        actor = _actor(context)
        with self.db.transaction() as tx:
            if context:
                key = tx.execute(
                    "SELECT id FROM tool_calls WHERE activity_id=? AND invocation_key=?",
                    (actor, context.invocation_key),
                ).fetchone()[0]
            else:
                key = "operator:type:" + str(uuid4())
            row = self._guard(tx, context, request.revision)
            self._require_page(row)
            tx.execute(
                "INSERT INTO browser_actions(id,actor,revision,observation,control,state,"
                "updated_at,kind) VALUES(?,?,?,?,?,'queued',?,'type')",
                (key, actor, request.revision, request.observation, request.control, self._now()),
            )
        return await self._submit(self._execute_type, context, request, key)

    def _execute_type(self, context, request: BrowserType, key: str):
        def authorize():
            with self.db.transaction() as tx:
                self._require_page(self._guard(tx, context, request.revision))
                if not self.observation or self.observation != (
                    request.revision,
                    request.observation,
                ):
                    raise Conflict("操作使用了旧的观察记录，请重新观察")
                if not tx.execute(
                    "UPDATE browser_actions SET state='applying',updated_at=? "
                    "WHERE id=? AND state='queued'",
                    (self._now(), key),
                ).rowcount:
                    raise Conflict("排队的操作已撤销")
                self.observation = None

        try:
            with self.db.read() as tx:
                self._guard(tx, context, request.revision)
            self.driver.perform(
                "type",
                request.observation,
                request.control,
                authorize,
                text_input=request.text,
                submit=request.submit,
            )
        except (Conflict, AdmissionDenied, ContextInvalidated, PluginOfferChanged) as exc:
            if isinstance(exc, BrowserUnavailable):
                return self._failed_io(request.revision, key, exc)
            self._record(key, "rejected", str(exc))
            raise
        except Exception:
            return self._failed_io(request.revision, key, BrowserUnavailable("浏览器连接中断"))
        self._record(key, "succeeded")
        self._refresh_preview()
        return {"typed": True, "submitted": request.submit, "receipt": key}

    async def scroll(self, context, request: BrowserScroll):
        revision, acquired = self._claim(context)
        if acquired:
            await self._submit(self._activate, revision)
        delta = request.amount if request.direction == "down" else -request.amount
        return await self._submit(self._scroll_and_observe, context, revision, delta)

    def _scroll_and_observe(self, context, revision, delta: int):
        def guard():
            with self.db.read() as tx:
                return self._guard(tx, context, revision)

        if guard()["state"] == "detached":
            self._activate(revision)
        self._require_page(guard())
        try:
            self.driver.perform("scroll", "", 0, guard, scroll_delta=delta)
        except BrowserUnavailable as exc:
            self._offline(revision, str(exc))
            raise
        return self._observe(context, revision, False)

    async def back(self, context):
        revision, acquired = self._claim(context)
        if acquired:
            await self._submit(self._activate, revision)
        return await self._submit(self._back_and_observe, context, revision)

    def _back_and_observe(self, context, revision):
        def guard():
            with self.db.read() as tx:
                return self._guard(tx, context, revision)

        if guard()["state"] == "detached":
            self._activate(revision)
        self._require_page(guard())
        try:
            new_url = self.driver.go_back(guard)
        except BrowserUnavailable as exc:
            self._offline(revision, str(exc))
            raise
        with self.db.transaction() as tx:
            self._revision(self._row(tx), revision)
            tx.execute("UPDATE browser_workspace SET url=? WHERE id=1", (new_url,))
        return self._observe(context, revision, False)

    async def screenshot(self, context, request: BrowserScreenshot):
        revision, acquired = self._claim(context)
        if acquired:
            await self._submit(self._activate, revision)
        raw, page_url, title = await self._submit(
            self._take_screenshot, context, revision, request.full_page
        )
        audience = (context.conversation_id or "@self") if context else "@self"
        saved = self.k.assets.store(
            audience,
            "browser-screenshot.png",
            raw,
            tool_call=(context.activity_id, context.invocation_key) if context else None,
        )
        return {
            "asset_id": saved["id"],
            "sha256": saved["sha256"],
            "mime": saved["mime"],
            "size": saved["size"],
            "url": page_url,
            "title": title,
            "attached": request.attach_to_reply,
        }

    async def operator_screenshot(self, request: BrowserScreenshot) -> bytes:
        revision, _ = self._claim(None)
        raw, _, _ = await self._submit(self._take_screenshot, None, revision, request.full_page)
        return raw

    async def operator_interact(self, request: OperatorInteract) -> dict:
        """人工接管状态下直接对浏览器画面执行点击、滚轮、输入、按键与导航。"""
        with self.db.read() as tx:
            row = self._row(tx)
            self._admit(tx, None, row)
            self._require_page(row)
            if row["owner"] != "operator":
                raise Conflict("请先点击「人工接管」获取浏览器控制权")
            revision = row["revision"]
        return await self._submit(self._execute_operator_interact, revision, request)

    def _execute_operator_interact(self, revision: int, request: OperatorInteract) -> dict:
        def guard():
            with self.db.read() as tx:
                return self._guard(tx, None, revision)

        if guard()["state"] == "detached":
            self._activate(revision)
        self._require_page(guard())
        interact_fn = getattr(self.driver, "interact", None)
        if not callable(interact_fn):
            raise Conflict("当前浏览器驱动不支持人工接管直接交互")
        try:
            url, title = interact_fn(
                request.action,
                guard,
                x=request.x,
                y=request.y,
                button=request.button,
                click_count=request.click_count,
                delta_x=request.delta_x,
                delta_y=request.delta_y,
                text=request.text,
                submit=request.submit,
                key=request.key,
            )
        except BrowserUnavailable as exc:
            self._offline(revision, str(exc))
            raise
        self.observation = None
        if url:
            with self.db.transaction() as tx:
                self._revision(self._row(tx), revision)
                tx.execute("UPDATE browser_workspace SET url=? WHERE id=1", (url,))
        snap = self._refresh_preview()
        return {
            "ok": True,
            "url": url,
            "title": title,
            "captured_at": snap["captured_at"] if snap else self._now(),
        }

    def _refresh_preview(self) -> dict | None:
        peek = getattr(self.driver, "peek_screenshot", None)
        if not callable(peek):
            return self._preview
        snap = peek()
        if not snap:
            return self._preview
        raw, url, title = snap
        self._preview = {
            "bytes": raw,
            "url": url,
            "title": title,
            "captured_at": self._now(),
        }
        return self._preview

    def preview_meta(self) -> dict:
        snap = self._preview
        if not snap:
            return {"has_preview": False, "url": None, "title": "", "captured_at": None}
        return {
            "has_preview": True,
            "url": snap["url"],
            "title": snap["title"],
            "captured_at": snap["captured_at"],
        }

    async def preview_screenshot(self, *, live: bool = True) -> dict | None:
        """只读获取浏览器当前或最近一次页面截图，绝不抢占工作区控制权或修改数据库状态。"""
        if (
            live
            and not self.closing
            and callable(getattr(self.driver, "peek_screenshot", None))
            and getattr(self.driver, "page", None) is not None
        ):
            try:
                await asyncio.wait_for(self._submit(self._refresh_preview), timeout=4.5)
            except Exception:
                pass
        return self._preview

    def _take_screenshot(self, context, revision, full_page: bool):
        def guard():
            with self.db.read() as tx:
                return self._guard(tx, context, revision)

        if guard()["state"] == "detached":
            self._activate(revision)
        self._require_page(guard())
        try:
            raw, url, title = self.driver.screenshot(full_page, guard)
            if not full_page:
                self._preview = {
                    "bytes": raw,
                    "url": url,
                    "title": title,
                    "captured_at": self._now(),
                }
            return raw, url, title
        except BrowserUnavailable as exc:
            self._offline(revision, str(exc))
            raise

    async def click(self, context, request: BrowserClick, *, operator_key=None):
        actor = _actor(context)
        with self.db.transaction() as tx:
            if context:
                key = tx.execute(
                    "SELECT id FROM tool_calls WHERE activity_id=? AND invocation_key=?",
                    (actor, context.invocation_key),
                ).fetchone()[0]
            else:
                key = "operator:" + operator_key
            prior = tx.execute("SELECT * FROM browser_actions WHERE id=?", (key,)).fetchone()
            if prior:
                if (prior["revision"], prior["observation"], prior["control"]) != (
                    request.revision,
                    request.observation,
                    request.control,
                ):
                    raise Conflict("同一操作编号不能变更操作或目标")
                if prior["state"] == "succeeded":
                    return _click_receipt(prior)
                raise Conflict(prior["detail"] or "此操作已经登记，请核对原记录")
            row = self._guard(tx, context, request.revision)
            self._require_page(row)
            tx.execute(
                "INSERT INTO browser_actions(id,actor,revision,observation,control,state,"
                "updated_at,kind) VALUES(?,?,?,?,?,'queued',?,'click')",
                (key, actor, request.revision, request.observation, request.control, self._now()),
            )
        try:
            return await self._submit(
                self._execute_click,
                context,
                request,
                key,
                on_finish=partial(self.recover_known, key) if context else None,
            )
        except asyncio.CancelledError:
            with self.db.transaction() as tx:
                tx.execute(
                    "UPDATE browser_actions SET state='rejected',detail='操作发出前调用已中断',"
                    "updated_at=? WHERE id=? AND state='queued'",
                    (self._now(), key),
                )
            if context:
                asyncio.get_running_loop().call_soon(self.recover_known, key)
            raise

    def _execute_click(self, context, request, key):
        def authorize():
            with self.db.transaction() as tx:
                self._require_page(self._guard(tx, context, request.revision))
                if not self.observation or self.observation != (
                    request.revision,
                    request.observation,
                ):
                    raise Conflict("操作使用了旧的观察记录，请重新观察")
                if not tx.execute(
                    "UPDATE browser_actions SET state='applying',updated_at=? "
                    "WHERE id=? AND state='queued'",
                    (self._now(), key),
                ).rowcount:
                    raise Conflict("排队的操作已撤销")
                self.observation = None

        try:
            with self.db.read() as tx:
                self._guard(tx, context, request.revision)
            self.driver.perform("click", request.observation, request.control, authorize)
        except (Conflict, AdmissionDenied, ContextInvalidated, PluginOfferChanged) as exc:
            if isinstance(exc, BudgetExceeded):
                self.k.root_budgets.record_block(context.activity_id, exc)
            if isinstance(exc, BrowserUnavailable):
                return self._failed_io(request.revision, key, exc)
            self._record(key, "rejected", str(exc))
            raise
        except Exception:
            return self._failed_io(request.revision, key, BrowserUnavailable("浏览器连接中断"))
        self._record(key, "succeeded")
        self._refresh_preview()
        return {"clicked": True, "receipt": key}

    def _failed_io(self, revision, key, exc):
        self._offline(revision, str(exc))
        with self.db.read() as tx:
            row = tx.execute("SELECT * FROM browser_actions WHERE id=?", (key,)).fetchone()
        if row["state"] == "succeeded":
            return _click_receipt(row)
        if row["state"] == "applying":
            self._record(key, "unknown", "操作已发出，结果待核对")
            raise ToolOutcomeUnknown("操作已发出，结果待核对") from None
        self._record(key, "rejected", str(exc))
        raise exc from None

    def _record(self, key, state, detail=""):
        with self.db.transaction() as tx:
            tx.execute(
                "UPDATE browser_actions SET state=?,detail=?,updated_at=? WHERE id=? "
                "AND state IN ('queued','applying')",
                (state, detail, self._now(), key),
            )

    def recover_known(self, key=None):
        from mkbot.runtime.recovery import WorkResolution

        if self.closing:
            return
        if key is None and self.capture_tool:
            for capture in self.db.rows(
                "SELECT t.id,t.work_id FROM tool_calls t JOIN work w ON w.id=t.work_id "
                "WHERE t.tool=? AND t.status='unknown' AND w.status='unknown'",
                (self.capture_tool,),
            ):
                with self.db.read() as tx:
                    try:
                        data = capture_receipt(tx, capture["id"], verify=True)
                    except (NotFound, ContextInvalidated):
                        data = None
                self.k.recovery.resolve(
                    capture["work_id"],
                    WorkResolution(
                        outcome="succeeded" if data else "failed",
                        detail="已核对保存在实例中的网页版本"
                        if data
                        else "中断前没有保存可用的网页版本",
                        tool_result=ToolResult(data=data) if data else None,
                    ),
                )
        query = (
            "SELECT b.*,t.work_id FROM browser_actions b "
            "JOIN tool_calls t ON t.id=b.id "
            "JOIN work w ON w.id=t.work_id WHERE b.state IN ('succeeded','rejected') "
            "AND t.status='unknown' AND w.status='unknown'"
        )
        if key is not None:
            query += " AND b.id=?"
        for row in self.db.rows(query, () if key is None else (key,)):
            succeeded = row["state"] == "succeeded"
            self.k.recovery.resolve(
                row["work_id"],
                WorkResolution(
                    outcome="succeeded" if succeeded else "failed",
                    detail=row["detail"] or "根据原工作区执行记录核对",
                    tool_result=ToolResult(data=_click_receipt(row)) if succeeded else None,
                ),
            )

    def review(self, key, request: BrowserReview):
        from mkbot.runtime.recovery import WorkResolution

        succeeded = request.clicked
        with self.db.transaction() as tx:
            row = tx.execute(
                "SELECT b.*,t.work_id FROM browser_actions b "
                "LEFT JOIN tool_calls t ON t.id=b.id WHERE b.id=?",
                (key,),
            ).fetchone()
            if not row or row["state"] != "unknown":
                raise Conflict("请刷新并选择对应的待核对操作")
            if not row["work_id"]:
                tx.execute(
                    "UPDATE browser_actions SET state=?,detail=?,updated_at=? WHERE id=?",
                    ("succeeded" if succeeded else "rejected", request.detail, self._now(), key),
                )
                audit(
                    tx,
                    "workspace.reviewed",
                    key,
                    {"kind": "click", "succeeded": succeeded},
                    self._now(),
                )
        if row["work_id"]:
            self.k.recovery.resolve(
                row["work_id"],
                WorkResolution(
                    outcome="succeeded" if succeeded else "failed",
                    detail=request.detail,
                    tool_result=ToolResult(data=_click_receipt(row)) if succeeded else None,
                ),
            )
        return self.status()

    def close(self):
        if self.closing:
            return
        self.closing = True
        if self.worker:
            try:
                self.worker.submit(self.driver.close).result()
            finally:
                self.worker.shutdown()
                self.worker = None
