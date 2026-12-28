"""AI 下单提案服务测试（人工确认门）

覆盖 client.services.order_proposal：
  - ai_order_confirm_enabled：确认门开关读取
  - create_proposal / get_proposal / list_proposals / cancel_proposal / confirm_proposal
提案写入本地 SQLite（~/.qtrader local.db），confirm 时 mock 数据源下单。
"""
import threading
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.integration

from client.services.order_proposal import (
    ai_order_confirm_enabled,
    cancel_proposal,
    confirm_proposal,
    create_proposal,
    get_proposal,
    list_proposals,
)


@pytest.fixture(autouse=True)
def _clean_proposals():
    """每个测试前清空提案表，保证独立"""
    from client.services.local_db import get_db
    db = get_db()
    db.execute_update("DELETE FROM order_proposals")
    yield
    db.execute_update("DELETE FROM order_proposals")


class TestAiOrderConfirmEnabled:
    """确认门开关"""

    def test_default_true_when_settings_missing(self, monkeypatch, tmp_path):
        """settings.yaml 缺失时默认开启确认门"""
        import client.services.order_proposal as op
        monkeypatch.setattr(op, "_settings_path", lambda: tmp_path / "no-settings.yaml")
        assert op.ai_order_confirm_enabled() is True

    def test_confirm_mode_from_settings(self):
        """现有 settings.yaml trade.ai_order_mode=confirm → 开启"""
        assert ai_order_confirm_enabled() is True

    def test_direct_mode_disabled(self, monkeypatch, tmp_path):
        """mode=direct 时确认门关闭"""
        import client.services.order_proposal as op
        import yaml
        cfg_file = tmp_path / "settings.yaml"
        cfg_file.write_text(yaml.dump({"trade": {"ai_order_mode": "direct"}}), encoding="utf-8")
        monkeypatch.setattr(op, "_settings_path", lambda: cfg_file)
        assert op.ai_order_confirm_enabled() is False


class TestProposalLifecycle:
    """提案创建/查询/撤销/确认"""

    def test_create_and_get(self):
        pid = create_proposal("600519.SH", "buy", 100, price=1200.0, stock_name="贵州茅台", reason="测试")
        assert pid > 0
        p = get_proposal(pid)
        assert p["stock_code"] == "600519.SH"
        assert p["side"] == "buy"
        assert p["qty"] == 100
        assert p["price"] == 1200.0
        assert p["status"] == "pending"

    def test_list_filter(self):
        create_proposal("600519.SH", "buy", 100)
        pid2 = create_proposal("000001.SZ", "sell", 200)
        assert len(list_proposals()) == 2
        assert len(list_proposals("pending")) == 2
        cancel_proposal(pid2)
        assert len(list_proposals("pending")) == 1

    def test_cancel_only_pending(self):
        pid = create_proposal("600519.SH", "buy", 100)
        assert cancel_proposal(pid) is True
        assert get_proposal(pid)["status"] == "canceled"
        assert cancel_proposal(pid) is False

    def test_confirm_calls_source_and_marks_done(self):
        pid = create_proposal("600519.SH", "buy", 100)
        src = MagicMock()
        src.place_order.return_value = {"order_id": "ORD1", "stock_code": "600519.SH"}
        mgr = MagicMock()
        mgr.get_active.return_value = src
        with patch("client.services.data_source.DataSourceManager", return_value=mgr):
            r = confirm_proposal(pid)
        assert r["ok"] is True
        assert r["order_id"] == "ORD1"
        src.place_order.assert_called_once_with("600519.SH", "buy", 100, 0.0, "")
        assert get_proposal(pid)["status"] == "confirmed"

    def test_confirm_non_pending_fails(self):
        pid = create_proposal("600519.SH", "buy", 100)
        cancel_proposal(pid)
        src = MagicMock()
        src.supports_trading = True
        mgr = MagicMock()
        mgr.get_active.return_value = src
        with patch("client.services.data_source.DataSourceManager", return_value=mgr):
            r = confirm_proposal(pid)
        assert r["ok"] is False

    def test_confirm_missing_proposal(self):
        src = MagicMock()
        src.supports_trading = True
        mgr = MagicMock()
        mgr.get_active.return_value = src
        with patch("client.services.data_source.DataSourceManager", return_value=mgr):
            r = confirm_proposal(99999)
        assert r["ok"] is False

    def test_confirm_unsupported_trading_keeps_pending(self):
        """只读数据源（共享内存）不得把提案推进到 confirmed/failed"""
        pid = create_proposal("600519.SH", "buy", 100)
        src = MagicMock()
        src.supports_trading = False
        mgr = MagicMock()
        mgr.get_active.return_value = src
        with patch("client.services.data_source.DataSourceManager", return_value=mgr):
            r = confirm_proposal(pid)
        assert r["ok"] is False
        assert "不支持实盘交易" in r["msg"]
        assert get_proposal(pid)["status"] == "pending"
        src.place_order.assert_not_called()

    def test_confirm_order_unknown_result_goes_failed_not_pending(self):
        """提交结果未知时**不得**回到 pending（否则再点一次确认 = 重复下单）

        旧行为是"下单失败回滚 pending 允许重试"。但 `_api_post` 把连接失败/超时/
        5xx 统一吞成 None，无法区分"没发出去"与"发出去了没收到回执"；超时场景下
        回滚成 pending 会让用户二次确认同一提案，造成重复委托。现落到终态 failed，
        要求人工到券商端核对。
        """
        pid = create_proposal("600519.SH", "buy", 100)
        src = MagicMock()
        src.place_order.return_value = None
        mgr = MagicMock()
        mgr.get_active.return_value = src
        with patch("client.services.data_source.DataSourceManager", return_value=mgr):
            r = confirm_proposal(pid)
        assert r["ok"] is False
        assert get_proposal(pid)["status"] == "failed"
        # 终态不可再次确认
        with patch("client.services.data_source.DataSourceManager", return_value=mgr):
            r2 = confirm_proposal(pid)
        assert r2["ok"] is False
        assert src.place_order.call_count == 1, "未知结果不得触发第二次下单"

    def test_confirm_place_order_exception_goes_failed(self):
        """place_order 抛异常穿透时也不得留在 confirmed 或回到 pending"""
        pid = create_proposal("600519.SH", "buy", 100)
        src = MagicMock()
        src.place_order.side_effect = RuntimeError("bridge exploded")
        mgr = MagicMock()
        mgr.get_active.return_value = src
        with patch("client.services.data_source.DataSourceManager", return_value=mgr):
            r = confirm_proposal(pid)
        assert r["ok"] is False
        assert "未知" in r["msg"]
        assert get_proposal(pid)["status"] == "failed"


class TestConfirmConcurrency:
    """H13 并发确认 TOCTOU：同一 pending 提案并发确认只允许下一单"""

    def test_concurrent_confirm_single_order(self):
        pid = create_proposal("600519.SH", "buy", 100)
        src = MagicMock()
        src.place_order.return_value = {"order_id": "ORD1", "stock_code": "600519.SH"}
        mgr = MagicMock()
        mgr.get_active.return_value = src

        barrier = threading.Barrier(2)
        results = []

        def _do():
            barrier.wait()  # 尽量同时进入 confirm_proposal，制造竞态窗口
            results.append(confirm_proposal(pid))

        # patch 提升到线程外层：patch 是进程级全局状态，若各线程在各自 with 内
        # patch，先退出线程会把模块属性恢复为真实类，导致另一线程下单读到真实
        # 数据源（place_order 返回 None → flaky）。统一覆盖整个并发段即可。
        with patch("client.services.data_source.DataSourceManager", return_value=mgr):
            threads = [threading.Thread(target=_do) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        ok_count = sum(1 for r in results if r["ok"])
        assert ok_count == 1                 # 只有一个请求认领成功
        assert src.place_order.call_count == 1  # 只下一单，杜绝重复下单
        assert get_proposal(pid)["status"] == "confirmed"
