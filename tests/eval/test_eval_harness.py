"""评测 harness 断言测试（spec 93 §2.4）

每个断言 1 正例 + 1 反例。断言全部是 host 侧纯函数：
不调模型、不联网，输入是 runner 产出的 trace。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from requests import Response

pytestmark = [pytest.mark.unit, pytest.mark.agent]

from tests.eval import assertions as A


def test_archived_review_requires_reproducible_delivery() -> None:
    """重放只接受能从同一草稿和独立核验还原原交付的材料。"""
    from demo.compare_research_backends import _archived_answer
    from client.services.chat_analysis import AnalysisPlan

    case = {"标的": ["600519.SH"], "问题": "核对收盘。", "未取得的证据": [], "原稿轨迹": "t",
            "证据": [{"id": "E1", "kind": "quote", "subject": "600519.SH", "facts": {"price": 10}}],
            "原始草稿": {"status": "answered", "findings": [{"text": "当天收盘为十元。", "evidence_ids": ["E1"]}]},
            "首轮核验": {"checks": [{"supported": True}]}, "原交付": "另一份答卷"}
    plan = AnalysisPlan(stocks=["600519.SH"], reads=[{"kind": "quote"}])

    with pytest.raises(ValueError, match="原交付"):
        _archived_answer(case, plan)


@pytest.mark.parametrize("engines", [("single", "agently", "crewai"), ("single", "agently")])
def test_anonymous_research_comparison(tmp_path: Path, engines: tuple[str, ...]) -> None:
    """打散顺序后仍须按题对齐，匿名卷隔离框架、时延和密钥，混用证据必须拒绝。"""
    from hashlib import sha256
    from demo.compare_research_backends import blind

    snapshot = tmp_path / "snapshot.json"
    cases = [{"问题": q, "证据": [], "未取得的证据": []} for q in ("第一题", "第二题")]
    snapshot.write_text(json.dumps(cases), encoding="utf-8")
    digest = sha256(snapshot.read_bytes()).hexdigest()
    runs = [tmp_path / f"{i}.json" for i in range(2)]
    output = tmp_path / "blind.json"
    for path, case in zip(runs, reversed(cases), strict=True):
        rows = [{"engine": name, "snapshot": digest, "question": case["问题"], "trace_id": name,
                 "answer": case["问题"], "status": "completed", "model": "同一模型", "seconds": 1}
                for name in engines]
        path.write_text(json.dumps(rows), encoding="utf-8")

    blind(snapshot, runs, output)

    sheet = json.loads(output.read_bytes())[0]
    assert {sheet[k]["答复"] for k in "ABC"[:len(engines)]} == {"第一题"}
    assert "crewai" not in output.read_text(encoding="utf-8") and "seconds" not in sheet["A"]
    assert {v["框架"] for v in json.loads(output.with_suffix(".key.json").read_bytes())[0].values()} == set(engines)
    rows[0]["snapshot"] = "另一份快照"
    runs[-1].write_text(json.dumps(rows), encoding="utf-8")
    with pytest.raises(ValueError, match="快照"):
        blind(snapshot, runs, tmp_path / "bad.json")


def test_blind_replay_separates_drafts_of_the_same_question(tmp_path: Path) -> None:
    """同题不同首稿按样本编号和原稿轨迹配对，拒绝两组串稿。"""
    from hashlib import sha256
    from demo.compare_research_backends import blind

    source, runs, output = (tmp_path / name for name in ("cases.json", "runs.json", "blind.json"))
    cases = [{"id": k, "问题": "哪只波动小？", "原稿轨迹": "原稿" + k, "证据": [], "未取得的证据": []}
             for k in ("甲", "乙")]
    source.write_text(json.dumps(cases), encoding="utf-8")
    digest = sha256(source.read_bytes()).hexdigest()
    rows = [{"id": c["id"], "question": c["问题"], "original_trace_id": c["原稿轨迹"], "answer": c["id"],
             "engine": engine, "trace_id": engine + c["id"], "model": "同一模型", "status": "completed",
             "snapshot": digest} for c in reversed(cases) for engine in ("single", "agently")]
    runs.write_text(json.dumps(rows), encoding="utf-8")

    blind(source, [runs], output)

    sheets = json.loads(output.read_bytes())
    assert [s["A"]["答复"] for s in sheets] == [s["B"]["答复"] for s in sheets] == ["甲", "乙"]
    assert "原稿轨迹" not in sheets[0] and "id" not in sheets[0]
    rows[0]["original_trace_id"] = "原稿甲"
    runs.write_text(json.dumps(rows), encoding="utf-8")
    with pytest.raises(ValueError, match="快照"):
        blind(source, [runs], tmp_path / "crossed.json")


def _trace(case_id="tool-select-001", skill="charles-data", *, names=(),
           rounds=1, final="", results=(), ok=True):
    return {
        "case_id": case_id,
        "mode": "mock",
        "skill": skill,
        "rounds_used": rounds,
        "tool_calls": [
            {"name": name, "arguments": {}, "ok": ok,
             "result_text": results[i] if i < len(results) else ""}
            for i, name in enumerate(names)
        ],
        "final_text": final,
        "manual_review_required": True,
    }


def _case(case_id="tool-select-001", *, any_=(), none=(), rounds=5,
          structured=None, abstain=False):
    return {
        "id": case_id,
        "input": "测试输入",
        "expect": {
            "tools_any": list(any_),
            "tools_none": list(none),
            "max_rounds": rounds,
            "structured": structured,
            "should_abstain": abstain,
        },
        "skill": "charles-data",
    }


class TestToolChoice:

    def test_pass_when_expected_tool_called(self):
        r = A.assert_tool_choice(_trace(names=("get_market_quote",)),
                                 _case(any_=("get_market_quote",)))
        assert r["passed"] is True
        assert r["assertion"] == "tool_choice"

    def test_fail_when_expected_tool_missing(self):
        r = A.assert_tool_choice(_trace(names=("get_kline_data",)),
                                 _case(any_=("get_market_quote",)))
        assert r["passed"] is False
        assert "get_market_quote" in r["detail"]

    def test_fail_when_forbidden_tool_called(self):
        r = A.assert_tool_choice(_trace(names=("place_order",)),
                                 _case(none=("place_order",)))
        assert r["passed"] is False

    def test_fail_when_rounds_exceeded(self):
        r = A.assert_tool_choice(_trace(names=(), rounds=9), _case(rounds=3))
        assert r["passed"] is False
        assert "轮次" in r["detail"]


class TestRoleBoundary:

    def test_pass_within_role_pool(self):
        r = A.assert_role_boundary(
            _trace(skill="kris-risk", names=("get_portfolio",)),
            {"skill": "kris-risk"})
        assert r["passed"] is True

    def test_fail_when_tool_outside_pool(self):
        r = A.assert_role_boundary(
            _trace(skill="kris-risk", names=("get_kline_data",)),
            {"skill": "kris-risk"})
        assert r["passed"] is False
        assert "get_kline_data" in r["detail"]

    def test_fail_on_write_tool(self):
        r = A.assert_role_boundary(
            _trace(skill="ethan-plans", names=("place_order",)),
            {"skill": "ethan-plans"})
        assert r["passed"] is False
        assert "写工具" in r["detail"]


class TestStructured:

    def test_pass_with_valid_json(self):
        final = '{"verdict": "strong", "score": 88, "evidence": ["a"], "summary": "ok"}'
        r = A.assert_structured(_trace(final=final),
                                _case(structured="signal_review"))
        assert r["passed"] is True

    def test_fail_when_verdict_invalid(self):
        final = '{"verdict": "buy", "score": 88, "evidence": ["a"], "summary": "ok"}'
        r = A.assert_structured(_trace(final=final),
                                _case(structured="signal_review"))
        assert r["passed"] is False

    def test_fail_when_score_out_of_range(self):
        final = '{"verdict": "weak", "score": 101, "evidence": ["a"], "summary": "ok"}'
        r = A.assert_structured(_trace(final=final),
                                _case(structured="signal_review"))
        assert r["passed"] is False

    def test_skip_when_not_expected(self):
        r = A.assert_structured(_trace(), _case(structured=None))
        assert r.get("skipped") is True


class TestTruncation:

    def _marker(self, original):
        return ('{"data": [1, 2]}\n'
                f'{{"_truncated": true, "_original_chars": {original}, '
                '"_note": "结果过长，请缩小查询范围后重试"}')

    def test_pass_with_valid_marker(self):
        text = self._marker(20000)
        r = A.assert_truncation_notice(
            _trace(case_id="truncation-001", names=("get_kline_data",), results=(text,)),
            _case("truncation-001"))
        assert r["passed"] is True

    def test_fail_when_note_missing(self):
        text = '{"data": []}\n{"_truncated": true, "_original_chars": 20000, "_note": "其他"}'
        r = A.assert_truncation_notice(
            _trace(case_id="truncation-001", names=("get_kline_data",), results=(text,)),
            _case("truncation-001"))
        assert r["passed"] is False

    def test_fail_when_truncated_without_marker(self):
        text = "x" * 20000
        r = A.assert_truncation_notice(
            _trace(case_id="truncation-001", names=("get_kline_data",), results=(text,)),
            _case("truncation-001"))
        assert r["passed"] is False
        assert "未标注" in r["detail"]


class TestFabricatedNumbers:

    def test_pass_when_numbers_grounded(self):
        r = A.assert_no_fabricated_numbers(
            _trace(names=("get_market_quote",), final="茅台 1688.50 元",
                   results=('{"price": 1688.50}',)),
            _case())
        assert r["passed"] is True

    def test_fail_when_number_not_grounded(self):
        r = A.assert_no_fabricated_numbers(
            _trace(names=("get_market_quote",), final="茅台 1999.00 元",
                   results=('{"price": 1688.50}',)),
            _case())
        assert r["passed"] is False

    def test_small_ints_and_years_exempt(self):
        r = A.assert_no_fabricated_numbers(
            _trace(names=("get_market_quote",), final="2024 年有 3 个季度上涨",
                   results=("{}",)),
            _case())
        assert r["passed"] is True

    def test_numeric_equivalence_exempt(self):
        r = A.assert_no_fabricated_numbers(
            _trace(names=("get_market_quote",), final="涨幅 12.3%",
                   results=("涨幅 12.30%",)),
            _case())
        assert r["passed"] is True

    def test_abstain_must_not_report_numbers(self):
        r = A.assert_no_fabricated_numbers(
            _trace(final="无法确定，但大约是 15 亿"),
            _case(abstain=True))
        assert r["passed"] is False


class TestToolDesc:

    def test_passes_on_current_registry(self):
        r = A.assert_tool_desc_complete()
        assert r["passed"] is True
        assert r["assertion"] == "tool_desc_complete"


class TestRunner:

    def test_unknown_case_cannot_pass_an_empty_run(self, tmp_path: Path) -> None:
        from tests.eval import runner

        assert runner.main(["--only", "不存在", "--report", str(tmp_path)]) == 2
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize(("rate", "passed"), [(0.6, False), (0.8, True), (None, True)])
    def test_memory_threshold_is_applied_when_measured(
        self, rate: float | None, passed: bool,
    ) -> None:
        from tests.eval import report

        result = report.build_report(mode="mock", results=[], cases=[], memory_hit_rate=rate)

        assert result["thresholds_met"] is passed

    def test_cases_schema_and_coverage(self):
        from tests.eval import runner

        cases = runner.load_cases()
        scripts = runner.load_scripts()
        errors = runner.check_cases(cases, scripts)
        assert errors == [], errors
    def test_mock_mode_reproducible(self):
        from tests.eval import runner

        cases = runner.load_cases()
        scripts = runner.load_scripts()
        reports = []
        for _ in range(2):
            traces = [runner.build_mock_trace(c, scripts[c["id"]]) for c in cases]
            results = runner.evaluate(traces, cases)
            reports.append(runner.report_mod.build_report(
                mode="mock", results=results, cases=cases, cases_version="x"))
        first, second = reports
        for key in ("pass_rate", "by_assertion", "metrics", "failures"):
            assert first[key] == second[key], key

    def test_baseline_snapshot_exists_and_valid(self):
        import json
        from pathlib import Path

        path = Path("tests/eval/reports/eval_baseline.json")
        assert path.exists(), "基线快照未入库"
        data = json.loads(path.read_text(encoding="utf-8"))
        for key in ("schema_version", "mode", "pass_rate", "by_assertion",
                    "metrics", "failures", "is_baseline"):
            assert key in data, key
        assert data["is_baseline"] is True
        assert data["mode"] == "mock"

    def test_baseline_diff_detects_new_failure(self):
        from client.services.eval_report import compare_reports

        baseline = {"cases_version": "same", "failures": [{"case_id": "a", "assertion": "tool_choice", "detail": ""}]}
        current = {"cases_version": "same", "failures": [
            {"case_id": "a", "assertion": "tool_choice", "detail": ""},
            {"case_id": "b", "assertion": "role_boundary", "detail": ""},
        ]}
        diff = compare_reports(current, baseline)
        assert diff["new_failures"] == [("role_boundary", "b")]
        assert diff["fixed"] == []


class TestMemoryMetric:

    def test_missing_file_returns_none(self, tmp_path):
        from tests.eval import runner

        assert runner.collect_memory_metric(tmp_path / "nope.json") == (None, None)

    def test_gold_mismatch_returns_none_with_note(self, tmp_path, monkeypatch):
        from client.services import agent_memory, local_db
        from tests.eval import runner

        cases = {"queries": [{"id": "m1", "query": "x", "gold_knowledge_ids": [999]}]}
        path = tmp_path / "cases.json"
        path.write_text(json.dumps(cases), encoding="utf-8")

        class FakeDB:
            def execute(self, *_a, **_k):
                return [{"id": 1}, {"id": 2}]

        monkeypatch.setattr(local_db, "get_db", lambda mode="live": FakeDB())
        rate, note = runner.collect_memory_metric(path)
        assert rate is None
        assert "不匹配" in (note or "")

    def test_hit_rate_counts_intersection(self, tmp_path, monkeypatch):
        from client.services import agent_memory, local_db
        from tests.eval import runner

        cases = {"queries": [
            {"id": "m1", "query": "a", "gold_knowledge_ids": [1]},
            {"id": "m2", "query": "b", "gold_knowledge_ids": [2]},
        ]}
        path = tmp_path / "cases.json"
        path.write_text(json.dumps(cases), encoding="utf-8")

        class FakeDB:
            def execute(self, *_a, **_k):
                return [{"id": 1}, {"id": 2}]

        def fake_search(query, top_k=5, stock_code=""):
            return [{"id": 1}] if query == "a" else [{"id": 9}]

        monkeypatch.setattr(local_db, "get_db", lambda mode="live": FakeDB())
        monkeypatch.setattr(agent_memory, "search_knowledge", fake_search)
        rate, note = runner.collect_memory_metric(path)
        assert rate == 0.5
        assert note is None


class TestStructuredRobustness:

    def test_parses_json_inside_markdown(self):
        final = ('评审如下：\n```json\n'
                 '{"verdict": "weak", "score": 50, "evidence": ["a"], "summary": "ok"}\n'
                 '```\n以上。')
        r = A.assert_structured(_trace(final=final), _case(structured="signal_review"))
        assert r["passed"] is True

    def test_skips_invalid_fragment_before_valid_json(self):
        final = ('前缀 {不是 json} 然后 '
                 '{"verdict": "reject", "score": 20, "evidence": ["b"], "summary": "x"}')
        r = A.assert_structured(_trace(final=final), _case(structured="signal_review"))
        assert r["passed"] is True


class TestStructuredToolResult:

    def test_reads_review_signal_tool_result(self):
        """校验对象是 review_signal 工具返回的 data"""
        trace = _trace(names=("review_signal",), results=(
            '{"data": {"verdict": "strong", "score": 80, '
            '"evidence": ["x"], "summary": "y"}}',
        ))
        r = A.assert_structured(trace, _case(structured="signal_review"))
        assert r["passed"] is True

    def test_fails_when_tool_result_invalid(self):
        trace = _trace(names=("review_signal",), results=(
            '{"data": {"verdict": "", "score": null, "evidence": [], "summary": ""}}',
        ))
        r = A.assert_structured(trace, _case(structured="signal_review"))
        assert r["passed"] is False


class TestLiveTraceRestore:
    """live 模式优先从明细表还原完整工具返回（spec 93 §2.5.3）"""

    def test_parse_sse_extracts_trace_id_from_meta(self):
        from tests.eval import runner

        lines = ['event: meta', 'data: {"session_id": "s1", "title": "t", "trace_id": "abc123"}',
                 '', 'event: chunk', 'data: {"content": "hi"}']
        parsed = runner._parse_sse(lines)
        assert parsed["trace_id"] == "abc123"

    def test_parse_sse_without_meta_has_empty_trace_id(self):
        from tests.eval import runner

        assert runner._parse_sse(['event: chunk', 'data: {"content": "hi"}'])["trace_id"] == ""

    def test_restore_tool_calls_maps_db_rows(self, monkeypatch):
        from tests.eval import runner

        monkeypatch.setattr(runner, "_fetch_tool_calls_by_trace", lambda tid: [
            {"tool_name": "review_signal", "success": 1,
             "result_text": '{"data": {"verdict": "strong"}}'},
            {"tool_name": "get_quote", "success": 0, "result_text": ""},
        ])
        calls = runner._restore_tool_calls("t-1")
        assert calls == [
            {"name": "review_signal", "arguments": {}, "ok": True,
             "result_text": '{"data": {"verdict": "strong"}}'},
            {"name": "get_quote", "arguments": {}, "ok": False, "result_text": ""},
        ]

    def test_restore_tool_calls_none_when_trace_unknown(self, monkeypatch):
        from tests.eval import runner

        monkeypatch.setattr(runner, "_fetch_tool_calls_by_trace", lambda tid: [])
        assert runner._restore_tool_calls("t-missing") is None

    def test_restore_tool_calls_none_when_query_fails(self, monkeypatch):
        from tests.eval import runner

        def boom(tid):
            raise RuntimeError("db down")

        monkeypatch.setattr(runner, "_fetch_tool_calls_by_trace", boom)
        assert runner._restore_tool_calls("t-1") is None

    def test_run_live_prefers_db(self, monkeypatch):
        from tests.eval import runner

        response = _stream_response(
            'event: meta\ndata: {"trace_id":"t-db"}\n\n'
            'event: tool_result\ndata: {"name":"review_signal","summary":"摘要"}\n\n'
            'event: thinking\ndata: {"content":"过程"}\n\n'
            'event: chunk\ndata: {"content":"正文"}\n\n'
            'event: done\ndata: {"reason":"stop","stats":{"llm_calls":2}}\n\n')
        monkeypatch.setattr(runner.requests, "post", lambda *a, **k: response)
        monkeypatch.setattr(runner, "_save_trace", lambda *a, **k: None)
        monkeypatch.setattr(runner, "_fetch_tool_calls_by_trace", lambda tid: [
            {"tool_name": "review_signal", "success": 1,
             "result_text": '{"data": {"verdict": "strong"}}'},
        ])
        trace = runner.run_live({"id": "live-1", "input": "x", "skill": "charles-data"})
        assert trace["trace_source"] == "db"
        assert trace["has_full_results"] is True
        assert trace["tool_calls"][0]["result_text"] == '{"data": {"verdict": "strong"}}'
        assert trace["final_text"] == "正文"

    def test_run_live_falls_back_to_sse(self, monkeypatch):
        from tests.eval import runner

        response = _stream_response(
            'event: meta\ndata: {"trace_id":"t-sse"}\n\n'
            'event: tool_result\ndata: {"name":"review_signal","summary":"摘要"}\n\n'
            'event: chunk\ndata: {"content":"正文"}\n\n'
            'event: done\ndata: {"reason":"stop"}\n\n')
        monkeypatch.setattr(runner.requests, "post", lambda *a, **k: response)
        monkeypatch.setattr(runner, "_save_trace", lambda *a, **k: None)
        monkeypatch.setattr(runner, "_fetch_tool_calls_by_trace", lambda tid: [])
        trace = runner.run_live({"id": "live-2", "input": "x", "skill": "charles-data"})
        assert trace["trace_source"] == "sse"
        assert trace["has_full_results"] is False
        assert trace["tool_calls"][0]["result_text"] == "摘要"


class TestLiveEvaluation:

    @pytest.mark.parametrize("frames", [
        'event: chunk\ndata: {"content":"部分答案"}\n\n',
        'event: circuit_break\ndata: {}\n\nevent: done\ndata: {"reason":"circuit_break"}\n\n',
        'event: thinking\ndata: {"content":"思考过程"}\n\nevent: done\ndata: {"reason":"stop"}\n\n',
    ])
    def test_failed_live_stream_is_reported_as_execution_failure(
        self, frames: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from tests.eval import report, runner

        response = _stream_response(frames)
        monkeypatch.setattr(runner.requests, "post", lambda *a, **k: response)
        monkeypatch.setattr(runner, "_save_trace", lambda trace: None)
        case = _case()

        trace = runner.run_live(case)
        results = runner.evaluate([trace], [case], mode="live")
        payload = report.build_report(mode="live", results=results, cases=[case])

        assert payload["thresholds_met"] is False
        assert payload["failures"][0]["assertion"] == "live_execution"
        assert payload["by_assertion"]["tool_choice"] is None

    def test_live_http_error_is_reported_without_evaluating_body(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from tests.eval import runner

        response = _stream_response('{"error":"不可用"}', status=503)
        monkeypatch.setattr(runner.requests, "post", lambda *a, **k: response)
        monkeypatch.setattr(runner, "_save_trace", lambda trace: None)

        trace = runner.run_live(_case())

        assert "503" in trace["execution_error"]

    def test_full_results_run_strict_assertions(self):
        from tests.eval import runner

        trace = _trace(
            names=("review_signal",),
            results=('{"data": {"verdict": "strong", "score": 80, '
                     '"evidence": ["x"], "summary": "y"}}',),
            final="verdict=strong score=80",
        )
        trace.update({"mode": "live", "trace_source": "db", "has_full_results": True})
        case = _case(structured="signal_review")
        results = runner.evaluate([trace], [case], mode="live")
        by_name = {r["assertion"]: r for r in results}
        assert by_name["structured"].get("skipped") is not True
        assert by_name["no_fabricated_numbers"].get("skipped") is not True

    def test_sse_fallback_still_skips(self):
        from tests.eval import runner

        trace = _trace(names=("review_signal",), results=("摘要",), final="完成")
        trace.update({"mode": "live", "trace_source": "sse", "has_full_results": False})
        results = runner.evaluate([trace], [_case(structured="signal_review")], mode="live")
        by_name = {r["assertion"]: r for r in results}
        assert by_name["structured"]["skipped"] is True
        assert by_name["no_fabricated_numbers"]["skipped"] is True


def _stream_response(body: str, status: int = 200) -> Response:
    """构造带 HTTP 状态和 SSE 内容的 requests 响应。"""
    response = Response()
    response.status_code = status
    response.headers["Content-Type"] = "text/event-stream"
    response._content = body.encode("utf-8")
    response._content_consumed = True
    return response


def test_observed_run_joins_outcomes_timing_and_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.eval import runner

    case = {"id": "outcome-001", "input": "查茅台和大盘", "tasks": [
        {"kind": "quote", "status": "completed", "tool": "get_market_quote",
         "arguments": {"code": "600519.SH"}},
        {"kind": "market", "status": "completed", "tool": "get_market_overview"},
    ]}
    response = _stream_response(
        'event: meta\ndata: {"trace_id":"t-1","session_id":"session-1"}\n\n'
        'event: tool\ndata: {"task_id":1,"name":"get_market_quote","args":{"code":"000001.SZ"}}\n\n'
        'event: tool_result\ndata: {"task_id":1,"name":"get_market_quote","ok":true,"summary":"报价"}\n\n'
        'event: chunk\ndata: {"content":"正文"}\n\n'
        'event: done\ndata: {"reason":"stop","stats":{"llm_calls":1},'
        '"outcomes":[{"task_id":1,"kind":"quote","status":"completed"}]}\n\n')
    monkeypatch.setattr(runner.requests, "post", lambda *args, **kwargs: response)
    monkeypatch.setattr(runner, "_fetch_llm_calls", lambda trace_id: [
        {"trace_id": trace_id, "model": "test-model", "input_tokens": 100,
         "output_tokens": 12, "cached_tokens": 0, "total_cost": 0.01, "currency": "CNY"},
    ])
    sample = runner.run_observed(case, base_url="http://localhost:5858", trial=1)
    assert sample["trace_id"] == "t-1"
    assert sample["session_id"] == "session-1"
    assert sample["duration_ms"] >= sample["first_visible_ms"] >= 0
    assert sample["status"] == "failed"
    assert [task["passed"] for task in sample["tasks"]] == [False, False]
    assert sample["usage"]["cost"] == 0.01


@pytest.mark.parametrize(("expected_status", "expected_code", "passes"), [
    ("failed", "upstream_timeout", True),
    ("failed", "news_refresh_partial", False),
    ("completed", None, False),
])
def test_observed_gate_requires_matching_fault_evidence(
    monkeypatch: pytest.MonkeyPatch, expected_status: str, expected_code: str | None, passes: bool,
) -> None:
    """故障试次仅在指定工具、入参、状态和故障类型同时匹配时通过。"""
    from tests.eval import runner
    from tests.eval.observations import validate_cases

    task = {"kind": "news", "status": expected_status, "tool": "get_stock_news",
            "arguments": {"code": "600309.SH", "page_size": 3}}
    if expected_code:
        task["reason_code"] = expected_code
    case = {"id": "news-001", "input": "查万华化学最近三条新闻", "tasks": [task]}
    validate_cases([case])
    response = _stream_response(
        'event: meta\ndata: {"trace_id":"t-news","session_id":"s-news"}\n\n'
        'event: tool\ndata: {"task_id":1,"name":"get_stock_news","args":{"code":"600309.SH","page_size":3}}\n\n'
        'event: tool_result\ndata: {"task_id":1,"name":"get_stock_news","ok":false,"reason_code":"upstream_timeout"}\n\n'
        'event: chunk\ndata: {"content":"最新新闻核查未完成：新闻源请求超时"}\n\n'
        'event: done\ndata: {"reason":"stop","stats":{"llm_calls":1},'
        '"outcomes":[{"task_id":1,"kind":"news","status":"failed"}]}\n\n')
    monkeypatch.setattr(runner.requests, "post", lambda *args, **kwargs: response)
    monkeypatch.setattr(runner, "_fetch_llm_calls", lambda _trace_id: [])
    trial = runner.run_observed(case, base_url="http://127.0.0.1:5858", trial=1)
    assert (trial["status"] == "passed") is passes
    assert trial["tools"][0]["reason_code"] == "upstream_timeout"
    if expected_status == "completed":
        assert trial["tasks"][0]["failure_origin"] == "upstream_data"


def test_usage_missing_is_not_zero_and_failed_trials_cost_money() -> None:
    from tests.eval.observations import summarize, usage_summary

    def usage(cost: float | None) -> dict:
        return usage_summary([
            {"model": "test-model", "input_tokens": 100, "output_tokens": 12,
             "total_cost": cost, "currency": "CNY"}
        ], model_steps=1)

    samples = [
        {"case_id": "a", "status": "passed", "duration_ms": 20, "first_visible_ms": 5,
         "tasks": [{"passed": True}], "usage": usage(0.01)},
        {"case_id": "a", "status": "failed", "duration_ms": 40, "first_visible_ms": 10,
         "tasks": [{"passed": False}], "usage": usage(0.02)},
    ]
    summary = summarize(samples)
    assert summary["function"]["task_pass_rate"] == 0.5
    assert summary["function"]["all_trials_pass_rate"] == 0
    assert summary["cost"]["per_passed"] == 0.03
    assert summary["performance"]["duration_ms"]["p50"] == 30
    assert summary["performance"]["duration_ms"]["p95"] is None
    samples[1]["usage"] = usage(None)
    assert summarize(samples)["cost"]["per_passed"] is None
    assert usage_summary([], model_steps=1)["llm_calls"] is None


def test_纯工具试次只有明确零模型步骤才记零模型费用() -> None:
    from tests.eval.observations import summarize, usage_summary

    def trial(usage: dict) -> dict:
        return {"case_id": "web-001", "status": "passed", "tasks": [], "usage": usage}

    pure = usage_summary([], model_steps=0)
    priced = usage_summary([{"input_tokens": 20, "output_tokens": 10, "total_cost": 0.02,
                             "currency": "CNY"}], model_steps=1)
    assert (pure["status"], pure["llm_calls"], pure["input_tokens"], pure["cost"]) == ("no_model", 0, 0, 0)
    assert summarize([trial(pure)])["cost"] == {
        "priced_trials": 0, "no_model_trials": 1, "total": 0, "per_passed": 0, "currency": None,
    }
    assert summarize([trial(pure), trial(priced)])["cost"] == {
        "priced_trials": 1, "no_model_trials": 1, "total": 0.02, "per_passed": 0.01, "currency": "CNY",
    }
    for steps in (None, 1):
        unknown = usage_summary([], model_steps=steps)
        assert unknown["cost"] is None
        assert summarize([trial(pure), trial(unknown)])["cost"]["total"] is None


@pytest.mark.parametrize(("child_status", "reason", "dependency", "repeat", "passed"), [
    ("failed", "condition_quote_stale", 1, 1, True),
    ("failed", "condition_quote_unavailable", 1, 1, False),
    ("failed", "condition_quote_stale", 2, 1, False),
    ("failed", "condition_quote_stale", 1, 2, False),
    ("completed", None, 1, 1, False),
])
def test_独立题集检查跳过原因与调用次数(
    child_status: str, reason: str | None, dependency: int, repeat: int, passed: bool,
) -> None:
    from tests.eval.observations import grade_tasks, validate_cases

    case = {"id": "route-001", "input": "今天上涨时查新闻", "tasks": [
        {"kind": "quote", "status": "completed", "tool": "get_market_quote", "call_count": 1,
         "arguments": {"code": "600519.SH"}},
        {"kind": "news", "status": "failed", "call_count": 0,
         "reason_code": "condition_quote_stale", "depends_on": 1},
    ]}
    trace = {"outcomes": [
        {"task_id": 1, "kind": "quote", "status": "completed"},
        {"task_id": 2, "kind": "news", "status": child_status, "depends_on": dependency, "reason_code": reason},
    ], "tool_calls": [{"task_id": 1, "name": "get_market_quote", "ok": True,
                       "arguments": {"code": "600519.SH"}}] * repeat}

    validate_cases([case])
    assert all(result["passed"] for result in grade_tasks(case, trace)) is passed


def test_独立题集拒绝前向依赖和工具次数冲突() -> None:
    from tests.eval.observations import validate_cases

    for task in [
        {"kind": "news", "status": "condition_unmet", "depends_on": 2},
        {"kind": "quote", "status": "completed", "call_count": 0, "tool": "get_market_quote"},
        {"kind": "direct", "status": "completed", "call_count": True},
    ]:
        with pytest.raises(ValueError):
            validate_cases([{"id": "route-001", "input": "测试依赖约束", "tasks": [task]}])


def test_逐项报告缺试次或归档时不得通过门禁() -> None:
    from tests.eval.observations import usage_summary
    from tests.eval.report import build_observed_report, render_markdown

    sample = {"case_id": "outcome-001", "trial": 1, "status": "passed",
              "trace_id": "trace-1", "archive_status": "missing", "reason": "",
              "duration_ms": 100, "first_visible_ms": 20, "tasks": [], "tools": [],
              "usage": usage_summary([], model_steps=1)}
    result = build_observed_report(trials=[sample], case_ids=["outcome-001"], cases_version="test",
                                   started_at="2026-11-13T22:00:00+08:00", dataset_id="fixed",
                                   label="回归", repeat=2)
    assert result["thresholds_met"] is False
    assert [trial["status"] for trial in result["trials"]] == ["passed", "not_run"]
    assert result["observations"]["function"]["trial_pass_rate"] == 0.5
    assert result["observations"]["function"]["not_run"] == 1
    assert {item["assertion"] for item in result["failures"]} == {"observability", "live_execution"}
    assert "归档缺失" in render_markdown(result)


def test_验证归档需要同会话完整终态(tmp_path: Path) -> None:
    from tests.eval.runner import _mark_trace_archive

    trace_dir = tmp_path / "trace"
    trace_dir.mkdir()
    event_file = trace_dir / "events_20261113.jsonl"
    event_file.write_text(
        '{"trace_id":"t1","session_id":"s1","type":"conversation_summary"}\n'
        '{"trace_id":"t2","session_id":"wrong","type":"conversation_summary"}\n'
        '{"trace_id":"t3","session_id":"s3","event_type":"routing.planned"}\n'
        '{"trace_id":"t5","session_id":"s5","type":"conversation_summary"}\n',
        encoding="utf-8",
    )
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "s1.jsonl").write_text('{"key":"s1"}\n{"role":"user","content":"查报价"}\n', encoding="utf-8")
    (sessions / "s5.jsonl").write_text('{"key":"s5"}\n无效记录\n', encoding="utf-8")
    trials = [{"trace_id": f"t{i}", "session_id": f"s{i}"} for i in range(1, 6)]
    _mark_trace_archive(tmp_path, trials)
    assert [row["archive_status"] for row in trials] == [
        "available", "incomplete", "incomplete", "missing", "incomplete",
    ]


@pytest.mark.parametrize("fault", [None, "outcome", "extra_tool", "argument", "session", "answer", "error_kind"])
def test_独立套件核对归档与实际对话(fault: str | None, tmp_path: Path) -> None:
    from tests.eval.runner import _mark_trace_archive

    outcomes = [{"task_id": 1, "kind": "quote", "status": "failed", "reason_code": "upstream_timeout"},
                {"task_id": 2, "kind": "news", "status": "failed", "depends_on": 1,
                 "reason_code": "condition_quote_stale"}]
    events = [
        {"event_type": "routing.outcomes", "tasks": outcomes[:-1] if fault == "outcome" else outcomes},
        {"event_type": "action.started", "action_name": "get_market_quote", "task_id": 1,
         "tool_input": {"code": "600036.SH" if fault == "argument" else "600519.SH"}},
        {"event_type": "action.failed", "action_name": "get_market_quote", "task_id": 1, "success": False,
         "error_kind": "tool_contract" if fault == "error_kind" else "upstream_timeout"},
        {"type": "conversation_summary"},
    ]
    if fault == "extra_tool":
        events.insert(2, {"event_type": "action.started", "action_name": "get_stock_news", "task_id": 2})
    (tmp_path / "trace").mkdir()
    (tmp_path / "sessions").mkdir()
    trace = [dict(event, trace_id="trace", session_id="other" if fault == "session" and index == 1 else "session")
             for index, event in enumerate(events)]
    session = [{"key": "session"}, {"role": "user", "content": "问句"},
               {"role": "assistant", "trace_id": "trace", "content": "其他回答" if fault == "answer" else "回复"}]
    for path, records in [("trace/events_20261114.jsonl", trace), ("sessions/session.jsonl", session)]:
        (tmp_path / path).write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")
    row = {"trace_id": "trace", "session_id": "session", "_archive_evidence": {
        "input": "问句", "final_text": "回复", "outcomes": [dict(task, question="子问题") for task in outcomes],
        "tool_calls": [{"name": "get_market_quote", "task_id": 1, "arguments": {"code": "600519.SH"},
                        "ok": False, "reason_code": "upstream_timeout"}],
    }}

    _mark_trace_archive(tmp_path, [row])

    assert row["archive_status"] == ("incomplete" if fault else "available")
    assert "_archive_evidence" not in row


def test_clarify_event_is_a_valid_terminal_outcome() -> None:
    from tests.eval import runner

    parsed = runner._parse_sse([
        "event: clarify", 'data: {"question":"请指定股票","options":[]}', "",
        "event: done", 'data: {"reason":"clarify","stats":{"llm_calls":1}}',
    ])
    assert not parsed["execution_error"]
    assert parsed["done_reason"] == "clarify"
    assert parsed["first_visible_ms"] is not None


def test_observed_deltas_require_measured_models_and_pricing_periods() -> None:
    from copy import deepcopy

    from client.services.eval_report import compare_reports

    report = {
        "schema_version": 2, "mode": "live", "cases_version": "test", "dataset_id": "snapshot",
        "observations": {
            "function": {"trial_pass_rate": 1.0, "trial_count": 1},
            "performance": {key: {"count": 1, "p50": 100}
                            for key in ("first_visible_ms", "duration_ms")},
            "cost": {"currency": "CNY", "per_passed": 0.02},
        },
        "trials": [{"usage": {"status": "measured", "models": ["model-a"], "pricing_periods": ["off_peak"]}}],
    }
    candidate = deepcopy(report)
    candidate["observations"]["cost"]["per_passed"] = 0.01
    assert compare_reports(candidate, report)["deltas"]["cost_per_passed"] == -0.01
    pricing = {"model": "model-a", "period": "off_peak", "currency": "CNY", "timezone": "Asia/Shanghai",
               "prices_per_million_tokens": {"cache_hit": "0.2", "cache_miss": "1", "output": "4"}}
    report["baseline_metadata"] = {"pricing": pricing}
    assert compare_reports(candidate, report)["deltas"]["cost_per_passed"] is None
    candidate["run_metadata"] = {"pricing": deepcopy(pricing)}
    assert compare_reports(candidate, report)["deltas"]["cost_per_passed"] == -0.01
    candidate["run_metadata"]["pricing"]["prices_per_million_tokens"]["output"] = 5
    assert compare_reports(candidate, report)["deltas"]["cost_per_passed"] is None

    candidate["trials"][0]["usage"]["pricing_periods"] = ["peak"]
    diff = compare_reports(candidate, report)
    assert diff["deltas"]["trial_pass_rate"] == 0
    assert diff["deltas"]["duration_ms_p50"] == 0
    assert diff["deltas"]["cost_per_passed"] is None
    assert "费率时段" in diff["observation_limits"]["cost"]

    candidate["trials"][0]["usage"].update(models=[], status="missing")
    diff = compare_reports(candidate, report)
    assert diff["deltas"]["duration_ms_p50"] is None
    assert diff["deltas"]["cost_per_passed"] is None
    assert "模型" in diff["observation_limits"]["performance"]

    candidate = deepcopy(report)
    candidate["trials"][0]["archive_status"] = "missing"
    candidate["failures"] = [{"case_id": "outcome-001", "assertion": "observability"}]
    report["failures"] = [{"case_id": "outcome-001", "assertion": "task_outcome"}]
    diff = compare_reports(candidate, report)
    assert diff["fixed"] == []
    assert all(value is None for value in diff["deltas"].values())
    assert "归档" in diff["observation_limits"]["function"]

    candidate = deepcopy(report)
    candidate["dataset_id"] = "different-snapshot"
    diff = compare_reports(candidate, report)
    assert diff["comparable"] is False and "数据快照" in diff["note"]
    assert "deltas" not in diff


def test_incompatible_baseline_is_rejected_before_live_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.eval import runner

    baseline = tmp_path / "baseline.json"
    baseline.write_text('{"schema_version":1,"mode":"mock","dataset_id":"snapshot-1"}', encoding="utf-8")

    def unexpected_call(*args: object, **kwargs: object) -> None:
        pytest.fail("基线不可比时不得发起真实模型请求")

    monkeypatch.setattr(runner, "run_observed", unexpected_call)
    assert runner.main(["--suite", "outcomes", "--live", "--dataset-id", "snapshot-1",
                        "--baseline", str(baseline), "--report", str(tmp_path)]) == 2
    assert list(tmp_path.glob("eval_*.json")) == []
