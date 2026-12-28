"""日K数据质量护栏测试（kline_quality）

背景：QMT 对本地无缓存的历史返回"四价相等、量额全 0"的占位数据，
2026-09-21/09-23 两天各有 85% 的行因此被当成真实行情入库。
本模块是**纯函数**护栏：单行识别 + 日级闸门（占位率超阈值 → 整日拒写）。
"""
from datetime import date

import pytest

from client.services.kline_quality import (
    PLACEHOLDER_DAY_MAX_RATIO,
    PLACEHOLDER_MIN_SAMPLE,
    is_placeholder_bar,
    placeholder_flags,
    row_is_placeholder,
    split_refused_days,
)


def row(day: str, o=10.0, h=10.5, l=9.5, c=10.2, vol=1000, amount=1_000_000):
    return (date.fromisoformat(day), o, h, l, c, vol, amount)


def ph_row(day: str, close=9.13):
    """占位行：四价相等 + 量额 0"""
    return (date.fromisoformat(day), close, close, close, close, 0, 0)


class TestIsPlaceholderBar:
    def test_zero_volume_flat_bar_is_placeholder(self):
        assert is_placeholder_bar(9.13, 9.13, 9.13, 9.13, 0) is True

    def test_real_bar_is_not_placeholder(self):
        assert is_placeholder_bar(9.08, 9.20, 9.04, 9.13, 468093) is False

    def test_zero_volume_but_moving_bar_is_not_placeholder(self):
        """有量无价差/无量有价差都不是占位（真实停牌以外的情况）"""
        assert is_placeholder_bar(9.00, 9.20, 8.90, 9.13, 0) is False
        assert is_placeholder_bar(9.13, 9.13, 9.13, 9.13, 100) is False

    def test_invalid_values_are_not_placeholder(self):
        assert is_placeholder_bar(None, None, None, None, None) is False
        assert is_placeholder_bar("x", "y", "z", "w", 0) is False

    def test_zero_row_is_placeholder(self):
        """全 0 行必须判为占位

        原契约写的是"全 0 行不算占位形态，交由上层按缺失处理"，但**上层从未
        有该处理**：`split_refused_days` 只认 `is_placeholder_bar`，于是
        95% 全 0 的交易日不会被日级闸门拦下，0 价行反而被 kept 后写库
        （与 2026-09-21/09-23 占位数据事故同类）。此处改为判为占位，
        由日级闸门整日拒写 + 逐行丢弃。
        """
        assert is_placeholder_bar(0, 0, 0, 0, 0) is True
        assert is_placeholder_bar(0.0, 0.0, 0.0, 0.0, 0) is True


class TestPlaceholderFlags:
    def test_flags_follow_column_order(self):
        kline = {
            "dates": ["20260922", "20260923"],
            "open": [9.08, 9.13], "high": [9.20, 9.13],
            "low": [9.04, 9.13], "close": [9.13, 9.13],
            "volume": [468093, 0],
        }
        assert placeholder_flags(kline) == [False, True]

    def test_empty_or_missing_columns(self):
        assert placeholder_flags(None) == []
        assert placeholder_flags({}) == []
        assert placeholder_flags({"dates": ["20260923"]}) == [False]


class TestRowIsPlaceholder:
    def test_detects_flat_zero_volume_row(self):
        assert row_is_placeholder(ph_row("2026-09-23")) is True
        assert row_is_placeholder(row("2026-09-23")) is False

    def test_short_row_not_placeholder(self):
        assert row_is_placeholder(()) is False


class TestSplitRefusedDays:
    def test_healthy_day_keeps_all_rows(self):
        """正常交易日只有 ~0.2% 停牌占位 → 全部保留"""
        rows = [row("2026-09-22") for _ in range(100)]
        rows += [ph_row("2026-09-22") for _ in range(2)]     # 2% < 20%
        kept, refused, refused_rows = split_refused_days(rows)
        assert len(kept) == 102
        assert refused == {}
        assert refused_rows == 0

    def test_placeholder_heavy_day_drops_only_placeholder_rows(self):
        """异常日（85% 占位）：只丢弃占位行，保留真实行（写假值最差，整日不写会丢真数据）"""
        rows = [ph_row("2026-09-23") for _ in range(85)]
        rows += [row("2026-09-23") for _ in range(15)]
        kept, refused, refused_rows = split_refused_days(rows)
        assert len(kept) == 15                      # 15 条真实行照写
        assert all(not row_is_placeholder(r) for r in kept)
        assert refused == {"2026-09-23": 85}        # 只统计被丢弃的占位行
        assert refused_rows == 85

    def test_only_bad_day_placeholders_dropped_others_kept(self):
        rows = ([ph_row("2026-09-23") for _ in range(88)]
                + [row("2026-09-23") for _ in range(12)]
                + [row("2026-09-22") for _ in range(50)])
        kept, refused, refused_rows = split_refused_days(rows)
        assert set(refused) == {"2026-09-23"}
        assert len(kept) == 62                      # 12 条 09-23 真实行 + 50 条 09-22
        assert sum(1 for r in kept if str(r[0])[:10] == "2026-09-22") == 50
        assert refused_rows == 88

    def test_repeated_runs_make_monotonic_progress(self):
        """多轮采集单调推进：每轮把新补齐的行收下，其余继续拒写"""
        rows = [ph_row("2026-09-23") for _ in range(80)] + [row("2026-09-23") for _ in range(20)]
        kept1, refused1, _ = split_refused_days(rows)
        assert len(kept1) == 20 and refused1 == {"2026-09-23": 80}
        # 源端又补齐了一批（占位降到 40%）
        rows2 = [ph_row("2026-09-23") for _ in range(40)] + [row("2026-09-23") for _ in range(60)]
        kept2, refused2, _ = split_refused_days(rows2)
        assert len(kept2) == 60 and refused2 == {"2026-09-23": 40}
        # 源端补齐到 95% 真实 → 闸门放行，剩下降为"停牌级"占位一并写入
        rows3 = [ph_row("2026-09-23") for _ in range(5)] + [row("2026-09-23") for _ in range(95)]
        kept3, refused3, _ = split_refused_days(rows3)
        assert len(kept3) == 100 and refused3 == {}

    def test_small_sample_not_judged(self):
        """行数不足最小样本量时不判定（避免小批次误杀真实停牌股）"""
        rows = [ph_row("2026-09-23") for _ in range(PLACEHOLDER_MIN_SAMPLE - 1)]
        kept, refused, _ = split_refused_days(rows)
        assert refused == {}
        assert len(kept) == PLACEHOLDER_MIN_SAMPLE - 1

    def test_threshold_boundary_exact_ratio_kept(self):
        """恰好等于阈值不算超（用 > 而非 >=），且分母含占位行"""
        total = 100
        n_ph = int(total * PLACEHOLDER_DAY_MAX_RATIO)
        rows = [ph_row("2026-09-23") for _ in range(n_ph)] + \
               [row("2026-09-23") for _ in range(total - n_ph)]
        kept, refused, _ = split_refused_days(rows)
        assert refused == {}
        assert len(kept) == total

    def test_mixed_dates_and_empty_input(self):
        assert split_refused_days([]) == ([], {}, 0)
        rows = [row("2026-09-22"), row("2026-09-21")]
        kept, refused, refused_rows = split_refused_days(rows)
        assert len(kept) == 2 and not refused and refused_rows == 0
