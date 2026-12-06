"""验证 MaiBot 风格口语分段器与多气泡投递链路。"""

from __future__ import annotations

from test_model_gateway import ScriptedProvider
from test_scheduler import choice, enable, receive, setting

from mkbot.channels.splitter import split_reply


def test_split_reply_handles_newlines_sentences_and_protects_structured_content():
    assert split_reply("在呢") == ["在呢"]
    assert split_reply("哇这么快！\n谢啦，我待会儿去逛逛B站") == [
        "哇这么快！",
        "谢啦，我待会儿去逛逛B站",
    ]

    long_para = (
        "哇这么快就登好啦！谢啦谢啦，我待会儿就去B站刷两眼评论区。"
        "顺便看看今天热搜有没有什么好玩的。"
    )
    parts = split_reply(long_para, max_bubbles=3, min_chars=24)
    assert 2 <= len(parts) <= 3
    assert "".join(parts).replace(" ", "") == long_para.replace(" ", "")

    # 4 lines capped to 3 bubbles without dropping any text.
    capped = split_reply("第一句\n第二句\n第三句\n第四句", max_bubbles=3)
    assert len(capped) == 3
    assert "第一句" in "\n".join(capped) and "第四句" in "\n".join(capped)

    # Code blocks, lists, and URLs must NEVER be split.
    code = "给你参考：\n```python\nprint(1)\nprint(2)\n```"
    assert split_reply(code) == [code]
    bullets = "今日清单：\n- 热干面\n- 蛋酒\n- 三鲜豆皮"
    assert split_reply(bullets) == [bullets]
    link = "这个视频不错 https://www.bilibili.com/video/BV1xx411c7mD 你有空可以看看！"
    assert split_reply(link) == [link]


async def test_chat_reply_split_enqueues_multiple_deliveries_in_order(kernel):
    enable(
        kernel,
        ScriptedProvider(choice("reply", text="在呢\n刚刷完一圈回来\n你今天忙完没")),
        debounce_seconds=0,
        conversation_cooldown_seconds=0,
    )
    setting(
        kernel,
        "scheduler",
        reply_split_enabled=True,
        reply_split_max_bubbles=3,
    )
    receive(kernel, "嗨嗨嗨")
    turn = await kernel.scheduler.step()
    assert turn["result"]["status"] == "completed"
    deliveries = kernel.outbox.list()
    assert len(deliveries) == 3
    assert [d["payload"]["text"] for d in deliveries] == ["在呢", "刚刷完一圈回来", "你今天忙完没"]
    assert len({d["activity_id"] for d in deliveries}) == 1
