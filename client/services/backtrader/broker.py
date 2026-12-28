"""A 股撮合 Broker（Backtrader Broker 子类）

撮合规则（六轮审查 P0-5 / P1-2 修正）：

- **成交时点**：市价单在信号 bar 的**下一根 bar 开盘价**成交（bt 默认
  `coo=False` + `coc=False`），无前视。
- **T+1**：当日买入的股份当日不可卖。实现为「可卖 = 持仓 − 当日买入」，
  而非原先的「当日买过就一律禁卖」——后者会**错误禁止卖出前一日已持有的
  底仓**。该模型同时正确覆盖两种真实场景：
    · 无底仓：当日买入当日不可卖（纯 T+1）
    · 有底仓做 T：可先卖出底仓、当日再买回（A 股允许）
- **涨跌停**：以**执行 bar 的开盘价**与真实涨跌停价（前收 × (1 ± 板块阈值)，
  四舍五入到分）比较。原实现用成交 bar 的**收盘价**判定、却用**开盘价**成交，
  导致「一字涨停开盘」被算成可成交（虚增收益）、「开盘可买但收盘涨停」被误拒
  （错杀真实买点）。
  **76-SPEC 涨停概率成交（可选第二档）**：默认仍是硬拦截（`limit_up/down_chance=None`，
  行为不变）；显式给 [0,1) 概率时按二项分布抽成交——建模"封板排队可能排到"
  的真实场景（abu ABuSlippageBuyBase 同构）。抽中后按开盘价（+既有 slip）成交。
- **停牌**：执行 bar 成交量为 0 时不成交。
- **费用**：`AShareCommission`（佣金 + 印花税）。

板块涨跌停阈值由 `client.services.market_service.limit_pct` 提供
（主板 10% / 创业板·科创板 20% / 北交所 30%）。**ST 股 5% 尚未建模**
（需要 ST 名单/标记，见 45-spec 附录 B）。
"""
import random as _random

from backtrader.brokers.bbroker import BackBroker

from .commission import AShareCommission


def _slip_from_config() -> float:
    """从 settings.yaml `trade.slippage_pct` 读取回测滑点（单边）

    六轮 P2-2：此前 `slip_perc` 恒为 0 —— 成交价恒等于开盘价，对跳空、
    低流动性个股是明显的乐观假设。配置缺失时返回 0（保持旧行为）。
    """
    from client.services.app_config import trade_config
    try:
        return float(trade_config().get("slippage_pct", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _chance(v, cfg_key: str) -> float | None:
    """76-SPEC 概率参数解析：显式值优先（钳 [0,1]），否则读 settings.yaml；均无 → None（硬拦截）"""
    if v is not None:
        try:
            return min(max(float(v), 0.0), 1.0)
        except (TypeError, ValueError):
            return None
    try:
        from client.services.app_config import trade_config
        raw = trade_config().get(cfg_key)
        if raw is None:
            return None
        return min(max(float(raw), 0.0), 1.0)
    except (TypeError, ValueError):
        return None


def limit_prices(data) -> tuple[float, float]:
    """(涨停价, 跌停价)：委托统一撮合真源 matching.limit_prices（spec 65）"""
    from client.services.matching import limit_prices as _limit_prices
    return _limit_prices(float(data.close[-1]), getattr(data, "_name", ""))


class AShareBroker(BackBroker):
    """A 股撮合 Broker：T+1 + 涨跌停 + 万1佣金/印花税（市价单次日开盘成交）

    `t_plus_1=False`（分时级别策略日内做T）时完全关闭 T+1 检查。
    注意：正确建模「有底仓做T」不需要关闭 T+1 —— 本 Broker 的
    「可卖 = 持仓 − 当日买入」已经允许卖出底仓。
    """

    def __init__(self, t_plus_1: bool = True, slip: float | None = None,
                 commission_rate: float | None = None,
                 limit_up_chance: float | None = None,
                 limit_down_chance: float | None = None,
                 random_seed: int | None = None):
        """Args:
            t_plus_1: True 启用 T+1 检查（默认）
            slip: 滑点单边比例覆盖值。**刻意不叫 `slip_perc`** —— 那是 bt 的
                参数名，会被 MetaParams 提前消费、根本传不到本 `__init__`，
                导致「显式传 0 也被配置覆盖」的隐蔽 bug。None = 用 settings.yaml。
            commission_rate: 佣金率覆盖值（前端「交易成本」下拉）；None = 用配置。
                **刻意不叫 `commission`** —— 实测 `commission` 也在
                `bt.brokers.BackBroker.params` 里，MetaParams 会把它吃掉，
                本 `__init__` 收到的是 None → 前端改费率完全不生效。同 slip 的
                命名规避手法。
            limit_up_chance / limit_down_chance: 76-SPEC 涨停/跌停**概率成交**
                （[0,1]；None=默认硬拦截保持旧行为；显式给值时封板按二项分布
                抽成交——本 Broker 只在开盘成交，该概率即"竞价封板排到队"的
                终值，abu 竞价降概率 0.8 因子已内含在调用方给的值里）。显式值
                优先，否则读 settings.yaml `trade.limit_up_deal_chance` /
                `trade.limit_down_deal_chance`。建议 random_seed 配合使用（可复现）。
            random_seed: 概率成交随机源种子（回测可复现；None=真随机）。
        """
        super().__init__()
        # 用 A 股佣金模型覆盖 bt 默认无佣金；commission_rate 非空时用调用方指定费率
        if commission_rate is not None:
            self.addcommissioninfo(AShareCommission(commission=float(commission_rate)))
        else:
            self.addcommissioninfo(AShareCommission())
        # 滑点（六轮 P2-2）：显式 slip 优先，否则取 settings.yaml。
        # 关键：bt 的 `_try_exec_market` 以 `doslip=self.p.slip_open` 调
        # `_slip_up` —— **`slip_open=False` 时 slip_perc 完全不生效**。本引擎
        # 全部是「信号 bar 收盘下单 → 次 bar 开盘成交」的市价单，因此必须
        # 同时打开 slip_open，否则滑点配置形同虚设。
        self.p.slip_perc = float(_slip_from_config() if slip is None else slip)
        self.p.slip_open = self.p.slip_perc > 0
        # 76-SPEC：涨跌停概率成交（None=硬拦截，行为不变）
        self._limit_up_chance = _chance(limit_up_chance, "limit_up_deal_chance")
        self._limit_down_chance = _chance(limit_down_chance, "limit_down_deal_chance")
        self._rng = _random.Random(random_seed)
        # T+1 依据：{data: (交易日, 当日买入股数)}
        self._t1_bought: dict = {}
        self.t_plus_1 = t_plus_1

    def _prob_fill(self, chance: float | None) -> bool:
        """76-SPEC：封板二项抽成交。None（未启用）→ False（硬拦截，行为不变）"""
        if chance is None:
            return False
        if chance >= 1.0:
            return True
        return self._rng.random() < chance

    # ── T+1 可用股份 ──

    def _today_bought(self, data) -> int:
        """当日已买入股数（跨交易日自动失效）"""
        rec = self._t1_bought.get(data)
        if not rec:
            return 0
        day, qty = rec
        try:
            cur = data.datetime.datetime(0).date()
        except (IndexError, AttributeError):
            return 0
        return qty if day == cur else 0

    def _sellable_size(self, data) -> int:
        """当日可卖股数 = 持仓 − 当日买入"""
        pos = self.getposition(data).size
        return max(0, pos - self._today_bought(data))

    # ── 市价单执行拦截（停牌 / 涨跌停 / T+1）──

    def _try_exec_market(self, order, popen, phigh, plow):
        """市价单执行前拦截：停牌 / 涨停拒买 / 跌停拒卖 / T+1 可用股份不足"""
        data = order.data

        # 停牌：执行 bar 无成交量 → 不成交（挂起等下一根）
        try:
            if float(data.volume[0]) <= 0:
                return
        except (IndexError, TypeError, ValueError):
            pass

        up, down = limit_prices(data)
        if order.isbuy():
            # 一字涨停开盘买不进（挂起等次日）；76-SPEC：启用概率成交时按
            # 二项分布抽"排队排到"——抽中继续按开盘价撮合，未中挂起
            if popen is not None and float(popen) >= up \
                    and not self._prob_fill(self._limit_up_chance):
                return
        else:
            # 一字跌停开盘卖不出（挂起等次日）；76-SPEC 对称概率成交
            if popen is not None and float(popen) <= down \
                    and not self._prob_fill(self._limit_down_chance):
                return
            # T+1：当日买入部分不可卖（底仓仍可卖）
            # 注意：backtrader 的卖单 size 为负数（实测 order.size = -100），
            # 必须取绝对值再与可卖股数比较，否则判断恒为 False（形同未生效）。
            if self.t_plus_1 and abs(order.size) > self._sellable_size(data):
                return

        return super()._try_exec_market(order, popen, phigh, plow)

    # ── 成交后累计当日买入（T+1 依据）──

    def _execute(self, order, ago=None, price=None, cash=None, position=None,
                 dtcoc=None):
        ret = super()._execute(order, ago=ago, price=price, cash=cash,
                               position=position, dtcoc=dtcoc)
        if ago is None or not order.executed.size or not order.isbuy():
            return ret
        try:
            day = order.data.datetime.datetime(0).date()
        except (IndexError, AttributeError):
            return ret
        prev = self._t1_bought.get(order.data)
        qty = (prev[1] if prev and prev[0] == day else 0) + order.executed.size
        self._t1_bought[order.data] = (day, qty)
        return ret
