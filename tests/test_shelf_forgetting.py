from contextlib import closing

from test_api import client as client
from test_browser_workspace import chrome as chrome
from test_idle_opportunities import shelf
from test_remote_jobs import serve_instance

from mkbot.memory.contracts import MemoryProposal
from mkbot.runtime.kernel import Kernel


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


async def test_workbench_forgets_only_the_confirmed_same_named_file_and_keeps_its_place(
    tmp_path, clock, chrome
):
    from playwright.async_api import async_playwright, expect

    with closing(Kernel(tmp_path, clock)) as k:
        first = shelf(k, "同名回函.txt", "甲室签收 R-371")
        other = shelf(k, "同名回函.txt", "乙室签收 C-214")
        for index in range(9):
            shelf(k, f"日记{index}.txt", str(index))
    async with serve_instance(tmp_path, clock, 0) as (_, port), async_playwright() as play:
        browser = await play.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        try:
            page = await browser.new_page(locale="zh-CN")
            await page.goto(f"http://127.0.0.1:{port}/#curiosity")
            await page.locator("#token").fill("isolated-test-admin-token")
            await page.locator("#login-form button").click()
            library = page.locator(".curiosity-library")
            await library.locator("summary").click()
            await library.locator("[data-material-next]").click()
            button = library.locator(f'[data-forget-material="{first["id"]}"]')
            dialog = page.get_by_role("dialog", name="忘记书架原件")
            for width in (1280, 390):
                await page.set_viewport_size({"width": width, "height": 800})
                await button.click()
                await expect(dialog).to_contain_text("甲室签收 R-371")
                await expect(dialog).not_to_contain_text("乙室签收")
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                if width == 1280:
                    await dialog.get_by_role("button", name="取消").click()
                    await expect(button).to_be_focused()
                else:
                    await dialog.get_by_role("button", name="确认遗忘").click()
            await expect(dialog).not_to_be_visible()
            await expect(library.locator("summary")).to_be_focused()
            await expect(library.locator(f'[data-forget-material="{other["id"]}"]')).to_be_visible()
            await expect(library.locator("[data-material-next]")).to_be_hidden()
            assert await button.count() == 0
        finally:
            await browser.close()
