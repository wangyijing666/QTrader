"""A 股佣金模型（Backtrader CommInfoBase 子类）

费用构成（六轮 P2-2 修正）：

| 费用 | 方向 | 费率来源 | 默认 |
|---|---|---|---|
| 佣金 | 双向 | `trade.commission_rate` | 0.00028（万 2.8） |
| 印花税 | **仅卖出** | `trade.stamp_tax_rate` | 0.0005（千 0.5） |
| 过户费 | 双向 | `trade.transfer_fee_rate` | 1e-5 |
| 最低佣金 | 双向 | `trade.min_commission` | 5 元 |

**修正前的问题**：印花税硬编码为**千 1**（0.001，2023-08-28 起已减半为千 0.5，
高估一倍）、完全**不含过户费**；而 `client/settings.yaml` 里其实配置了正确的
`stamp_tax_rate: 0.0005` 与 `transfer_fee_rate: 1.0e-05` —— 但这两个键在
`client/` Python 代码中**零引用**（死配置），回测跑的是另一套硬编码费率。

现改为统一从配置读取（`client/services/app_config.py`），回测 / 参数优化 /
实盘口径一致。参数仍可显式覆盖，便于单测与逐笔核对。

买卖方向由 size 符号区分：size > 0 买入，size < 0 卖出（与 `BackBroker._execute`
的调用一致）。
"""
from __future__ import annotations

import backtrader as bt

from client.services.app_config import trade_config
from client.services.matching import calc_fees


def _fee_params() -> dict:
    """从 settings.yaml 的 trade 节解析费率（缺失/非法 → 内置默认）"""
    cfg = trade_config()

    def _num(key: str, default: float) -> float:
        try:
            return float(cfg.get(key, default))
        except (TypeError, ValueError):
            return default

    return {
        "commission": _num("commission_rate", 0.00028),
        "stamp_duty": _num("stamp_tax_rate", 0.0005),
        "transfer_fee": _num("transfer_fee_rate", 1e-5),
        "min_commission": _num("min_commission", 5.0),
    }


_DEFAULTS = _fee_params()


class AShareCommission(bt.CommInfoBase):
    """A 股佣金模型：双向佣金（最低 5 元）+ 双向过户费 + 卖出印花税"""

    params = (
        ("commission", _DEFAULTS["commission"]),        # 佣金率（双向）
        ("stocklike", True),
        ("commtype", bt.CommInfoBase.COMM_PERC),
        ("percabs", True),           # commission 为小数 0.00028，非百分比数值
        ("stamp_duty", _DEFAULTS["stamp_duty"]),        # 卖出印花税
        ("transfer_fee", _DEFAULTS["transfer_fee"]),    # 过户费（双向）
        ("min_commission", _DEFAULTS["min_commission"]),  # 最低佣金（元）
    )

    def _getcommission(self, size, price, pseudoexec):
        """委托统一撮合真源 matching.calc_fees（spec 65）

        买入 = 佣金（最低 5 元）+ 过户费
        卖出 = 佣金（最低 5 元）+ 过户费 + 印花税
        """
        if size == 0:
            return 0.0
        return calc_fees(
            price, abs(int(size)), is_sell=size < 0,
            commission_rate=self.p.commission,
            stamp_duty=self.p.stamp_duty,
            transfer_fee=self.p.transfer_fee,
            min_commission=self.p.min_commission,
        )
