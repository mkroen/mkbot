import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta

import pytest
from test_api import TOKEN
from test_api import client as client
from test_browser_workspace import chrome as chrome
from test_consolidation import result, reviewed, setup
from test_memory import activity
from test_memory_review import known, resolution
from test_model_gateway import ScriptedProvider, answer, configured
from test_scoped_source_panel import serve_local

from mkbot.domain.errors import Conflict
from mkbot.memory.contracts import MemoryEdit, MemoryProposal
from mkbot.memory.review import ReviewCurrentComparison, ReviewRequest
from mkbot.models.contracts import ModelReply, ToolCall, Usage
from mkbot.runtime.kernel import Kernel


def peer(memory):
    return {"id": memory["id"], "revision": memory["revision"]}


def open_review(kernel, candidate, old, *others):
    return kernel.memory_review.create(
        ReviewRequest(
            candidate_id=candidate["id"],
            candidate_revision=candidate["revision"],
            existing_id=old["id"],
            existing_revision=old["revision"],
            additional_existing=[peer(item) for item in others],
            relation="update",
            reason="来信明确更正这些时段的教室",
        )
    )


def decide(kernel, review, decision, **options):
    return kernel.memory_review.resolve(
        review["id"],
        resolution(
            review,
            decision,
            additional_existing=[peer(t["memory"]) for t in review["targets"][1:]],
            **options,
        ),
    )


def profile_ids(kernel, audience="group:public"):
    return {m["id"] for m in kernel.memory.profile("test/alice", audience)["items"]}


def classes(kernel):
    return [
        known(kernel, text, public=True, kind="fact")
        for text in (
            "工作日的装订课在南馆。",
            "周末的装订课也在南馆。",
            "美术课仍在东馆。",
            "从今天起，工作日和周末的装订课都迁到北馆。",
        )
    ]


def test_one_correction_can_extend_a_pending_review_and_replace_every_confirmed_old_record(kernel):
    weekday, weekend, art, notice = classes(kernel)
    initial = open_review(kernel, notice, weekday)
    grouped = open_review(kernel, initial["candidate"], weekend)
    assert grouped["id"] == initial["id"]
    assert [t["memory"]["id"] for t in grouped["targets"]] == [weekday["id"], weekend["id"]]
    assert kernel.memory_review.list()["pending_count"] == 1
    assert profile_ids(kernel) == {art["id"]}
    with pytest.raises(Conflict):
        kernel.memory_review.resolve(initial["id"], resolution(initial, "replace"))
    with pytest.raises(Conflict):
        kernel.memory_review.resolve(grouped["id"], resolution(grouped, "replace"))
    result = decide(kernel, grouped, "replace")
    assert result["result_ids"] == [notice["id"]]
    assert profile_ids(kernel) == {notice["id"], art["id"]}
    assert result["candidate"]["evidence_refs"] == notice["evidence_refs"]
    for old in (weekday, weekend):
        assert kernel.memory.get(old["id"])["superseded_by"] == notice["id"]
    assert kernel.memory_review.list()["pending_count"] == 0


def test_bulk_review_rejects_wrong_revision_without_partial_changes_and_can_keep_an_exception(
    kernel,
):
    weekday, weekend, art, notice = classes(kernel)
    with pytest.raises(Conflict):
        open_review(kernel, notice, weekday, weekend | {"revision": weekend["revision"] + 1})
    assert kernel.memory.get(notice["id"])["revision"] == notice["revision"]
    assert kernel.memory_review.list()["pending_count"] == 0
    review = open_review(kernel, notice, weekday, weekend, art)
    result = decide(kernel, review, "replace", retain_ids=[art["id"]])
    assert set(result["result_ids"]) == {art["id"], notice["id"]}
    assert [t["memory"]["id"] for t in result["targets"] if t["retained"]] == [art["id"]]
    assert kernel.memory.get(art["id"])["revision"] == art["revision"]
    assert profile_ids(kernel) == {art["id"], notice["id"]}


async def test_consolidation_compares_all_explicit_targets_in_one_job_and_scopes_the_hold(kernel):
    weekday = known(kernel, "工作日课在南馆", kind="fact", public=True)
    weekend = known(kernel, "周末课在南馆", kind="fact", public=True)
    source = reviewed(kernel, "我两次都去北馆上课")
    comparisons = [
        {
            "memory_id": row["id"],
            "revision": row["revision"],
            "relation": "update",
            "reason": row["content"] + "的地点有变",
        }
        for row in [weekday, weekend]
    ]
    provider = ScriptedProvider(
        result(source, kind="fact", content="两次都去北馆", comparisons=comparisons)
    )
    setup(kernel, provider)
    run = await kernel.scheduler.step()
    assert run["result"]["status"] == "completed", run
    (review,) = kernel.memory_review.list()["items"]
    assert [t["reason"] for t in review["targets"]] == [c["reason"] for c in comparisons]
    assert all(
        t["memory"]["id"] in provider.requests[0].messages[-1].content for t in review["targets"]
    )
    assert [r["id"] for r in kernel.consolidation.detail(review["activity_id"])["reviews"]] == [
        review["id"]
    ]
    assert profile_ids(kernel, "private:alice") == set()
    assert profile_ids(kernel) == {weekday["id"], weekend["id"]}
    assert kernel.memory.context_item(review["candidate"])["source_refs"] == [source]
    saved = decide(kernel, review, "keep_both")
    assert set(saved["result_ids"]) == profile_ids(kernel, "private:alice")
    assert profile_ids(kernel) == {weekday["id"], weekend["id"]}


async def test_chat_updates_only_read_versions_and_keeps_one_independent_statement(kernel):
    weekday = known(kernel, "晚班周一在南馆", kind="fact")
    weekend = known(kernel, "晚班周六在南馆", kind="fact")
    source = reviewed(kernel, "晚班这两天都改到北馆")
    data = dict(
        kind="fact",
        subjects=["test/alice"],
        content="晚班这两天都改到北馆",
        tier="long",
        source_refs=[source],
        supersedes=weekday["id"],
        expected_revision=weekday["revision"],
        additional_updates=[peer(weekend)],
    )
    provider = ScriptedProvider(
        ModelReply(
            tool_calls=[ToolCall(id="classrooms", name="memory__remember", arguments=data)],
            usage=Usage(input_tokens=12, output_tokens=8),
        ),
        answer("两项地点变化已待核对。"),
    )
    unused = configured(kernel, provider)
    kernel.activities.transition(unused, "completed")
    chat = activity(kernel, triggers=[source[6:]])
    kernel.memory.select_refs(chat, [peer(weekday)])
    with pytest.raises(Conflict, match="实际读过"):
        kernel.memory.propose(MemoryProposal(**data), activity_id=chat)
    kernel.memory.select_refs(chat, [peer(weekday), peer(weekend)])
    with pytest.raises(Conflict, match="新的独立"):
        kernel.memory.propose(
            MemoryProposal(
                **(
                    data
                    | {
                        "source_refs": [
                            *weekday["evidence_refs"],
                            "memory:" + weekend["id"],
                        ]
                    }
                )
            ),
            activity_id=chat,
        )
    completed = await kernel.agent.run(chat)
    assert completed["status"] == "completed", completed
    (tool,) = kernel.db.rows("SELECT status,result FROM tool_calls WHERE activity_id=?", (chat,))
    assert tool["status"] == "succeeded"
    review = kernel.memory_review.detail(json.loads(tool["result"])["data"]["review_id"])
    assert len(review["targets"]) == 2
    assert review["candidate"]["evidence_refs"] == [source]
    saved = decide(kernel, review, "replace")
    assert saved["candidate"]["confidence"] == "self_report"
    assert profile_ids(kernel, "private:alice") == {saved["candidate_id"]}


def test_secondary_revision_race_rolls_back_and_only_one_concurrent_decision_succeeds(kernel):
    weekday, weekend, art, notice = classes(kernel)
    group = open_review(kernel, notice, weekday, weekend)
    kernel.memory.revise(
        weekend["id"], MemoryEdit(expected_revision=weekend["revision"], importance=0.7)
    )
    with pytest.raises(Conflict, match="版本"):
        decide(kernel, group, "replace")
    assert kernel.memory.get(weekday["id"])["status"] == "active"
    group = kernel.memory_review.detail(group["id"])
    assert group["stale"]

    def apply():
        try:
            return decide(kernel, group, "replace")["status"]
        except Conflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: apply(), range(2)))
    assert sorted(results) == ["conflict", "replace"]
    assert profile_ids(kernel) == {notice["id"], art["id"]}


def test_keep_old_preserves_each_origin_and_an_ambiguous_candidate_has_no_single_successor(kernel):
    weekday, weekend, art, notice = classes(kernel)
    group = open_review(kernel, notice, weekday, weekend)
    closed = decide(kernel, group, "keep_existing")
    assert closed["candidate"]["superseded_by"] is None
    assert closed["result_ids"] == [weekday["id"], weekend["id"]]
    assert profile_ids(kernel) == {weekday["id"], weekend["id"], art["id"]}
    assert all(t["memory"]["revision"] == 1 for t in closed["targets"])


def test_exact_chat_retry_reuses_the_review_but_a_narrower_disclosure_has_its_own_candidate(kernel):
    first, second, _, notice = classes(kernel)
    (source,) = notice["evidence_refs"]
    chat = activity(kernel, conversation="group:public", triggers=[source[6:]])
    kernel.memory.select_refs(chat, [peer(first), peer(second)])
    proposal = MemoryProposal(
        kind="fact",
        subjects=notice["subjects"],
        content=notice["content"],
        tier="long",
        source_refs=[source],
        supersedes=first["id"],
        expected_revision=first["revision"],
        additional_updates=[peer(second)],
    )
    initial = kernel.memory.propose(proposal, activity_id=chat)
    with kernel.db.transaction() as tx:
        kernel.memory.acknowledge_review_holds_in(tx, chat)
    count_rows = (
        "SELECT (SELECT count(*) FROM memory_sources) AS sources, "
        "(SELECT count(*) FROM memories) AS memories, "
        "(SELECT count(*) FROM memory_versions) AS versions"
    )
    counts = kernel.db.rows(count_rows)
    assert kernel.memory.propose(proposal, activity_id=chat)["review_id"] == initial["review_id"]
    assert kernel.db.rows(count_rows) == counts
    limited = kernel.memory.propose(
        proposal.model_copy(update={"disclosure_scope": ["group:public"]}), activity_id=chat
    )
    assert limited["review_id"] != initial["review_id"]
    assert limited["disclosure_scope"] == ["group:public"] and initial["disclosure_scope"] == ["*"]
    assert kernel.memory_review.list()["pending_count"] == 2


def test_merge_scoped_evidence_expiry_forgetting_and_restart(tmp_path, clock):
    location = tmp_path / "group-merge"
    with closing(Kernel(location, clock)) as k:
        first = known(k, "工作日地点", kind="fact", public=True)
        second = known(
            k, "周末地点仅确认到下月", kind="fact", valid_until=clock.now() + timedelta(days=30)
        )
        third = known(k, "独立的例外课程", kind="fact", public=True)
        notice = known(k, "两个时段都更新", kind="fact", public=True)
        review = open_review(k, notice, first, second, third)
        key = review["id"]
        saved = decide(
            k, review, "merge", retain_ids=[third["id"]], merged_content="确认两处教室已改"
        )
        merged = saved["result"]
        assert merged["confidence"] == "operator" and merged["valid_until"] == second["valid_until"]
        assert set(merged["evidence_refs"]) >= set(
            first["evidence_refs"] + second["evidence_refs"] + notice["evidence_refs"]
        )
        assert not set(third["evidence_refs"]) & set(merged["evidence_refs"])
        assert profile_ids(k) == {third["id"]}
    with closing(Kernel(location, clock)) as k:
        assert set(k.memory_review.detail(key)["result_ids"]) == {merged["id"], third["id"]}
        k.memory.forget(second["id"], k.memory.get(second["id"])["revision"])
        assert k.memory.get(merged["id"])["status"] == "forgotten"
        assert k.memory.get(third["id"])["status"] == "active"
        scrubbed = k.memory_review.detail(key)
        assert all(t["reason"] == "" for t in scrubbed["targets"])
        assert not k.db.rows(
            "SELECT id FROM memory_reviews WHERE reason!='' OR resolution_reason!=''"
        )


def test_retarget_only_secondary_record_without_silently_accepting_a_successor(kernel):
    weekday, weekend, art, notice = classes(kernel)
    other = known(kernel, "周末先改到中馆。", public=True, kind="fact")
    competing = open_review(kernel, other, weekend)
    group = open_review(kernel, notice, weekday, weekend)
    decide(kernel, competing, "replace")
    stale = kernel.memory_review.detail(group["id"])
    later = stale["targets"][1]
    assert (
        stale["current_replacement"] is None and later["current_replacement"]["id"] == other["id"]
    )
    with pytest.raises(Conflict):
        decide(kernel, stale, "replace")
    corrected = kernel.memory_review.compare_current(
        stale["id"],
        ReviewCurrentComparison(
            expected_revision=stale["revision"],
            candidate_revision=stale["candidate"]["revision"],
            existing_id=weekend["id"],
            existing_revision=later["memory"]["revision"],
            current_id=other["id"],
            current_revision=later["current_replacement"]["revision"],
        ),
    )
    assert [t["memory"]["id"] for t in corrected["targets"]] == [weekday["id"], other["id"]]
    assert corrected["targets"][1]["comparison_history"][0]["content"] == weekend["content"]
    assert corrected["targets"][0]["comparison_history"] == []
    decide(kernel, corrected, "replace")
    assert profile_ids(kernel) == {art["id"], notice["id"]}


def test_duplicate_target_foreign_subject_and_retained_content_child_are_atomic(kernel):
    first, second, unrelated, notice = classes(kernel)
    with pytest.raises(ValueError, match="只能列入一次"):
        open_review(kernel, notice, first, first)
    outsider = reviewed(kernel, "他人提起另一门课程", sender="bob", audience="private:bob")
    foreign = kernel.memory.propose(
        MemoryProposal(
            kind="fact",
            subjects=["test/bob"],
            content="另一门课程",
            source_refs=[outsider],
        ),
        operator=True,
    )
    with pytest.raises((Conflict, ValueError)):
        open_review(kernel, notice, first, foreign)
    assert kernel.memory.get(notice["id"])["revision"] == 1
    child = kernel.memory.propose(
        MemoryProposal(
            kind="fact",
            subjects=["test/alice"],
            content="根据工作日教室整理的笔记",
            source_refs=["memory:" + first["id"]],
            tier="long",
        ),
        operator=True,
    )
    group = open_review(kernel, notice, first, second, child)
    with pytest.raises(Conflict, match="单独保留"):
        decide(kernel, group, "replace", retain_ids=[child["id"]])
    assert all(kernel.memory.get(r["id"])["status"] == "active" for r in [first, second, child])
    assert kernel.memory_review.list()["pending_count"] == 1
    decide(kernel, group, "replace")
    assert profile_ids(kernel) == {notice["id"], unrelated["id"]}


@pytest.mark.parametrize("width", [390, 1280])
def test_real_chrome_previews_appends_and_resolves_each_record(client, chrome, width):
    from playwright.sync_api import expect, sync_playwright

    k = client.app.state.kernel
    first, second, art, notice = classes(k)
    client.headers.pop("Authorization")
    with sync_playwright() as play:
        browser = play.chromium.launch(channel="chrome", headless=True)
        try:
            page = browser.new_page(viewport={"width": width, "height": 840})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route(
                "http://127.0.0.1/**",
                lambda route: route.fulfill(**serve_local(client, route.request)),
            )
            page.goto("http://127.0.0.1/#reviews")
            page.locator("#token").fill(TOKEN)
            page.locator("#login-form button").click()
            page.locator("#review-manual-section summary").click()
            page.locator("#review-manual-candidate").fill(notice["id"])
            page.locator("#review-manual-existing").fill(first["id"])
            page.locator("#review-extra-add").click()
            page.locator("[data-review-extra]").fill(second["id"])
            page.locator("#review-manual-reason").fill("依据原信核对两个时段")
            page.locator("#review-manual button[type=submit]").click()
            preview = page.locator("#review-manual-preview")
            for row in [first, second, notice]:
                expect(preview).to_contain_text(row["content"])
            page.locator("#review-manual-create").click()
            expect(page.locator("#review-existing .review-target")).to_have_count(2)
            page.locator("#review-add-existing").click()
            expect(page.locator("#review-manual-candidate")).to_have_value(notice["id"])
            page.locator("#review-manual-existing").fill(art["id"])
            page.locator("#review-manual-reason").fill("美术课安排需要单独保留")
            page.locator("#review-manual button[type=submit]").click()
            expect(preview).to_contain_text(art["content"])
            page.locator("#review-manual-create").click()
            expect(page.locator("#review-existing .review-target")).to_have_count(3)
            expect(page.locator("#review-count")).to_have_text("1 项待核对")
            page.locator("#review-decision").select_option("replace")
            card = page.locator(".review-target").filter(has_text=art["content"])
            checkbox = card.get_by_role("checkbox")
            assert checkbox.evaluate("""el => {
                const text = document.createRange();
                text.selectNodeContents(el.parentElement.lastChild);
                const label = text.getBoundingClientRect();
                const box = el.getBoundingClientRect();
                return box.right <= label.left && box.top < label.bottom && label.top < box.bottom;
            }""")
            checkbox.check()
            page.locator("#review-resolution-reason").fill("核实工作日和周末的装订课均搬迁")
            page.locator("#review-resolution button[type=submit]").click()
            expect(page.locator("#review-detail-status")).to_contain_text("已采用候选")
            expect(page.locator("#review-count")).to_have_text("0 项待核对")
            expect(page.locator(".review-target").filter(has_text=art["content"])).to_contain_text(
                "已单独保留"
            )
            assert profile_ids(k) == {art["id"], notice["id"]}
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not errors
        finally:
            browser.close()
