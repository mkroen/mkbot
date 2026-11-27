from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta

from fastapi.testclient import TestClient
from test_api import TOKEN
from test_memory_review import known, resolution

from mkbot.api.app import create_app
from mkbot.memory.contracts import MemoryEdit
from mkbot.memory.review import ReviewRequest
from mkbot.runtime.kernel import Kernel


def compare(k, candidate, existing):
    return k.memory_review.create(
        ReviewRequest(
            candidate_id=candidate["id"],
            candidate_revision=candidate["revision"],
            existing_id=existing["id"],
            existing_revision=existing["revision"],
            relation="update",
            reason="负责人更正了样书的装订材料",
        )
    )


def corrections(k, clock, *, public=False, expires=None):
    old = known(k, "试印本先用订书钉", public=public)
    clock.advance(seconds=10)
    middle = known(k, "试印本改用棉线")
    clock.advance(seconds=10)
    latest = known(k, "试印本最终选用麻线", public=public, valid_until=expires)
    first = compare(k, middle, old)
    later = compare(k, latest, old)
    k.memory_review.resolve(first["id"], resolution(first, "replace"))
    return old, k.memory.get(middle["id"]), k.memory_review.detail(later["id"])


def versioned(review):
    return {
        "expected_revision": review["revision"],
        "candidate_revision": review["candidate"]["revision"],
        "existing_revision": review["existing"]["revision"],
        "current_id": review["current_replacement"]["id"],
        "current_revision": review["current_replacement"]["revision"],
    }


def test_follow_latest_preserves_the_candidate_and_both_sources_through_restart(tmp_path, clock):
    instance = tmp_path / "instance"
    with closing(Kernel(instance, clock)) as k:
        old, current, review = corrections(k, clock)
        key = review["id"]
        expected_refs = review["candidate"]["evidence_refs"]
        assert review["current_replacement"]["id"] == current["id"]
        body = versioned(review)
        app = create_app(tmp_path / "unused", TOKEN, clock=clock)
        app.state.kernel = k
        client = TestClient(app)
        url = "/api/memory-reviews/" + key + "/compare-current"
        assert client.post(url, json=body).status_code == 401
        client.headers["Authorization"] = "Bearer " + TOKEN
        k.memory.revise(
            current["id"],
            MemoryEdit(expected_revision=current["revision"], content="试印本改用两股棉线"),
        )
        assert client.post(url, json=body).status_code == 409
        refreshed = client.get("/api/memory-reviews/" + key).json()
        response = client.post(url, json=versioned(refreshed))
        assert response.status_code == 200, response.text
        ready = response.json()
        assert ready["id"] == key and ready["status"] == "pending" and not ready["stale"]
        assert ready["existing"]["content"] == "试印本改用两股棉线"
        assert ready["candidate"]["id"] == review["candidate"]["id"]
        assert (
            ready["candidate"]["evidence_refs"] == expected_refs
            and ready["candidate"]["status"] == "pending"
        )
        assert ready["comparison_history"][0]["memory_id"] == old["id"]
        assert ready["comparison_history"][0]["content"] == old["content"]
        assert k.memory.profile("test/alice", "private:alice")["items"] == []
    with closing(Kernel(instance, clock)) as k:
        ready = k.memory_review.detail(key)
        accepted = k.memory_review.resolve(key, resolution(ready, "replace"))
        assert accepted["result"]["content"] == "试印本最终选用麻线"
        assert accepted["result"]["evidence_refs"] == expected_refs
        assert k.memory.get(current["id"])["superseded_by"] == accepted["result"]["id"]
        assert [r["id"] for r in k.memory.profile("test/alice", "private:alice")["items"]] == [
            accepted["result"]["id"]
        ]
        assert k.memory.profile("test/alice", "private:other")["items"] == []


def test_following_a_changed_chain_cannot_select_an_unrelated_or_outdated_target(kernel, clock):
    k = kernel
    old, middle, review = corrections(k, clock)
    url = "/api/memory-reviews/" + review["id"] + "/compare-current"
    app = create_app(k.assets.root.parent / "unused", TOKEN, clock=clock)
    app.state.kernel = k
    client = TestClient(app, headers={"Authorization": "Bearer " + TOKEN})
    old_request = versioned(review)
    fourth = known(k, "手工釉蓝线")
    newest = compare(k, fourth, middle)
    k.memory_review.resolve(newest["id"], resolution(newest, "replace"))
    live = k.memory_review.detail(review["id"])
    assert live["current_replacement"]["id"] == fourth["id"]
    assert client.post(url, json=old_request).status_code == 409
    unrelated = known(k, "喜欢茶")
    assert (
        client.post(url, json=versioned(live) | {"current_id": unrelated["id"]}).status_code == 409
    )

    def submit():
        return client.post(url, json=versioned(live)).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: submit(), range(2)))
    assert sorted(results) == [200, 409]
    ready = k.memory_review.detail(review["id"])
    assert ready["existing"]["id"] == fourth["id"] and len(ready["comparison_history"]) == 1
    assert ready["comparison_history"][0]["memory_id"] == old["id"]
    merged = k.memory_review.resolve(
        ready["id"], resolution(ready, "merge", merged_content="试印只用麻线，正式本用釉蓝线")
    )
    assert merged["result"]["content"] == "试印只用麻线，正式本用釉蓝线"


def test_comparing_with_a_private_successor_narrows_scope_and_preserves_forgetting(kernel, clock):
    k = kernel
    old, private, review = corrections(k, clock, public=True)
    assert review["candidate"]["disclosure_scope"] != private["disclosure_scope"]
    app = create_app(k.assets.root.parent / "unused", TOKEN, clock=clock)
    app.state.kernel = k
    client = TestClient(app, headers={"Authorization": "Bearer " + TOKEN})
    ready = client.post(
        "/api/memory-reviews/" + review["id"] + "/compare-current", json=versioned(review)
    ).json()
    assert ready["existing"]["id"] == private["id"]
    adopted = k.memory_review.resolve(ready["id"], resolution(ready, "replace"))["result"]
    assert adopted["evidence_refs"] == review["candidate"]["evidence_refs"]
    assert adopted["disclosure_scope"] == private["disclosure_scope"]
    assert k.memory.profile("test/alice", "group:public")["items"] == []
    middle = k.memory.get(private["id"])
    k.memory.forget(private["id"], middle["revision"])
    assert k.memory.get(adopted["id"])["status"] == "forgotten"
    assert k.memory_review.detail(review["id"])["reason"] == ""


def test_expired_candidate_and_forgotten_original_cannot_be_reused(kernel, clock):
    k = kernel
    old, current, review = corrections(k, clock, expires=clock.now() + timedelta(minutes=1))
    request = versioned(review)
    app = create_app(k.assets.root.parent / "unused", TOKEN, clock=clock)
    app.state.kernel = k
    client = TestClient(app, headers={"Authorization": "Bearer " + TOKEN})
    url = "/api/memory-reviews/" + review["id"] + "/compare-current"
    clock.advance(seconds=90)
    assert not k.memory_review.detail(review["id"]).get("current_replacement")
    assert client.post(url, json=request).status_code == 409
    k.memory.forget(old["id"], k.memory.get(old["id"])["revision"])
    assert not k.memory_review.detail(review["id"]).get("current_replacement")
    assert client.post(url, json=request).status_code == 409
