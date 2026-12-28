import pytest
pytestmark = pytest.mark.unit

"""
策略回测器单元测试（Backtrader 化：撮合/绩效由 bt 承担）

撮合规则（T+1/涨跌停/佣金/印花税）由 AShareBroker/AShareCommission 承担，
详见 tests/test_ashare_broker.py / test_ashare_commission.py。本文件保留
门面错误路径。
"""


class TestBacktester:
    def test_run_unknown_strategy(self):
        """未迁移为 bt.Strategy 类的策略应返回错误"""
        from client.services.backtester import Backtester

        result = Backtester().run("unknown", "600519.SH")
        assert "error" in result
