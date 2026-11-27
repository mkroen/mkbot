from pathlib import Path

import httpx
import pytest
from test_api import TOKEN
from test_api import client as client
from test_conversation_history import invoke
from test_curiosity import actor
from test_internal_chat import model
from test_memory_dependencies import derive
from test_model_gateway import ScriptedProvider, answer
from test_outreach import configure, decision, proposal, target
from test_reading import send
from test_self_context import activity, all_records

from mkbot.api.app import create_app
from mkbot.character.self_context import SelfContextQuery
from mkbot.memory.contracts import ManualMemory, MemoryEdit, MemoryProposal

PRIVATE = "private:library"
GROUP = "group:readers"
SUMMARY = "我做完了装订练习。"


def share_summary(k, *, public=True, audience=GROUP):
    private = k.memory.operator_source("私人练习批次。", scope=[PRIVATE])
    shared = k.memory.operator_source("公开练习说明。", scope=["*"]) if public else None
    memory = k.memory.propose(
        MemoryProposal(
            kind="experience",
            tier="long",
            subjects=["self"],
            content=SUMMARY,
            source_refs=[private, shared] if public else [private],
        ),
        operator=True,
    )
    assert all_records(k.self_context.inspect(SelfContextQuery(audience=audience))) == []
    memory = k.memory.revise(
        memory["id"],
        MemoryEdit(
            expected_revision=memory["revision"],
            use_scope=[PRIVATE, audience],
            disclosure_scope=[PRIVATE, audience],
            allow_wider_sharing=True,
        ),
    )
    return memory, private, shared


@pytest.mark.parametrize("public", [False, True])
def test_shared_summary_and_evidence_in_preview_recall_profile_and_actual_prompt(kernel, public):
    k = kernel
    memory, private, shared = share_summary(k, public=public)
    permitted = [shared] if public else []
    scoped = k.self_context.inspect(SelfContextQuery(audience=GROUP))
    (card,) = all_records(scoped)
    (recalled,) = k.memory.search(audience=GROUP, query="装订")
    for row in (card, recalled, k.memory.get(memory["id"], audience=GROUP)):
        assert row["content"] == SUMMARY and row["source_refs"] == row["evidence_refs"] == permitted
        assert set(row["source_roles"]) == set(permitted) and not row["scope_refs"]
    profile = k.memory.profile("self", GROUP)
    assert profile["independent_sources"] == len(permitted)
    picker = k.curiosity.resource_page(GROUP, "learning", "剪纸", 0, selected_id=memory["id"])
    assert not picker["items"]
    for row in (profile["items"][0], scoped["context_preview"]["memories"][0], picker["selected"]):
        assert row["id"] == memory["id"] and row["source_refs"] == permitted
    messages = k.context.build(activity(k, audience=GROUP, paused=False, goal="聊聊装订练习"))
    prompt = "\n".join(msg.content for msg in messages)
    assert SUMMARY in prompt and private not in prompt and "私人练习批次" not in prompt
    if public:
        assert shared in prompt

    for audience in (None, PRIVATE):
        (original_view,) = all_records(k.self_context.inspect(SelfContextQuery(audience=audience)))
        assert set(original_view["source_refs"]) == {private, *permitted}
    assert set(k.memory.history(memory["id"])[-1]["source_refs"]) == {private, *permitted}
    assert k.memory.forget_preview(memory["id"])["source_count"] == 1 + len(permitted)


async def test_outreach_model_receives_only_the_origins_for_its_recipient(kernel):
    k = kernel
    recipient = target(k)
    memory, private, shared = share_summary(k, audience=recipient)
    request = k.outreach.propose(proposal(k, recipient, memory))
    provider = ScriptedProvider(decision(text=SUMMARY))
    configure(k, provider)
    turn = await k.scheduler.step()
    assert turn["result"]["status"] == "completed", turn
    messages = "\n".join(item.content for req in provider.requests for item in req.messages)
    assert SUMMARY in messages and shared in messages and private not in messages
    k.chat.deliver()
    assert k.outreach.get(request["id"])["status"] == "sent"


def test_scoped_original_checks_owner_audience_revision_and_current_source(client):
    k = client.app.state.kernel
    memory, private, shared = share_summary(k)
    params = {"revision": memory["revision"], "audience": GROUP}
    path = "/api/originals/memory/" + memory["id"] + "/"
    card_path = "/api/memory/" + memory["id"]
    assert client.get(card_path, params={"audience": GROUP}).json()["source_refs"] == [shared]
    assert set(client.get(card_path).json()["source_refs"]) == {private, shared}
    other = k.memory.operator_source("另一份已公开的说明。", scope=["*"])
    original = client.get(path + shared, params=params)
    assert original.status_code == 200 and original.json()["text"] == "公开练习说明。"
    assert "no-store" in original.headers["cache-control"]
    for ref in (private, other):
        assert client.get(path + ref, params=params).status_code == 404
    assert (
        client.get(path + private, params=params | {"audience": PRIVATE}).json()["text"]
        == "私人练习批次。"
    )
    assert client.get("/api/memory-sources/" + private).status_code == 200
    assert client.get(path + shared, params={"audience": GROUP}).status_code == 422
    assert client.get(path + shared, params={"revision": memory["revision"]}).status_code == 422
    assert (
        client.get(path + shared, params=params, headers={"Authorization": ""}).status_code == 401
    )

    updated = k.memory.revise(
        memory["id"], MemoryEdit(expected_revision=memory["revision"], disclosure_scope=[PRIVATE])
    )
    assert client.get(path + shared, params=params).status_code == 404
    assert client.get(card_path, params={"audience": GROUP}).status_code == 404
    current = params | {"revision": updated["revision"]}
    assert client.get(path + shared, params=current).status_code == 404
    private_view = current | {"audience": PRIVATE}
    assert client.get(path + shared, params=private_view).status_code == 200
    k.memory.forget(memory["id"], updated["revision"])
    assert client.get(path + shared, params=private_view).status_code == 404
    assert client.get("/api/memory-sources/" + private).json()["redacted"]


def test_scoped_dependencies_keep_their_own_use_and_disclosure(client):
    k = client.app.state.kernel
    support = k.memory.create_manual(
        ManualMemory(kind="fact", subjects=["self"], content="公开依据", scope=["*"])
    )
    private = k.memory.create_manual(
        ManualMemory(kind="fact", subjects=["self"], content="内部资料", scope=[PRIVATE, "@self"])
    )
    private = k.memory.revise(
        private["id"],
        MemoryEdit(
            expected_revision=private["revision"],
            use_scope=[PRIVATE, GROUP, "@self"],
            disclosure_scope=[PRIVATE],
            allow_wider_sharing=True,
        ),
    )
    aid = actor(k)
    k.memory.select_refs(
        aid, [{"id": row["id"], "revision": row["revision"]} for row in (support, private)]
    )
    child = derive(k, aid, ["memory:" + support["id"]])
    child = k.memory.revise(
        child["id"],
        MemoryEdit(
            expected_revision=child["revision"],
            use_scope=[GROUP, "@self"],
            disclosure_scope=[GROUP],
            allow_wider_sharing=True,
        ),
    )
    (dependency,) = private["source_refs"]
    own = k.memory.get(child["id"], audience="@self")
    group = k.memory.get(child["id"], audience=GROUP)
    assert dependency in own["scope_refs"] and dependency not in group["source_roles"]
    assert (
        k.memory.context_item(own)["source_refs"]
        == group["evidence_refs"]
        == support["evidence_refs"]
    )
    path = f"/api/originals/memory/{child['id']}/{dependency}"
    params = {"revision": child["revision"], "audience": "@self"}
    assert client.get(path, params=params).json()["text"] == "内部资料"
    assert client.get(path, params=params | {"audience": GROUP}).status_code == 404
    assert child["id"] in k.memory.forget(private["id"], private["revision"])["affected_ids"]


DOCUMENTS = [
    ("meadow-2.pdf", {"page": 2}, "pdf-page"),
    ("schedule-2.docx", {"word": {"table": 1, "row": 2, "column": 2}}, "word-context"),
    ("phenology-2.xlsx", {"workbook": {"sheet": "北坡", "cell": "C2"}}, "workbook-context"),
]


async def read_document(k, file, location):
    chat = k.chat.create()["id"]
    data = (Path(__file__).parent / "fixtures" / "reading" / file).read_bytes()
    asset = k.assets.store(chat, file, data)
    send(k, chat, "请读这份资料。", asset)
    aid = actor(k, chat)
    provider = ScriptedProvider(
        invoke("reader__read", {"asset_id": asset["id"], **location}), answer("读完了这一段。")
    )
    model(k, provider)
    result = await k.agent.run(aid)
    assert result["status"] == "completed", result
    work = next(
        w
        for w in k.self_context.inspect(SelfContextQuery(audience=chat))["activities"]
        if w["id"] == aid
    )
    (observed,) = work["confirmed_observations"]
    ref = observed["source_ref"]
    memory = k.memory.propose(
        MemoryProposal(kind="fact", subjects=["self"], content="读了原件。", source_refs=[ref]),
        operator=True,
    )
    return chat, memory, work, ref


@pytest.mark.parametrize(("file", "location", "view"), DOCUMENTS)
async def test_open_scoped_document_and_activity_observation_then_narrow(
    kernel, clock, tmp_path, file, location, view, monkeypatch
):
    k = kernel
    chat, memory, work, ref = await read_document(k, file, location)
    aid = work["id"]
    app = create_app(tmp_path / "unused", TOKEN, clock=clock)
    app.state.kernel = k
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://local.test",
        headers={"Authorization": "Bearer " + TOKEN},
    ) as client:
        params = {"revision": memory["revision"], "audience": chat}
        path = f"/api/originals/memory/{memory['id']}/{ref}"
        activity_path = f"/api/originals/activity/{aid}/{ref}"
        activity_params = {"revision": work["version"], "audience": chat}
        for url, binding in [(path, params), (activity_path, activity_params)]:
            detail = await client.get(url, params=binding)
            assert detail.json()["reading"]["original_verified"], detail.text
            assert (await client.get(url, params=binding | {"audience": GROUP})).status_code == 404
            opened = await client.get(url, params=binding | {"view": view})
            assert opened.status_code == 200
            if view == "pdf-page":
                assert opened.content.startswith(b"\x89PNG")
            else:
                assert opened.json()["quote"] == detail.json()["text"]
        method = {
            "pdf-page": "pdf_preview",
            "word-context": "word_context",
            "workbook-context": "workbook_context",
        }[view]
        read_original = getattr(k.reading, method)

        def narrow_during_read(source_ref):
            document = read_original(source_ref)
            k.memory.revise(
                memory["id"],
                MemoryEdit(
                    expected_revision=memory["revision"],
                    use_scope=["@self"],
                    disclosure_scope=["@self"],
                    allow_wider_sharing=True,
                ),
            )
            return document

        with monkeypatch.context() as patch:
            patch.setattr(k.reading, method, narrow_during_read)
            assert (await client.get(path, params=params | {"view": view})).status_code == 404
        assert (await client.get(path, params=params | {"view": view})).status_code == 404
        k.memory.invalidate_context(aid, "测试资料已收回")
        assert (
            await client.get(activity_path, params=activity_params | {"view": view})
        ).status_code == 404
