"""通过内置 Action 的正式注册入口核对工具输入、回执和可见数据边界。"""
from __future__ import annotations

import json
from datetime import date, datetime, tzinfo
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import ANY, Mock

import pytest

from client.services.trading_calendar import VERIFIED_SOURCE, VerifiedTradingDays
from client.tools import manager
from tests.eval.tool_contracts import DATASET, DIRECT, ToolResults, load_dataset
from tests.test_query_trading_day import calendar as exchange_days  # noqa: F401 复用交易所开休市样本

SUITE = load_dataset()


@pytest.fixture
def storage_read(case: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """隔离分页与排期查询，核对工具交给存储的全部位置和关键字参数。"""
    sources = {
        "get_report_data": "client.services.report_storage.query_stock_report",
        "get_calendar_events": "client.services.calendar_storage.query_calendar_events",
        "get_catalyst_events": "client.services.catalyst_storage.query_catalyst_events",
        "get_trade_plan": "client.services.trade_plan.query_plans",
    }
    upstream = case["upstream"]
    read = Mock(return_value=upstream["result"])
    monkeypatch.setattr(sources[case["tool"]], read)
    yield
    read.assert_called_once_with(*upstream["args"], **upstream["kwargs"])


@pytest.fixture
def sector_source(case: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """只暴露指定的板块读取，核对排名方向、范围和条数。"""
    upstream = case["upstream"]
    read = Mock(return_value=upstream["result"])
    source = SimpleNamespace(**{upstream["method"]: read})
    monkeypatch.setattr("client.tools.market_tools._get_source", lambda: source)
    yield
    read.assert_called_once_with(*upstream["args"], **upstream["kwargs"])


@pytest.fixture
def overview_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """把既有行情快照中的概览及涨跌停原始记录交给大盘工具。"""
    archive = DATASET.parent.parent / "snapshots" / "outcomes_20261112.json"
    snapshot = json.loads(archive.read_text(encoding="utf-8"))
    source = SimpleNamespace(get_market_overview=lambda: snapshot["overview"],
                             get_limit_up_down_stats=lambda: snapshot["limit_up_down"])
    monkeypatch.setattr("client.tools.market_tools._get_source", lambda: source)


@pytest.fixture
def empty_market_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """同时隔离市场情绪和趋势环境的缺口。"""
    monkeypatch.setattr("client.tools.market_tools._get_source", lambda: SimpleNamespace(get_market_sentiment=lambda: None))
    monkeypatch.setattr("client.services.market_env.get_market_env", lambda: None)


@pytest.fixture
def macro_rows(case: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """核查宏观查询传给数据库的指标键和期数。"""
    upstream = case["upstream"]
    read = Mock(return_value=upstream["rows"])
    monkeypatch.setattr("client.services.local_db.get_db", lambda mode: SimpleNamespace(execute=read))
    yield
    read.assert_called_once_with(ANY, (upstream["indicator"], upstream["limit"]))


@pytest.fixture
def stock_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """文件案例使用独立目录，读取空态和拒写均不能产生文件。"""
    monkeypatch.setattr("client.tools.stock_file_tools.PROJECTS_DIR", tmp_path / "stocks")
    yield
    assert not list(tmp_path.iterdir())


@pytest.fixture
def no_search_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """仅在该用例中移除搜索凭据。"""
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)


@pytest.fixture
def raw_daily(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """把冻结的通达信原始字节放回正常目录，由正式读取器解码。"""
    for code, records in SUITE["tdx_day"]["records"].items():
        directory = tmp_path / "vipdoc" / code[:2] / "lday"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{code}.day").write_bytes(b"".join(bytes.fromhex(record) for record in records))
    monkeypatch.setattr("client.services.stock_indicators.tdx_root", lambda: tmp_path)


@pytest.fixture
def qmt_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """在 QMT 读取边界回放逐证券快照，业务代码负责判断时点和计算涨幅。"""
    archive = DATASET.parent.parent / "snapshots" / "outcomes_20261112.json"
    snapshot = json.loads(archive.read_text(encoding="utf-8"))
    observed = datetime.fromisoformat(snapshot["captured_at"])
    days = VerifiedTradingDays(VERIFIED_SOURCE, (date(2026, 11, 11), date(2026, 11, 12)))

    class SnapshotClock(datetime):
        """固定市场观察日，使离线回放经过原有 QMT 快照读取路径。"""

        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return observed.astimezone(tz) if tz else observed.replace(tzinfo=None)

    def read_tick(method: str, arguments: list[list[str]], *, timeout: float, strict: bool) -> dict[str, Any]:
        assert method == "get_full_tick" and strict
        [[code]] = arguments
        quote = snapshot["quotes"][code]
        stamp = datetime.fromisoformat(quote["as_of"])
        return {code: {"lastPrice": quote["last_price"], "lastClose": quote["last_close"],
                       "time": int(stamp.timestamp() * 1000)}}

    monkeypatch.setattr("client.services.market_indicators.datetime", SnapshotClock)
    monkeypatch.setattr("client.services.market_indicator_sources.datetime", SnapshotClock)
    monkeypatch.setattr("client.services.market_indicator_sources.get_calendar", lambda: SimpleNamespace(verified_days=lambda: days))
    monkeypatch.setattr("client.services.qmt_shared_client.QmtSharedClient", lambda: SimpleNamespace(query=read_tick))
    monkeypatch.setattr("client.services.market_indicator_sources.execute_query", lambda sql, args: [])


@pytest.fixture
def account_source(case: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """只提供本题指定账户读取，核实实际选择的委托、成交或持仓通道。"""
    upstream = case["upstream"]
    if "positions" in upstream:
        read = Mock(return_value=upstream["positions"])
        source = SimpleNamespace(get_positions=read)
        arguments = ()
    else:
        read = Mock(side_effect=ConnectionError("QMT 读取中断")) if upstream.get("offline") else Mock(return_value=upstream["record"])
        source = SimpleNamespace(get_trade_activity=read)
        arguments = (upstream["kind"],)
    monkeypatch.setattr("client.tools.trade_tools._get_source", lambda: source)
    yield
    read.assert_called_once_with(*arguments)


@pytest.fixture
def intraday_source(case: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """分钟数据读取只接受原题的代码、交易日和来源范围。"""
    upstream = case["upstream"]
    source = object()
    read = Mock(return_value=(upstream["data"], {}))
    monkeypatch.setattr("client.tools.market_tools._get_source", lambda: source)
    monkeypatch.setattr("client.services.readonly_intraday.read_intraday", read)
    yield
    args = (source, upstream["code"], date.fromisoformat(upstream["day"]))
    options = {"local_only": True} if upstream["local_only"] else {}
    read.assert_called_once_with(*args, **options)


@pytest.fixture
def similar_trades(case: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """记录因子快照和相似交易检索实际收到的标的与条数。"""
    upstream = case["upstream"]
    snapshot = {"date": upstream["date"]}
    build = Mock(return_value=snapshot)
    matches = Mock(return_value=[])
    monkeypatch.setattr("client.services.feature_extractor.build_snapshot", build)
    monkeypatch.setattr("client.services.ump_edge.edge_vote", lambda record: {})
    monkeypatch.setattr("client.services.ump_edge.search_similar_orders", matches)
    yield
    build.assert_called_once_with(upstream["code"])
    matches.assert_called_once_with(snapshot, top_n=upstream["limit"])


@pytest.fixture
def memory_reader(case: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """隔离存储，核对记忆检索的条数、标的和失败回执。"""
    upstream = case["upstream"]
    read = (Mock(side_effect=ConnectionError("记忆库不可用")) if upstream.get("offline")
            else Mock(return_value=upstream.get("items", [])))
    monkeypatch.setattr("client.services.agent_memory.search_knowledge", read)
    yield
    read.assert_called_once_with(upstream["query"], top_k=upstream["top_k"], stock_code=upstream["stock_code"])


@pytest.fixture
def memory_writer(case: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """隔离持久化和向量服务，核对确认后的原文、来源和返回编号。"""
    upstream = case["upstream"]
    write = Mock(side_effect=ConnectionError("记忆库不可用")) if upstream.get("offline") else Mock(return_value=upstream["id"])
    monkeypatch.setattr("client.services.agent_memory.save_knowledge_with_vector", write)
    yield
    write.assert_called_once_with(upstream["kind"], upstream["content"], stock_code=upstream["stock_code"],
                                  tags=upstream["tags"], source="manual")


def assert_fields(actual: Any, expected: Any, path: str = "回执") -> None:
    """对象检查指定字段；序列检查全部项、顺序和长度；标量检查 JSON 类型和值。"""
    if isinstance(expected, dict):
        assert isinstance(actual, dict), path
        for key, value in expected.items():
            assert key in actual, f"{path} 缺少字段 {key}"
            assert_fields(actual[key], value, f"{path}.{key}")
    elif isinstance(expected, list):
        assert isinstance(actual, list) and len(actual) == len(expected), path
        for index, (item, value) in enumerate(zip(actual, expected, strict=True)):
            assert_fields(item, value, f"{path}[{index}]")
    elif type(expected) in (int, float):
        assert type(actual) in (int, float), path
        target = pytest.approx(expected, rel=1e-12, abs=1e-12) if isinstance(expected, float) else expected
        assert actual == target, path
    else:
        assert type(actual) is type(expected) and actual == expected, path


def test_catalog_matches_registered_tools() -> None:
    """新增或退役内置工具时，评测清单必须与真实注册表一同变更。"""
    mcp = {tool["name"] for tool in manager.get_by_tags(["mcp"])}
    assert set(SUITE["regressions"]) == set(manager.names()) - mcp


@pytest.mark.parametrize(("actual", "expected"), [
    ({}, {"value": None}),
    ({"value": False}, {"value": 0}),
    ({"rows": ["B", "A"]}, {"rows": ["A", "B"]}),
    ({"data": [0]}, {"data": []}),
    ({"value": 3237294}, {"value": 32372.94}),
], ids=["missing-null", "false-zero", "order", "empty", "volume-scale"])
def test_checker_rejects_wrong_receipts(actual: dict[str, Any], expected: dict[str, Any]) -> None:
    """缺字段、真假值混用、序列变化和单位倍率错均须判失败。"""
    with pytest.raises(AssertionError):
        assert_fields(actual, expected)


def test_manifest_requires_a_direct_case(tmp_path: Path) -> None:
    """有专项测试的工具也要通过正式注册入口接受评测。"""
    case = SUITE["cases"][0]
    data = {"version": 1, "regressions": {case["tool"]: [], "extra": ["tests/test_extra.py"]}, "cases": [case]}
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ValueError, match="extra"):
        load_dataset(path)


def test_manifest_rejects_any_error_as_success(tmp_path: Path) -> None:
    """仅检查 error 存在会把无关的限流或服务错误也算成参数校验通过。"""
    case = {"id": "scope", "tool": "get_portfolio", "kind": "invalid", "basis": "账户范围非法",
            "args": {"scope": "unknown"}, "expect": {}, "text_fields": ["error"]}
    path = tmp_path / "cases.json"
    path.write_text(json.dumps({"version": 1, "regressions": {"get_portfolio": []}, "cases": [case]}), encoding="utf-8")

    with pytest.raises(ValueError, match="缺少回执断言"):
        load_dataset(path)


@pytest.mark.parametrize("scenario", ["passed", "missing", "deselected", "skipped", "teardown", "catalog"])
def test_gate_keeps_incomplete_results(scenario: str) -> None:
    """即使 pytest 返回零，漏跑、跳过、清理失败和注册表未通过都必须阻断。"""
    case = SUITE["cases"][0]
    results = ToolResults({"version": 1, "regressions": {case["tool"]: []}, "cases": [case]})
    node = next(iter(results.cases))
    catalog = f"{DIRECT}::test_catalog_matches_registered_tools"
    collected = [catalog] if scenario in {"missing", "deselected"} else [catalog, node]
    items = [Mock(nodeid=key) for key in collected]
    if scenario == "deselected":
        results.pytest_deselected([Mock(nodeid=node)])
    results.pytest_collection_finish(Mock(items=items))

    for key in collected:
        skipped = (scenario == "catalog" and key == catalog) or (scenario == "skipped" and key == node)
        results.pytest_runtest_logreport(pytest.TestReport(
            key, (DIRECT, 0, "case"), {}, "skipped" if skipped else "passed", None, "call"))
    if scenario == "teardown":
        results.pytest_runtest_logreport(pytest.TestReport(node, (DIRECT, 0, "case"), {}, "failed", "清理失败", "teardown"))
    report = results.summary(0)

    assert report["passed"] is (scenario == "passed")
    if scenario in {"missing", "deselected"}:
        assert report["uncollected"] == [node]
    if scenario == "catalog":
        assert report["checks"][catalog]["outcome"] == "skipped"
    if scenario == "skipped":
        assert report["totals"] == {"skipped": 1}
    if scenario == "teardown":
        assert report["totals"] == {"failed": 1}
        assert report["cases"][node]["phase"] == "teardown"
        assert "清理失败" in report["cases"][node]["detail"]


@pytest.mark.parametrize("case", SUITE["cases"], ids=lambda case: case["id"])
def test_registered_tool(case: dict[str, Any], request: pytest.FixtureRequest) -> None:
    """从正式入口执行指定参数，只按冻结的期望和上游证据判分。"""
    if fixture := case.get("fixture"):
        request.getfixturevalue(fixture)

    receipt = manager.call(case["tool"], **case["args"])

    json.dumps(receipt, ensure_ascii=False, allow_nan=False)
    assert_fields(receipt, case["expect"])
    if "error_contains" in case:
        message = receipt.get("error")
        assert isinstance(message, str) and case["error_contains"] in message, message
    if "decimal_result" in case:
        value = receipt["result"]
        assert isinstance(value, str) and Decimal(value) == Decimal(case["decimal_result"])
    for key in case.get("absent", []):
        assert key not in receipt, f"回执应省略 {key}"
    for path in case.get("text_fields", []):
        value = receipt
        for key in path.split("."):
            value = value[int(key)] if isinstance(value, list) else value[key]
        assert isinstance(value, str) and value.strip(), f"{path} 缺少说明或来源"
