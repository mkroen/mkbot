"""打印服务适配示例。目标服务地址和它能访问的 mkbot 地址由实例管理者配置。"""

import os
from urllib.parse import quote

import httpx
from pydantic import Field

from mkbot.domain.models import StrictModel
from mkbot.plugins.contracts import (
    AcceptedJob,
    DeferredJob,
    JobReceipt,
    Manifest,
    Plugin,
    RemoteJob,
    Tool,
)


class PrintRequest(StrictModel):
    text: str = Field(min_length=1, max_length=1000)


def build():
    jobs_url = os.environ["MKBOT_PRINTER_JOBS_URL"].rstrip("/")
    callback_base = os.environ["MKBOT_PRINTER_CALLBACK_BASE"].rstrip("/")

    def order_status(response):
        response.raise_for_status()
        data = response.json()
        if response.status_code == 202:
            return AcceptedJob.model_validate(data)
        if data.get("outcome") == "deferred":
            return DeferredJob.model_validate(data)
        return JobReceipt.model_validate(data)

    async def submit(context, arguments):
        callback = context.job_callback
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            response = await client.post(
                jobs_url,
                headers={"Idempotency-Key": context.invocation_key},
                json={
                    "text": arguments.text,
                    "activity": context.activity_id,
                    "root": context.root_id,
                    "callback": callback_base + callback.path,
                    "token": callback.token,
                },
            )
        return order_status(response)

    async def poll(query):
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            response = await client.get(
                jobs_url + "/" + quote(query.remote_id, safe=""),
                headers={"Idempotency-Key": query.invocation_key},
            )
        return order_status(response)

    async def cancel(query):
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            response = await client.post(
                jobs_url + "/" + quote(query.remote_id, safe="") + "/cancel",
                headers={"Idempotency-Key": query.request_key},
                json={"original_invocation": query.invocation_key},
            )
        return order_status(response)

    async def defer(query):
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            response = await client.post(
                jobs_url + "/" + quote(query.remote_id, safe="") + "/defer",
                headers={"Idempotency-Key": query.request_key},
                json={
                    "original_invocation": query.invocation_key,
                    "until": query.until.isoformat(),
                },
            )
        return order_status(response)

    return Plugin(
        Manifest(
            id="printjob",
            name="远端打印",
            version="1.2.0",
            description="打印一段文字并核对成品回执",
        ),
        (
            Tool(
                "run",
                "提交一份打印订单",
                PrintRequest,
                submit,
                effect="external",
                remote_job=RemoteJob(
                    poll=poll,
                    reserve_micro_usd=70,
                    cancel=cancel,
                    service_scope=jobs_url,
                    defer=defer,
                ),
            ),
        ),
    )
