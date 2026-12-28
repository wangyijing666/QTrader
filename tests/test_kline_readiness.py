"""日K当日就绪探测与覆盖自检测试（spec 98 §4.3 / §4.9）

- probe_today：只看当天那一根；当天缺失或占位超阈值判未就绪
- today_coverage：当日写入数 / 前一交易日覆盖数
全部 mock 数据源与 DB，不依赖真实桥接。
"""
from datetime import date, datetime
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

from client.services.kline_probe import probe_today, today_coverage


def _kline(dates, placeholder_idx=()):
    n = len(dates)
    rows = []
    for i in range(n):
        if i in placeholder_idx:
            rows.append((10.0, 10.0, 10.0, 10.0, 0, 0.0))
        else:
            rows.append((10.0, 11.0, 9.0, 10.5, 100, 10000.0))
    return {
        "dates": list(dates),
        "open": [r[0] for r in rows], "high": [r[1] for r in rows],
        "low": [r[2] for r in rows], "close": [r[3] for r in rows],
        "volume": [r[4] for r in rows], "amount": [r[5] for r in rows],
    }


NOW = datetime(2026, 10, 20, 20, 0)
TODAY = "20261020"


class TestProbeToday:
    def test_default_sample_uses_full_source_roster(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from client.services.data_source import DataSourceManager

        codes = [f"{i:06d}.SZ" for i in range(201)]
        monkeypatch.setattr(DataSourceManager, "get_active", lambda self: SimpleNamespace(
            get_kline_stock_codes=lambda: codes))

        result = probe_today(now=NOW, fetch_fn=lambda sample: {
            code: _kline([TODAY]) for code in sample
        })

        assert result["sampled"] == 200
        assert result["ready"] is True

    def test_small_sample_timeout_is_not_ready(self) -> None:
        def timeout(codes: list[str]) -> dict:
            raise TimeoutError("共享通道超时")

        result = probe_today(now=NOW, codes=["600000.SH"], fetch_fn=timeout)
        assert result["ready"] is False
        assert result["fetch_status"] == "timeout"

    def _probe(self, kmap, codes=None, now=NOW):
        codes = codes or list(kmap)
        return probe_today(now=now, codes=codes, fetch_fn=lambda cs: kmap)

    def test_all_real_ready(self):
        """200 只样本当天都是真实数据 → 就绪"""
        kmap = {f"{i:06d}.SH": _kline(["20261017", TODAY]) for i in range(30)}
        r = self._probe(kmap)
        assert r["ready"] is True
        assert r["today"] == TODAY
        assert r["ph_count"] == 0

    def test_today_missing_not_ready(self):
        """K 线最新日期仍是前一交易日 → 当天缺失，判未就绪"""
        kmap = {f"{i:06d}.SH": _kline(["20261016", "20261017"]) for i in range(30)}
        r = self._probe(kmap)
        assert r["ready"] is False
        assert r["missing"] == 30

    def test_placeholder_over_threshold_not_ready(self):
        """当天占位 11 只（>10）→ 未就绪"""
        kmap = {f"{i:06d}.SH": _kline(["20261017", TODAY],
                                      placeholder_idx=((1,) if i < 11 else ()))
                for i in range(200)}
        r = self._probe(kmap)
        assert r["ready"] is False
        assert r["ph_count"] == 11

    def test_placeholder_at_threshold_ready(self):
        """当天占位 10 只（=阈值）→ 就绪（停牌噪声允许）"""
        kmap = {f"{i:06d}.SH": _kline(["20261017", TODAY],
                                      placeholder_idx=((1,) if i < 10 else ()))
                for i in range(200)}
        r = self._probe(kmap)
        assert r["ready"] is True
        assert r["ph_count"] == 10

    def test_no_sample_not_ready(self):
        """样本为空 → 未就绪（无法确认）"""
        r = probe_today(now=NOW, codes=[], fetch_fn=lambda cs: {})
        assert r["ready"] is False


class TestTodayCoverage:
    def _coverage(self, rows_by_sql):
        def query(sql, params=()):
            if "LIMIT 5" in sql:
                key = "recent"
            elif "MAX(trade_date)" in sql:
                key = "prev_date"
            elif "trade_date=%s" in sql:
                key = "today"
            else:
                key = "other"
            return rows_by_sql.get(key, [])
        return today_coverage(now=NOW, query_fn=query)

    def test_full_coverage(self):
        """当日 6900 / 最近 5 日峰值 6923 → 完整"""
        r = self._coverage({
            "today": [{"n": 6900}],
            "prev_date": [{"d": date(2026, 10, 17)}],
            "recent": [{"n": 6923}, {"n": 6923}, {"n": 6923}],
        })
        assert r["complete"] is True
        assert r["ratio"] == pytest.approx(6900 / 6923, rel=1e-4)

    def test_partial_coverage_incomplete(self):
        """当日 2311 / 最近 5 日峰值 6923 → 不完整"""
        r = self._coverage({
            "today": [{"n": 2311}],
            "prev_date": [{"d": date(2026, 10, 17)}],
            "recent": [{"n": 2311}, {"n": 6923}, {"n": 6923}],
        })
        assert r["complete"] is False
        assert r["ratio"] < 0.95

    def test_partial_prev_day_does_not_mask_gap(self):
        """前一交易日自身残缺（2311）不能把当日 2311 判成完整"""
        r = self._coverage({
            "today": [{"n": 2311}],
            "prev_date": [{"d": date(2026, 10, 19)}],
            "recent": [{"n": 2311}, {"n": 6923}],
        })
        assert r["complete"] is False

    def test_no_prev_day_skips(self):
        """无历史交易日（首个交易日）→ 跳过自检，不误报"""
        r = self._coverage({
            "today": [{"n": 100}],
            "prev_date": [],
            "recent": [],
        })
        assert r["complete"] is True
        assert r["ratio"] is None
