import json

import httpx
import pytest
from test_memory import activity, event, remember

from mkbot.cli import main
from mkbot.memory.replay import ReplaySuite, load_suite, run_suite


def test_unmatched_hot_memory_is_not_selected_for_an_unrelated_question(kernel, clock):
    memory = remember(kernel, event(kernel, clock), text="喜欢天文", importance=1, tier="long")
    with kernel.db.transaction() as tx:
        tx.execute("UPDATE memories SET activation=5 WHERE id=?", (memory["id"],))
    current = activity(kernel)
    assert (
        kernel.memory.search(
            audience="private:alice", query="咖啡", select=True, activity_id=current
        )
        == []
    )
    assert kernel.memory.references(current) == []
    assert kernel.memory.search(audience="private:alice", query="天文")[0]["id"] == memory["id"]


def test_distinct_facts_from_one_message_do_not_become_independent_evidence(kernel, clock):
    source = event(kernel, clock, text="我喜欢咖啡，也喜欢安静")
    coffee = remember(kernel, source, text="喜欢咖啡", tier="long")
    quiet = remember(kernel, source, text="喜欢安静", tier="long")
    result = kernel.memory.search(audience="private:alice", query="咖啡 安静")
    assert {row["id"] for row in result} == {coffee["id"], quiet["id"]}
    assert kernel.memory.profile("qq/alice", "private:alice")["independent_sources"] == 1
    assert all(row["recall_explanation"]["matched_terms"] for row in result)


async def test_builtin_replay_passes_without_http_or_production_data(monkeypatch):
    async def forbidden_network(*args, **kwargs):
        raise AssertionError("离线回放不得发出 HTTP 请求")

    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden_network)
    report = await run_suite(load_suite())
    assert report["cases"] == report["passed"] == 37, [
        item for item in report["retrieval"] + report["consolidation"] if not item["passed"]
    ]
    assert report["failed"] == report["real_model_calls"] == 0
    assert all(item["forbidden_returns"] == [] for item in report["retrieval"])


async def test_annotated_replay_detects_semantically_wrong_but_structurally_valid_output():
    original = load_suite()
    data = next(case for case in original.consolidation if case.id == "C11").model_dump(mode="json")
    data["response"]["memories"][0]["content"] = "已经完成一幅水彩作品"
    suite = ReplaySuite.model_validate(
        {"name": "错误提炼示例", "as_of": original.as_of, "consolidation": [data]}
    )
    report = await run_suite(suite)
    assert report["failed"] == 1 and report["passed"] == 0
    result = report["consolidation"][0]
    assert result["status"] == "completed"
    assert result["unexpected"][0][0] == "已经完成一幅水彩作品"
    assert result["missing"][0][0] == "计划学习水彩，尚未开始"


async def test_replay_checks_expiry_and_disclosure_in_addition_to_content():
    original = load_suite()
    data = next(case for case in original.consolidation if case.id == "C05").model_dump(mode="json")
    data["response"]["memories"][0]["valid_until"] = "2026-11-08T02:00:00Z"
    suite = ReplaySuite.model_validate(
        {"name": "时效标注", "as_of": original.as_of, "consolidation": [data]}
    )
    result = (await run_suite(suite))["consolidation"][0]
    assert result["status"] == "completed" and not result["passed"]
    assert result["attribute_errors"] == ["接下来一小时在开会"]
    data["response"]["memories"][0]["valid_until"] = "2026-11-08T01:00:00Z"
    data["expected"][0]["scope"] = ["*"]
    suite = ReplaySuite.model_validate(
        {"name": "范围标注", "as_of": original.as_of, "consolidation": [data]}
    )
    assert (await run_suite(suite))["failed"] == 1


async def test_tied_retrieval_replay_is_reproducible():
    original = load_suite()
    suite = ReplaySuite(
        name="稳定排序",
        as_of=original.as_of,
        retrieval=[case for case in original.retrieval if case.id in ("R01", "R17")],
    )
    assert await run_suite(suite) == await run_suite(suite)


async def test_invalid_case_is_reported_without_hiding_later_results():
    original = load_suite()
    data = original.retrieval[0].model_dump(mode="json")
    data["memories"][1]["scope"] = ["private:bob"]
    suite = ReplaySuite.model_validate(
        {
            "name": "单项错误",
            "as_of": original.as_of,
            "retrieval": [data, original.retrieval[1].model_dump()],
        }
    )
    report = await run_suite(suite)
    assert report["failed"] == report["passed"] == 1
    assert "同一回放来源" in report["retrieval"][0]["error"]
    assert report["retrieval"][1]["passed"]


def test_cli_report_does_not_initialize_the_requested_instance(tmp_path, monkeypatch):
    original = load_suite()
    suite = ReplaySuite(name="CLI 回放", as_of=original.as_of, retrieval=[original.retrieval[1]])
    fixture = tmp_path / "suite.json"
    fixture.write_text(suite.model_dump_json(), encoding="utf-8")
    report_path = tmp_path / "reports" / "result.json"
    instance = tmp_path / "untouched-instance"

    def no_token(*args):
        raise AssertionError("回放不应初始化实例认证")

    monkeypatch.setattr("mkbot.cli.admin_token", no_token)
    main(
        [
            "--data-dir",
            str(instance),
            "memory-replay",
            "--suite",
            str(fixture),
            "--output",
            str(report_path),
        ]
    )
    assert not instance.exists()
    assert json.loads(report_path.read_text(encoding="utf-8"))["passed"] == 1


def test_cli_failed_expectation_has_nonzero_exit_and_preserves_report(tmp_path):
    original = load_suite()
    data = original.retrieval[1].model_dump(mode="json")
    data["expected"] = ["noise"]
    suite = ReplaySuite.model_validate(
        {"name": "错误预期", "as_of": original.as_of, "retrieval": [data]}
    )
    fixture, output = tmp_path / "suite.json", tmp_path / "report.json"
    fixture.write_text(suite.model_dump_json(), encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        main(["memory-replay", "--suite", str(fixture), "--output", str(output)])
    assert error.value.code == 1
    assert json.loads(output.read_text(encoding="utf-8"))["failed"] == 1
    before = fixture.read_bytes()
    with pytest.raises(SystemExit) as error:
        main(["memory-replay", "--suite", str(fixture), "--output", str(fixture)])
    assert error.value.code == 2 and fixture.read_bytes() == before


def test_suite_rejects_ambiguous_ids_and_empty_benchmarks():
    original = load_suite()
    data = original.model_dump()
    data["retrieval"].append(data["retrieval"][0])
    with pytest.raises(ValueError, match="不能重复"):
        ReplaySuite.model_validate(data)
    with pytest.raises(ValueError, match="至少一个"):
        ReplaySuite(name="空场景", as_of=original.as_of)
