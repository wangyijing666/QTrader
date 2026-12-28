"""宏观经济数据采集器测试（macro_collector）

覆盖 client.services.macro_collector 核心逻辑：
  - _normalize_period：各种月份格式统一为 YYYY-MM
  - _find_col：按子串匹配列名
  - _num：安全转 float，NaN/None/非数字返回 None
  - collect_all：全量采集流程（mock 各指标采集函数）
"""
from datetime import datetime
import pytest

pytestmark = pytest.mark.unit

from unittest.mock import patch, MagicMock
import pandas as pd

from client.services.macro_collector import MacroDataCollector
from client.services import macro_collector


def test_collect_selected_indicator_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """指定 M2 时只执行对应采集，不请求其他指标。"""
    collector = MacroDataCollector()
    selected = MagicMock(return_value=7)
    other = MagicMock(side_effect=AssertionError("不应采集 CPI"))
    monkeypatch.setattr(collector, "collect_m2", selected)
    monkeypatch.setattr(collector, "collect_cpi", other)
    progress: list[dict] = []
    assert collector.collect_all(indicator="m2", progress_update=progress.append) == {"m2": 7, "cancelled": False}
    assert (progress[0]["done"], progress[0]["total"], progress[0]["current"]) == (0, 1, "M2 同比")
    assert progress[-1]["done"] == 1 and progress[-1]["metrics"]["处理记录"] == (7, "条")
    selected.assert_called_once_with()
    other.assert_not_called()


class TestNormalizePeriod:
    """月份格式统一为 YYYY-MM"""

    def test_chinese_format(self):
        """2026年06月份 -> 2026-06"""
        assert MacroDataCollector._normalize_period("2026年06月份") == "2026-06"

    def test_chinese_format_short_month(self):
        """2026年6月 -> 2026-06"""
        assert MacroDataCollector._normalize_period("2026年6月") == "2026-06"

    def test_dot_format(self):
        """2026.6 -> 2026-06"""
        assert MacroDataCollector._normalize_period("2026.6") == "2026-06"

    def test_dash_format(self):
        """2026-06 -> 2026-06"""
        assert MacroDataCollector._normalize_period("2026-06") == "2026-06"

    def test_compact_format(self):
        """201501 -> 2015-01"""
        assert MacroDataCollector._normalize_period("201501") == "2015-01"

    def test_slash_format(self):
        """2026/06 -> 2026-06"""
        assert MacroDataCollector._normalize_period("2026/06") == "2026-06"

    def test_invalid_format_returns_none(self):
        """无法解析的格式返回 None"""
        assert MacroDataCollector._normalize_period("abc") is None
        assert MacroDataCollector._normalize_period("") is None
        assert MacroDataCollector._normalize_period("2026") is None


class TestFindCol:
    """按子串匹配列名"""

    def test_exact_match(self):
        cols = ["月份", "全国同比", "全国环比"]
        assert MacroDataCollector._find_col(cols, "全国", "同比") == "全国同比"

    def test_partial_match(self):
        cols = ["CPI同比数据", "PPI同比数据"]
        assert MacroDataCollector._find_col(cols, "CPI") == "CPI同比数据"

    def test_no_match(self):
        cols = ["月份", "日期"]
        assert MacroDataCollector._find_col(cols, "同比") is None

    def test_multiple_keys(self):
        """多个关键字必须全部命中"""
        cols = ["M2同比", "M2环比", "M1同比"]
        assert MacroDataCollector._find_col(cols, "M2", "同比") == "M2同比"


class TestNum:
    """安全转 float"""

    def test_normal_number(self):
        assert MacroDataCollector._num(1.5) == 1.5
        assert MacroDataCollector._num("3.14") == pytest.approx(3.14)

    def test_nan_returns_none(self):
        import math
        assert MacroDataCollector._num(float('nan')) is None

    def test_none_returns_none(self):
        assert MacroDataCollector._num(None) is None

    def test_non_numeric_returns_none(self):
        assert MacroDataCollector._num("abc") is None

    def test_integer_string(self):
        assert MacroDataCollector._num("100") == 100.0


class TestCollectAll:
    """全量采集流程"""

    @pytest.fixture(autouse=True)
    def _mock_db(self, monkeypatch):
        """Mock MySQL 连接避免真实数据库调用"""
        mock_db = MagicMock()
        monkeypatch.setattr("client.services.macro_collector.get_db", lambda mode: mock_db)

    def test_collect_all_success(self):
        """成功采集所有指标"""
        collector = MacroDataCollector()
        fake_results = {
            "cpi": 10, "ppi": 8, "pmi": 12, "m2": 15,
            "social_financing": 5, "lpr": 4, "bond_yield": 2
        }
        for name, count in fake_results.items():
            method_name = f"collect_{name}" if name != "bond_yield" else "collect_bond_yield"
            setattr(collector, method_name, lambda c=count: c)

        result = collector.collect_all()
        assert result["cancelled"] is False
        assert result["cpi"] == 10
        assert result["ppi"] == 8

    def test_collect_all_with_cancel_event(self):
        """cancel_event 置位后中断"""
        import threading
        collector = MacroDataCollector()
        cancel = threading.Event()
        cancel.set()
        result = collector.collect_all(cancel_event=cancel)
        assert result["cancelled"] is True

    def test_collect_all_with_progress_cb(self):
        """progress_cb 收到进度上报"""
        collector = MacroDataCollector()
        # mock 所有采集函数返回 0
        for name in ["cpi", "ppi", "pmi", "m2", "social_financing", "lpr", "bond_yield"]:
            method_name = f"collect_{name}" if name != "bond_yield" else "collect_bond_yield"
            setattr(collector, method_name, lambda: 0)

        progress_msgs = []
        collector.collect_all(progress_cb=progress_msgs.append)
        assert len(progress_msgs) == 7
        assert any("宏观采集" in m for m in progress_msgs)

    def test_collect_all_exception_handling(self) -> None:
        """单个指标采集失败不影响其他指标"""
        collector = MacroDataCollector()

        def _boom() -> int:
            raise RuntimeError("采集异常")

        collector.collect_cpi = _boom
        collector.collect_ppi = lambda: 5
        for name in ["pmi", "m2", "social_financing", "lpr", "bond_yield"]:
            method_name = f"collect_{name}" if name != "bond_yield" else "collect_bond_yield"
            setattr(collector, method_name, lambda: 0)

        result = collector.collect_all()
        assert result["cpi"] == -1  # 失败标记为 -1
        assert result["ppi"] == 5
        assert result["failed"] == 6
        assert "cpi" in result["reason"] and "采集异常" in result["reason"]
        assert result["m2"] == -1
        assert "上游未返回可入库的数据" in result["reason"]


def test_social_financing_uses_current_official_flow_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """按官方增量表逐月入库，不能误读存量或未发布月份。"""
    clock = MagicMock()
    clock.now.return_value = datetime(2026, 11, 14)
    monkeypatch.setattr(macro_collector, "datetime", clock)
    db = MagicMock()
    monkeypatch.setattr(macro_collector, "get_db", lambda mode: db)
    index = MagicMock()
    index.content = (
        '<meta charset="utf-8"><table><tr><td>社会融资规模存量统计表</td><td><a href="/stock.htm">htm</a></td></tr>'
        '<tr><td>社会融资规模增量统计表</td><td><a href="/flow.htm">htm</a></td></tr></table>'
    ).encode()
    flow = MagicMock()
    flow.content = (
        "<table><tr><td colspan='2'>社会融资规模增量统计表</td></tr><tr><td>Month</td><td>AFRE (flow)</td></tr>"
        "<tr><td>2026.09</td><td>35547</td></tr><tr><td>2026.10</td><td>11429</td></tr>"
        "<tr><td>2026.11</td><td></td></tr></table>"
    ).encode("gb18030")
    fetch = MagicMock(side_effect=[index, flow])
    monkeypatch.setattr(macro_collector.requests, "get", fetch)

    assert MacroDataCollector().collect_social_financing() == 2
    assert fetch.call_args.args[0] == "https://www.pbc.gov.cn/flow.htm"
    assert [call.args[1] for call in db.execute_update.call_args_list] == [
        ("social_financing", 35547.0, "亿元", "2026-09"),
        ("social_financing", 11429.0, "亿元", "2026-10"),
    ]


def test_bond_uses_each_markets_latest_valid_date(monkeypatch: pytest.MonkeyPatch) -> None:
    """一边休市时继续用其最近交易日，不能给缺值填另一个市场的日期。"""
    import akshare as ak

    db = MagicMock()
    monkeypatch.setattr(macro_collector, "get_db", lambda mode: db)
    monkeypatch.setattr(ak, "bond_zh_us_rate", lambda: pd.DataFrame({
        "日期": ["2026-11-13", "2026-11-12"],
        "中国国债收益率10年": [1.6123, 1.6032],
        "美国国债收益率10年": [None, 5.1],
    }))

    assert MacroDataCollector().collect_bond_yield() == 2
    assert [call.args[1] for call in db.execute_update.call_args_list] == [
        ("bond_cn_10y", 1.6123, "%", "2026-11-13"),
        ("bond_us_10y", 5.1, "%", "2026-11-12"),
    ]


class TestInsert:
    """幂等写入（mock DB）"""

    @pytest.fixture(autouse=True)
    def _mock_db(self, monkeypatch):
        """Mock MySQL 连接避免真实数据库调用"""
        mock_db = MagicMock()
        monkeypatch.setattr("client.services.macro_collector.get_db", lambda mode: mock_db)
        self.mock_db = mock_db

    def test_insert_calls_execute_update(self):
        """_insert 调用 execute_update 幂等写入"""
        collector = MacroDataCollector()
        collector._insert("cpi", 1.5, "2026-06", "%")
        self.mock_db.execute_update.assert_called_once()
        sql = self.mock_db.execute_update.call_args[0][0]
        assert "ON DUPLICATE KEY UPDATE" in sql
        args = self.mock_db.execute_update.call_args[0][1]
        assert args[0] == "cpi"
        assert args[1] == 1.5
        assert args[2] == "%"
        assert args[3] == "2026-06"
