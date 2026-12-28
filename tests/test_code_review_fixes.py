"""全量审查修复的回归测试（2026-09-25 轮次）

覆盖本轮审查确认并修复的缺陷，每条用例对应一个**真实触发过的后果**，
防止后续重构把它们改回去。逐条编号与 `docs/review/` 报告一致：

- A-C1  数据源配置接口明文回传 token/账号 → 脱敏 + "脱敏值=不修改"往返
- B1-C1 分时内存缓存键只有 code → 历史分时与当日分时互相污染
- B1-H1 批量 K 线缺省复权口径 follow → 违反 spec 49 单一真源 front
- B1-H5 无 tick 时返回全 0 广度并被写入快照缓存 → 改为 None
- C-H2  限额配置为 0 静默关闭风控 → fail-closed
- C-H3  place_order 结果未知时回滚 pending → 重复下单（见 test_order_proposal）
- D-C2  session_id 路径穿越 → 白名单 + resolve 复核
- E-H2  qty_pct 越界被 bt abs() 放大成满仓 → 拒绝/夹取
- E-H6  AShareBroker(commission=...) 被 MetaParams 吞掉 → 前端费率下拉失效
- G-M1  占位判据要求 close>0 → 全 0 行绕过日级闸门
"""
import os
import re
import threading
import time

import pytest

pytestmark = pytest.mark.unit


# ════════════════════════════════════════════════════════════
# A-C1：凭据脱敏 + 往返语义
# ════════════════════════════════════════════════════════════

class TestCredentialMasking:
    def test_mask_hides_middle(self):
        from client.app.settings_api import _mask
        masked = _mask("learnivio_token_12345678")
        assert "learnivio_token_12345678" not in masked
        assert masked.startswith("lea")
        assert masked.endswith("78")
        assert "*" in masked

    def test_mask_empty_stays_empty(self):
        from client.app.settings_api import _mask
        assert _mask("") == ""
        assert _mask(None) == ""

    def test_keep_secret_semantics(self):
        """空值 / 与脱敏值相同 = 未修改 → 保留库中原值"""
        from client.app.settings_api import _keep_secret, _mask
        real = "learnivio_token_12345678"
        assert _keep_secret("", real) is True
        assert _keep_secret(None, real) is True
        assert _keep_secret(_mask(real), real) is True
        assert _keep_secret("brand-new-token", real) is False

    def test_get_does_not_leak_secret(self, tmp_path, monkeypatch):
        """GET /data-source 不得出现明文 account_id"""
        import client.app.settings_api as mod
        account = "8890751234"
        cfg_file = tmp_path / "settings.yaml"
        cfg_file.write_text(
            "data_source:\n  active: qmt_shared\n  qmt_shared:\n"
            f"    account_id: {account}\n",
            encoding="utf-8")
        monkeypatch.setattr(mod, "SETTINGS_PATH", cfg_file)

        from flask import Flask
        app = Flask(__name__)
        app.register_blueprint(mod.settings_bp, url_prefix="/api/local/settings")
        body = app.test_client().get("/api/local/settings/data-source").get_data(as_text=True)
        assert account not in body
        assert "account_id_set" in body


# ════════════════════════════════════════════════════════════
# B1-H1：批量 K 线复权口径默认必须与单只一致（front）
# ════════════════════════════════════════════════════════════

class TestBatchKlineDividendDefault:
    def test_default_is_front(self):
        import inspect
        from client.services.qmt_shared_source import QmtSharedSource
        from client.services.qmt_utils import DIVIDEND_TYPE
        sig = inspect.signature(QmtSharedSource.get_batch_kline)
        assert sig.parameters["dividend_type"].default == DIVIDEND_TYPE
        assert DIVIDEND_TYPE == "front"

    def test_matches_single_kline_default(self):
        import inspect
        from client.services.qmt_shared_source import QmtSharedSource
        single = inspect.signature(QmtSharedSource.get_kline).parameters["dividend_type"].default
        batch = inspect.signature(QmtSharedSource.get_batch_kline).parameters["dividend_type"].default
        assert single == batch, "批量与单只复权口径必须同源（spec 49）"


# ════════════════════════════════════════════════════════════
# B1-H5：市场概览不得把"数据源全挂"渲染成"全 0 广度"
# ════════════════════════════════════════════════════════════

class TestMarketOverviewRobustness:
    def _api(self, tick, codes):
        from client.services.market_aggregate import MarketAggregator

        class _Source:
            def get_market_ticks(self, wanted):
                if not tick:
                    return {}
                return {code: tick[code] for code in wanted if code in tick}

            def get_all_stock_codes(self):
                return codes

        return MarketAggregator(_Source())

    def test_zero_last_close_does_not_crash(self):
        """昨收为 0（停牌/占位行）时不得 ZeroDivisionError"""
        tick = {"000001.SH": {"lastPrice": 3200.0, "lastClose": 0}}
        api = self._api(tick, ["000001.SH"])
        out = api.market_overview()
        # 指数被跳过（无有效昨收），且全市场无 tick → 返回 None（而非全 0 广度）
        assert out is None

    def test_string_values_do_not_crash(self):
        """桥接可能以字符串返回数值（default=str）→ 不得 TypeError"""
        tick = {"000001.SH": {"lastPrice": "3200.5", "lastClose": "3180.0"}}
        api = self._api(tick, ["000001.SH"])
        out = api.market_overview()   # 此前此处抛 TypeError → 接口 500
        assert out is not None
        idx = out["indices"][0]
        assert idx["last_price"] == pytest.approx(3200.5)
        assert idx["change_pct"] == pytest.approx(round((3200.5 / 3180.0 - 1) * 100, 2))

    def test_no_tick_returns_none(self):
        api = self._api(None, ["600519.SH"])
        assert api.market_overview() is None


# ════════════════════════════════════════════════════════════
# C-H2：限额配置写错必须 fail-closed（不能静默关闭风控）
# ════════════════════════════════════════════════════════════

class TestOrderLimitsFailClosed:
    def _patch_cfg(self, monkeypatch, cfg):
        import client.services.order_validation as mod
        monkeypatch.setattr(mod, "_trade_cfg", lambda: cfg)

    def test_zero_max_qty_rejected(self, monkeypatch):
        from client.services.order_validation import limits_config_error, validate_order
        self._patch_cfg(monkeypatch, {"max_order_qty": 0})
        assert limits_config_error()
        r = validate_order("600519.SH", "buy", 100)
        assert r["ok"] is False

    def test_zero_max_amount_rejected(self, monkeypatch):
        from client.services.order_validation import limits_config_error
        self._patch_cfg(monkeypatch, {"max_order_amount": 0})
        assert limits_config_error()

    def test_nonnumeric_rejected(self, monkeypatch):
        from client.services.order_validation import limits_config_error
        self._patch_cfg(monkeypatch, {"max_order_qty": "abc"})
        assert limits_config_error()

    def test_missing_keys_use_defaults(self, monkeypatch):
        from client.services.order_validation import limits_config_error, order_limits
        self._patch_cfg(monkeypatch, {})
        assert limits_config_error() == ""
        max_qty, max_amount = order_limits()
        assert max_qty > 0 and max_amount > 0

    def test_nan_price_rejected(self):
        """float('nan') 与任何比较都 False → 会绕过全部价格闸门"""
        from client.services.order_validation import validate_order
        assert validate_order("600519.SH", "buy", 100, float("nan"))["ok"] is False
        assert validate_order("600519.SH", "buy", 100, "nan")["ok"] is False
        assert validate_order("600519.SH", "buy", 100, float("inf"))["ok"] is False

    def test_fractional_qty_rejected_not_truncated(self):
        """qty=100.9 此前被 int() 静默截断为 100（改了用户意图）"""
        from client.services.order_validation import validate_order
        r = validate_order("600519.SH", "buy", 100.9)
        assert r["ok"] is False

    def test_integral_float_qty_ok(self):
        from client.services.order_validation import validate_order
        r = validate_order("600519.SH", "buy", 100.0, 10.0)
        assert r["ok"] is True and r["qty"] == 100


# ════════════════════════════════════════════════════════════
# D-C2：session_id 路径穿越
# ════════════════════════════════════════════════════════════

class TestSessionPathTraversal:
    def test_traversal_ids_rejected(self):
        from client.app.chat_api import _safe_session_path
        for bad in ("../../etc/passwd", "..\\..\\win.ini", "a/b", "a\\b",
                    "..", ".", "x" * 65, "", "  ", "sess\x00id", "sess;rm"):
            assert _safe_session_path(bad) is None, f"应拒绝: {bad!r}"

    def test_normal_id_accepted(self):
        from client.app.chat_api import _SESSION_DIR, _safe_session_path
        p = _safe_session_path("abc-123_XYZ")
        assert p is not None
        assert p.parent == _SESSION_DIR.resolve()
        assert p.name == "abc-123_XYZ.jsonl"

    def test_remove_rejects_traversal(self, tmp_path, monkeypatch):
        """删除接口不得删到会话目录之外的文件"""
        import client.app.chat_api as mod
        outside = tmp_path / "victim.jsonl"
        outside.write_text("important", encoding="utf-8")
        mod._remove_session_file(f"../../{tmp_path.name}/victim")
        assert outside.exists(), "越界删除必须被拒绝"


# ════════════════════════════════════════════════════════════
# E-H2：qty_pct 越界不得被放大成满仓
# ════════════════════════════════════════════════════════════

class TestSizerBounds:
    def _sizer(self, qty_pct):
        from client.services.backtrader.sizer import AShareSizer
        s = AShareSizer()
        s.p.qty_pct = qty_pct
        return s

    class _Data:
        class _Line:
            def __init__(self, v):
                self._v = v

            def __getitem__(self, _i):
                return self._v
        close = None

    def _run(self, qty_pct, cash=100000.0, price=10.0):
        s = self._sizer(qty_pct)
        d = self._Data()
        d.close = self._Data._Line(price)
        return s._getsizing(None, cash, d, True)

    def test_negative_qty_pct_returns_zero(self):
        """-50 此前经 bt abs() 变成满仓买入"""
        assert self._run(-50) == 0

    def test_nan_qty_pct_returns_zero(self):
        assert self._run(float("nan")) == 0

    def test_over_100_clamped_to_full(self):
        """1000 此前算出超额股数 → 逐笔 Margin 拒单"""
        assert self._run(1000) == self._run(100)

    def test_normal_pct_is_lot_aligned(self):
        got = self._run(50)
        assert got > 0 and got % 100 == 0


# ════════════════════════════════════════════════════════════
# E-H6：AShareBroker 费率覆盖必须真的生效
# ════════════════════════════════════════════════════════════

class TestBrokerCommissionOverride:
    def test_commission_rate_reaches_comminfo(self):
        """`commission=` 是 bt BrokerBase.params 的键，会被 MetaParams 吞掉"""
        from client.services.backtrader.broker import AShareBroker
        b = AShareBroker(commission_rate=0.005)
        rates = {getattr(ci.p, "commission", None) for ci in b.comminfo.values()}
        assert 0.005 in rates, f"费率覆盖未生效: {rates}"

    def test_default_uses_settings(self):
        from client.services.backtrader.broker import AShareBroker
        b = AShareBroker()
        rates = {getattr(ci.p, "commission", None) for ci in b.comminfo.values()}
        assert rates and 0.005 not in rates

    def test_commission_keyword_still_swallowed(self):
        """保留现状证据：bt 会吃掉 commission= 关键字（故必须用 commission_rate）"""
        import backtrader as bt
        assert "commission" in dict(bt.brokers.BackBroker.params._getpairs())


# ════════════════════════════════════════════════════════════
# G-M1：全 0 行必须判为占位（否则绕过日级闸门入库）
# ════════════════════════════════════════════════════════════

class TestPlaceholderGate:
    def test_all_zero_row_is_placeholder(self):
        from client.services.kline_quality import is_placeholder_bar
        assert is_placeholder_bar(0, 0, 0, 0, 0) is True

    def test_flat_prev_close_row_is_placeholder(self):
        from client.services.kline_quality import is_placeholder_bar
        assert is_placeholder_bar(9.13, 9.13, 9.13, 9.13, 0) is True

    def test_real_and_moving_rows_are_not(self):
        from client.services.kline_quality import is_placeholder_bar
        assert is_placeholder_bar(9.08, 9.20, 9.04, 9.13, 468093) is False
        assert is_placeholder_bar(9.00, 9.20, 8.90, 9.13, 0) is False

    def test_all_zero_day_is_refused_by_daily_gate(self):
        """一天全是 0 价占位行 → 整日拒写（2026-09 事故形态）"""
        from datetime import date
        from client.services.kline_quality import split_refused_days
        rows = [(date(2026, 9, 23), 0.0, 0.0, 0.0, 0.0, 0, 0) for _ in range(20)]
        kept, refused, refused_rows = split_refused_days(rows)
        assert not kept
        assert refused, "全 0 占位日必须被拒写"
        assert refused_rows


# ════════════════════════════════════════════════════════════
# 配置读取缓存（性能）：重复读取不得反复解析 YAML
# ════════════════════════════════════════════════════════════

class TestConfigReadCaching:
    def test_repeated_load_returns_cached_object(self):
        from client.services import data_source as mod
        a = mod._load_config()
        b = mod._load_config()
        assert a is b, "配置应缓存（此前每次构造客户端都重新读盘+解析 YAML ≈3.4ms）"
