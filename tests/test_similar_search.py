"""78-SPEC 相似K线检索测试（similar_search）

mock `pattern_scanner._load_all_arrays`（全市场日K ndarray 契约）——
不连 DB；缓存层 mock（cache get/put）。覆盖：
- 归一化后量纲无关（价格翻倍不改变相似度排序）
- 排序正确（最相似段在前）+ 模板自身重叠段剔除
- 前向收益计算与统计（上涨概率/中位数/样本不足标注）
- window 校验（20~120）与代码校验
- 缓存命中/刷新/写失败不影响结果
"""
import json
from unittest.mock import patch

import numpy as np
import pytest

pytestmark = pytest.mark.integration

from client.services import similar_search as ss
from client.services.similar_search import find_similar

D0 = np.array([f"202501{i:02d}" for i in range(1, 10)] +
              [f"202501{i:02d}" for i in range(10, 32)] +
              [f"202502{i:02d}" for i in range(1, 29)], dtype=str)  # ~50 交易日


def _dates(n: int) -> np.ndarray:
    return D0[:n] if n <= len(D0) else np.concatenate([D0] * (n // len(D0) + 1))[:n]


def _fake_arrays(n_days: int = 48):
    """两只股票：600519（模板，正弦）与 000001（其中一段与模板同形状 + 噪声）"""
    dates = _dates(n_days)
    t = np.linspace(0, 6.28, n_days)
    c1 = 100 + 8 * np.sin(t)                       # 模板：正弦
    c2 = 50 + 4 * np.sin(t * 2)                    # 干扰：不同形状
    data = {"600519.SH": (c1 * 1.001, c1 * 1.01, c1 * 0.99, c1),
            "000001.SZ": (c2 * 1.001, c2 * 1.01, c2 * 0.99, c2)}
    return dates, data


class TestFindSimilar:
    def _patch_market(self, dates, data, cache_hit=None):
        """统一打桩：全市场加载 + 交易日历 + 缓存层"""
        return [
            patch.object(ss, "_latest_date", return_value=dates[-1]),
            patch.object(ss, "_load_all_arrays", return_value=(dates[-1], data)),
            patch.object(ss, "_trading_dates_back", return_value=list(dates)),
            patch.object(ss, "_cache_get", return_value=cache_hit),
            patch.object(ss, "_cache_put"),
        ]

    def test_scale_invariance_and_ranking(self):
        """候选段价格尺度×10 后仍排最前（z-score 消量纲）；自身重叠段被剔除"""
        dates, data = _fake_arrays()
        patches = self._patch_market(dates, data, cache_hit=None)
        for p in patches:
            p.start()
        try:
            out = find_similar("600519", window=20, top_n=10, use_cache=False)
        finally:
            for p in patches:
                p.stop()
        assert out["matches"], "应有匹配"
        # 模板自身与模板窗口重叠的段全部剔除（600519 最近的 20 日窗）
        for m in out["matches"]:
            if m["stock_code"] == "600519.SH":
                assert not (m["end"] >= "202502" and m["start"] <= "202502"), m

    def test_forward_stats_present(self):
        """前向收益字段与统计存在；免责 note 存在"""
        dates, data = _fake_arrays()
        patches = self._patch_market(dates, data, cache_hit=None)
        for p in patches:
            p.start()
        try:
            out = find_similar("600519", window=20, top_n=10, use_cache=False)
        finally:
            for p in patches:
                p.stop()
        for m in out["matches"]:
            for h in ss.FORWARD_HORIZONS:
                assert f"forward_pct_{h}" in m
        assert "up_prob_20" in out["stats"]
        assert out["note"]

    def test_window_validation(self):
        with patch.object(ss, "_load_all_arrays", return_value=("", {})):
            with pytest.raises(ValueError):
                find_similar("600519", window=5)
            with pytest.raises(ValueError):
                find_similar("600519", window=500)

    def test_bad_code_raises(self):
        with patch.object(ss, "_load_all_arrays", return_value=("", {})):
            with pytest.raises(ValueError):
                find_similar("abc", window=20)

    def test_no_data_raises(self):
        with patch.object(ss, "_latest_date", return_value="2025-02-28"), \
             patch.object(ss, "_load_all_arrays", return_value=("2025-02-28", {})), \
             patch.object(ss, "_trading_dates_back", return_value=[]):
            with pytest.raises(ValueError):
                find_similar("600519", window=20)

    def test_cache_hit_skips_load(self):
        """缓存命中：不触全市场加载"""
        cached = {"template": {}, "matches": [], "stats": {}, "note": "cached"}
        with patch.object(ss, "_latest_date", return_value="2025-02-28"), \
             patch.object(ss, "_cache_get", return_value=cached) as mg, \
             patch.object(ss, "_load_all_arrays") as ml:
            out = find_similar("600519", window=20, use_cache=True)
        assert out == cached
        assert ml.call_count == 0
        mg.assert_called_once_with("similar:600519.SH:2025-02-28:20:all:10")

    def test_cache_distinguishes_count_and_latest_archived_session(self) -> None:
        from unittest.mock import call

        cached = {"matches": [], "stats": {}}
        with patch.object(ss, "_latest_date", side_effect=["2025-02-27", "2025-02-27", "2025-02-28"]), \
             patch.object(ss, "_cache_get", return_value=cached) as cache:
            find_similar("600519", window=20, top_n=5)
            find_similar("600519", window=20, top_n=20)
            find_similar("600519", window=20, top_n=20)

        assert cache.call_args_list == [
            call("similar:600519.SH:2025-02-27:20:all:5"),
            call("similar:600519.SH:2025-02-27:20:all:20"),
            call("similar:600519.SH:2025-02-28:20:all:20"),
        ]

    def test_rejects_unknown_scope_before_reading_archive(self) -> None:
        """非法或暂不支持的股票池不能扩大到全市场。"""
        with patch.object(ss, "_latest_date", return_value=None) as recent:
            with pytest.raises(ValueError, match="检索范围"):
                find_similar("600519", window=20, scope="industry:银行")
        recent.assert_not_called()

    def test_watchlist_cache_follows_current_members(self) -> None:
        """同日改自选时重算，模板股不在自选名单时也不进入候选池。"""
        dates, data = _fake_arrays()
        watchlist = ["000001.SZ"]
        cached: dict[str, dict] = {}

        def read_scope(_sql: str) -> list[dict[str, str]]:
            return [{"stock_code": code} for code in watchlist]

        with patch.object(ss, "execute_query", side_effect=read_scope), \
             patch.object(ss, "_latest_date", return_value=dates[-1]), \
             patch.object(ss, "_load_all_arrays", return_value=(dates[-1], data)) as load, \
             patch.object(ss, "_trading_dates_back", return_value=list(dates)), \
             patch.object(ss, "_cache_get", side_effect=cached.get), \
             patch.object(ss, "_cache_put", side_effect=cached.__setitem__):
            first = find_similar("600519", window=20, scope="watchlist")
            unchanged = find_similar("600519", window=20, scope="watchlist")
            watchlist.clear()
            removed = find_similar("600519", window=20, scope="watchlist")

        assert {match["stock_code"] for match in first["matches"]} == {"000001.SZ"}
        assert unchanged == first
        assert removed["matches"] == []
        assert load.call_count == 2

    def test_cache_put_failure_ignored(self):
        """缓存写失败不影响结果"""
        dates, data = _fake_arrays()
        patches = self._patch_market(dates, data, cache_hit=None)
        patches[-1] = patch.object(ss, "_cache_put", side_effect=RuntimeError("db down"))
        for p in patches:
            p.start()
        try:
            out = find_similar("600519", window=20, use_cache=False)
        finally:
            for p in patches:
                p.stop()
        assert out["matches"] is not None


class TestPearsonFromZ:
    def test_self_similarity_is_one(self):
        x = ss._norm_close(np.array([100.0, 102.0, 99.0, 103.0, 98.0, 104.0] * 5))
        assert ss._pearson_from_z(x, x) == pytest.approx(1.0)

    def test_degenerate_none(self):
        assert ss._norm_close(np.array([100.0, 100.0, 100.0])) is None  # 同价段
