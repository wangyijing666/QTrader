"""日K源端就绪探测模块测试(kline_probe)

覆盖:抽样、就绪判定(阈值/停牌不误杀/缺样判坏)、下载窗口计算、
run_probe 全流程(就绪直通、未就绪触发补下载 + 复测、复测仍坏不抛异常)。
全部 mock 数据源与 DB,不依赖真实桥接。
"""
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

from client.services.kline_probe import (
    download_window,
    pick_sample_codes,
    probe_recent,
    run_probe,
)


def _kline(dates, placeholder_idx=()):
    """构造 K 线列式结构;placeholder_idx 中的索引为占位行(量 0 且四价相等)"""
    n = len(dates)
    opens, highs, lows, closes, vols, amts = [], [], [], [], [], []
    for i in range(n):
        if i in placeholder_idx:
            opens.append(0.0); highs.append(0.0); lows.append(0.0)
            closes.append(0.0); vols.append(0); amts.append(0.0)
        else:
            opens.append(10.0); highs.append(11.0); lows.append(9.0)
            closes.append(10.5); vols.append(100); amts.append(10000.0)
    return {"dates": list(dates), "open": opens, "high": highs, "low": lows,
            "close": closes, "volume": vols, "amount": amts}


def _db_rows(codes):
    return [{"c": c} for c in codes]


# ── pick_sample_codes ──────────────────────────────

class TestPickSampleCodes:
    def test_samples_from_latest_day(self):
        """从库内最新交易日等距抽样并打乱"""
        with patch("client.services.db_pool.execute_query",
                   return_value=_db_rows([f"60000{i}.SH" for i in range(10)])):
            picked = pick_sample_codes(sample=5)
        assert len(picked) == 5
        assert all(c.startswith("60000") for c in picked)

    def test_empty_db_returns_empty(self):
        """库内无股票返回空列表"""
        with patch("client.services.db_pool.execute_query", return_value=[]):
            assert pick_sample_codes() == []


# ── probe_recent 就绪判定 ───────────────────────────

class TestProbeRecent:
    def _patch_days(self, days):
        """patch 交易日查询(返回升序交易日列表)"""
        return patch("client.services.db_pool.execute_query",
                     return_value=[{"d": d} for d in days])

    def test_all_real_ready(self):
        """抽样全部真实 → 就绪"""
        days = ["2026-10-01", "2026-10-02"]
        kmap = {c: _kline(["20261001", "20261002"]) for c in ["A", "B", "C"]}
        with self._patch_days(days), \
             patch("client.services.data_source.DataSourceManager") as mgr:
            mgr.return_value.get_active.return_value.get_batch_kline_strict.return_value = kmap
            r = probe_recent(days=2, codes=["A", "B", "C"])
        assert r["ready"] is True
        assert r["bad_days"] == []
        assert r["real_ratio"] == 1.0

    def test_placeholder_day_detected(self):
        """某交易日 90% 占位 → 未就绪,该日进 bad_days"""
        days = ["2026-10-01", "2026-10-02"]
        kmap = {
            "A": _kline(["20261001", "20261002"], placeholder_idx=(1,)),
            "B": _kline(["20261001", "20261002"], placeholder_idx=(1,)),
            "C": _kline(["20261001", "20261002"]),
        }
        with self._patch_days(days), \
             patch("client.services.data_source.DataSourceManager") as mgr:
            mgr.return_value.get_active.return_value.get_batch_kline_strict.return_value = kmap
            r = probe_recent(days=2, codes=["A", "B", "C"])
        assert r["ready"] is False
        assert r["bad_days"] == ["2026-10-02"]

    def test_suspended_rows_not_misjudged(self):
        """少量占位(真实停牌,~2%)不误杀 → 就绪"""
        days = ["2026-10-01"]
        codes = [f"S{i}" for i in range(50)]
        kmap = {c: _kline(["20261001"]) for c in codes}
        # 仅 1/50 = 2% 占位
        kmap["S0"] = _kline(["20261001"], placeholder_idx=(0,))
        with self._patch_days(days), \
             patch("client.services.data_source.DataSourceManager") as mgr:
            mgr.return_value.get_active.return_value.get_batch_kline_strict.return_value = kmap
            r = probe_recent(days=1, codes=codes)
        assert r["ready"] is True

    def test_missing_day_judged_bad(self):
        """抽样在某交易日整体无数据(total=0)→ 判坏日(宁可多补一次下载)"""
        days = ["2026-10-01", "2026-10-02"]
        kmap = {"A": _kline(["20261001"]), "B": _kline(["20261001"])}
        with self._patch_days(days), \
             patch("client.services.data_source.DataSourceManager") as mgr:
            mgr.return_value.get_active.return_value.get_batch_kline_strict.return_value = kmap
            r = probe_recent(days=2, codes=["A", "B"])
        assert r["ready"] is False
        assert r["bad_days"] == ["2026-10-02"]

    def test_no_trading_days_raises(self):
        """库内无任何交易日 → 明确抛错(无法确定探测区间)"""
        with patch("client.services.db_pool.execute_query", return_value=[]):
            with pytest.raises(ValueError):
                probe_recent(codes=["A"])


# ── download_window ─────────────────────────────────

class TestDownloadWindow:
    def test_window_pads_earliest_bad_day(self):
        """窗口起点 = 最早坏日往前推 5 自然日,终点 = 今天"""
        start, end = download_window(["2026-10-08", "2026-10-09"])
        assert start == "20261003"
        assert end == date.today().strftime("%Y%m%d")

    def test_empty_bad_days_raises(self):
        with pytest.raises(ValueError):
            download_window([])


# ── run_probe 全流程 ────────────────────────────────

class TestRunProbe:
    def test_ready_no_download(self):
        """源端就绪 → 直接返回,不触发任何下载"""
        probe_result = {"ready": True, "bad_days": [], "real_ratio": 1.0,
                        "per_day": {}, "sampled": 3, "days": ["2026-10-01"]}
        with patch("client.services.kline_probe.pick_sample_codes",
                   return_value=["A", "B", "C"]), \
             patch("client.services.kline_probe.probe_recent",
                   return_value=probe_result) as p, \
             patch("client.services.data_source.DataSourceManager") as mgr:
            r = run_probe()
        assert r["ready"] is True
        assert p.call_count == 1
        mgr.return_value.get_active.return_value.get_all_stock_codes.assert_not_called()

    def test_not_ready_triggers_download_and_recheck(self):
        """未就绪 → 按缺口窗口对全市场补下载 → 复测就绪"""
        first = {"ready": False, "bad_days": ["2026-10-02"], "real_ratio": 0.5,
                 "per_day": {}, "sampled": 2, "days": ["2026-10-01", "2026-10-02"]}
        recheck = {"ready": True, "bad_days": [], "real_ratio": 1.0,
                   "per_day": {}, "sampled": 2, "days": ["2026-10-01", "2026-10-02"]}
        with patch("client.services.kline_probe.pick_sample_codes",
                   return_value=["A", "B"]), \
             patch("client.services.kline_probe.probe_recent",
                   side_effect=[first, recheck]), \
             patch("client.services.data_source.DataSourceManager") as mgr:
            src = mgr.return_value.get_active.return_value
            src.get_all_stock_codes.return_value = ["A", "B", "C"]
            src.download_history_batch.return_value = 3
            r = run_probe()
        assert r["ready"] is True
        assert r["recheck"]["ready"] is True
        # 下载窗口:最早坏日 10-02 往前 5 天 → 09-27
        args, kwargs = src.download_history_batch.call_args
        assert args[0] == ["A", "B", "C"]
        assert args[2] == "20260927"
        assert args[3] == date.today().strftime("%Y%m%d")

    def test_recheck_still_bad_no_raise(self):
        """复测仍未就绪 → 返回 ready=False(15:30 采集日级闸门兜底),不抛异常"""
        bad = {"ready": False, "bad_days": ["2026-10-02"], "real_ratio": 0.5,
               "per_day": {}, "sampled": 2, "days": ["2026-10-02"]}
        with patch("client.services.kline_probe.pick_sample_codes",
                   return_value=["A"]), \
             patch("client.services.kline_probe.probe_recent",
                   return_value=bad), \
             patch("client.services.data_source.DataSourceManager") as mgr:
            mgr.return_value.get_active.return_value.get_all_stock_codes.return_value = ["A"]
            mgr.return_value.get_active.return_value.download_history_batch.return_value = 1
            r = run_probe()
        assert r["ready"] is False
        assert r["recheck"]["ready"] is False

    def test_empty_db_skips(self):
        """库内无股票(首次部署)→ skipped,不算失败"""
        with patch("client.services.kline_probe.pick_sample_codes",
                   return_value=[]):
            r = run_probe()
        assert r.get("skipped") is True

    def test_repair_disabled_skips_download(self):
        """repair=False(只探测不动手)→ 未就绪也不触发下载"""
        bad = {"ready": False, "bad_days": ["2026-10-02"], "real_ratio": 0.5,
               "per_day": {}, "sampled": 1, "days": ["2026-10-02"]}
        with patch("client.services.kline_probe.pick_sample_codes",
                   return_value=["A"]), \
             patch("client.services.kline_probe.probe_recent",
                   return_value=bad), \
             patch("client.services.data_source.DataSourceManager") as mgr:
            r = run_probe(repair=False)
        assert r["ready"] is False
        mgr.return_value.get_active.return_value.download_history_batch.assert_not_called()

    def test_source_without_download_reports_unsupported(self):
        """数据源无补下载能力(共享内存)→ 明确标记 repair_supported=False"""
        bad = {"ready": False, "bad_days": ["2026-10-02"], "real_ratio": 0.5,
               "per_day": {}, "sampled": 1, "days": ["2026-10-02"]}
        stub = MagicMock(spec=["get_all_stock_codes", "get_batch_kline_strict"])
        with patch("client.services.kline_probe.pick_sample_codes",
                   return_value=["A"]), \
             patch("client.services.kline_probe.probe_recent",
                   return_value=bad), \
             patch("client.services.data_source.DataSourceManager") as mgr:
            mgr.return_value.get_active.return_value = stub
            r = run_probe()
        assert r["ready"] is False
        assert r["repair_supported"] is False
        stub.get_all_stock_codes.assert_not_called()
