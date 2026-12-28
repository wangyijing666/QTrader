"""持仓个股「日K × 分时」结合复盘测试（spec 61 Phase 2）

覆盖：
- `daily_metrics`：均线/排列/60日位置/量比/振幅/影线/缺口/收盘位置/量价形态
- `intraday_metrics`：开盘方式/日内高低点时间/收盘 vs VWAP/尾盘方向/量能时段分布/路径/成交密集区
- `combo_pattern`：结合矩阵（趋势健康/顶部预警/超跌反弹/派发嫌疑/缩量回调/中性）
- `key_levels`：支撑在下、压力在上、含 MA/近 20 日极值/VWAP/密集区
- `review_stock_day`：组装 + 计划 verdict 复用 55-SPEC + 落库 + 子项降级 + 分时与日K一致性守卫
- 幂等：`(trade_date, stock_code)` upsert
- API + 任务接线
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import Mock

import pytest

from client.services import stock_review as sr

pytestmark = pytest.mark.unit

DAYS = ["2026-09-23", "2026-09-22", "2026-09-21", "2026-09-18", "2026-09-17"]


def _sessions(last: date, count: int) -> tuple[date, ...]:
    """构造连续开市日期，日线删行不能改变测试日历。"""
    result = []
    while len(result) < count:
        if last.weekday() < 5:
            result.append(last)
        last -= timedelta(days=1)
    return tuple(reversed(result))


def _bars(closes, volumes=None, day_last="2026-09-23"):
    """构造升序日K（最后一天为复盘日）"""
    out = []
    n = len(closes)
    vols = volumes or [1000] * n
    days = _sessions(date.fromisoformat(day_last), n)
    for i, c in enumerate(closes):
        out.append({
            "stock_code": "600756.SH", "trade_date": str(days[i]),
            "open_price": c, "high_price": c * 1.01, "low_price": c * 0.99,
            "close_price": c, "volume": vols[i], "amount": c * vols[i] * 100,
            "stock_name": "浪潮软件", "industry": "IT服务",
        })
    return out


def _intra(prices, times=None, pre_close=None):
    n = len(prices)
    ts = times or [f"{'09' if i < 120 else '13'}{(30 + i) % 60:02d}" for i in range(n)]
    vols = [100] * n
    amts = [p * 100 * 100 for p in prices]
    avg, cv, ca = [], 0, 0.0
    for i in range(n):
        cv += vols[i]
        ca += amts[i]
        avg.append(round(ca / (cv * 100), 3) if cv else 0)
    return {"code": "600756.SH", "pre_close": pre_close or prices[0],
            "times": ts, "prices": prices, "avg_prices": avg,
            "volumes": vols, "amounts": amts, "opens": list(prices),
            "highs": list(prices), "lows": list(prices)}


# ── 日K侧 ────────────────────────────────────────────


class TestDailyMetrics:
    def test_均线与多头排列(self):
        bars = _bars([10.0 + i * 0.1 for i in range(60)])
        m = sr.daily_metrics(bars)
        assert m["ma5"] and m["ma20"] and m["ma60"]
        assert m["ma_state"] == "多头排列"
        assert m["above_ma"] == ["ma5", "ma10", "ma20", "ma60"]

    def test_空头排列(self):
        bars = _bars([20.0 - i * 0.1 for i in range(60)])
        assert sr.daily_metrics(bars)["ma_state"] == "空头排列"

    def test_数据不足时均线为None而不崩(self):
        m = sr.daily_metrics(_bars([10.0, 10.5, 11.0]))
        assert m["ma5"] is None and m["ma20"] is None and m["ma_state"] == "数据不足"

    def test_60日位置分位(self):
        bars = _bars([10.0 + i * 0.1 for i in range(60)])
        m = sr.daily_metrics(bars)
        assert m["pos_60d"] is not None and m["pos_60d"] > 90      # 创新高附近

    def test_量比与放量滞涨(self):
        vols = [1000] * 59 + [3000]
        bars = _bars([10.0] * 59 + [10.02], volumes=vols)
        m = sr.daily_metrics(bars)
        assert m["vol_ratio"] == pytest.approx(3.0, abs=0.05)
        assert m["volume_pattern"] == "放量滞涨"

    def test_缩量回调(self):
        vols = [1000] * 59 + [500]
        bars = _bars([10.0] * 59 + [9.7], volumes=vols)
        assert sr.daily_metrics(bars)["volume_pattern"] == "缩量回调"

    def test_收盘位置与振幅(self):
        bars = _bars([10.0] * 59 + [10.0])
        bars[-1].update({"open_price": 10.0, "high_price": 10.5, "low_price": 9.5,
                         "close_price": 10.4})
        m = sr.daily_metrics(bars)
        assert m["close_position"] == pytest.approx(90.0, abs=0.1)   # (10.4-9.5)/(10.5-9.5)
        assert m["amplitude"] == pytest.approx(10.0, abs=0.1)        # 1.0/10

    def test_影线与缺口(self):
        bars = _bars([10.0] * 59 + [10.0])
        bars[-1].update({"open_price": 10.2, "high_price": 10.4, "low_price": 9.9,
                         "close_price": 10.1})
        m = sr.daily_metrics(bars)
        assert m["gap_pct"] == pytest.approx(2.0, abs=0.05)          # 高开 2%
        assert m["upper_shadow_pct"] > 0 and m["lower_shadow_pct"] > 0

    def test_涨跌幅与5日趋势(self):
        bars = _bars([10.0] * 55 + [10.0, 10.1, 10.2, 10.3, 11.0])
        m = sr.daily_metrics(bars)
        assert m["chg_pct"] == pytest.approx((11.0 / 10.3 - 1) * 100, abs=0.01)
        assert m["trend_5d"] == pytest.approx(10.0, abs=0.1)


# ── 分时侧 ───────────────────────────────────────────


class TestIntradayMetrics:
    def test_真实开盘和分钟内高低点不等于分钟收盘峰谷(self) -> None:
        """首分钟内价格反转、日内极值先后多次出现时，取实际开盘和首次极值。"""
        intra = _intra([10.3, 10.2, 10.1, 10.25], times=["0931", "0932", "0933", "0934"], pre_close=10)
        intra.update({"opens": [9.8, 10.3, 10.2, 10.1], "highs": [10.3, 10.8, 10.5, 10.8],
                      "lows": [9.7, 10.1, 10.0, 9.5]})

        result = sr.intraday_metrics(intra)

        assert (result["open"], result["open_chg"], result["path"]) == (9.8, -2.0, "低开高走")
        assert (result["high"], result["high_time"], result["high_chg"]) == (10.8, "0932", 8.0)
        assert (result["low"], result["low_time"], result["low_chg"]) == (9.5, "0934", -5.0)

    def test_只有分钟收盘时不冒充开盘与最高最低(self) -> None:
        intra = {"times": ["0931", "0932", "0933"], "prices": [10.2, 10.5, 10.1], "pre_close": 10}

        result = sr.intraday_metrics(intra)

        assert result["close"] == 10.1 and "开盘" in result["path"]
        assert all(result[key] is None for key in
                   ("open", "open_chg", "high", "high_time", "high_chg", "low", "low_time", "low_chg"))
        assert result["minute_closes"] == {"first": 10.2, "first_time": "0931", "high": 10.5,
                                           "high_time": "0932", "low": 10.1, "low_time": "0933"}
        assert "分钟收盘" in result["note"] and "不能替代" in result["note"]

    @pytest.mark.parametrize("highs", [[10.4], [10.4, None], [10.4, float("nan")], [10.4, 10.0]])
    def test_最高价列缺失或与收盘冲突不影响真实最低价(self, highs: list[float | None]) -> None:
        intra = _intra([10.1, 10.2], times=["0931", "0932"], pre_close=10)
        intra.update({"highs": highs, "lows": [9.7, 10.1]})

        result = sr.intraday_metrics(intra)

        assert result["high"] is result["high_chg"] is result["high_time"] is None
        assert result["low"] == 9.7 and result["low_time"] == "0931" and result["open"] == 10.1
        assert result["minute_closes"]["high"] == 10.2

    def test_首分钟不是开市时点不能给出日开盘(self) -> None:
        result = sr.intraday_metrics(_intra([10.1, 10.2], times=["1001", "1002"], pre_close=10))

        assert result["open"] is result["open_chg"] is None
        assert result["minute_closes"]["first"] == 10.1

    def test_后续某分钟缺开盘不抹掉首分钟真实开盘(self) -> None:
        intra = _intra([10.1, 10.2], times=["0931", "0932"], pre_close=10)
        intra.update({"opens": [9.8, None], "lows": [9.7, 10.1]})

        result = sr.intraday_metrics(intra)

        assert result["open"] == 9.8 and result["open_chg"] == -2.0
        assert result["high"] == 10.2 and result["low"] == 9.7

    def test_盘后额外记录不计入当日复盘(self) -> None:
        moments = [f"{minute // 60:02d}{minute % 60:02d}"
                   for minute in (*range(571, 691), *range(781, 901), 930)]
        intra = _intra([10.2] * 240 + [11], times=moments, pre_close=10)

        result = sr.intraday_metrics(intra, require_full_session=True)

        assert result["path"] == "分时覆盖不足" and "时段" in result["note"]
        assert result.get("high") is result.get("close") is None

    def test_归档分钟倒序不计算高低开和尾盘(self) -> None:
        moments = [f"{minute // 60:02d}{minute % 60:02d}"
                   for minute in (*range(571, 691), *range(781, 901))]
        intra = _intra([10.2] * len(moments), times=moments[::-1], pre_close=10)

        result = sr.intraday_metrics(intra, require_full_session=True)

        assert result["path"] == "分时覆盖不足" and "顺序" in result["note"]
        assert result.get("open_chg") is result.get("tail_dir") is None

    def test_开盘方式与日内高低点时间(self):
        # 前收 10；09:31 冲高 10.5（最高），13:05 探底 9.8（最低），收 10.2
        prices = [10.2] + [10.5] + [10.0] * 5 + [9.8] + [10.0] * 10 + [10.2] * 5
        times = ["0930", "0931"] + [f"093{i}" for i in range(2, 7)] + ["1305"] \
            + [f"13{i:02d}" for i in range(6, 16)] + [f"14{i:02d}" for i in range(10, 15)]
        m = sr.intraday_metrics(_intra(prices, times=times, pre_close=10.0))
        assert m["open_chg"] == pytest.approx(2.0, abs=0.05)
        assert m["high_time"] == "0931"
        assert m["low_time"] == "1305"
        assert m["high_chg"] == pytest.approx(5.0, abs=0.05)

    def test_收盘vs均价线与尾盘方向(self):
        prices = [10.0] * 10 + [10.05] * 10 + [10.4] * 10
        m = sr.intraday_metrics(_intra(prices, pre_close=10.0))
        assert m["close_vs_vwap"] > 0
        assert m["tail_dir"] > 0
        assert m["path"] in ("低开高走", "平开上行", "单边上行")

    def test_量能时段分布(self):
        prices = [10.0] * 20
        intra = _intra(prices, pre_close=10.0)
        intra["amounts"] = [100.0] * 2 + [1.0] * 18       # 前两根占绝对多数
        m = sr.intraday_metrics(intra)
        assert m["head_amt_ratio"] is not None and m["head_amt_ratio"] > 0.5

    def test_高开低走路径(self):
        prices = [10.5] + [10.4] * 5 + [10.0] * 10 + [9.9] * 5
        m = sr.intraday_metrics(_intra(prices, pre_close=10.0))
        assert m["open_chg"] > 0 and m["tail_dir"] < 0
        assert m["path"] == "高开低走"

    def test_成交密集区(self):
        prices = [10.0] * 5 + [10.5] * 10 + [10.1] * 5
        m = sr.intraday_metrics(_intra(prices, pre_close=10.0))
        lo, hi = m["dense_zone"]
        assert lo <= 10.5 <= hi

    def test_空分时不崩(self):
        m = sr.intraday_metrics({})
        assert m["close_vs_vwap"] is None and m["path"] == "无分时数据"


# ── 结合矩阵 ─────────────────────────────────────────


class TestComboPattern:
    def _d(self, state="多头排列", vpat="常态", pos=70.0):
        return {"ma_state": state, "volume_pattern": vpat, "pos_60d": pos}

    def _i(self, vwap=1.0, tail=0.5, path="低开高走"):
        return {"close_vs_vwap": vwap, "tail_dir": tail, "path": path}

    def test_趋势健康(self):
        pat, why = sr.combo_pattern(self._d(), self._i())
        assert pat == "趋势健康" and why

    def test_顶部预警_多头但分时走弱(self):
        pat, _ = sr.combo_pattern(self._d(), self._i(vwap=-0.8, tail=-0.6, path="高开低走"))
        assert pat == "顶部预警"

    def test_超跌反弹_空头但分时走强(self):
        pat, _ = sr.combo_pattern(self._d(state="空头排列"), self._i(vwap=0.6, tail=0.4))
        assert pat == "超跌反弹"

    def test_派发嫌疑_放量滞涨优先(self):
        pat, _ = sr.combo_pattern(self._d(vpat="放量滞涨"), self._i(vwap=0.5, tail=0.5))
        assert pat == "派发嫌疑"

    def test_缩量回调(self):
        pat, _ = sr.combo_pattern(self._d(vpat="缩量回调", state="缠绕"), self._i(vwap=-0.1, tail=0.1))
        assert pat == "缩量回调"

    def test_中性观望(self):
        pat, _ = sr.combo_pattern(self._d(state="缠绕", vpat="常态"), self._i(vwap=0.0, tail=0.0))
        assert pat == "中性观望"

    def test_无分时数据时按日K定性(self):
        pat, why = sr.combo_pattern(self._d(vpat="放量滞涨"), {"close_vs_vwap": None})
        assert pat == "派发嫌疑" and why


# ── 关键价位 ─────────────────────────────────────────


class TestKeyLevels:
    def test_支撑在下压力在上(self):
        bars = _bars([10.0 + i * 0.05 for i in range(60)])
        daily = sr.daily_metrics(bars)
        intra = sr.intraday_metrics(_intra([13.0] * 20, pre_close=13.0))
        lv = sr.key_levels(daily, intra, bars[-1])
        assert all(x["price"] < bars[-1]["close_price"] for x in lv["support"])
        assert all(x["price"] > bars[-1]["close_price"] for x in lv["resistance"])
        assert lv["support"] and lv["resistance"]
        assert all("label" in x and "price" in x for x in lv["support"])

    def test_支撑按由近到远排序(self):
        bars = _bars([10.0 + i * 0.05 for i in range(60)])
        lv = sr.key_levels(sr.daily_metrics(bars), {}, bars[-1])
        prices = [x["price"] for x in lv["support"]]
        assert prices == sorted(prices, reverse=True)

    def test_无数据不崩(self):
        lv = sr.key_levels({}, {}, {})
        assert lv["support"] == [] and lv["resistance"] == []


# ── 组装 / 落库 ──────────────────────────────────────


def _fake_db(plans, bars_by_code, intra_by_code):
    def _q(sql: str, params: tuple = ()):
        norm = " ".join(sql.split())
        if "FROM trade_plan" in norm:
            return plans
        if "FROM trade_stock_daily d" in norm:
            want = set(params[:-2]) if "BETWEEN" in norm else set(params[:-1])
            return [b for c, rows in bars_by_code.items() for b in rows
                    if not want or c in want]
        if "MAX(trade_date)" in norm:
            return [{"d": "2026-09-23"}]
        if "FROM review_stock_daily" in norm:
            return []
        return []
    return _q


def _plan(code: str = "600756.SH") -> dict:
    import json
    from datetime import datetime

    return {"id": 1, "stock_code": code, "trace_id": "trace-review",
            "confirmed_at": datetime(2026, 9, 22, 15), "effective_until": datetime(2026, 9, 25, 15),
            "body": json.dumps({"stock_name": "浪潮软件", "plan_json": {"conditions_version": 1,
                               "take_profit": [], "add_plan": [], "stop_loss": [
                                   {"condition_id": "stop_loss-1", "kind": "price_threshold",
                                    "direction": "at_or_below", "price": "13.0",
                                    "condition": "价格低于 13 元", "action": "复核"}]}})}


class TestReviewStockDay:
    @pytest.fixture(autouse=True)
    def _calendar(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from client.services import report_dates

        def window(end: date, count: int, *, now: datetime) -> tuple[date, ...]:
            return _sessions(end, count)

        monkeypatch.setattr(report_dates, "closed_trade_window", window)

    @staticmethod
    def _review(bars: list[dict]) -> dict:
        return sr.review_stock_day(DAYS[0], ["600756.SH"], save=False, plan_review={"items": []},
                                   query_fn=_fake_db([], {"600756.SH": bars}, {}),
                                   fetch_intraday=lambda *_: {})

    def test_缺失前收不能跨日算涨跌和量比(self) -> None:
        bars = _bars([10.0] * 59 + [11.0])
        bars.pop(-2)

        result = self._review(bars)

        daily = result["items"][0]["daily"]
        assert daily["as_of"] == DAYS[0] and daily["close"] == 11.0
        assert daily["prev_date"] == DAYS[1] and daily["prev_close"] is None
        assert daily["missing_dates"] == [DAYS[1]] and daily["no_trade_dates"] == []
        assert daily["chg_pct"] is daily["vol_ratio"] is daily["amplitude"] is daily["gap_pct"] is None
        assert daily["trend_5d"] is daily["ma5"] is daily["pos_60d"] is None
        assert daily["note"] and result["warnings"]

    def test_有明确零成交不解释为缺档或有量平盘(self) -> None:
        bars = _bars([10.0] * 59 + [11.0])
        bars[-2].update(high_price=10.0, low_price=10.0, volume=0, amount=0)

        result = self._review(bars)

        daily = result["items"][0]["daily"]
        assert daily["missing_dates"] == [] and daily["no_trade_dates"] == [DAYS[1]]
        assert daily["prev_close"] is daily["chg_pct"] is daily["vol_ratio"] is None
        assert "无成交" in daily["note"] and "停牌" not in daily["note"]

    def test_中间坏记录只影响依赖它的窗口(self) -> None:
        bars = _bars([10.0] * 59 + [11.0])
        bars[-6]["high_price"] = 0.0

        result = self._review(bars)

        daily = result["items"][0]["daily"]
        assert daily["invalid_dates"] == [bars[-6]["trade_date"]]
        assert daily["ma5"] == 10.2 and daily["chg_pct"] == 10.0
        assert daily["trend_5d"] is daily["vol_ratio"] is daily["ma10"] is daily["win60_high"] is None
        assert all("60日" not in item["label"] for item in result["items"][0]["levels"]["resistance"])

    def test_完整样本保留各窗口及首尾日期(self) -> None:
        bars = _bars([10.0] * 59 + [11.0])

        result = self._review(bars)

        daily = result["items"][0]["daily"]
        assert daily["missing_dates"] == daily["no_trade_dates"] == daily["invalid_dates"] == []
        assert daily["trend_5d"] == daily["trend_20d"] == 10.0 and daily["vol_ratio"] == 1.0
        assert daily["ma60"] == pytest.approx(10.017) and daily["pos_60d"] is not None

    def test_当日零成交不出虚假方向和支撑位(self) -> None:
        bars = _bars([10.0] * 60)
        bars[-1].update(high_price=10.0, low_price=10.0, volume=0, amount=0)

        result = self._review(bars)

        item = result["items"][0]
        assert item["pattern"] == "当日无成交" and not item["levels"]
        assert item["daily"]["no_trade_dates"] == [DAYS[0]]
        assert item["daily"].get("chg_pct") is None and result["warnings"]

    def _setup(self, monkeypatch):
        saved: list = []
        monkeypatch.setattr(sr, "save_stock_reviews",
                            lambda rows, **k: saved.append(rows) or len(rows))
        return saved

    def test_组装日K与分时及计划verdict(self, monkeypatch):
        saved = self._setup(monkeypatch)
        bars = _bars([13.0] * 59 + [13.8])
        bars[-1].update({"high_price": 14.06, "low_price": 13.79, "open_price": 13.9, "trade_date": "2026-09-23"})
        r = sr.review_stock_day("2026-09-23",
                                query_fn=_fake_db([_plan()], {"600756.SH": bars}, {}),
                                fetch_intraday=lambda codes, day: {
                                    "600756.SH": _intra([13.9] * 10 + [13.85] * 10,
                                                        pre_close=14.08) | {"code": "600756.SH", "date": "20260923"}})
        assert r["date"] == "2026-09-23" and r["reviewed"] == 1
        it = r["items"][0]
        assert it["stock_code"] == "600756.SH"
        assert it["daily"]["ma_state"]
        assert it["intraday"]["path"]
        assert it["pattern"]
        assert it["plan_verdict"] in ("triggered", "deviation", "not_triggered", "no_data")
        assert saved and saved[0][0]["stock_code"] == "600756.SH"

    def test_计划结论不使用个股页前复权日K(self, monkeypatch):
        """日K低于阈值也不能替代有效区间内的实际价格证据。"""
        self._setup(monkeypatch)
        bars = _bars([13.0] * 59 + [12.6])
        bars[-1].update({"high_price": 13.1, "low_price": 12.5, "open_price": 13.0})
        r = sr.review_stock_day("2026-09-23",
                                query_fn=_fake_db([_plan()], {"600756.SH": bars}, {}),
                                fetch_intraday=lambda codes, day: {})
        assert r["items"][0]["plan_verdict"] == "no_data"

    def test_错日分时末价相同也拒绝(self, monkeypatch):
        """分时按证券和成交日期核验。"""
        self._setup(monkeypatch)
        bars = _bars([13.0] * 59 + [13.8])
        r = sr.review_stock_day("2026-09-23",
                                query_fn=_fake_db([_plan()], {"600756.SH": bars}, {}),
                                fetch_intraday=lambda codes, day: {
                                    "600756.SH": _intra([13.8] * 20, pre_close=13.0) | {
                                        "code": "600756.SH", "date": "20260922"}})
        it = r["items"][0]
        assert it["intraday"]["path"] == "无分时数据"
        assert any("分时" in w for w in r["warnings"])

    def test_通达信分时只有片段时报告实际覆盖(self, monkeypatch):
        self._setup(monkeypatch)
        bars = _bars([13.0] * 59 + [13.8])
        partial = _intra([13.85] * 10 + [13.8] * 10, pre_close=13.9) | {
            "code": "600756.SH", "date": "20260923", "source": "tdx_file"}
        r = sr.review_stock_day("2026-09-23",
                                query_fn=_fake_db([_plan()], {"600756.SH": bars}, {}),
                                fetch_intraday=lambda codes, day: {"600756.SH": partial},
                                require_full_session=True)
        it = r["items"][0]
        assert it["intraday"]["path"] == "分时覆盖不足"
        assert it["intraday"]["bars"] == 20
        assert "high" not in it["intraday"]
        assert "09:30 至 09:49" in it["intraday"]["note"]
        assert "19/240" in it["intraday"]["note"]

    def test_无日K时降级不崩(self, monkeypatch):
        self._setup(monkeypatch)
        r = sr.review_stock_day("2026-09-23",
                                query_fn=_fake_db([_plan()], {}, {}),
                                fetch_intraday=lambda codes, day: {})
        assert r["items"][0]["pattern"] == "无日K数据" or r["items"][0]["daily"] == {}

    def test_分时抓取失败降级(self, monkeypatch):
        self._setup(monkeypatch)
        bars = _bars([13.0] * 59 + [13.8])

        def _boom(codes, day):
            raise RuntimeError("qmt down")

        r = sr.review_stock_day("2026-09-23",
                                query_fn=_fake_db([_plan()], {"600756.SH": bars}, {}),
                                fetch_intraday=_boom)
        assert r["reviewed"] == 1
        assert r["items"][0]["daily"]
        assert r["warnings"]

    def test_无计划则reviewed为0(self, monkeypatch):
        self._setup(monkeypatch)
        r = sr.review_stock_day("2026-09-23",
                                query_fn=_fake_db([], {}, {}),
                                fetch_intraday=lambda codes, day: {})
        assert r["reviewed"] == 0 and r["items"] == []

    def test_无交易日返回error(self):
        r = sr.review_stock_day(query_fn=lambda *a, **k: [])
        assert "error" in r


class TestStockStore:
    def test_保存走upsert(self, monkeypatch):
        writes: list = []
        import client.services.db_pool as db
        monkeypatch.setattr(db, "execute_write",
                            lambda sql, params=None: writes.append(" ".join(sql.split()).upper()) or 1)
        n = sr.save_stock_reviews([{"trade_date": "2026-09-23", "stock_code": "600756.SH",
                                    "daily_json": "{}", "intraday_json": "{}",
                                    "levels_json": "{}", "pattern": "趋势健康",
                                    "plan_verdict": "not_triggered", "narrative": ""}])
        assert n == 1 and "ON DUPLICATE KEY UPDATE" in writes[0]

    def test_读取解析(self):
        import json
        row = {"trade_date": "2026-09-23", "stock_code": "600756.SH", "stock_name": "浪潮软件",
               "industry": "IT服务", "daily_json": json.dumps({"ma_state": "多头排列"}),
               "intraday_json": json.dumps({"path": "低开高走"}),
               "levels_json": json.dumps({"support": [], "resistance": []}),
               "pattern": "趋势健康", "plan_verdict": "not_triggered", "narrative": "n",
               "created_at": "2026-09-23 15:50:00"}
        got = sr.get_stock_reviews("2026-09-23", query_fn=lambda *a, **k: [row])
        assert got["date"] == "2026-09-23"
        assert got["items"][0]["daily"]["ma_state"] == "多头排列"
        assert got["items"][0]["industry"] == "IT服务"

    def test_读取无数据不抛(self):
        got = sr.get_stock_reviews(query_fn=lambda *a, **k: [])
        assert got["date"] is None and got["items"] == []


# ── 接线 ─────────────────────────────────────────────


class TestWiring:
    def test_蓝图已在create_app注册(self):
        from client.app.server import create_app
        app = create_app()
        rules = {str(r) for r in app.url_map.iter_rules()}
        for path in ("/api/local/review/stocks", "/api/local/review/stocks/run"):
            assert path in rules, f"{path} 未在 create_app 中注册"

    def test_手动预览按同日计划结果串接个股复盘(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """手动预览把已核对的计划交给个股复盘，不写入归档。"""
        from flask import Flask
        from client.app.review_api import review_bp
        from client.services import market_review, plan_review

        day = "2026-09-23"
        plans = {"date": day, "items": [{"verdict": "not_triggered"}],
                 "reviewed": 1, "saved": 0, "by_verdict": {"not_triggered": 1}}
        read_plans = Mock(return_value=plans)
        stocks = Mock(return_value={"date": day, "reviewed": 1})
        monkeypatch.setattr(plan_review, "review_day", read_plans)
        monkeypatch.setattr(market_review, "review_market_day", Mock(return_value={"date": day}))
        monkeypatch.setattr(sr, "review_stock_day", stocks)
        app = Flask(__name__)
        app.register_blueprint(review_bp, url_prefix="/api/local/review")

        response = app.test_client().post(f"/api/local/review/run?date={day}&narrate=1")

        assert response.status_code == 200
        assert response.get_json()["data"]["stocks"] == {"date": day, "reviewed": 1}
        read_plans.assert_called_once_with(day, save=False)
        stocks.assert_called_once_with(day, save=False, narrate=True, plan_review=plans)

    def test_复用plan_review的verdict不重写解析(self):
        from pathlib import Path
        src = Path("client/services/stock_review.py").read_text(encoding="utf-8")
        assert "review_day" in src
        assert "parse_plan_triggers" not in src      # 单一真源：不自己解析计划条件
