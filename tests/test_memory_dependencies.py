import sqlite3
from datetime import timedelta

import pytest
from conftest import restore_v20_memory_dependency_schema
from test_memory import activity, event, remember

from mkbot.domain.errors import Conflict
from mkbot.memory.contracts import ManualMemory, MemoryEdit, MemoryProposal
from mkbot.runtime.kernel import Kernel
from mkbot.storage.database import SCHEMA_VERSION


def derive(k, actor, refs, content="依据资料形成的结论"):
    return k.memory.propose(
        MemoryProposal(
            kind="fact", subjects=["qq/alice"], content=content, tier="long", source_refs=refs
        ),
        activity_id=actor,
    )


def pair(k, clock):
    support = remember(k, event(k, clock, text="我喜欢茶"), text="喜欢茶")
    context = k.memory.create_manual(
        ManualMemory(
            kind="current_state",
            subjects=["qq/alice"],
            content="今天很忙",
            scope=["private:alice", "@self"],
            valid_until=clock.now() + timedelta(hours=1),
        )
    )
    actor = activity(k)
    k.memory.select_refs(
        actor, [{"id": row["id"], "revision": row["revision"]} for row in (support, context)]
    )
    return support, context, actor


def test_incidental_memory_does_not_become_evidence_expiry_or_confirmation(kernel, clock):
    support, context, actor = pair(kernel, clock)
    child = derive(kernel, actor, ["memory:" + support["id"]])
    assert child["valid_until"] is None
    assert child["confidence"] == support["confidence"]
    assert child["occurred_at"] == support["occurred_at"]
    assert child["evidence_refs"] == support["evidence_refs"]
    assert set(context["source_refs"]) <= set(child["scope_refs"])
    assert kernel.memory.context_item(child)["source_refs"] == support["evidence_refs"]
    assert child["disclosure_scope"] == ["private:alice"]
    assert (
        kernel.db.rows(
            "SELECT kind FROM memory_derivations WHERE parent_id=? AND child_id=?",
            (context["id"], child["id"]),
        )[0]["kind"]
        == "scope"
    )


def test_incidental_raw_input_cannot_refresh_event_time_or_add_evidence(kernel, clock):
    original = event(kernel, clock, text="我喜欢安静")
    source = "event:" + original
    clock.advance(seconds=60)
    other = "event:" + event(kernel, clock, text="今天的无关话题")
    actor = activity(kernel)
    kernel.memory.select_sources(actor, [source, other])
    child = derive(kernel, actor, [source])
    assert child["evidence_refs"] == [source] and child["scope_refs"] == [other]
    with kernel.db.read() as tx:
        assert child["occurred_at"] == kernel.memory._source(tx, source)["occurred_at"]
    assert kernel.memory.profile("qq/alice", "private:alice")["independent_sources"] == 1


def test_content_correction_leaves_scope_only_conclusions_available(kernel, clock):
    support, context, actor = pair(kernel, clock)
    child = derive(kernel, actor, ["memory:" + support["id"]])
    reader = activity(kernel)
    kernel.memory.select_refs(reader, [{"id": child["id"], "revision": child["revision"]}])
    kernel.memory.revise(
        context["id"], MemoryEdit(expected_revision=context["revision"], content="现在不忙了")
    )
    assert kernel.memory.get(child["id"])["status"] == "active"
    kernel.memory.assert_context(reader)
    kernel.memory.revise(
        support["id"], MemoryEdit(expected_revision=support["revision"], content="现在更喜欢咖啡")
    )
    assert kernel.memory.get(child["id"])["status"] == "superseded"


def test_context_expiry_does_not_expire_independently_supported_conclusion(kernel, clock):
    support, context, actor = pair(kernel, clock)
    child = derive(kernel, actor, ["memory:" + support["id"]])
    clock.advance(seconds=3601)
    rows = kernel.memory.search(audience="private:alice", query="依据资料")
    assert child["id"] in {r["id"] for r in rows}
    assert context["id"] not in {r["id"] for r in rows}


@pytest.mark.parametrize("operation", ["restrict", "forget"])
def test_privacy_changes_still_reach_scope_only_descendants(kernel, clock, operation):
    support, context, actor = pair(kernel, clock)
    child = derive(kernel, actor, ["memory:" + support["id"]])
    reader = activity(kernel)
    kernel.memory.select_refs(reader, [{"id": child["id"], "revision": child["revision"]}])
    if operation == "restrict":
        kernel.memory.revise(
            context["id"],
            MemoryEdit(
                expected_revision=context["revision"],
                use_scope=["@self"],
                disclosure_scope=["@self"],
            ),
        )
        assert kernel.memory.get(child["id"])["status"] == "superseded"
    else:
        kernel.memory.forget(context["id"], context["revision"])
        assert kernel.memory.get(child["id"])["status"] == "forgotten"
    assert kernel.db.rows("SELECT 1 FROM context_invalidations WHERE activity_id=?", (reader,))


def test_forgetting_still_covers_private_context_even_when_not_declared_as_evidence(kernel, clock):
    support, context, actor = pair(kernel, clock)
    with kernel.db.transaction() as tx:
        kernel.memory.select_activity_scope_in(tx, actor, actor)
    child = derive(kernel, actor, ["memory:" + support["id"]])
    preview = kernel.memory.forget_preview(child["id"])
    assert context["id"] in preview["affected_ids"]
    assert preview["context_source_count"] == 2
    result = kernel.memory.forget(child["id"], child["revision"])
    assert set(result["affected_ids"]) == set(preview["affected_ids"])
    assert kernel.memory.get(context["id"])["status"] == "forgotten"
    with kernel.db.read() as tx:
        for source in context["source_refs"] + ["activity:" + actor]:
            with pytest.raises(Conflict, match="遗忘"):
                kernel.memory._source(tx, source)
    with pytest.raises(Conflict, match="遗忘"):
        kernel.memory.propose(
            MemoryProposal(
                kind="fact",
                subjects=["qq/alice"],
                content="旧结论不能重生",
                source_refs=support["source_refs"],
            ),
            operator=True,
        )


def test_content_role_wins_if_same_source_is_also_incidental(kernel, clock):
    support, _, actor = pair(kernel, clock)
    source = support["evidence_refs"][0]
    kernel.memory.select_sources(actor, [source])
    child = derive(kernel, actor, ["memory:" + support["id"], source])
    assert child["evidence_refs"] == [source] and child["source_roles"][source] == "content"


def test_transitive_derivation_keeps_context_separate(kernel, clock):
    support, context, actor = pair(kernel, clock)
    child = derive(kernel, actor, ["memory:" + support["id"]])
    reader = activity(kernel)
    kernel.memory.select_refs(reader, [{"id": child["id"], "revision": child["revision"]}])
    grandchild = derive(kernel, reader, ["memory:" + child["id"]], "再次整理的结论")
    assert grandchild["evidence_refs"] == support["evidence_refs"]
    assert set(context["source_refs"]) <= set(grandchild["scope_refs"])
    kernel.memory.revise(context["id"], MemoryEdit(expected_revision=1, content="无关近况更新"))
    assert kernel.memory.get(grandchild["id"])["status"] == "active"
    kernel.memory.forget(context["id"], 2)
    assert kernel.memory.get(grandchild["id"])["status"] == "forgotten"


def test_v20_migration_keeps_unclassified_historical_dependencies(tmp_path, clock):
    k = Kernel(tmp_path, clock)
    row = k.memory.create_manual(
        ManualMemory(kind="fact", subjects=["self"], content="旧记录", scope=["@self"])
    )
    k.close()
    connection = sqlite3.connect(tmp_path / "mkbot.sqlite3")
    restore_v20_memory_dependency_schema(connection)
    connection.execute("PRAGMA user_version=20")
    connection.commit()
    connection.close()
    k = Kernel(tmp_path, clock)
    try:
        loaded = k.memory.get(row["id"])
        assert set(loaded["source_roles"].values()) == {"legacy"}
        assert loaded["evidence_refs"] == row["evidence_refs"]
        assert k.db.rows("PRAGMA user_version")[0]["user_version"] == SCHEMA_VERSION == 21
    finally:
        k.close()


def test_dependency_and_edit_preview_are_readonly_and_match_actual_changes(kernel, clock):
    support, context, actor = pair(kernel, clock)
    independent = derive(kernel, actor, ["memory:" + support["id"]], "独立的茶偏好")
    dependent = derive(kernel, actor, ["memory:" + context["id"]], "基于当前忙碌状态的判断")
    before = kernel.db.connection.total_changes
    detail = kernel.memory.dependencies.inspect(context["id"])
    assert detail["counts"]["children"] == 2
    assert detail["counts"]["content_descendants"] == 1
    assert detail["counts"]["all_descendants"] == 2
    edit = MemoryEdit(expected_revision=1, content="今天不忙了")
    preview = kernel.memory.dependencies.preview_edit(context["id"], edit)
    assert {row["id"] for row in preview["memories"]} == {context["id"], dependent["id"]}
    assert preview["affected_memory_count"] == 2
    assert preview["changed_fields"] == ["content"]
    sharing = kernel.memory.dependencies.preview_edit(
        context["id"], MemoryEdit(expected_revision=1, use_scope=["@self"])
    )
    assert sharing["mode"] == "sharing" and sharing["affected_memory_count"] == 3
    assert kernel.db.connection.total_changes == before
    kernel.memory.revise(context["id"], edit)
    assert kernel.memory.get(independent["id"])["status"] == "active"
    assert kernel.memory.get(dependent["id"])["status"] == "superseded"
    affected_activities = kernel.db.rows("SELECT activity_id FROM context_invalidations")
    assert {row["activity_id"] for row in affected_activities} == {
        row["id"] for row in preview["activities"]
    }


def test_unchanged_edit_does_not_bump_version_or_invalidate_readers(kernel, clock):
    support, _, actor = pair(kernel, clock)
    edit = MemoryEdit(
        expected_revision=1,
        content=support["content"],
        importance=support["importance"],
        use_scope=support["use_scope"],
        valid_until=support["valid_until"],
    )
    preview = kernel.memory.dependencies.preview_edit(support["id"], edit)
    assert preview["mode"] == "unchanged" and preview["affected_memory_count"] == 0
    before = kernel.db.connection.total_changes
    assert kernel.memory.revise(support["id"], edit)["revision"] == 1
    assert kernel.db.connection.total_changes == before
    kernel.memory.assert_context(actor)


def test_sorting_metadata_does_not_supersede_derived_facts(kernel, clock):
    support, _, actor = pair(kernel, clock)
    child = derive(kernel, actor, ["memory:" + support["id"]])
    edit = MemoryEdit(expected_revision=1, importance=0.9, tier="long")
    preview = kernel.memory.dependencies.preview_edit(support["id"], edit)
    assert preview["mode"] == "metadata" and preview["affected_memory_count"] == 1
    changed = kernel.memory.revise(support["id"], edit)
    assert changed["revision"] == 2
    assert kernel.memory.get(child["id"])["status"] == "active"
    assert kernel.memory.get(child["id"])["evidence_refs"] == support["evidence_refs"]


def test_dependency_api_requires_auth_and_rejects_stale_edit_preview(tmp_path, clock):
    from fastapi.testclient import TestClient

    from mkbot.api.app import create_app

    with TestClient(create_app(tmp_path, "dependency-local-token", clock=clock)) as client:
        k = client.app.state.kernel
        row = k.memory.create_manual(
            ManualMemory(
                kind="fact", subjects=["self"], content="可查看依赖的记录", scope=["@self"]
            )
        )
        path = "/api/memory/" + row["id"]
        assert client.get(path + "/dependencies").status_code == 401
        assert client.post(path + "/edit-preview", json={"expected_revision": 1}).status_code == 401
        client.headers["Authorization"] = "Bearer dependency-local-token"
        before = k.db.connection.total_changes
        detail = client.get(path + "/dependencies").json()
        assert detail["counts"]["evidence_sources"] == 1
        assert client.post(path + "/edit-preview", json={"expected_revision": 2}).status_code == 409
        preview = client.post(
            path + "/edit-preview", json={"expected_revision": 1, "content": "修改后的记录"}
        )
        assert preview.status_code == 200 and preview.json()["affected_memory_count"] == 1
        assert k.db.connection.total_changes == before and k.models.calls() == []


async def test_actual_input_snapshot_keeps_each_selected_memory_source_role(kernel, clock):
    from test_model_gateway import ScriptedProvider, answer, configured

    from mkbot.models.contracts import Message

    support, context, actor = pair(kernel, clock)
    child = derive(kernel, actor, ["memory:" + support["id"]])
    configured(kernel, ScriptedProvider(answer()))
    reader = activity(kernel)
    kernel.memory.select_refs(reader, [{"id": child["id"], "revision": 1}])
    await kernel.models.call(
        reader, "roles", "planner", [Message(role="user", content="读取有来源的结论")]
    )
    call = kernel.models.calls()[0]
    item = kernel.diagnostics.call(call["id"])["input"]["provenance"]["memories"][0]
    assert item["source_roles"][support["evidence_refs"][0]] == "content"
    assert item["source_roles"][context["source_refs"][0]] == "scope"
