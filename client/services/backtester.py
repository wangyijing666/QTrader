"""策略回测器 — 单股单策略历史回测（Backtrader 引擎单路径）

撮合（T+1 / 涨跌停 / 佣金 / 印花税）、仓位（整手）、绩效指标全部由
Backtrader（AShareBroker / AShareSizer / analyzers）承担（02-12 spec），
本模块仅保留门面：`Backtester.run()` → `BacktraderEngine.run()`。

用法:
    from client.services.backtester import Backtester
    bt = Backtester()
    result = bt.run("ma-crossover", "600519.SH", count=240)
    # result["metrics"]["total_return_pct"], result["trades"], ...
"""
from typing import Optional

from client.services.strategy_loader import get_strategy_loader
from client.services.data_source import DataSourceManager


class Backtester:
    """策略回测器门面（Backtrader 引擎单路径）"""

    def __init__(self):
        # 确保数据源已注册（引擎 _load_kline 需要）
        import client.services.qmt_shared_source  # noqa: F401
        self._loader = get_strategy_loader()
        self._data_src = DataSourceManager().get_active()

    def run(
        self,
        strategy_key: str,
        stock_code: str,
        count: int = 240,
        cash: float = 100000.0,
        params: Optional[dict] = None,
    ) -> dict:
        """执行单只股票策略回测（Backtrader 引擎直接跑 bt.Strategy 类）

        Args:
            strategy_key: 策略标识
            stock_code: 股票代码
            count: 回测使用的 K 线根数
            cash: 初始资金
            params: 策略参数覆盖

        Returns:
            BacktestResult dict
        """
        from client.services.backtrader_engine import BacktraderEngine
        return BacktraderEngine().run(strategy_key, stock_code, count, cash, params)
