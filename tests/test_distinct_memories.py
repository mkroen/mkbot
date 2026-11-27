from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from test_api import TOKEN
from test_memory_review import compare, known, resolution

from mkbot.api.app import create_app
from mkbot.domain.errors import Conflict
from mkbot.memory.contracts import MemoryEdit, MemoryProposal
from mkbot.memory.review import ReviewReopen, ReviewRequest
from mkbot.runtime.kernel import Kernel


def manual_review(k, old, candidate):
    return k.memory_review.create(
        ReviewRequest(
            candidate_id=candidate["id"],
            candidate_revision=candidate["revision"],
            existing_id=old["id"],
            existing_revision=old["revision"],
            reason="核对两条封签说明各自指的样书",
        )
    )


def profile(k, audience):
    return {m["id"]: m for m in k.memory.profile("test/alice", audience)["items"]}


async def test_public_and_private_accounts_retain_their_own_origins_across_restart(tmp_path, clock):
    directory = tmp_path / "separate"
    with closing(Kernel(directory, clock)) as k:
        old = known(k, "展会上摆样书，我用海蓝封签。", public=True)
        clock.advance(seconds=90)
        review, source, _ = await compare(
            k,
            old,
            text="今天寄给朋友的样书，我用朱红封签。",
            relation="conflict",
            valid_until=(clock.now() + timedelta(hours=2)).isoformat(),
        )
        held = review["candidate"]
        assert not profile(k, "private:alice")
        assert set(profile(k, "group:public")) == {old["id"]}
        saved = k.memory_review.resolve(review["id"], resolution(review, "keep_both"))
        assert saved["status"] == "keep_both"
        assert saved["result_id"] is None and saved["result"] is None
        assert saved["result_ids"] == [old["id"], held["id"]]
        assert saved["existing"] == review["existing"]
        assert k.memory.get(old["id"]) == old
        for key in (
            "id",
            "content",
            "kind",
            "confidence",
            "subjects",
            "source_refs",
            "evidence_refs",
            "use_scope",
            "disclosure_scope",
            "occurred_at",
            "valid_from",
            "valid_until",
        ):
            assert saved["candidate"][key] == held[key], key
        assert saved["candidate"]["revision"] == held["revision"] + 1
        assert saved["candidate"]["confidence"] == "self_report"
        assert saved["candidate"]["evidence_refs"] == [source]
    with closing(Kernel(directory, clock)) as k:
        assert k.memory_review.detail(review["id"])["result_ids"] == saved["result_ids"]
        assert k.memory_review.list()["pending_count"] == 0
        private = profile(k, "private:alice")
        assert {row["content"] for row in private.values()} == {old["content"], held["content"]}
        assert private[old["id"]]["source_refs"] == old["evidence_refs"]
        assert private[held["id"]]["source_refs"] == [source]
        assert set(profile(k, "private:bob")) == set(profile(k, "group:public")) == {old["id"]}
        clock.advance(seconds=7201)
        assert set(profile(k, "private:alice")) == {old["id"]}


async def test_reopened_equivalence_can_preserve_both_and_forget_just_the_candidate(kernel):
    k = kernel
    old = known(k, "展会上摆样书，我用海蓝封签。")
    duplicate, source, _ = await compare(
        k, old, text="海蓝封签只用于展会留样。", relation="equivalent"
    )
    assert duplicate["status"] == "deduplicated"
    reopened = k.memory_review.reopen(
        duplicate["id"],
        ReviewReopen(
            expected_revision=duplicate["revision"],
            candidate_revision=duplicate["candidate"]["revision"],
            existing_revision=old["revision"],
        ),
    )
    saved = k.memory_review.resolve(reopened["id"], resolution(reopened, "keep_both"))
    assert saved["candidate"]["superseded_by"] is None
    assert set(profile(k, "private:alice")) == set(saved["result_ids"])
    assert saved["candidate"]["evidence_refs"] == [source]
    k.memory.forget(saved["candidate_id"], saved["candidate_revision"])
    assert set(profile(k, "private:alice")) == {old["id"]}
    cleared = k.memory_review.detail(saved["id"])
    assert cleared["reason"] == cleared["resolution_reason"] == ""
    assert (
        cleared["candidate"]["content"] == "" and cleared["existing"]["content"] == old["content"]
    )


def test_separate_review_releases_only_its_own_hold(kernel):
    k = kernel
    old = known(k, "展会用海蓝封签", public=True)
    note = k.memory.propose(
        MemoryProposal(
            kind="inference",
            subjects=old["subjects"],
            content="展会上可准备海蓝纸",
            tier="long",
            source_refs=["memory:" + old["id"]],
        ),
        operator=True,
    )
    first = manual_review(k, old, known(k, "寄朋友用朱红封签"))
    other = manual_review(k, old, known(k, "展会也许改用草绿封签"))
    saved = k.memory_review.resolve(first["id"], resolution(first, "keep_both"))
    assert set(profile(k, "private:alice")) == {saved["candidate_id"]}
    assert k.memory_review.list()["pending_count"] == 1
    assert set(profile(k, "group:public")) == {old["id"], note["id"]}
    k.memory_review.resolve(other["id"], resolution(other, "keep_existing"))
    assert set(profile(k, "private:alice")) == {old["id"], note["id"], saved["candidate_id"]}


def test_two_memories_from_one_letter_preserve_attribution_and_count_one_source(kernel):
    k = kernel
    original = known(k, "展会封签海蓝，寄朋友的封签朱红。")
    notes = [
        k.memory.propose(
            MemoryProposal(
                kind=kind,
                subjects=original["subjects"],
                content=content,
                tier="long",
                source_refs=original["evidence_refs"],
            ),
            operator=True,
        )
        for kind, content in [("preference", "展会封签海蓝"), ("inference", "寄朋友或许偏好暖色")]
    ]
    review = manual_review(k, *notes)
    k.memory_review.resolve(review["id"], resolution(review, "keep_both"))
    portrait = k.memory.profile("test/alice", "private:alice")
    assert portrait["independent_sources"] == 1
    for note in notes:
        row = next(m for m in portrait["items"] if m["id"] == note["id"])
        assert (row["confidence"], row["source_refs"]) == (
            note["confidence"],
            original["evidence_refs"],
        )


def test_stale_duplicate_and_expired_confirmations_never_partially_apply(kernel, clock):
    k = kernel
    old = known(k, "展会封签用海蓝")
    first = manual_review(k, old, known(k, "寄样书用朱红"))
    app = create_app(k.assets.root.parent / "unused", TOKEN, clock=clock)
    app.state.kernel = k
    with closing(TestClient(app, headers={"Authorization": "Bearer " + TOKEN})) as client:
        url = "/api/memory-reviews/" + first["id"] + "/resolve"
        body = resolution(first, "keep_both").model_dump()
        old = k.memory.revise(
            old["id"], MemoryEdit(expected_revision=old["revision"], content="展会样书用海蓝")
        )
        assert client.post(url, json=body).status_code == 409
        current = k.memory_review.detail(first["id"])
        assert current["status"] == "pending" and current["candidate"] == first["candidate"]
        body = resolution(current, "keep_both").model_dump()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: client.post(url, json=body).status_code, range(2)))
        assert sorted(results) == [200, 409]
    later = manual_review(
        k, old, known(k, "一小时内寄样可用黄纸", valid_until=clock.now() + timedelta(hours=1))
    )
    clock.advance(seconds=3600)
    with pytest.raises(Conflict, match="到期"):
        k.memory_review.resolve(later["id"], resolution(later, "keep_both"))
    assert k.memory_review.detail(later["id"])["candidate"]["status"] == "pending"
