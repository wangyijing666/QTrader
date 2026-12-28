"""工具层股票代码规范化（101-SPEC 衍生修复 B 的测试）

背景：`build_snapshot` / `get_kline` 等按 `stock_code` 精确查库，库里是
`603341.SH`；工具若只做 `as_str()` 不做后缀补全，用 `603341` 就查不到，
报「无 K 线数据」——模型据此得出「该公司无数据」的错误结论。

2026-10-21 实测：`review_signal` 因该原因失败 13 次。
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from client.services.data_source import normalize_stock_code
from client.tools.deps import normalize_code, normalize_code_or_raw


class TestNormalizeStockCode:
    @pytest.mark.parametrize(("raw", "want"), [
        ("600519", "600519.SH"),
        ("603341", "603341.SH"),
        ("688981", "688981.SH"),
        ("000001", "000001.SZ"),
        ("300638", "300638.SZ"),
        ("002305", "002305.SZ"),
        ("430047", "430047.BJ"),
        ("830799", "830799.BJ"),
        ("920001", "920001.BJ"),
        ("600519.sh", "600519.SH"),
        ("600519.SH", "600519.SH"),
    ])
    def test_stock_codes(self, raw, want):
        """普通 A 股代码补全与大小写归一"""
        assert normalize_stock_code(raw) == want

    @pytest.mark.parametrize(("raw", "want"), [
        ("399001", ""),   # 深证成指：严格口径不认（80-SPEC 契约，勿改）
        ("399006", ""),   # 创业板指
    ])
    def test_sz_index_rejected_by_strict_normalizer(self, raw, want):
        """`normalize_stock_code` 是严格口径：只认股票/ETF/转债，指数返回空串

        指数补后缀由工具层 `normalize_code_or_raw` 负责（见 TestNormalizeCodeWrapper）。
        """
        assert normalize_stock_code(raw) == want

    def test_unknown_returns_empty(self):
        """无法识别的输入返回空串（由调用方决定如何回落）"""
        assert normalize_stock_code("") == ""
        assert normalize_stock_code("abc") == ""
        assert normalize_stock_code("12345") == ""


class TestNormalizeCodeWrapper:
    def test_delegates_and_handles_none(self):
        """工具层包装：None / 非字符串不崩，正常代码透传"""
        assert normalize_code("603341") == "603341.SH"
        assert normalize_code(None) == ""
        assert normalize_code(600519) == "600519.SH"

    def test_unknown_stays_empty(self):
        """识别失败返回空串，调用方据此决定是否回落到原值"""
        assert normalize_code("abc") == ""

    @pytest.mark.parametrize(("raw", "want"), [
        ("399001", "399001.SZ"),   # 深证成指
        ("399006", "399006.SZ"),   # 创业板指
        ("600519", "600519.SH"),
    ])
    def test_index_gets_suffix_at_tool_layer(self, raw, want):
        """工具层补指数后缀：严格口径不认指数，但工具层查行情需要完整代码"""
        assert normalize_code_or_raw(raw) == want

    def test_unknown_keeps_raw(self):
        """识别失败保留原值，不猜市场"""
        assert normalize_code_or_raw("abc") == "abc"
        assert normalize_code_or_raw("") == ""
