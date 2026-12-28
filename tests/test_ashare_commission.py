"""A 股佣金模型（AShareCommission）单元测试

费用公式（六轮 P2-2 修正）：
  买入 = 佣金（最低 5 元）+ 过户费
  卖出 = 佣金（最低 5 元）+ 过户费 + 印花税
方向由 size 符号区分（size > 0 买入、size < 0 卖出）。

**注意**：本文件显式传入费率参数，测的是**公式**，不绑定 settings.yaml 的当前
取值（后者由 `TestFeeConfigWiring` 单独覆盖）。
"""
import pytest

pytestmark = pytest.mark.unit

from client.services.backtrader.commission import AShareCommission


def _comm(**overrides) -> AShareCommission:
    """构造固定费率的佣金模型：万1 佣金 / 千0.5 印花税 / 过户费 0（默认）"""
    params = {"commission": 0.0001, "stamp_duty": 0.0005,
              "transfer_fee": 0.0, "min_commission": 5.0}
    params.update(overrides)
    return AShareCommission(**params)


class TestAShareCommission:
    def test_buy_small_lot_uses_min_commission(self):
        """小额买入佣金 < 5 元 → 按最低 5 元计"""
        # 100 股 × 10 元 = 1000 元，万 1 = 0.1 元 < 5
        assert _comm()._getcommission(100, 10, pseudoexec=True) == 5.0

    def test_buy_large_lot_proportional(self):
        """大额买入按万 1 比例计佣（> 5 元）"""
        # 10000 股 × 10 元 = 10 万，万 1 = 10 元
        assert _comm()._getcommission(10000, 10, pseudoexec=True) == pytest.approx(10.0)

    def test_sell_adds_stamp_duty(self):
        """卖出 = 佣金（最低 5 元）+ 印花税千 0.5"""
        # 1000 股 × 10 元 = 1 万：佣金 max(1,5)=5 + 印花税 10000×0.0005=5
        assert _comm()._getcommission(-1000, 10, pseudoexec=True) == pytest.approx(10.0)

    def test_buy_sell_side_asymmetric(self):
        """买卖费用不对称（卖出才有印花税）"""
        c = _comm()
        assert c._getcommission(-10000, 10, pseudoexec=True) > \
            c._getcommission(10000, 10, pseudoexec=True)

    def test_zero_size_no_commission(self):
        """0 股无费用"""
        assert _comm()._getcommission(0, 10, pseudoexec=True) == 0.0

    def test_transfer_fee_charged_both_sides(self):
        """过户费双向收取（六轮 P2-2 新增项）"""
        c = _comm(transfer_fee=1e-5)
        # 10000 股 × 10 元 = 10 万；佣金 10 + 过户费 100000×1e-5 = 1 → 11
        assert c._getcommission(10000, 10, pseudoexec=True) == pytest.approx(11.0)
        # 卖出：11 + 印花税 100000×0.0005 = 50 → 61
        assert c._getcommission(-10000, 10, pseudoexec=True) == pytest.approx(61.0)

    def test_stamp_duty_only_on_sell(self):
        """印花税只对卖出收取（买入不含）"""
        with_tax = _comm()
        no_tax = _comm(stamp_duty=0.0)
        assert (with_tax._getcommission(-10000, 10, pseudoexec=True)
                > no_tax._getcommission(-10000, 10, pseudoexec=True))
        assert (with_tax._getcommission(10000, 10, pseudoexec=True)
                == no_tax._getcommission(10000, 10, pseudoexec=True))


class TestFeeConfigWiring:
    """费率必须来自 settings.yaml（六轮 P2-2：此前是「死配置」，零引用）"""

    def test_defaults_come_from_settings(self):
        from client.services.app_config import trade_config
        from client.services.backtrader.commission import _DEFAULTS

        cfg = trade_config()
        if "commission_rate" in cfg:
            assert _DEFAULTS["commission"] == pytest.approx(float(cfg["commission_rate"]))
        if "stamp_tax_rate" in cfg:
            assert _DEFAULTS["stamp_duty"] == pytest.approx(float(cfg["stamp_tax_rate"]))
        if "transfer_fee_rate" in cfg:
            assert _DEFAULTS["transfer_fee"] == pytest.approx(float(cfg["transfer_fee_rate"]))

    def test_stamp_duty_is_half_of_old_hardcoded(self):
        """回归：印花税不得再回到硬编码的千 1（现行卖出为千 0.5）"""
        from client.services.backtrader.commission import _DEFAULTS
        assert _DEFAULTS["stamp_duty"] <= 0.0005 + 1e-12, \
            "印花税被改回千 1（2023-08-28 起卖出已减半为千 0.5）"

    def test_app_config_shared_reader(self):
        """统一配置入口可读且 path 指向 client/settings.yaml"""
        from client.services.app_config import load_settings, settings_path
        assert settings_path().name == "settings.yaml"
        assert isinstance(load_settings(), dict)
