"""
新增 AI 工具测试：形态雷达（聚合/单形态列表）+ 策略回测 + 参数优化

工具为薄封装（market_tools / strategy_tools），测试聚焦：
- 参数校验（缺参/非法形态返回 error）
- 返回精简（AI 上下文友好，nav/trades/图表叠加等大数组被裁剪）
- 对底层服务的调用透传（mock 服务层，不连 MySQL/数据源）
"""
import pytest
pytestmark = pytest.mark.integration

import numpy as np
import pandas as pd
from unittest.mock import patch

from client.tools.market_tools import scan_market_patterns
from client.tools.strategy_tools import (
    backtest_strategy,
    scan_strategy,
    _SCAN_MAX_HITS,
    review_signal as review_signal_tool,
    backtest_review as backtest_review_tool,
)


# ── 构造辅助 ──

def _kline_df(n: int = 8, code_date="2026-08-11"):
    """构造末尾看涨吞没的日K（复用 02-13/02-14 实证构造）"""
    base = 10.0 + np.arange(n, dtype=float) * 0.1
    o = base.copy()
    c = base.copy() + 0.05
    o[-2], c[-2] = c[-2] + 0.15, c[-2]        # 倒数第 2 根：阴线
    o[-1], c[-1] = c[-2] - 0.2, o[-2] + 0.2   # 末尾：大阳吞没
    h = np.maximum(o, c) + 0.3
    l = np.minimum(o, c) - 0.3
    idx = pd.date_range(end=code_date, periods=n, freq="D")
    return pd.DataFrame({"open": o, "high": h, "low": l,
                         "close": c, "volume": 1e6}, index=idx)


def _mock_load(data, date="2026-08-11"):
    """patch pattern_scanner._load_all_arrays（扫描热路径，不连真实 MySQL）"""
    arrays = {
        code: (df["open"].to_numpy(), df["high"].to_numpy(),
               df["low"].to_numpy(), df["close"].to_numpy())
        for code, df in data.items()
    }
    return patch("client.services.pattern_scanner._load_all_arrays",
                 return_value=(date, arrays))


def _backtest_result() -> dict:
    """构造完整回测结果（含应被精简掉的大数组）"""
    return {
        "strategy_key": "macd-cross",
        "stock_code": "600519.SH",
        "period": {"start": "2026-01-01", "end": "2026-08-11", "bars": 150},
        "params": {"macd_fast": 12, "macd_slow": 26, "macd_signal": 9},
        "metrics": {"total_return_pct": 12.5, "win_rate": 60.0, "trade_count": 5},
        "signals": [{"date": "2026-03-01", "signal": "buy", "price": 100.0},
                    {"date": "2026-04-01", "signal": "sell", "price": 110.0}],
        "trades": [{"idx": 1}, {"idx": 2}],
        "nav": [{"date": "2026-01-01", "nav": 100000.0}],
        "macd_data": [{"date": "2026-01-01", "dif": 0.1}],
    }


# ── 1. 形态聚合 scan_market_patterns ──

class TestScanMarketPatterns:
    def test_structure(self):
        """返回聚合结构（date/patterns），无 error"""
        data = {"600519.SH": _kline_df()}
        with _mock_load(data):
            result = scan_market_patterns(date="2026-08-11")
        assert "error" not in result
        assert result["data"]["date"] == "2026-08-11"
        assert result["data"]["total"] >= 1
        pats = result["data"]["patterns"]
        assert any(p["func"] == "CDLENGULFING" for p in pats)

    def test_date_optional(self):
        """date 缺省时 resolve_date 解析为最新交易日（保证缓存 key 一致）"""
        data = {"600519.SH": _kline_df()}
        with _mock_load(data), \
             patch("client.services.pattern_scanner._latest_date",
                   return_value="2026-08-11"):
            result = scan_market_patterns()
        assert "error" not in result
        assert result["data"]["date"] == "2026-08-11"

    def test_empty(self):
        """无数据：total=0 不报错"""
        with _mock_load({}):
            result = scan_market_patterns(date="2026-08-11")
        assert "error" not in result
        assert result["data"]["total"] == 0


# ── 3b. 全市场策略选股 scan_strategy（2026-09-28 恢复注册）──

def _scan_result(n_hits: int = 2) -> dict:
    """构造 scan_market 返回（hits 含应被精简掉的 signal 等内部字段）"""
    hits = [{"code": f"60000{i}.SH", "name": f"股{i}", "date": "2026-09-26",
             "price": 10.0 + i, "reason": "箱体突破", "signal": "buy"}
            for i in range(n_hits)]
    return {"hits": hits, "scanned": 5200, "hit_count": n_hits, "elapsed_ms": 18000}


class TestScanStrategyTool:
    def test_hits_slim(self):
        """精简返回：只留 code/name/date/price/reason，内部字段不外泄"""
        with patch("client.services.strategy_scanner.scan_market") as M:
            M.return_value = _scan_result()
            result = scan_strategy(strategy_key="golden-pit")
        assert "error" not in result
        assert result["hit_count"] == 2
        assert result["scanned"] == 5200
        assert result["hits"][0]["code"] == "600000.SH"
        assert "signal" not in result["hits"][0]

    def test_params_passthrough(self):
        """lookback_days / bar_days / params / codes 透传给 scan_market"""
        with patch("client.services.strategy_scanner.scan_market") as M:
            M.return_value = _scan_result(0)
            scan_strategy(strategy_key="shadow-lure", lookback_days=10,
                          bar_days=300, params={"min_cap": 30},
                          codes=["600519.SH"])
        _, kwargs = M.call_args
        assert kwargs["lookback_days"] == 10
        assert kwargs["bar_days"] == 300
        assert kwargs["params"] == {"min_cap": 30}
        assert kwargs["codes"] == ["600519.SH"]

    def test_missing_key(self):
        """缺 strategy_key 返回 error（不调服务）"""
        result = scan_strategy(strategy_key="")
        assert "error" in result

    def test_unsupported_passthrough(self):
        """不支持的策略：透传 error 与 supported 列表"""
        with patch("client.services.strategy_scanner.scan_market") as M:
            M.return_value = {"error": "该策略暂未支持选股：rsi-14",
                              "supported": ["golden-pit", "macd-box", "shadow-lure"]}
            result = scan_strategy(strategy_key="rsi-14")
        assert "rsi-14" in result["error"]
        assert result["supported"] == ["golden-pit", "macd-box", "shadow-lure"]

    def test_hits_truncated(self):
        """命中超过上限时截断（防大 JSON 撑爆上下文），真实命中数仍如实报出"""
        with patch("client.services.strategy_scanner.scan_market") as M:
            M.return_value = _scan_result(50)
            result = scan_strategy(strategy_key="golden-pit")
        assert len(result["hits"]) == _SCAN_MAX_HITS
        assert result["hit_count"] == 50


# ── 4. 策略回测 backtest_strategy ──

class TestBacktestStrategy:
    def test_slim_output(self):
        """精简返回：metrics/signals/period 保留，大数组（nav/trades/macd_data）裁剪"""
        with patch("client.services.backtester.Backtester") as M:
            M.return_value.run.return_value = _backtest_result()
            result = backtest_strategy(strategy_key="macd-cross",
                                       stock_code="600519.SH")
        assert "error" not in result
        assert result["metrics"]["total_return_pct"] == 12.5
        assert len(result["signals"]) == 2
        assert result["trade_count"] == 2
        assert result["period"]["bars"] == 150
        assert "nav" not in result
        assert "macd_data" not in result

    def test_params_passthrough(self):
        """count/cash/params 透传给 Backtester.run"""
        with patch("client.services.backtester.Backtester") as M:
            M.return_value.run.return_value = _backtest_result()
            backtest_strategy(strategy_key="macd-cross", stock_code="600519.SH",
                              count=300, cash=50000.0,
                              params={"macd_fast": 6})
        _, kwargs = M.return_value.run.call_args
        assert kwargs["count"] == 300
        assert kwargs["cash"] == 50000.0
        assert kwargs["params"] == {"macd_fast": 6}

    def test_missing_key(self):
        """缺 strategy_key 返回 error"""
        result = backtest_strategy(strategy_key="", stock_code="600519.SH")
        assert "error" in result

    def test_service_error_passthrough(self):
        """底层回测错误透传"""
        with patch("client.services.backtester.Backtester") as M:
            M.return_value.run.return_value = {"error": "K 线数据不足（需要 ≥30 根）"}
            result = backtest_strategy(strategy_key="macd-cross",
                                       stock_code="600519.SH")
        assert result["error"] == "K 线数据不足（需要 ≥30 根）"


# ── 4. 单信号 AI 评审 review_signal ──

_SNAP = {"stock_code": "600519.SH", "date": "2026-08-11", "close": 1346.5,
         "trend": "up", "factors": {"rsi": 61.88}, "percentiles": {"rsi": 88},
         "patterns": {}}
_REVIEW = {"strategy_key": "macd-cross", "stock_code": "600519.SH",
           "signal_date": "2026-08-11", "side": "buy", "verdict": "strong",
           "score": 80, "evidence": ["MACD 金叉量能放大"],
           "summary": "量价配合良好"}


class TestReviewSignalTool:
    def test_review_flow(self) -> None:
        """评审工具读取快照和模型结论，只交付精简结果。"""
        with patch("client.services.feature_extractor.build_snapshot",
                   return_value=_SNAP), \
             patch("client.services.signal_reviewer.review_signal",
                   return_value={**_REVIEW, "snapshot": _SNAP}), \
             patch("client.services.signal_reviewer.save_review") as mock_save:
            result = review_signal_tool(stock_code="600519.SH",
                                        strategy_key="macd-cross", signal="buy", date=_SNAP["date"])
        assert "error" not in result
        assert result["data"]["verdict"] == "strong"
        assert result["data"]["score"] == 80
        assert "snapshot" not in result["data"]
        mock_save.assert_not_called()

    def test_snapshot_passes_date(self):
        """date 缺省时快照取最新交易日，回填 signal_date"""
        with patch("client.services.feature_extractor.build_snapshot",
                   return_value=_SNAP) as mock_bs, \
             patch("client.services.signal_reviewer.review_signal",
                   return_value=dict(_REVIEW)), \
             patch("client.services.signal_reviewer.save_review"):
            review_signal_tool(stock_code="600519.SH",
                               strategy_key="macd-cross", signal="buy")
        # build_snapshot 收到 date=None → 用最新交易日
        assert mock_bs.call_args[0][1] is None

    def test_missing_params(self):
        """缺 stock_code/strategy_key 返回 error"""
        assert "error" in review_signal_tool(strategy_key="macd-cross", signal="buy")
        assert "error" in review_signal_tool(stock_code="600519.SH", signal="buy")

    def test_invalid_signal(self):
        """signal 非法返回 error（不触发底层）"""
        with patch("client.services.feature_extractor.build_snapshot",
                   side_effect=AssertionError("不应触发快照")):
            result = review_signal_tool(stock_code="600519.SH",
                                        strategy_key="macd-cross", signal="hold")
        assert "error" in result

    def test_snapshot_failure_error(self):
        """因子快照失败返回 error"""
        with patch("client.services.feature_extractor.build_snapshot",
                   side_effect=ValueError("K 线数据不足")):
            result = review_signal_tool(stock_code="600519.SH",
                                        strategy_key="macd-cross", signal="buy")
        assert "error" in result


# ── 6. 回测评审对照 backtest_review ──

_BT_REVIEW = {
    "strategy_key": "macd-cross", "stock_code": "600519.SH",
    "baseline": {"trade_count": 3, "win_rate": 66.67, "total_pnl_pct": 10.0},
    "filtered": {"trade_count": 2, "win_rate": 100.0, "total_pnl_pct": 13.0},
    "reviews": [{"signal_date": "20260710", "verdict": "strong", "trade_pnl_pct": 8.0},
                {"signal_date": "20260805", "verdict": "reject", "trade_pnl_pct": -3.0}],
}


class TestBacktestReviewTool:
    def test_comparison_output(self):
        """返回 baseline/filtered 对照 + reviews 摘要"""
        with patch("client.services.backtester.Backtester") as M:
            M.return_value.run.return_value = _backtest_result()
            with patch("client.services.signal_reviewer.review_backtest",
                       return_value=_BT_REVIEW) as mock_rb:
                result = backtest_review_tool(strategy_key="macd-cross",
                                              stock_code="600519.SH")
        assert "error" not in result
        assert result["baseline"]["trade_count"] == 3
        assert result["filtered"]["win_rate"] == 100.0
        assert result["reviews"][0]["verdict"] == "strong"
        mock_rb.assert_called_once()

    def test_read_only_review_disables_save(self) -> None:
        """回测评审工具调用存量服务时关闭写入能力。"""
        with patch("client.services.backtester.Backtester") as M:
            M.return_value.run.return_value = _backtest_result()
            with patch("client.services.signal_reviewer.review_backtest",
                       return_value=_BT_REVIEW) as mock_rb:
                result = backtest_review_tool(strategy_key="macd-cross", stock_code="600519.SH")
        assert "error" not in result
        mock_rb.assert_called_once()
        assert mock_rb.call_args.kwargs["save"] is False

    def test_missing_params(self):
        """缺 strategy_key/stock_code 返回 error"""
        assert "error" in backtest_review_tool(stock_code="600519.SH")
        assert "error" in backtest_review_tool(strategy_key="macd-cross")

    def test_backtest_error_passthrough(self):
        """底层回测错误透传"""
        with patch("client.services.backtester.Backtester") as M:
            M.return_value.run.return_value = {"error": "K 线数据不足（需要 ≥30 根）"}
            result = backtest_review_tool(strategy_key="macd-cross",
                                          stock_code="600519.SH")
        assert "error" in result
