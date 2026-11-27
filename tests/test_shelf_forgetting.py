from test_api import client as client
from test_idle_opportunities import shelf

from mkbot.memory.contracts import MemoryProposal


def test_shelf_forgetting_checks_the_selected_original_and_updated_memory_impact(client):
    k = client.app.state.kernel
    first = shelf(k, "同名回函.txt", "旧编号 784，第一份回函")
    other = shelf(k, "同名回函.txt", "新编号 593，第二份回函")
    url = "/api/reading/materials/" + first["id"]
    preview = client.get(url + "/forget-preview").json()
    assert preview["excerpt"] == "旧编号 784，第一份回函" and preview["memory_count"] == 0
    old = k.memory.propose(
        MemoryProposal(
            kind="fact", subjects=["纸样"], content="编号 784", source_refs=[first["source_ref"]]
        ),
        operator=True,
    )
    assert (
        client.post(url + "/forget", json={"expected_impact": preview["impact"]}).status_code == 409
    )
    assert old["status"] != "forgotten"
    preview = client.get(url + "/forget-preview").json()
    assert preview["memory_count"] == 1
    for expected in (False, True):
        reply = client.post(url + "/forget", json={"expected_impact": preview["impact"]})
        assert reply.status_code == 200 and reply.json()["already_forgotten"] is expected
    assert k.memory.get(old["id"])["status"] == "forgotten"
    assert client.get(url + "/forget-preview").json() == {"id": first["id"], "forgotten": True}
    assert [item["id"] for item in k.reading.personal(0)["items"]] == [other["id"]]
    assert (
        len(k.db.rows("SELECT seq FROM audit WHERE event_type='reading.material_forgotten'")) == 1
    )
    private = k.assets.store(k.chat.create()["id"], "同名回函.txt", b"chat-only")
    for suffix, method in [("forget-preview", client.get), ("forget", client.post)]:
        args = {} if suffix == "forget-preview" else {"json": {}}
        assert method(f"/api/reading/materials/{private['id']}/{suffix}", **args).status_code == 404
