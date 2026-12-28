"""118 号配对评测的题目覆盖、匿名票数和关键错误门槛。"""
import json
from pathlib import Path
from typing import Any

import pytest

from demo.eval_autonomous_evidence import CASES, save, score


@pytest.mark.parametrize("version", [2, 3, 4, 5, 6])
def test_new_holdout_preserves_regressions_and_replaces_open_questions(version: int) -> None:
    """启封后的开放题留作诊断，新题及带时点的回归题用各自稳定编号。"""
    original = json.loads(CASES.read_text(encoding="utf-8"))
    current = json.loads(CASES.with_name(f"autonomous_evidence_118_v{version}.json").read_text(encoding="utf-8"))
    for key in ("clock", "repeats", "holdout_wins"):
        assert current[key] == original[key]
    assert ([q for q in current["cases"] if q["group"] == "regression"]
            == [q for q in original["cases"] if q["group"] == "regression"])
    questions = {q["question"] for q in current["cases"] if q["group"] == "holdout"}
    assert len(questions) == 24
    assert questions.isdisjoint(q["question"] for q in original["cases"])
    for number in range(2, version):
        previous = json.loads(CASES.with_name(f"autonomous_evidence_118_v{number}.json").read_text(encoding="utf-8"))
        assert questions.isdisjoint(q["question"] for q in previous["cases"])
    assert len({q["id"] for q in current["cases"]}) == len(current["cases"]) == 48


@pytest.mark.parametrize(("wins", "fault", "pending", "expected"), [
    (13, False, False, "通过"), (12, False, False, "未通过"),
    (13, True, False, "未通过"), (13, False, True, "待人工评审"),
])
def test_release_gate_requires_real_ballots_and_zero_critical_errors(
    tmp_path: Path, wins: int, fault: bool, pending: bool, expected: str,
) -> None:
    """每题三次须胜两次；已知关键错误及空白评审分别阻止发布。"""
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    reviews: list[dict[str, Any]] = []
    keys = []
    for case in cases["cases"]:
        for trial in range(1, cases["repeats"] + 1):
            trial_id = f"{case['id']}-{trial}"
            chosen = "A" if case["group"] == "holdout" and int(case["id"][1:]) <= wins and trial <= 2 else "平"
            reviews.append({"id": trial_id, "scores": dict.fromkeys(("回答原问", "证据支撑", "遵守范围", "首屏可读"), chosen),
                            "hard_errors": {"A": [], "B": []}, "reason": "测试计票规则", "preference": chosen})
            keys.append({"id": trial_id, "A": "new", "B": "old"})
    if fault:
        reviews[0]["hard_errors"]["A"] = ["数字与所引用的证据不符"]
    if pending:
        reviews[0]["preference"] = ""
    save(tmp_path / "blind-review.json", reviews)
    save(tmp_path / "blind-key.json", keys)

    result = score(tmp_path, "new")

    assert result["status"] == expected
    assert result["counts"]["新版"] == wins
    if expected == "通过":
        reviews[0]["A"] = "另一批候选给出的不同答复"
        ballot = tmp_path / "exported.json"
        save(ballot, reviews)
        with pytest.raises(ValueError, match="本批匿名"):
            score(tmp_path, "new", ballot)

def test_market_archive_projects_only_the_identical_requested_day(tmp_path: Path) -> None:
    """按交易日查询可以读取同一份最近行情；别的交易日没有这项授权。"""
    from demo.eval_autonomous_evidence import PublicSnapshot

    path = tmp_path / "archive.json"
    observed = {"data": {"overview": {"dated": {"as_of": "2026-12-03", "indices": []}},
                         "limit_up_down": {"as_of": "2026-12-03", "up_count": 8}}}
    save(path, [{"name": "get_market_overview", "args": {}, "value": observed}])
    snapshot = PublicSnapshot(path)
    assert snapshot.read("get_market_overview", trade_date="2026-12-03") == observed
    assert snapshot.read("get_market_overview", trade_date="2026-12-02")["reason_code"] == "snapshot_unavailable"


def test_archive_lookup_error_preserves_delivered_sse(monkeypatch: pytest.MonkeyPatch) -> None:
    """一条追溯接口的错误不能丢掉读者已经收到的答案、时点和实际工具列表。"""
    import requests
    from demo import eval_autonomous_evidence as evaluation

    reply = {"final_text": "已收到的回答", "duration_ms": 123, "trace_id": "真实请求标识",
             "session_id": "原会话", "tool_calls": [{"name": "get_market_quote"}], "done_reason": "stop"}
    def get(url: str) -> Any:
        if "/executions/" in url:
            raise requests.HTTPError("404 执行记录尚不可读")
        return [{"role": "assistant", "trace_id": reply["trace_id"], "content": reply["final_text"]}]
    monkeypatch.setattr(evaluation, "read_data", get)
    record = evaluation.trial_record("http://127.0.0.1", reply)
    assert record["text"] == reply["final_text"] and record["trace"] == reply["trace_id"]
    assert record["session"] == reply["session_id"] and record["tools"] == reply["tool_calls"]
    assert record["history_matches"] and not record["error"]
    assert "404" in record["verification_errors"]["trace"] and record["calls"] is None
