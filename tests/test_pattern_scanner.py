"""
K 线形态选股雷达测试（02-14 spec 验收）

覆盖：
- CDL 中文映射表：talib 61 种 CDL 全覆盖、name 非空
- _scan_stock：单股最后一根 K 线形态识别（复用 02-13 吞没构造，上下文 >=3 根）
- scan_all 聚合：bullish/bearish 计数、strong、direction 多数方、count>0 过滤、降序
- scan_pattern：单形态个股列表（code/close/change_pct/strength/signal_dir/date）
- 参数校验：is_valid_pattern / 非法 func 抛 ValueError
- 数据不足（< LOOKBACK）的股票跳过
- _load_all_kline 为 mock（不连真实 MySQL），scan_cached 缓存由 conftest 每用例清空
"""
import json
from typing import Any

import numpy as np
import pandas as pd
import talib
import pytest

pytestmark = pytest.mark.integration
from unittest.mock import patch

from client.services.pattern_scanner import (
    PATTERN_NAMES, LOOKBACK, PatternScanner,
    _scan_stock, _load_all_kline, fetch_stock_names,
    is_valid_pattern, get_pattern_name,
    set_persist_enabled, clear_caches,
)


@pytest.fixture(autouse=True)
def _isolate_scan_cache():
    """禁用 MySQL 持久化 + 清空进程内缓存：保证用例间不互相污染"""
    set_persist_enabled(False)
    clear_caches()
    yield
    clear_caches()


# ── 构造辅助 ──

def _kline_df(bullish: bool = True, n: int = 8, code_date="2026-08-11"):
    """构造 n 根日K：前段普通阳线，倒数第 2 根反向实体，末尾 K 线吞没它

    复用 02-13 实证：CDL 需足够上下文（吞没 >=3 根），n=8 保证触发。
    """
    base = 10.0 + np.arange(n, dtype=float) * 0.1
    o = base.copy()
    c = base.copy() + 0.05
    if bullish:
        o[-2], c[-2] = c[-2] + 0.15, c[-2]        # 倒数第 2 根：阴线
        o[-1], c[-1] = c[-2] - 0.2, o[-2] + 0.2   # 末尾：大阳吞没
    else:
        o[-2], c[-2] = c[-2], c[-2] + 0.15        # 倒数第 2 根：阳线
        o[-1], c[-1] = o[-2] + 0.2, c[-2] - 0.2   # 末尾：大阴吞没
    h = np.maximum(o, c) + 0.3
    l = np.minimum(o, c) - 0.3
    idx = pd.date_range(end=code_date, periods=n, freq="D")
    return pd.DataFrame({"open": o, "high": h, "low": l,
                         "close": c, "volume": 1e6}, index=idx)


def _plain_kline(n: int = 8, code_date="2026-08-11"):
    """连续普通阳线（无形态）"""
    o = np.arange(10.0, 10.0 + n, dtype=float)
    c = o + 0.5
    idx = pd.date_range(end=code_date, periods=n, freq="D")
    return pd.DataFrame({"open": o, "high": c + 0.2, "low": o - 0.2,
                         "close": c, "volume": 1e6}, index=idx)


def _marubozu_kline(code_date="2026-08-11"):
    """构造末尾光头光脚大阳线（前置随机游走提供 CDL 上下文，不触发吞没）"""
    rng = np.random.default_rng(7)
    n = 20
    close = 10.0 + np.cumsum(rng.normal(0, 0.2, n))
    open_ = np.concatenate([[close[0]], close[:-1]])
    high = np.maximum(open_, close) + rng.uniform(0.05, 0.3, n)
    low = np.minimum(open_, close) - rng.uniform(0.05, 0.3, n)
    open_[-1] = low[-1] = 10.0
    close[-1] = high[-1] = 11.0
    idx = pd.date_range(end=code_date, periods=n, freq="D")
    return pd.DataFrame({"open": open_, "high": high, "low": low,
                         "close": close, "volume": 1e6}, index=idx)


def _mock_load(data: dict, date="2026-08-11"):
    """patch _load_all_arrays（扫描热路径）返回 (date, {code: (o,h,l,c)})

    兼容传入 {code: DataFrame}（自动取 numpy 数组），不连真实 MySQL。
    """
    arrays = {
        code: (df["open"].to_numpy(), df["high"].to_numpy(),
               df["low"].to_numpy(), df["close"].to_numpy())
        for code, df in data.items()
    }
    return patch("client.services.pattern_scanner._load_all_arrays",
                 return_value=(date, arrays))


# ── 1. CDL 映射表 ──

class TestPatternMeta:
    def test_all_cdl_covered(self):
        """PATTERN_NAMES 覆盖 talib 全部 61 种 CDL 形态"""
        cdl = [f for f in talib.get_functions() if f.startswith("CDL")]
        assert len(cdl) >= 61
        missing = [f for f in cdl if f not in PATTERN_NAMES]
        assert missing == []

    def test_names_nonempty(self):
        """每种形态都有非空中文名"""
        assert all(name.strip() for name in PATTERN_NAMES.values())

    def test_is_valid_pattern(self):
        """is_valid_pattern 校验：已知形态 True、未知 False"""
        assert is_valid_pattern("CDLENGULFING")
        assert is_valid_pattern("cdlhammer")
        assert not is_valid_pattern("CDLXYZ")
        assert not is_valid_pattern("SMA")

    def test_get_pattern_name(self):
        """get_pattern_name 返回中文名"""
        assert get_pattern_name("CDLENGULFING") == "吞没形态"


# ── 2. 单股扫描 _scan_stock ──

class TestScanStock:
    def test_bullish_engulfing(self):
        """看涨吞没：CDLENGULFING 命中 strength=100"""
        df = _kline_df(bullish=True)
        signals = _scan_stock(df["open"].to_numpy(), df["high"].to_numpy(),
                              df["low"].to_numpy(), df["close"].to_numpy())
        assert signals.get("CDLENGULFING", 0) > 0

    def test_bearish_engulfing(self):
        """看跌吞没：CDLENGULFING 命中 strength<0"""
        df = _kline_df(bullish=False)
        signals = _scan_stock(df["open"].to_numpy(), df["high"].to_numpy(),
                              df["low"].to_numpy(), df["close"].to_numpy())
        assert signals.get("CDLENGULFING", 0) < 0

    def test_no_pattern_empty(self):
        """普通阳线：无任何形态信号"""
        df = _plain_kline()
        signals = _scan_stock(df["open"].to_numpy(), df["high"].to_numpy(),
                              df["low"].to_numpy(), df["close"].to_numpy())
        assert signals == {}


# ── 3. 聚合 scan_all ──

class TestScanAll:
    def test_aggregate_counts(self):
        """聚合：bullish/bearish 计数、strong、count>0 过滤、降序"""
        data = {
            "600519.SH": _kline_df(bullish=True),    # 看涨吞没
            "000001.SZ": _kline_df(bullish=True),    # 看涨吞没
            "000002.SZ": _kline_df(bullish=False),   # 看跌吞没
            "000003.SZ": _plain_kline(),             # 无形态，应被过滤
        }
        with _mock_load(data):
            result = PatternScanner().scan_all(date="2026-08-11")

        assert result["date"] == "2026-08-11"
        assert result["scanned"] == 4
        pats = result["patterns"]
        assert result["total"] == len(pats) == 1      # 只有吞没，无形态股票被过滤

        p = pats[0]
        assert p["func"] == "CDLENGULFING"
        assert p["name"] == "吞没形态"
        assert p["bullish_count"] == 2
        assert p["bearish_count"] == 1
        assert p["count"] == 3
        assert p["direction"] == "bullish"            # 多数方

    def test_sorted_by_count_desc(self):
        """多形态按命中数降序（吞没 2 只 > 光头光脚 1 只）"""
        data = {
            "600519.SH": _kline_df(bullish=True),    # CDLENGULFING 看涨
            "000001.SZ": _kline_df(bullish=True),    # CDLENGULFING 看涨
            "000002.SZ": _marubozu_kline(),          # 光头光脚（不触发吞没）
        }
        with _mock_load(data):
            result = PatternScanner().scan_all(date="2026-08-11")
        pats = result["patterns"]
        funcs = [p["func"] for p in pats]
        assert funcs[0] == "CDLENGULFING"        # 命中 2 只最大，排最前
        assert pats[0]["count"] == 2
        assert "CDLMARUBOZU" in funcs            # 第二形态存在且 count=1
        counts = [p["count"] for p in pats]
        assert counts == sorted(counts, reverse=True)

    def test_date_passed_to_load(self):
        """date 参数透传给 _load_all_arrays（扫描热路径）"""
        data = {"600519.SH": _kline_df(bullish=True)}
        with _mock_load(data, date="2026-07-01") as m:
            PatternScanner().scan_all(date="2026-07-01")
        assert m.call_args.args[0] == "2026-07-01"

    def test_empty_data(self):
        """无数据：空聚合（total=0, scanned=0）"""
        with _mock_load({}):
            result = PatternScanner().scan_all(date="2026-08-11")
        assert result["total"] == 0
        assert result["scanned"] == 0
        assert result["patterns"] == []


# ── 4. 单形态个股列表 scan_pattern ──

class TestScanPattern:
    def test_items_fields(self):
        """个股列表字段：code/close/change_pct/strength/signal_dir/date"""
        data = {"600519.SH": _kline_df(bullish=True)}
        with _mock_load(data):
            result = PatternScanner().scan_pattern("CDLENGULFING", date="2026-08-11")

        assert result["func"] == "CDLENGULFING"
        assert result["name"] == "吞没形态"
        assert result["direction"] == "bullish"
        assert result["total"] == 1
        item = result["items"][0]
        assert item["code"] == "600519.SH"
        assert item["signal_dir"] == "bullish"
        assert item["signal_date"] == "2026-08-11"
        assert item["close"] == pytest.approx(11.0)      # 吞没末尾阳线 close
        assert item["change_pct"] > 0                     # 末尾阳线收涨
        assert abs(item["strength"]) > 0

    def test_filters_to_signal_stock(self):
        """只返回命中该形态的股票，其余跳过"""
        data = {
            "600519.SH": _kline_df(bullish=True),
            "000001.SZ": _plain_kline(),
        }
        with _mock_load(data):
            result = PatternScanner().scan_pattern("CDLENGULFING", date="2026-08-11")
        assert result["total"] == 1
        assert [i["code"] for i in result["items"]] == ["600519.SH"]

    def test_invalid_func_raises(self):
        """未知形态抛 ValueError（API 层转 400）"""
        with _mock_load({}):
            with pytest.raises(ValueError):
                PatternScanner().scan_pattern("CDLXYZ", date="2026-08-11")

    def test_bearish_direction(self):
        """看跌形态 direction=bearish、signal_dir=bearish"""
        data = {"000002.SZ": _kline_df(bullish=False)}
        with _mock_load(data):
            result = PatternScanner().scan_pattern("CDLENGULFING", date="2026-08-11")
        assert result["direction"] == "bearish"
        assert result["items"][0]["signal_dir"] == "bearish"


# ── 5. 数据不足跳过（_load_all_kline 真实逻辑） ──

class TestDataShort:
    def test_非交易日按真实归档日截止(self) -> None:
        """周末请求周五收盘数据时，结果日期和查询上界都是实际交易日。"""
        from client.services import pattern_scanner

        days = ["2026-12-17", "2026-12-18"]
        with patch.object(pattern_scanner, "_trading_dates_back", return_value=days), \
             patch.object(pattern_scanner, "fetch_records", return_value=([], [])) as query:
            day, data = pattern_scanner._load_all_arrays("2026-12-19", 2)

        assert day == "2026-12-18" and data == {}
        assert query.call_args.args[1] == tuple(days)

    def test_无归档日不代填请求日期(self) -> None:
        """早于首个归档日时不能以查询日期冒充行情日期。"""
        from client.services import pattern_scanner

        with patch.object(pattern_scanner, "_trading_dates_back", return_value=[]), \
             patch.object(pattern_scanner, "fetch_records") as query:
            result = pattern_scanner._load_all_arrays("1900-01-01", 60)

        assert result == ("", {})
        query.assert_not_called()

    def test_实际归档按日期排序并排除缺日与未来数据(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """真实隔离 MySQL 验证乱序、缺日、跨假期以及缺失价格的处理。"""
        from db_config import get_connection
        from client.services import pattern_scanner
        from client.services.db_pool import rows_as_dicts

        with get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT DATABASE()")
            assert cur.fetchone()[0].lower() == "qtrader_test"
            cur.execute(
                "CREATE TEMPORARY TABLE trade_stock_daily (stock_code VARCHAR(20), trade_date DATE,"
                " open_price DECIMAL(10,2), high_price DECIMAL(10,2), low_price DECIMAL(10,2),"
                " close_price DECIMAL(10,2), UNIQUE KEY (stock_code,trade_date))"
            )
            cur.executemany("INSERT INTO trade_stock_daily VALUES (%s,%s,%s,%s,%s,%s)", [
                ("600000.SH", "2026-10-12", 14, 15, 12, 14.36),
                ("600000.SH", "2026-09-30", 11, 12, 10, 11.02),
                ("600000.SH", "2026-10-13", 15, 16, 14, 15.45),
                ("600000.SH", "2026-10-09", 12, 13, 11, 12.01),
                ("000001.SZ", "2026-09-29", 9, 10, 8, 9),
                ("000001.SZ", "2026-09-30", 10, 11, 9, 10),
                ("000001.SZ", "2026-10-12", 11, 12, 10, 11),
            ])

            def query(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
                cur.execute(sql, params)
                return rows_as_dicts(cur)

            def fetch(sql: str, params: tuple[Any, ...]) -> tuple[list[str], list[tuple[Any, ...]]]:
                cur.execute(sql, params)
                return [field[0] for field in cur.description], list(cur.fetchall())

            monkeypatch.setattr(pattern_scanner, "execute_query", query)
            monkeypatch.setattr(pattern_scanner, "fetch_records", fetch)
            day, data = pattern_scanner._load_all_arrays("2026-10-12", 3)

            assert day == "2026-10-12" and set(data) == {"600000.SH"}
            np.testing.assert_array_equal(data["600000.SH"], [
                [11, 12, 14], [12, 13, 15], [10, 11, 12], [11.02, 12.01, 14.36],
            ])
            cur.execute("UPDATE trade_stock_daily SET high_price=NULL WHERE trade_date='2026-10-09'")
            with pytest.raises(ValueError, match="日线价格"):
                pattern_scanner._load_all_arrays("2026-10-12", 3)

    def test_load_all_skips_short_kline(self):
        """_load_all_kline：少于 lookback 根的股票被过滤（patch execute_query）"""
        lookback = 5
        rows = []
        # 足量：6 根
        for i in range(6):
            d = (pd.Timestamp("2026-08-11") - pd.Timedelta(days=6 - i)).strftime("%Y-%m-%d")
            rows.append({"stock_code": "600519.SH", "trade_date": d,
                         "open_price": 10.0 + i, "high_price": 11.0 + i,
                         "low_price": 9.0 + i, "close_price": 10.5 + i})
        # 不足：4 根
        for i in range(4):
            d = (pd.Timestamp("2026-08-11") - pd.Timedelta(days=4 - i)).strftime("%Y-%m-%d")
            rows.append({"stock_code": "000001.SZ", "trade_date": d,
                         "open_price": 5.0 + i, "high_price": 6.0 + i,
                         "low_price": 4.0 + i, "close_price": 5.5 + i})
        fields = ["trade_date", "open_price", "high_price", "low_price", "close_price"]
        groups: dict[str, list] = {}
        for row in reversed(rows):
            groups.setdefault(row["stock_code"], []).append([row[key] for key in fields])
        tuples = [(code, json.dumps(bars)) for code, bars in groups.items()]
        with patch("client.services.pattern_scanner._trading_dates_back",
                   return_value=["2026-08-05", "2026-08-11"]), \
             patch("client.services.pattern_scanner.fetch_records",
                   return_value=(["stock_code", "bars"], tuples)):
            date, data = _load_all_kline("2026-08-11", lookback=lookback)
        assert "600519.SH" in data
        assert "000001.SZ" not in data
        assert date == "2026-08-11"
        assert data["600519.SH"]["close"].tolist() == [11.5, 12.5, 13.5, 14.5, 15.5]

    def test_load_all_uses_trading_day_window(self):
        """取数窗口 = 最近 lookback 个交易日（替代自然日 2.5 倍估算，行数 -60%）"""
        dates = ["2026-06-30", "2026-08-10", "2026-08-11"]
        captured = {}

        def _fake_fetch(sql, params):
            captured["sql"] = sql
            captured["params"] = params
            return (["stock_code", "bars"], [])

        with patch("client.services.pattern_scanner._trading_dates_back",
                   return_value=dates) as m_dates, \
             patch("client.services.pattern_scanner.fetch_records",
                   side_effect=_fake_fetch):
            date, data = _load_all_kline("2026-08-11", lookback=LOOKBACK)

        m_dates.assert_called_once_with(LOOKBACK, ref="2026-08-11")
        assert captured["params"] == (dates[0], "2026-08-11")
        assert date == "2026-08-11"
        assert data == {}

    def test_trading_dates_back_sql(self):
        """_trading_dates_back：走 DISTINCT+LIMIT 只取需要的交易日"""
        from client.services.pattern_scanner import _trading_dates_back
        with patch("client.services.pattern_scanner.execute_query",
                   return_value=[{"trade_date": "2026-08-11"},
                                 {"trade_date": "2026-08-10"}]) as m:
            got = _trading_dates_back(60, ref="2026-08-11")
        sql, params = m.call_args.args[0], m.call_args.args[1]
        assert "DISTINCT trade_date" in sql and "LIMIT" in sql
        assert params == ("2026-08-11", 60)
        assert got == ["2026-08-10", "2026-08-11"]   # 升序返回


# ── 6. 日期归一化 resolve_date ──

class TestResolveDate:
    def test_explicit_date_unchanged(self):
        """显式日期原样返回"""
        assert PatternScanner().resolve_date("2026-08-10") == "2026-08-10"

    def test_none_to_latest(self):
        """None 解析为 trade_stock_daily 最新交易日（保证缓存 key 一致）"""
        with patch("client.services.pattern_scanner.execute_query",
                   return_value=[{"latest": "2026-08-11"}]):
            assert PatternScanner().resolve_date(None) == "2026-08-11"

    def test_none_no_data(self):
        """无数据返回空串"""
        with patch("client.services.pattern_scanner.execute_query", return_value=[]):
            assert PatternScanner().resolve_date(None) == ""


# ── 7. 名称本地查询 fetch_stock_names ──

class TestFetchNames:
    def test_fetch_stock_names(self):
        """本地 MySQL trade_stock 批量查名称（mock execute_query）"""
        rows = [{"stock_code": "600519.SH", "stock_name": "贵州茅台"},
                {"stock_code": "000001.SZ", "stock_name": "平安银行"}]
        with patch("client.services.pattern_scanner.execute_query",
                   return_value=rows) as m:
            names = fetch_stock_names(["600519.SH", "000001.SZ"])
        assert names == {"600519.SH": "贵州茅台", "000001.SZ": "平安银行"}
        # SQL 用 IN 占位符传参
        assert "600519.SH" in m.call_args.args[1]

    def test_fetch_stock_names_empty(self):
        """空代码列表不查库"""
        assert fetch_stock_names([]) == {}
