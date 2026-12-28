"""大盘 + 板块复盘测试（spec 61 Phase 1）

覆盖：
- `limit_pct_for` 四类：主板 10 / 创业板与科创 20 / **ST 5** / **北交所 30**（实测库内 208 只 ST）
- `compute_breadth`：涨跌家数、中位数、等权、|涨跌|≥5%、成交额 5 日对比、停牌/新股剔除
- `compute_sentiment`：涨停/跌停/炸板（high 触板但收盘未封）、**连板高度跨日**、昨日对比与趋势
- `compute_sectors`：行业等权涨幅、上涨家数占比、5 日动量、龙头（涨幅最大）、排名与 top/bottom
- `tone_of`：五态（普涨/普跌/结构分化/**指数失真**/缩量整理）
- `read_index_daily`：QMT get_kline 落地 `review_index_daily` 且幂等；日期无匹配不写
- `review_market_day`：组装 + 落库 + **子项异常降级不整条失败**（errors 留痕）
- `save_market_review` / `get_market_review` / `market_review_dates`：主键幂等、无数据不抛
- `narrate_market`：LLM 不可用/异常 → 空串（不抛、不阻断）
- API 三端点 + **断言已在 create_app 注册**（55-SPEC 教训：写完 API 忘接线）
- 定时任务 `plan_review` 串接市场复盘
"""
from __future__ import annotations

import json
from datetime import date, datetime

import pytest

from client.services import market_review as mr

pytestmark = pytest.mark.unit

DAYS = ["2026-09-23", "2026-09-22", "2026-09-21", "2026-09-18",
        "2026-09-17", "2026-09-16", "2026-09-15", "2026-09-14"]


@pytest.fixture(autouse=True)
def _核验交易日(monkeypatch: pytest.MonkeyPatch) -> None:
    """采用独立日历，删掉一条测试日线只制造行情缺口，不会改变开市日。"""
    from client.services import report_dates

    def window(end: date, count: int, *, now: datetime) -> tuple[date, ...]:
        days = [date.fromisoformat(d) for d in reversed(DAYS) if d <= str(end)]
        return tuple(days[-count:])

    monkeypatch.setattr(report_dates, "closed_trade_window", window)


# ── 假 DB ────────────────────────────────────────────


class FakeDB:
    """按 SQL 片段分发的假查询函数（沿用 test_plan_review 的约定：查询函数可注入）"""

    def __init__(self, closes, meta=None, highs=None, amounts=None, days=None,
                 index_rows=None, market_rows=None, boom_on=()):
        self.closes = closes                  # {day: {code: close}}
        self.days = days or [d for d in DAYS if d in closes]
        self.meta = meta or {}                # {code: (name, industry)}
        self.highs = highs or {}
        self.amounts = amounts or {}
        self.volumes: dict[str, dict[str, float]] = {}
        self.index_rows = index_rows or []
        self.market_rows = market_rows or []
        self.boom_on = tuple(boom_on)
        self.sqls: list[str] = []

    # 对外接口
    def __call__(self, sql: str, params: tuple = ()):
        norm = " ".join(sql.split())
        self.sqls.append(norm)
        for key in self.boom_on:
            if key in norm:
                raise RuntimeError(f"boom on {key}")
        if "FROM review_market_daily" in norm:
            return list(self.market_rows)
        if "FROM review_index_daily" in norm:
            return list(self.index_rows)
        if "COUNT(DISTINCT trade_date)" in norm:
            day = str(params[0])
            return [{"n": sum(1 for d in self.days if d > day)}]
        if "SELECT stock_code, trade_date, close_price" in norm:
            lo, hi = str(params[0]), str(params[1])
            out = []
            for d in self.days:
                if lo <= d <= hi:
                    out += [{"stock_code": c, "trade_date": d, "close_price": v,
                             "open_price": v, "high_price": self.highs.get(d, {}).get(c, v), "low_price": v,
                             "volume": self.volumes.get(d, {}).get(c, 1000),
                             "amount": self.amounts.get(d, {}).get(c, 0.0)}
                            for c, v in (self.closes.get(d) or {}).items()]
            return out
        if "WHERE d.trade_date = %s" in norm:
            day = str(params[0])
            out = []
            for c, close in (self.closes.get(day) or {}).items():
                name, industry = self.meta.get(c, ("", ""))
                out.append({"stock_code": c, "open_price": close, "high_price":
                            (self.highs.get(day) or {}).get(c, close),
                            "low_price": close, "close_price": close,
                            "volume": self.volumes.get(day, {}).get(c, 1000),
                            "amount": (self.amounts.get(day) or {}).get(c, 0.0),
                            "stock_name": name, "industry": industry})
            return out
        if "close_price FROM trade_stock_daily WHERE trade_date = %s" in norm:
            day = str(params[0])
            return [{"stock_code": c, "close_price": v}
                    for c, v in (self.closes.get(day) or {}).items()]
        if "MAX(trade_date) AS d FROM trade_stock_daily WHERE trade_date <" in norm:
            day = str(params[0])
            prev = [d for d in self.days if d < day]
            return [{"d": prev[0] if prev else None}]
        if "MAX(trade_date)" in norm:
            return [{"d": self.days[0] if self.days else None}]
        return []


def _db_one(code="600519.SH", prev=10.0, close=11.0, name="贵州茅台", industry="白酒",
            high=None, amount=1.0e8, **over):
    """单只股票的极简库：前一交易日 + 复盘日（`**over` 透传给 FakeDB，如 boom_on）"""
    closes = {DAYS[1]: {code: prev}, DAYS[0]: {code: close}}
    highs = {DAYS[0]: {code: high if high is not None else close}}
    amounts = {DAYS[0]: {code: amount}, DAYS[1]: {code: amount}}
    return FakeDB(closes, meta={code: (name, industry)}, highs=highs, amounts=amounts, **over)


# ── 涨跌停口径 ───────────────────────────────────────


class TestLimitPct:
    def test_主板10(self):
        assert mr.limit_pct_for("600519.SH") == 10.0
        assert mr.limit_pct_for("002409.SZ") == 10.0

    def test_创业板与科创20(self):
        assert mr.limit_pct_for("300750.SZ") == 20.0
        assert mr.limit_pct_for("688111.SH") == 20.0

    @pytest.mark.parametrize("code", ["302132.SZ", "309799.SZ"])
    def test_创业板扩展代码按两成封板(self, code: str) -> None:
        """创业板改码后，涨跌一成仍未封板。"""
        assert mr.limit_up_price(10.0, code) == 12.0
        assert mr.limit_down_price(10.0, code) == 8.0
        assert mr._hit_limit_up(12.0, 10.0, code) and not mr._hit_limit_up(11.0, 10.0, code)
        assert mr._hit_limit_down(8.0, 10.0, code) and not mr._hit_limit_down(9.0, 10.0, code)

    def test_北交所30(self):
        assert mr.limit_pct_for("830799.BJ") == 30.0

    def test_主板ST为5(self):
        """实测库内 208 只 ST —— 主板 ST 是 5%"""
        assert mr.limit_pct_for("600519.SH", "ST某某") == 5.0
        assert mr.limit_pct_for("600519.SH", "*ST某某") == 5.0

    def test_创业板与科创的ST仍是20(self):
        """修正（真 bug）：早期让 ST 优先于板块 → 创业板/科创板 ST 被判 5%，
        实测后果是创业板/科创板 ST 股只要跌 5% 就被误判跌停
        （复盘跌停 20 家 vs 行情页 13 家，多出的 7 家里 3 只是创业板/科创板 ST）。
        注册制下创业板(30)/科创板(688/689) 股票含 ST 的涨跌幅仍为 20%。"""
        assert mr.limit_pct_for("300750.SZ", "ST某某") == 20.0
        assert mr.limit_pct_for("300338.SZ", "*ST开元") == 20.0
        assert mr.limit_pct_for("688121.SH", "*ST卓然") == 20.0
        assert mr.limit_pct_for("830799.BJ", "ST某某") == 30.0

    def test_ST仅认前缀(self):
        """名称里含 ST 但非前缀 → 按板块规则"""
        assert mr.limit_pct_for("600519.SH", "某ST化") == 10.0

    def test_涨停价四舍五入两位(self):
        assert mr.limit_up_price(9.09, "600519.SH") == 10.0        # 9.09*1.1=9.999 → 10.00
        assert mr.limit_down_price(9.09, "600519.SH") == 8.18      # 9.09*0.9=8.181 → 8.18

    def test_封板判定不看名字(self):
        """封板判定以"是否恰好落在合法限幅价上"为准，对过期 ST 名不敏感。

        实测 2026-09-23：5 只带 *ST/ST 名的股票当日 +6.0%（既非 5% 也非 10% 限幅）
        → 名字已过期；按名字套 5% 会误判涨停（复盘 56 vs 行情页 51）。"""
        # 20.84 → 22.09 是 +6.0%，不是任何合法限幅 → 不得算涨停（旧实现按 ST 5% 算成涨停）
        assert mr._hit_limit_up(22.09, 20.84, "000838.SZ", "*ST发展") is False
        # 真 ST 封板：20.84 → 21.88（+5%，恰好落档）→ 算涨停
        assert mr._hit_limit_up(21.88, 20.84, "000838.SZ", "*ST发展") is True
        # 主板 +10% 恰好落档
        assert mr._hit_limit_up(11.0, 10.0, "600519.SH") is True
        # 创业板 +20% 恰好落档；+10% 不算（未封板）
        assert mr._hit_limit_up(12.0, 10.0, "300750.SZ") is True
        assert mr._hit_limit_up(11.0, 10.0, "300750.SZ") is False
        # 差一分钱不算封板
        assert mr._hit_limit_up(10.98, 10.0, "600519.SH") is False
        # 跌停对称
        assert mr._hit_limit_down(9.0, 10.0, "600519.SH") is True
        assert mr._hit_limit_down(9.02, 10.0, "600519.SH") is False


# ── 广度 ─────────────────────────────────────────────


class TestReviewSamples:
    """同日广度、情绪、行业及量能均按实际日历和沪深京股票范围计算。"""

    @staticmethod
    def _mixed() -> FakeDB:
        codes = ["600519.SH", "302132.SZ", "920992.BJ", "510300.SH", "899050.BJ"]
        closes = {day: dict.fromkeys(codes, 10.0) for day in DAYS}
        closes[DAYS[0]] = dict(zip(codes, [11.0, 12.0, 7.0, 11.0, 13.0]))
        amounts = {day: dict(zip(codes, [100, 200, 300, 400, 500])) for day in DAYS}
        amounts[DAYS[0]] = dict(zip(codes, [200, 400, 600, 400, 500]))
        return FakeDB(closes, meta={c: ("样本", "甲") for c in codes}, amounts=amounts)

    def test_三项及历史量能均排除基金指数(self) -> None:
        db = self._mixed()

        result = mr.review_market_day(DAYS[0], query_fn=db, save=False)

        assert result["errors"] == []
        for part in ("breadth", "sentiment", "sectors"):
            item = result[part]
            assert item["source"] == "通达信日线归档" and item["universe"] == "沪深京A股"
            assert item["date"] == DAYS[0] and item["prev_date"] == DAYS[1]
            assert item["sample_count"] == 3
            assert item["missing_dates"] == []
        breadth, sentiment = result["breadth"], result["sentiment"]
        assert (breadth["total"], breadth["up"], breadth["down"], breadth["flat"]) == (3, 2, 1, 0)
        assert breadth["excluded_non_stock"] == 2 and breadth["excluded"] == 0
        assert breadth["limit_up"] == sentiment["limit_up"] == 2
        assert breadth["limit_down"] == sentiment["limit_down"] == 1
        assert sentiment["streak_truncated"] is False
        assert breadth["amount_total"] == 1200 and breadth["amount_valid_count"] == 3
        assert breadth["amount_ma5"] == 600 and breadth["amount_ratio"] == 2
        assert breadth["amount_ma5_dates"] == DAYS[1:6]
        sector, = result["sectors"]["ranking"]
        assert sector["n"] == 3 and sector["amount"] == 1200
        assert sector["chg"] == sector["momentum_5d"] == 0
        assert sector["leader_code"] == "302132.SZ"
        assert sum("SELECT stock_code, trade_date, close_price" in sql for sql in db.sqls) == 1
        assert sum("WHERE d.trade_date = %s" in sql for sql in db.sqls) == 1

    @pytest.mark.parametrize("invalid", [0, -1, float("inf"), float("nan")])
    def test_无效量价不算作涨停或平盘(self, invalid: float) -> None:
        db = self._mixed()
        db.volumes[DAYS[0]] = {"600519.SH": invalid}
        db.closes[DAYS[0]]["302132.SZ"] = invalid
        db.highs[DAYS[0]] = {"302132.SZ": 12.0}

        review = mr.review_market_day(DAYS[0], query_fn=db, save=False)

        assert not review["errors"]
        b, s = review["breadth"], review["sentiment"]
        assert b["total"] == s["sample_count"] == 1 and b["excluded"] == 2
        assert b["amount_total"] == 600 and b["amount_valid_count"] == 1
        assert b["limit_up"] == s["limit_up"] == s["broken"] == 0
        assert b["limit_down"] == s["limit_down"] == 1
        assert review["sectors"]["ranking"][0]["n"] == 1
        json.dumps(review, allow_nan=False)

    def test_缺前交易日不拿更早日线补前收(self) -> None:
        db = self._mixed()
        db.days.remove(DAYS[1])

        review = mr.review_market_day(DAYS[0], query_fn=db, save=False)

        b, s = review["breadth"], review["sentiment"]
        assert b["total"] == 0 and b["excluded"] == 3 and b["prev_date"] == DAYS[1]
        assert b["up_ratio"] is b["median_chg"] is b["amount_ma5"] is b["amount_ratio"] is None
        assert s["limit_up"] is s["prev_limit_up"] is s["trend"] is None
        assert review["sectors"]["ranking"] == []
        assert review["tone"] == "未知" and "缺" in review["tone_reason"]

    def test_缺中间交易日仍可看昨日涨跌但不能算五日指标(self) -> None:
        db = self._mixed()
        db.days.remove(DAYS[2])

        review = mr.review_market_day(DAYS[0], query_fn=db, save=False)

        b, s = review["breadth"], review["sentiment"]
        assert b["total"] == 3 and b["amount_total"] == 1200
        assert b["amount_ma5"] is b["amount_ratio"] is None
        assert b["amount_ma5_dates"] == DAYS[1:6]
        assert s["limit_up"] == 2 and s["prev_limit_up"] is s["trend"] is None
        assert s["max_streak"] == 1 and s["streak_truncated"] is True
        for part in ("breadth", "sentiment", "sectors"):
            assert review[part]["missing_dates"] == [DAYS[2]]
        assert review["sectors"]["ranking"][0]["momentum_5d"] is None
        assert "均值的 0%" not in review["tone_reason"]

    def test_缺成交额不补零且不妨碍价格统计(self) -> None:
        db = self._mixed()
        db.amounts[DAYS[0]] = {"600519.SH": float("nan"), "302132.SZ": -1, "920992.BJ": None}

        review = mr.review_market_day(DAYS[0], query_fn=db, save=False)

        b = review["breadth"]
        assert b["total"] == 3 and b["amount_valid_count"] == 0
        assert b["amount_total"] is b["amount_ratio"] is None
        assert review["sectors"]["ranking"][0]["amount"] is None
        json.dumps(review, allow_nan=False)

    def test_非交易日和无当日归档禁止借用旧日或写库(self) -> None:
        db = self._mixed()
        db.closes.pop(DAYS[0])

        for day in ("2026-09-19", DAYS[0]):
            result = mr.review_market_day(day, query_fn=db, save=False)

            assert result["error"] and result["date"] == day
            assert not result.get("breadth")

    def test_无有效昨日比较时不把零家当作昨日涨停结论(self) -> None:
        db = self._mixed()
        db.volumes[DAYS[2]] = dict.fromkeys(db.closes[DAYS[2]], 0)

        sentiment = mr.compute_sentiment(DAYS[0], query_fn=db)

        assert sentiment["limit_up"] == 2
        assert sentiment["prev_limit_up"] is sentiment["trend"] is None

    def test_行情查询失败保留指数和错误且不覆盖归档(self, monkeypatch: pytest.MonkeyPatch) -> None:
        db = _db_one(boom_on=("WHERE d.trade_date",), index_rows=[{"index_code": "000001.SH",
                                                                  "close_price": 3200.0}])
        writes = []
        monkeypatch.setattr(mr, "save_market_review", writes.append)

        review = mr.review_market_day(DAYS[0], query_fn=db)

        assert review["indices"][0]["close"] == 3200.0
        assert review["errors"] and review["tone"] == "未知"
        assert not writes


class TestBreadth:
    def test_涨跌家数与中位数等权(self):
        closes = {DAYS[1]: {"600001.SH": 10.0, "600002.SH": 10.0, "600003.SH": 10.0},
                  DAYS[0]: {"600001.SH": 11.0, "600002.SH": 9.8, "600003.SH": 10.0}}
        db = FakeDB(closes, meta={"600001.SH": ("甲", "X"), "600002.SH": ("乙", "X"), "600003.SH": ("丙", "Y")},
                    amounts={DAYS[0]: {"600001.SH": 1e8, "600002.SH": 1e8, "600003.SH": 1e8}})
        b = mr.compute_breadth(DAYS[0], query_fn=db)
        assert b["total"] == 3 and b["up"] == 1 and b["down"] == 1 and b["flat"] == 1
        assert b["gt5"] == 1 and b["lt_minus5"] == 0
        assert b["median_chg"] == 0.0
        assert b["up_ratio"] == pytest.approx(1 / 3, abs=1e-3)
        assert b["equal_weight_chg"] == pytest.approx((10 + (-2) + 0) / 3, abs=1e-3)

    def test_中位数抗指数失真(self):
        """5 只里 2 只涨停、3 只小跌 → 中位数为负，等权为正（这正是"指数失真"的判据）"""
        codes = [f"60000{i}.SH" for i in range(1, 6)]
        closes = {DAYS[1]: dict.fromkeys(codes, 10.0),
                  DAYS[0]: dict(zip(codes, [11.0, 11.0, 9.9, 9.9, 9.9]))}
        db = FakeDB(closes, meta={code: (name, "X") for code, name in zip(codes, "ABCDE")})
        b = mr.compute_breadth(DAYS[0], query_fn=db)
        assert b["median_chg"] < 0 < b["equal_weight_chg"]
        assert b["limit_up"] == 2

    def test_涨停按ST5percent(self):
        db = _db_one(code="600519.SH", prev=10.0, close=10.5, name="ST某某", industry="白酒")
        b = mr.compute_breadth(DAYS[0], query_fn=db)
        assert b["limit_up"] == 1

    def test_涨停按创业板20percent(self):
        db = _db_one(code="300750.SZ", prev=10.0, close=12.0, name="宁德时代", industry="电池")
        assert mr.compute_breadth(DAYS[0], query_fn=db)["limit_up"] == 1
        db2 = _db_one(code="300750.SZ", prev=10.0, close=11.0, name="宁德时代", industry="电池")
        assert mr.compute_breadth(DAYS[0], query_fn=db2)["limit_up"] == 0

    def test_停牌与新股剔除(self):
        closes = {DAYS[1]: {"600001.SH": 10.0, "600002.SH": 10.0},
                  DAYS[0]: {"600001.SH": 11.0, "600002.SH": 0.0}}
        db = FakeDB(closes, meta={"600001.SH": ("甲", "X"), "600002.SH": ("乙", "X")})
        b = mr.compute_breadth(DAYS[0], query_fn=db)
        assert b["total"] == 1 and b["excluded"] == 1

    def test_成交额5日对比(self):
        amounts = {d: {"600001.SH": 1.0e8} for d in DAYS}
        amounts[DAYS[0]] = {"600001.SH": 2.0e8}
        closes = {d: {"600001.SH": 10.0} for d in DAYS}
        db = FakeDB(closes, meta={"600001.SH": ("甲", "X")}, amounts=amounts)
        b = mr.compute_breadth(DAYS[0], query_fn=db)
        assert b["amount_total"] == pytest.approx(2.0e8)
        assert b["amount_ma5"] == pytest.approx(1.0e8)
        assert b["amount_ratio"] == pytest.approx(2.0)


# ── 情绪 ─────────────────────────────────────────────


class TestSentiment:
    def test_炸板_最高触板收盘未封(self):
        """high 触及涨停价但收盘低于涨停价 = 炸板（最该复盘的一类）"""
        db = _db_one(prev=10.0, close=10.5, high=11.0, name="贵州茅台")
        s = mr.compute_sentiment(DAYS[0], query_fn=db)
        assert s["limit_up"] == 0 and s["broken"] == 1

    def test_涨停与跌停(self):
        closes = {DAYS[1]: {"600001.SH": 10.0, "600002.SH": 10.0}, DAYS[0]: {"600001.SH": 11.0, "600002.SH": 9.0}}
        db = FakeDB(closes, meta={"600001.SH": ("甲", "X"), "600002.SH": ("乙", "X")},
                    highs={DAYS[0]: {"600001.SH": 11.0, "600002.SH": 10.0}})
        s = mr.compute_sentiment(DAYS[0], query_fn=db)
        assert s["limit_up"] == 1 and s["limit_down"] == 1 and s["broken"] == 0

    def test_连板高度跨日(self):
        """09-21/22/23 连续涨停（10.9→11.99→13.19→14.51），09-18 未涨停 → 连板 3"""
        c = "600001.SH"
        closes = {
            "2026-09-17": {c: 10.0}, "2026-09-18": {c: 10.9},
            "2026-09-21": {c: 11.99}, "2026-09-22": {c: 13.19}, "2026-09-23": {c: 14.51},
        }
        amounts = {d: {c: 1e8} for d in closes}
        db = FakeDB(closes, meta={c: ("甲", "X")},
                    highs={d: {c: v} for d, vv in closes.items() for c2, v in vv.items()}, amounts=amounts)
        s = mr.compute_sentiment("2026-09-23", query_fn=db)
        assert s["limit_up"] == 1
        assert s["max_streak"] == 3

    def test_昨日对比与趋势(self):
        c = "600001.SH"
        closes = {DAYS[2]: {c: 10.0, "600002.SH": 10.0},          # 09-21（算 09-22 的前收）
                  DAYS[1]: {c: 11.0, "600002.SH": 10.0},          # 09-22：A 涨停
                  DAYS[0]: {c: 12.1, "600002.SH": 11.0}}          # 09-23：A、B 都涨停
        db = FakeDB(closes, meta={c: ("甲", "X"), "600002.SH": ("乙", "X")},
                    highs={DAYS[0]: {c: 12.1, "600002.SH": 11.0},
                           DAYS[1]: {c: 11.0, "600002.SH": 10.0}})
        s = mr.compute_sentiment(DAYS[0], query_fn=db)
        assert s["limit_up"] == 2 and s["prev_limit_up"] == 1
        assert s["trend"] == "up"

    def test_ST涨停在breadth与sentiment一致(self):
        """回归（真 bug，实测踩到）：`_limit_up_sets` 早期没传 name → ST 按 10% 判，
        同一天 breadth.limit_up=56 而 sentiment.limit_up=51，复盘页自己两个数字打架。
        现在两者共用 `_hit_limit_up`（单一真源），ST 5% 必须两边都生效。"""
        c = "600519.SH"
        closes = {DAYS[1]: {c: 10.0}, DAYS[0]: {c: 10.5}}      # ST 股 +5% = 涨停
        db = FakeDB(closes, meta={c: ("ST某某", "白酒")},
                    highs={DAYS[0]: {c: 10.5}})
        b = mr.compute_breadth(DAYS[0], query_fn=db)
        s = mr.compute_sentiment(DAYS[0], query_fn=db)
        assert b["limit_up"] == 1, "breadth 必须认 ST 5% 涨停"
        assert s["limit_up"] == 1, "sentiment 必须认 ST 5% 涨停"
        assert b["limit_up"] == s["limit_up"], "两个口径不得打架"

    def test_涨停数在breadth与sentiment一致_混合场景(self):
        """混合（主板 10% / 创业板 20% / 主板ST 5% / 炸板 / 跌停）→ 两个口径必须逐一相等

        代码必须用真实前缀：档位是按板块前缀判的，用 "G.SZ" 这种假代码会被当主板。"""
        codes = {"600000.SH": ("主板", "X"), "300750.SZ": ("创业", "X"),
                 "600519.SH": ("ST某某", "X"), "600001.SH": ("炸板", "X"),
                 "600002.SH": ("跌停", "X")}
        closes = {DAYS[1]: {c: 10.0 for c in codes},
                  DAYS[0]: {"600000.SH": 11.0,    # 主板涨停（+10%）
                            "300750.SZ": 12.0,    # 创业板涨停（+20%）
                            "600519.SH": 10.5,    # 主板 ST 涨停（+5%）
                            "600001.SH": 10.4,    # 最高触板但收盘未封 → 炸板
                            "600002.SH": 9.0}}    # 主板跌停（-10%）
        highs = {DAYS[0]: {"600000.SH": 11.0, "300750.SZ": 12.0, "600519.SH": 10.5,
                           "600001.SH": 11.0, "600002.SH": 10.0}}
        db = FakeDB(closes, meta=codes, highs=highs)
        b = mr.compute_breadth(DAYS[0], query_fn=db)
        s = mr.compute_sentiment(DAYS[0], query_fn=db)
        assert (b["limit_up"], b["limit_down"]) == (3, 1)
        assert (s["limit_up"], s["limit_down"]) == (3, 1)
        assert s["broken"] == 1


# ── 板块 ─────────────────────────────────────────────


class TestSectors:
    def _db(self):
        codes = {"600001.SH": ("甲", "半导体"), "600002.SH": ("乙", "半导体"),
                 "600003.SH": ("丙", "白酒"), "600004.SH": ("丁", "")}
        # 五个交易日涨幅使用基准日及之后五日的真实连续窗口。
        closes = {d: dict.fromkeys(codes, 10.0) for d in DAYS[:6]}
        closes[DAYS[0]] = {"600001.SH": 10.5, "600002.SH": 10.1, "600003.SH": 9.7, "600004.SH": 10.0}
        amounts = {DAYS[0]: {"600001.SH": 3e8, "600002.SH": 1e8, "600003.SH": 2e8, "600004.SH": 1e7}}
        return FakeDB(closes, meta=codes, amounts=amounts)

    def test_等权涨幅与上涨占比(self):
        r = mr.compute_sectors(DAYS[0], query_fn=self._db())
        semi = next(x for x in r["ranking"] if x["industry"] == "半导体")
        assert semi["n"] == 2
        assert semi["chg"] == pytest.approx(3.0, abs=1e-3)        # (+5% +1%)/2
        assert semi["up_ratio"] == pytest.approx(1.0)

    def test_龙头取涨幅最大(self):
        r = mr.compute_sectors(DAYS[0], query_fn=self._db())
        semi = next(x for x in r["ranking"] if x["industry"] == "半导体")
        assert semi["leader_code"] == "600001.SH" and semi["leader_name"] == "甲"
        assert semi["leader_chg"] == pytest.approx(5.0, abs=1e-3)

    def test_按涨幅降序与topbottom(self):
        r = mr.compute_sectors(DAYS[0], top_n=1, query_fn=self._db())
        assert r["ranking"][0]["industry"] == "半导体"
        assert r["ranking"][-1]["industry"] == "白酒"
        assert len(r["top"]) == 1 and len(r["bottom"]) == 1
        assert r["top"][0]["industry"] == "半导体"
        assert r["bottom"][0]["industry"] == "白酒"

    def test_行业缺失归入未分类(self):
        r = mr.compute_sectors(DAYS[0], query_fn=self._db())
        assert any(x["industry"] == "未分类" for x in r["ranking"])

    def test_5日动量(self):
        db = self._db()
        db.closes[DAYS[5]]["600001.SH"] = 10.0
        db.closes[DAYS[0]]["600001.SH"] = 11.0            # 5 日 +10%
        db.closes[DAYS[0]]["600002.SH"] = 10.0
        r = mr.compute_sectors(DAYS[0], query_fn=db)
        semi = next(x for x in r["ranking"] if x["industry"] == "半导体")
        assert semi["momentum_5d"] == pytest.approx(5.0, abs=1e-3)   # (+10% +0%)/2

    def test_一次区间拉取不逐日全表扫(self):
        """源码断言：5 日动量用一次区间查询，禁止在循环里逐日查全市场"""
        from pathlib import Path
        src = Path("client/services/market_review.py").read_text(encoding="utf-8")
        assert "SQL_CLOSE_RANGE" in src


# ── 定调 ─────────────────────────────────────────────


class TestTone:
    def _b(self, up_ratio, median, amount_ratio=1.0):
        return {"up_ratio": up_ratio, "median_chg": median, "equal_weight_chg": median,
                "amount_ratio": amount_ratio, "gt5": 0, "limit_up": 0, "limit_down": 0,
                "up": 0, "down": 0, "total": 0}

    def _idx(self, chg):
        return [{"code": "000001.SH", "name": "上证指数", "change_pct": chg}]

    def test_普涨(self):
        t, why = mr.tone_of(self._b(0.8, 1.2), self._idx(1.0))
        assert t == "普涨" and why

    def test_普跌(self):
        t, _ = mr.tone_of(self._b(0.2, -1.5), self._idx(-1.2))
        assert t == "普跌"

    def test_指数失真_指数涨中位数跌(self):
        t, why = mr.tone_of(self._b(0.4, -0.8), self._idx(0.9))
        assert t == "指数失真" and "中位" in why

    def test_缩量整理(self):
        t, _ = mr.tone_of(self._b(0.5, 0.1, amount_ratio=0.6), self._idx(0.05))
        assert t == "缩量整理"

    def test_结构分化(self):
        t, _ = mr.tone_of(self._b(0.5, 0.6), self._idx(0.5))
        assert t == "结构分化"

    def test_无指数不崩(self):
        t, _ = mr.tone_of(self._b(0.5, 0.6), [])
        assert t in ("普涨", "普跌", "结构分化", "缩量整理", "指数失真", "未知")

    def test_缺失指数涨跌幅不参与定调(self):
        """指数无前收（None）不能被当成"指数平盘"，否则普涨日会被误判成指数失真（实测 09-18）"""
        idx = [{"code": "000001.SH", "name": "上证指数", "change_pct": None}]
        t, _ = mr.tone_of(self._b(0.76, 1.088), idx)
        assert t == "普涨"


# ── 指数落库 ─────────────────────────────────────────


class TestIndexDaily:
    def _row(self, prev_close=3200.0, prev_date="2026-09-22"):
        return {"trade_date": "2026-09-23", "index_code": "000001.SH", "index_name": "上证指数",
                "open_price": 3200, "high_price": 3260, "low_price": 3190,
                "close_price": 3250, "volume": 1, "amount": 2.0,
                "prev_close": prev_close, "prev_date": prev_date}

    @staticmethod
    def _q(rows, prev_day="2026-09-22"):
        def _inner(sql, params=()):
            if "MAX(trade_date) AS d FROM trade_stock_daily WHERE trade_date <" in " ".join(sql.split()):
                return [{"d": prev_day}]
            return rows
        return _inner

    def test_读取解析(self):
        out = mr.read_index_daily("2026-09-23", query_fn=self._q([self._row()]))
        assert out and out[0]["code"] == "000001.SH" and out[0]["close"] == 3250.0
        assert out[0]["change_pct"] == pytest.approx(1.56)

    def test_无前收时change_pct为None(self):
        """无前收必须是 None，**不能是 0.0** —— 0.00% 会被定调当成"指数平盘"（实测踩坑）"""
        out = mr.read_index_daily("2026-09-23",
                                  query_fn=self._q([self._row(prev_close=None, prev_date=None)]))
        assert out[0]["change_pct"] is None

    def test_基准非真实前一交易日时不给涨跌幅(self):
        """表内有空洞（只落过 09-18 与 09-23）时，不能拿 09-18 当 09-23 的前收
        ——实测那样算出 +0.63%，真实是 -0.39%"""
        out = mr.read_index_daily("2026-09-23",
                                  query_fn=self._q([self._row(prev_date="2026-09-18")]))
        assert out[0]["change_pct"] is None

    def test_指数与日线同缺上个交易日也不允许旧前收(self) -> None:
        """两个归档都少 22 日时，21 日的值仍不是 23 日的前收。"""
        q = self._q([self._row(prev_date=DAYS[2])], prev_day=DAYS[2])

        result = mr.read_index_daily(DAYS[0], query_fn=q)

        assert result[0]["change_pct"] is None

# ── 组装 / 落库 / 读取 ───────────────────────────────


class TestReviewMarketDay:
    def test_组装与落库(self, monkeypatch):
        saved: list = []
        monkeypatch.setattr(mr, "save_market_review", lambda row, write_fn=None: saved.append(row) or 1)
        monkeypatch.setattr(mr, "read_index_daily",
                            lambda day, query_fn=None: [{"code": "000001.SH", "name": "上证指数",
                                                         "close": 3250.0, "change_pct": 0.8}])
        r = mr.review_market_day(DAYS[0], query_fn=_db_one())
        assert r["date"] == DAYS[0]
        assert r["breadth"]["total"] == 1 and r["sentiment"]["limit_up"] == 1
        assert r["tone"] and r["tone_reason"]
        assert r["sectors"]["ranking"]
        assert saved and saved[0]["trade_date"] == DAYS[0]

    def test_子项异常降级不整条失败(self, monkeypatch):
        monkeypatch.setattr(mr, "save_market_review", lambda row, write_fn=None: 1)
        monkeypatch.setattr(mr, "read_index_daily", lambda day, query_fn=None: [])
        def fail_amount(window: mr._ReviewWindow) -> None:
            raise RuntimeError("成交额均值计算失败")

        monkeypatch.setattr(mr, "_amount_ma5", fail_amount)
        db = _db_one()
        r = mr.review_market_day(DAYS[0], query_fn=db)
        assert r["date"] == DAYS[0]
        assert r["errors"], "子项异常必须留痕"
        assert r["tone"]                                   # 主流程仍产出
        assert r["sentiment"]["limit_up"] == 1 and r["sectors"]["ranking"]

    def test_缺省取最新交易日(self, monkeypatch):
        monkeypatch.setattr(mr, "save_market_review", lambda row, write_fn=None: 0)
        monkeypatch.setattr(mr, "read_index_daily", lambda day, query_fn=None: [])
        r = mr.review_market_day(query_fn=_db_one())
        assert r["date"] == DAYS[0]

    def test_无交易日返回错误(self):
        r = mr.review_market_day(query_fn=lambda *a, **k: [])
        assert "error" in r

    def test_叙述可选且失败降级(self, monkeypatch):
        monkeypatch.setattr(mr, "save_market_review", lambda row, write_fn=None: 1)
        monkeypatch.setattr(mr, "read_index_daily", lambda day, query_fn=None: [])
        r = mr.review_market_day(DAYS[0], query_fn=_db_one(), narrate=True,
                                 narrate_fn=lambda review: "今天普涨。")
        assert r["narrative"] == "今天普涨。"

        def _boom(review):
            raise RuntimeError("llm down")

        r2 = mr.review_market_day(DAYS[0], query_fn=_db_one(), narrate=True, narrate_fn=_boom)
        assert r2["narrative"] == "" and r2["date"] == DAYS[0]


class TestMarketStore:
    def test_保存走upsert(self, monkeypatch):
        writes: list = []
        import client.services.db_pool as db
        monkeypatch.setattr(db, "execute_write",
                            lambda sql, params=None: writes.append(" ".join(sql.split())) or 1)
        n = mr.save_market_review({"trade_date": DAYS[0], "tone": "普涨",
                                   "indices": [], "breadth": {}, "sentiment": {},
                                   "sectors": {}, "narrative": ""})
        assert n == 1 and "ON DUPLICATE KEY UPDATE" in writes[0].upper()

    def test_读取解析json(self):
        row = {"trade_date": "2026-09-23", "indices_json": json.dumps([{"code": "000001.SH"}]),
               "breadth_json": json.dumps({"up": 1}), "sentiment_json": "{}",
               "sector_json": json.dumps({"top": []}), "tone": "普涨", "tone_reason": "r",
               "narrative": "n", "created_at": "2026-09-23 15:50:00"}
        r = mr.get_market_review("2026-09-23", query_fn=lambda *a, **k: [row])
        assert r["date"] == "2026-09-23" and r["indices"][0]["code"] == "000001.SH"
        assert r["breadth"]["up"] == 1 and r["tone"] == "普涨"

    def test_读取无数据不抛(self):
        r = mr.get_market_review(query_fn=lambda *a, **k: [])
        assert r["date"] is None and r["indices"] == []

    def test_读取异常不抛(self):
        def _boom(*a, **k):
            raise RuntimeError("db down")
        assert mr.get_market_review(query_fn=_boom)["date"] is None

    def test_日期列表带tone(self):
        rows = [{"trade_date": "2026-09-23", "tone": "普涨"},
                {"trade_date": "2026-09-22", "tone": "普跌"}]
        out = mr.market_review_dates(query_fn=lambda *a, **k: rows)
        assert [x["date"] for x in out] == ["2026-09-23", "2026-09-22"]
        assert out[0]["tone"] == "普涨"


# ── LLM 叙述 ─────────────────────────────────────────


class TestNarrate:
    def test_正常返回(self):
        txt = mr.narrate_market({"date": DAYS[0], "tone": "普涨", "breadth": {"up": 1}},
                                llm=lambda prompt: "今天普涨。")
        assert txt == "今天普涨。"

    def test_llm异常返回空串(self):
        def _boom(prompt):
            raise RuntimeError("llm down")
        assert mr.narrate_market({"date": DAYS[0]}, llm=_boom) == ""

    def test_llm空返回空串(self):
        assert mr.narrate_market({"date": DAYS[0]}, llm=lambda prompt: "") == ""

    def test_prompt含数字与禁改约束(self):
        seen: list = []
        mr.narrate_market({"date": DAYS[0], "tone": "普涨",
                           "breadth": {"up": 3200, "down": 1500}, "sentiment": {"limit_up": 45}},
                          llm=lambda prompt: seen.append(prompt) or "ok")
        p = seen[0]
        assert "3200" in p and "45" in p
        assert "不得" in p or "不要" in p          # 必须硬约束"不许改数字"


# ── API / 任务接线 ───────────────────────────────────


class TestApiAndTask:
    def _client(self, monkeypatch, out=None):
        from flask import Flask
        from client.app.review_api import review_bp
        app = Flask(__name__)
        app.register_blueprint(review_bp, url_prefix="/api/local/review")
        return app.test_client()

    def test_蓝图已在create_app注册(self):
        """回归（55-SPEC 教训）：写完 API 必须真的挂到 create_app 上，否则页面 404"""
        from client.app.server import create_app
        app = create_app()
        rules = {str(r) for r in app.url_map.iter_rules()}
        for path in ("/api/local/review/market", "/api/local/review/market/run",
                     "/api/local/review/market/dates"):
            assert path in rules, f"{path} 未在 create_app 中注册"

    def test_GET_market_200(self, monkeypatch):
        monkeypatch.setattr(mr, "get_market_review",
                            lambda day=None, query_fn=None: {"date": None, "indices": [],
                                                             "breadth": {}, "sentiment": {},
                                                             "sectors": {}, "tone": "",
                                                             "narrative": ""})
        c = self._client(monkeypatch)
        r = c.get("/api/local/review/market")
        assert r.status_code == 200 and r.get_json()["code"] == 200

    def test_POST_market_run_200(self, monkeypatch):
        import client.app.review_api as api
        monkeypatch.setattr(mr, "review_market_day",
                            lambda *a, **k: {"date": DAYS[0], "tone": "普涨", "errors": []})
        r = self._client(monkeypatch).post("/api/local/review/market/run?narrate=1")
        assert r.status_code == 200
        assert r.get_json()["data"]["tone"] == "普涨"

    def test_GET_market_dates_200(self, monkeypatch):
        monkeypatch.setattr(mr, "market_review_dates",
                            lambda limit=30, query_fn=None: [{"date": DAYS[0], "tone": "普涨"}])
        r = self._client(monkeypatch).get("/api/local/review/market/dates")
        assert r.status_code == 200 and r.get_json()["data"]["dates"][0]["tone"] == "普涨"

    def test_run_串接市场复盘(self, monkeypatch):
        """POST /review/run 同时跑计划复盘 + 市场复盘；市场复盘失败不阻断计划复盘"""
        from flask import Flask
        from client.app.review_api import review_bp
        import client.services.plan_review as pr
        import client.services.trade_plan as tp
        import client.app.review_api as api

        monkeypatch.setattr(tp, "reconcile_plan_status",
                            lambda **k: {"holdings": {}, "cancelled_count": 0, "reason": "ok"})
        monkeypatch.setattr(pr, "review_day",
                            lambda day=None, save=True: {"date": DAYS[0], "reviewed": 0,
                                                             "saved": 0, "by_verdict": {}})

        def _boom(*a, **k):
            raise RuntimeError("market boom")

        monkeypatch.setattr(mr, "review_market_day", _boom)
        app = Flask(__name__)
        app.register_blueprint(review_bp, url_prefix="/api/local/review")
        resp = app.test_client().post("/api/local/review/run")
        assert resp.status_code == 200
        body = resp.get_json()["data"]
        assert "market" in body and body["date"] == DAYS[0]

    def test_轮动写入后复核公开盘后报告(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """收益和资金重复登记同一交易日只触发一次核对。"""
        from datetime import date
        from types import SimpleNamespace
        from client.services import task_registry

        dates = []
        monkeypatch.setattr(task_registry, "_archive_imported_day",
                            lambda _ctx, day: dates.append(day) or {"status": "waiting"})
        result = {"day_results": {"2026-12-02": {"status": "ready"}},
                  "source_results": {"industry": {"day_results": {
                      "2026-12-02": {"status": "partial"}, "2026-12-01": {"status": "unavailable"}}}}}

        task_registry._review_after_rotation(SimpleNamespace(check_cancel=lambda: False), result)

        assert dates == [date(2026, 12, 2)]
        assert result["public_reviews"] == {"2026-12-02": {"status": "waiting"}}
