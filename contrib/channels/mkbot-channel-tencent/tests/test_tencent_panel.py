from contextlib import closing

import httpx
from test_browser_workspace import chrome as chrome
from test_remote_jobs import serve_instance
from test_scheduler import setting
from test_tencent_evidence import ADMIN, AT, SECRET, challenge, packet, platform, seed, signed
from test_tencent_media import DEFAULT_ORIGIN, SCAN, seed_media

from mkbot.runtime.kernel import Kernel


async def test_connect_an_empty_account_before_the_first_incoming_message(
    tmp_path, clock, chrome, monkeypatch
):
    from playwright.async_api import async_playwright, expect

    monkeypatch.setenv("MKBOT_TENCENT_SECRET", SECRET)
    with platform() as (url, calls):
        monkeypatch.setattr("mkbot_channel_tencent.channel.API_BASE", url)
        async with serve_instance(tmp_path, clock, 0) as (_, port), async_playwright() as play:
            origin = f"http://127.0.0.1:{port}"
            browser = await play.chromium.launch(
                channel="chrome", headless=True, chromium_sandbox=True
            )
            page = await browser.new_page(viewport={"width": 360, "height": 800}, locale="zh-CN")
            await page.goto(origin + "/#channels")
            await page.locator("#token").fill(ADMIN)
            await page.locator("#login-form button").click()
            fields = page.locator("#tencent-form")
            await expect(fields).to_be_visible()
            verify = page.get_by_role("button", name="验证凭证")
            await expect(verify).to_be_disabled()
            await fields.locator('[name="app_id"]').fill("101")
            await fields.get_by_role("button", name="保存腾讯设置").click()
            await expect(page.locator("#tencent-enabled")).to_have_text("未启用")
            await verify.click()
            await expect(page.locator("#tencent-credential")).to_contain_text("已取得令牌")
            await expect(page.locator("#tencent-callback")).to_have_text("待启用")
            await fields.locator('[name="enabled"]').check()
            await fields.get_by_role("button", name="保存腾讯设置").click()
            await expect(page.locator("#tencent-callback")).to_have_text("等待平台验证")
            async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
                assert (await challenge(client)).is_success
                assert (await signed(client, packet(clock, AT, "first-group"))).is_success
            await page.get_by_role("button", name="刷新状态与回执").click()
            await expect(page.locator("#tencent-callback")).to_contain_text("已应答验证")
            group = page.locator("#tencent-scenarios tr").nth(1)
            await expect(group).to_contain_text("1 封")
            await expect(group).to_contain_text("暂无回执")
            await expect(page.locator("#tencent-deliveries")).to_have_text("暂无投递记录。")
            assert [p for p, _ in calls] == ["/app/getAppAccessToken"]
            await page.locator("#tencent-scheduler").click()
            await expect(page.locator("#page-title")).to_have_text("运行调度")
            await browser.close()


async def test_open_listen_download_and_forget_an_original(tmp_path, clock, chrome, monkeypatch):
    from playwright.async_api import async_playwright, expect

    monkeypatch.setenv("MKBOT_TENCENT_SECRET", SECRET)
    with closing(Kernel(tmp_path, clock)) as k:
        row, _, _ = await seed_media(k, tmp_path, clock)
        setting(k, "scheduler", enabled=False)
    async with serve_instance(tmp_path, clock, 0) as (_, port), async_playwright() as play:
        browser = await play.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
        origin = f"http://127.0.0.1:{port}"
        for width, height in ((1366, 768), (1440, 900), (360, 800), (390, 844)):
            page = await browser.new_page(
                viewport={"width": width, "height": height}, locale="zh-CN"
            )
            await page.goto(origin + "/#channels")
            await page.locator("#token").fill(ADMIN)
            await page.locator("#login-form button").click()
            await page.locator("#tencent-settings summary").click()
            origins = page.locator("#tencent-form [name=media_origins]")
            await expect(origins).to_have_value(DEFAULT_ORIGIN)
            await origins.fill(DEFAULT_ORIGIN + "\nhttps://media.example.org")
            await page.get_by_role("button", name="刷新状态与回执").click()
            await expect(origins).to_have_value(DEFAULT_ORIGIN + "\nhttps://media.example.org")
            await origins.fill(DEFAULT_ORIGIN)
            await page.locator("#tencent-settings summary").click()
            await (
                page.locator("#tencent-scenarios tr")
                .nth(1)
                .get_by_role("button", name="1 封 · 查看")
                .click()
            )
            files = page.locator("#inbox-original .inbox-media")
            await expect(files.locator("li")).to_have_count(3)
            await expect(files.locator("li").first).to_contain_text("PNG")
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await files.get_by_role("button", name="查看图片 · 来信图片").click()
            await expect(files.locator("img")).to_have_js_property("naturalWidth", 12)
            await files.get_by_role("button", name="收起原件 · 来信图片").click()
            await expect(files.locator("img")).to_have_count(0)
            await files.get_by_role("button", name="回听语音 · 来信语音").click()
            audio = files.locator("audio")
            duration = await audio.evaluate("async el => { await el.play(); return el.duration; }")
            assert duration > 0
            await expect(audio).to_have_js_property("paused", False)
            blob = await audio.get_attribute("src")
            async with page.expect_download() as downloading:
                await files.get_by_role("button", name="下载 PDF · 来信 PDF").click()
            saved = tmp_path / f"original-{width}.pdf"
            await (await downloading.value).save_as(saved)
            assert saved.read_bytes() == SCAN
            if width == 390:
                response = await page.request.post(
                    origin + "/api/inbox/" + row["id"] + "/forget",
                    headers={"Authorization": "Bearer " + ADMIN},
                )
                assert response.ok
                await expect(files).to_have_count(0, timeout=12000)
            elif width == 360:
                await page.locator("#inbox-back").click()
                await expect(page.locator("#inbox-list")).to_be_visible()
                await page.locator('[data-message-id="' + row["id"] + '"]').click()
                await expect(
                    files.get_by_role("button", name="回听语音 · 来信语音")
                ).to_be_visible()
                await expect(files.locator("audio")).to_have_count(0)
            else:
                await page.locator("#inbox-channel-back").click()
                await expect(page.locator("#tencent-scenarios")).to_be_visible()
            assert not await page.evaluate(
                """u => new Promise(resolve => {
                const probe = new Audio();
                probe.onloadedmetadata = () => resolve(true);
                probe.onerror = () => resolve(false);
                probe.src = u;
                probe.load();
            })""",
                blob,
            )
            await page.close()
        await browser.close()


async def test_switch_channel_inspect_old_message_and_verify_saved_account(
    tmp_path, clock, chrome, monkeypatch
):
    from playwright.async_api import async_playwright, expect

    monkeypatch.setenv("MKBOT_TENCENT_SECRET", SECRET)
    with platform() as (url, calls):
        monkeypatch.setattr("mkbot_channel_tencent.channel.API_BASE", url)
        with closing(Kernel(tmp_path, clock)) as k:
            state = await seed(k, tmp_path, clock)
            private = state["scenarios"][0]["reply"]
        async with serve_instance(tmp_path, clock, 0) as (_, port), async_playwright() as play:
            browser = await play.chromium.launch(
                channel="chrome", headless=True, chromium_sandbox=True
            )
            for w, h in ((1366, 768), (1440, 900), (360, 800), (390, 844)):
                page = await browser.new_page(viewport={"width": w, "height": h}, locale="zh-CN")
                await page.goto(f"http://127.0.0.1:{port}/#channels")
                await page.locator("#token").fill(ADMIN)
                await page.locator("#login-form button").click()
                matrix = page.locator("#tencent-scenarios")
                await expect(matrix.locator("tr")).to_have_count(3)
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                history = page.locator("#tencent-deliveries")
                await expect(history.locator("details")).to_have_count(6)
                await page.locator("#tencent-next").click()
                old = history.locator("details")
                await expect(old).to_have_count(1)
                await old.locator("summary").click()
                await expect(old.locator("dl")).to_contain_text("reply-private-first")
                link = old.get_by_role("button", name="查看原来信")
                await link.click()
                await expect(page.locator("#inbox-channel-message")).to_have_text(
                    "原消息 private-first"
                )
                await expect(page.locator("#inbox-detail .inbox-body")).to_have_text(
                    "来信 private-first"
                )
                await expect(
                    page.locator('[data-handling-for="' + private["event_id"] + '"]')
                ).to_be_visible()
                await page.get_by_role("button", name="返回消息渠道").click()
                await expect(link).to_be_focused()
                await expect(page.locator("#tencent-page-number")).to_have_text("第 2 页")
                await page.get_by_role("button", name="失败或待核对").click()
                await expect(history.locator("details")).to_have_count(2)
                await expect(history).to_contain_text("已失败")
                await expect(history).to_contain_text("待核对")
                await expect(matrix.locator("tr").last).to_contain_text("暂无回执")
                before = len(calls)
                await page.get_by_role("button", name="刷新状态与回执").click()
                await page.get_by_role("button", name="OneBot", exact=False).first.click()
                await expect(page.locator("#channel-settings")).to_be_visible()
                await expect(matrix).not_to_be_visible()
                await page.locator('[data-adapter="tencent"]').click()
                await expect(history.locator("details")).to_have_count(2)
                await page.locator("#tencent-settings summary").click()
                appid = page.locator("#tencent-form [name=app_id]")
                await appid.fill("202")
                await expect(page.get_by_role("button", name="验证凭证")).to_be_disabled()
                await page.get_by_role("button", name="刷新状态与回执").click()
                await expect(appid).to_have_value("202")
                assert len(calls) == before
                await appid.fill("101")
                await page.get_by_role("button", name="验证凭证").click()
                await expect(page.locator("#notice")).to_have_text("已取得腾讯访问凭证")
                assert len(calls) == before + 1 and calls[-1][0] == "/app/getAppAccessToken"
                if w == 1366:
                    await history.locator("details").first.locator("summary").click()
                    await page.get_by_role("button", name="核对投递结果").click()
                    await expect(page.locator("#recovery-editor")).to_be_visible()
                    await expect(page.locator("#recovery-summary")).to_contain_text("投递")
                if w == 390:
                    await appid.fill("202")
                    await page.get_by_role("button", name="保存腾讯设置").click()
                    await expect(page.locator("#tencent-account")).to_have_text("AppID 202")
                    await expect(matrix).not_to_contain_text("reply-private-first")
                    await expect(history).to_have_text("暂无投递记录。")
                    await expect(page.locator("#tencent-credential")).to_have_text("尚未验证")
                await page.close()
            await browser.close()
