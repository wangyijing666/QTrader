"""
策略系统领域模型

所有策略系统使用的数据结构定义在此。
"""
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional


class SignalSide(Enum):
    """信号方向"""
    BUY = "buy"
    SELL = "sell"
    HOLD = "hold"


class OrderStatus(Enum):
    """订单状态"""
    PENDING = "pending"
    SUBMITTED = "submitted"
    CANCELLED = "cancelled"
    FILLED = "filled"


class RouteMode(Enum):
    """路由执行模式"""
    AUTO = "auto"       # 自动执行
    ADVISE = "advise"   # 仅提示，等待确认


class OrderPriceType(Enum):
    """下单价格类型"""
    LIMIT_EXACT = "limit_exact"
    LIMIT_SIGNAL = "limit_signal"
    MARKET = "market"


class TriggerType(Enum):
    """Stage 触发条件类型"""
    PRICE_BELOW = "price_below"
    PRICE_ABOVE = "price_above"
    MA_CROSS = "ma_cross"
    LOSS_PCT_OF_COST = "loss_pct_of_cost"
    GAIN_PCT_OF_COST = "gain_pct_of_cost"


@dataclass
class Signal:
    """策略评估产生的信号"""
    side: SignalSide          # buy / sell / hold
    stock_code: str
    price: float              # 触发价格
    qty: Optional[int] = None          # 指定股数（可选）
    qty_pct: Optional[float] = None    # 仓位百分比（可选）
    reason: str = ""
    strategy_key: str = ""
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())

    def is_valid(self) -> bool:
        """信号是否有效"""
        return self.side != SignalSide.HOLD and self.price > 0


@dataclass
class Stage:
    """PriceTarget 策略档位

    stage 是 PriceTarget 类策略的触发档位：
    - 价格触发：低于/高于某个阈值时买入/卖出
    - 均线触发：均线金叉/死叉时操作
    - 浮动触发：基于持仓成本的盈亏比例
    """
    id: str                   # 档位 ID（防重复触发）
    trigger: TriggerType      # 触发条件
    value: float              # 触发值（价格/百分比等）
    action: str               # buy / sell / sell_pct
    qty_pct: float = 1.0      # 触发后执行比例
    sl_pct: Optional[float] = None     # 该档止损
    ma_period: Optional[int] = None    # 均线周期（trigger=ma_cross 时）
    buffer_pct: Optional[float] = None  # 缓冲百分比


@dataclass
class StrategyMeta:
    """策略元数据"""
    key: str
    name: str
    description: str = ""
    version: str = "v1"
    timeframe: str = "1d"     # 1d / 1m / W / M
    kind: str = "indicator"   # indicator / price_target
    default_params: dict = field(default_factory=dict)


@dataclass
class Route:
    """策略路由：一只股票挂载到一个策略上"""
    stock_code: str
    stock_name: str = ""
    strategy_key: str = ""
    mode: RouteMode = RouteMode.ADVISE
    max_position_pct: float = 0.15     # 单股仓位上限
    stop_loss_pct: float = 0.08        # 止损比例
    custom_params: dict = field(default_factory=dict)
    priority: int = 5
    order_price: OrderPriceType = OrderPriceType.LIMIT_SIGNAL
    limit_offset_pct: float = 0.01
    triggered_stages: list[str] = field(default_factory=list)
    locked_version: Optional[str] = None
    attached_at: str = field(default_factory=lambda: datetime.now().isoformat())


@dataclass
class PendingOrder:
    """待执行订单"""
    target_kind: str          # live / sim
    strategy_key: str
    stock_code: str
    stock_name: str = ""
    side: str = "buy"
    qty: Optional[int] = None
    signal_price: float = 0.0
    reason: str = ""
    status: OrderStatus = OrderStatus.PENDING
    target_at: Optional[str] = None
    placed_at: Optional[str] = None
    qmt_order_id: Optional[str] = None
