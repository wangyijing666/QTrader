"""
数据源抽象层 — 统一行情/交易的接口契约

数据源:
  - qmt_shared: 通过共享内存通道访问 QMT（qmt_collect/qmt_shared_loader.py），
    当前唯一数据源（HTTP 桥接与 miniQMT/xtdata 直连均已下线）

用法:
    from client.services.data_source import DataSourceManager
    src = DataSourceManager().get_active()
    quote = src.get_realtime_quote("600519.SH")
"""
from __future__ import annotations

from abc import ABC, abstractmethod
import re
import threading
import time
from typing import Any, Callable, Literal, Optional

from client.services.collection_progress import CollectionProgressCallback


def normalize_stock_code(q: str) -> str:
    """6 位代码 / 完整代码 → 带市场后缀的完整格式；非代码输入返回空串

    各数据源与股票提及解析共用的代码规范化入口，避免重复实现。
    """
    q = (q or "").strip()
    if re.fullmatch(r"\d{6}\.[A-Za-z]{2}", q):
        return q.upper()
    if re.fullmatch(r"\d{6}", q):
        # H5：长前缀优先匹配——92 开头是北交所，不能被 "9" 误判为沪市
        if q.startswith(("92", "8", "4")):
            return f"{q}.BJ"
        if q.startswith(("60", "68", "5", "9", "11")):
            return f"{q}.SH"
        if q.startswith(("00", "30", "20", "12", "15", "16", "17", "18", "31")):
            return f"{q}.SZ"
    return ""


class DataSource(ABC):
    """数据源抽象基类 — 所有数据源必须实现的接口契约

    每个方法返回 None 表示该数据源不支持此功能。
    不存在隐式降级，不支持就是不支持。
    """

    #: 是否支持实盘下单/撤单。只读数据源必须保持 False，
    #: 交易入口据此在提交前返回明确错误，而不是落到通道的 None。
    supports_trading: bool = False

    # ── 连接管理 ──
    @abstractmethod
    def check_connection(self) -> bool:
        """检查当前连接状态（只读，不触发重连）"""

    def ensure_connected(self) -> bool:
        """确保已连接（尝试重连），默认与 check_connection 同义"""
        return self.check_connection()

    def close(self) -> None:
        """关闭连接，释放资源"""

    # ── 行情 ──
    def get_batch_kline_strict(self, codes: list[str], count: int,
                               dividend_type: str) -> dict[str, dict]:
        """只读日K源端数据，不允许回读采集目标表。"""
        raise ConnectionError("当前数据源不支持严格日K取数")

    def get_kline_stock_codes(self) -> list[str]:
        """取得本轮日K采集标的清单；不使用历史行情表替代源端清单。"""
        raise ConnectionError("当前数据源不支持严格日K清单")

    @abstractmethod
    def get_realtime_quote(self, code: str) -> Optional[dict]:
        """获取单只股票实时行情"""

    def get_realtime_quotes(self, codes: list[str]) -> dict[str, dict]:
        """批量获取实时行情（默认逐只调用，子类可覆盖优化）"""
        result = {}
        for code in codes:
            q = self.get_realtime_quote(code)
            if q:
                result[code] = q
        return result

    def get_market_ticks(self, codes: list[str]) -> dict[str, dict]:
        """批量标准 tick，供全市场聚合（概览/涨跌停/情绪/板块）使用。

        标准字段沿用 QMT full_tick：lastPrice/lastClose/open/high/low/
        volume/amount。默认实现由 get_realtime_quotes 转换；有原生批量
        接口的数据源应覆盖此方法。
        """
        ticks: dict[str, dict] = {}
        for code, quote in self.get_realtime_quotes(codes).items():
            ticks[code] = {
                "lastPrice": quote.get("last_price"),
                "lastClose": quote.get("last_close"),
                "open": quote.get("open"),
                "high": quote.get("high"),
                "low": quote.get("low"),
                "volume": quote.get("volume"),
                "amount": quote.get("amount"),
            }
        return ticks

    def get_kline(self, code: str, period: str = "1d", count: int = 100,
                  dividend_type: str = "front") -> Optional[dict]:
        """获取 K 线数据

        Args:
            dividend_type: 复权口径（spec 49 统一为前复权 front）。实现方应透传该参数，
                使回测/信号评估/图表与落库口径一致、可复现。
        """

    def get_batch_kline(
        self, codes: list[str], period: str = "1d", count: int = 100,
        dividend_type: str = "front",
    ) -> dict[str, dict]:
        """批量获取多只股票 K 线数据

        默认实现：逐只调用 get_kline；数据源可自行覆盖以提高批量性能。

        Args:
            codes: 股票代码列表
            period: K 线周期
            count: 返回根数
            dividend_type: 复权口径（spec 49，默认 front）

        Returns:
            {code: kline_dict, ...}
            其中 kline_dict 格式与 get_kline 返回一致
        """
        result = {}
        for code in codes:
            kline = self.get_kline(code, period, count, dividend_type=dividend_type)
            if kline:
                result[code] = kline
        return result

    def get_intraday(self, code: str, use_db_cache: bool = True) -> Optional[dict]:
        """获取今日分时数据

        Args:
            code: 股票代码
            use_db_cache: 是否允许命中"仅价格"的降采样数据库缓存（sparkline 用）。
                分时图完整渲染（详情页 / WS 推送）需要 times/avg_prices/volumes/
                amounts/opens 等字段，必须传 False，避免拿到不完整数据。
        """

    def get_intraday_by_date(self, code: str, date: str) -> Optional[dict]:
        """获取指定交易日的历史分时数据（训练营回放用）

        Args:
            code: 股票代码
            date: 交易日 YYYYMMDD

        Returns:
            dict: {code, date, pre_close, times, prices, avg_prices, volumes, amounts, opens}
            或 None（无数据/不支持）
        """
        return None

    def get_stock_name(self, code: str) -> Optional[str]:
        """查询股票中文名称"""

    def get_stock_names(self, codes: list[str]) -> dict[str, str]:
        """批量查询股票名称（默认逐只，子类可覆盖优化）"""
        result = {}
        for code in codes:
            name = self.get_stock_name(code)
            if name:
                result[code] = name
        return result

    def search_stocks(self, query: str, limit: int = 10) -> list[dict]:
        """按代码前缀或名称关键词搜索股票

        每个数据源自行实现检索方式（全市场索引 / 直接查询），
        返回 [{code, name}, ...]，最多 limit 条。默认实现返回空。
        """
        return []

    def get_5day_intraday(self, code: str) -> Optional[dict]:
        """获取近 5 个交易日分时叠加数据"""

    def get_market_overview(self) -> Optional[dict]:
        """获取市场概览（大盘指数 + 涨跌分布）"""

    def get_limit_up_down_stats(self) -> Optional[dict]:
        """获取全市场涨跌停全景统计"""

    # ── 板块 ──
    def get_sector_list(self) -> list[dict]:
        """获取板块列表"""
        return []

    def get_sector_members(self, sector_name: str) -> list[str]:
        """获取板块成分股"""
        return []

    def get_sector_realtime_performance(self, sector_name: str) -> Optional[dict]:
        """获取板块实时行情聚合"""
        return None

    def get_all_sectors_performance(self, top_n: int = 20) -> list[dict]:
        """获取所有板块涨跌幅排名"""
        return []

    # ── 市场情绪（§12.3） ──
    def get_market_sentiment(self) -> Optional[dict]:
        """获取市场情绪综合指标（综合分/涨跌比/成交额变化/涨跌停比等）"""
        return None

    def get_sector_sentiment(self, top_n: int = 10, direction: str = "top") -> list[dict]:
        """获取各板块情绪排名（direction: "top" 最强 / "bottom" 最弱）"""
        return []

    def get_sentiment_history(self, days: int = 30) -> list[dict]:
        """获取情绪走势历史（用于 ECharts 曲线展示）"""
        return []

    # ── 财务数据（§6.5） ──
    def collect_financial(self, code: str, *, strict: bool = False) -> int:
        """采集单只股票财务数据入库（按报告期幂等更新），返回写入/更新记录数

        各数据源自行实现采集方式（QMT HTTP 桥接），统一写 MySQL trade_stock_financial。
        不支持时返回 0，严格采集时报告错误。
        """
        if strict:
            raise NotImplementedError("当前数据源不支持财务采集")
        return 0

    def collect_all_financial(self, codes: Optional[list[str]] = None,
                              cancel_event: Optional[threading.Event] = None,
                              progress_cb: Optional[Callable[[str], None]] = None, *,
                              progress_update: CollectionProgressCallback | None = None) -> dict:
        """全市场财务数据批量采集（断点续传，跳过已有最新报告期的股票）

        各数据源自行实现批量采集（QMT HTTP 桥接），
        统一写 MySQL trade_stock_financial。定时线程按当前激活源分发，
        切换数据源自动生效。

        Args:
            codes: 待采集代码列表；None 表示全市场
            cancel_event: threading.Event，置位后当前批次完成即提前退出
            progress_cb: 回调(msg)，每批完成上报一次进度
            progress_update: 发布可供界面轮询的标的核对计数

        Returns:
            {"collected": int, "skipped": int, "failed": int}
        """
        return {"collected": 0, "skipped": 0, "failed": 0}

    # ── 账户 ──
    @abstractmethod
    def get_account_info(self) -> Optional[dict]:
        """获取账户资产信息"""

    @abstractmethod
    def get_positions(self) -> list[dict]:
        """获取持仓列表"""

    def get_portfolio_summary(self) -> Optional[dict]:
        """获取组合摘要（默认组合账户+持仓数据，子类可覆盖）"""

    # ── 交易 ──
    @abstractmethod
    def place_order(self, stock_code: str, side: str, qty: int,
                     price: float = 0.0, stock_name: str = "") -> Optional[dict]:
        """下单"""

    @abstractmethod
    def cancel_order(self, order_id: str) -> bool:
        """撤单"""

    def get_orders(self) -> list[dict]:
        """获取委托列表"""
        return []

    def get_deals(self) -> list[dict]:
        """获取成交明细"""
        return []

    def get_today_orders(self) -> list[dict]:
        """获取今日委托列表（默认与 get_orders 一致，子类可覆盖）"""
        return self.get_orders()

    def get_trade_activity(self, kind: Literal["order", "deal"]) -> dict[str, Any]:
        """读取今日交易记录及来源、日期和读取时间，无法读取时抛出异常。"""
        raise NotImplementedError("当前数据源未接入交易记录查询")

    # ── 全市场/指数成分（供策略扫描、名称索引等跨源场景） ──
    def get_all_stock_codes(self) -> list[str]:
        """获取全市场 A 股代码列表（含 ETF）"""
        return []

    def get_index_stocks(self, index_name: str) -> list[str]:
        """获取指数/板块成分股代码（如 沪深300/上证50），未知指数返回空列表"""
        return []


# ── DataSourceManager ──────────────────────────────────

_SOURCE_MAP: dict[str, type[DataSource]] = {}


def _register_source(name: str, cls: type) -> None:
    """注册数据源类（模块加载时自动调用）"""
    _SOURCE_MAP[name] = cls


# ── 进程级配置缓存（性能优化 #12：避免重复解析 YAML） ──
_config_cache_data: Optional[dict] = None
_config_cache_last_load: float = 0.0
_config_lock = threading.Lock()
_CONFIG_CACHE_TTL: float = 600.0  # 10 分钟缓存有效期


def _load_config() -> dict:
    """加载 settings.yaml 中的 data_source 配置（进程级缓存）

    缓存策略：
    - 缓存 10 分钟（配置文件很少变化）
    - 线程安全（threading.Lock）
    - 超过 TTL 重新加载（支持运行时修改配置）
    """
    global _config_cache_data, _config_cache_last_load
    now = time.time()
    if _config_cache_data is not None and now - _config_cache_last_load < _CONFIG_CACHE_TTL:
        return _config_cache_data

    with _config_lock:
        if _config_cache_data is not None and now - _config_cache_last_load < _CONFIG_CACHE_TTL:
            return _config_cache_data

        try:
            from pathlib import Path
            import yaml
            root = Path(__file__).resolve().parent.parent.parent
            settings_path = root / "client" / "settings.yaml"
            if settings_path.exists():
                with open(settings_path, encoding="utf-8") as f:
                    cfg = yaml.safe_load(f) or {}
                _config_cache_data = cfg.get("data_source", {})
                _config_cache_last_load = now
                return _config_cache_data
        except Exception:
            pass
        return {}


def reset_config_cache() -> None:
    """使 settings.yaml 的 data_source 配置缓存失效（设置页保存后调用）。"""
    global _config_cache_data, _config_cache_last_load
    with _config_lock:
        _config_cache_data = None
        _config_cache_last_load = 0.0


_manager_instance: Optional[DataSourceManager] = None
_manager_lock = threading.RLock()


class DataSourceManager:
    """数据源管理器（单例）

    管理当前激活的数据源，支持运行时切换。

    用法:
        mgr = DataSourceManager()
        src = mgr.get_active()
        mgr.switch("qmt_shared")
    """

    _initialized: bool
    _active: str
    _current: Optional[DataSource]

    def __new__(cls) -> DataSourceManager:
        global _manager_instance
        with _manager_lock:
            if _manager_instance is None:
                _manager_instance = super().__new__(cls)
                _manager_instance._initialized = False
            return _manager_instance

    def __init__(self) -> None:
        with _manager_lock:
            if self._initialized:
                return
            cfg = _load_config()
            self._active = cfg.get("active", "qmt_shared")
            self._current = None
            self._create_source()
            self._initialized = True

    @property
    def active(self) -> str:
        """当前激活的数据源名称"""
        return self._active

    def get_active(self) -> DataSource:
        """获取当前激活的数据源实例"""
        with _manager_lock:
            if self._current is None:
                self._create_source()
            assert self._current is not None
            return self._current

    def switch(self, name: str) -> None:
        """切换到指定数据源

        Args:
            name: "qmt_shared"（当前唯一数据源；接口保留以便未来新增源）

        Raises:
            ValueError: 未知的数据源名称
        """
        if name not in _SOURCE_MAP:
            valid = list(_SOURCE_MAP.keys())
            raise ValueError(f"未知的数据源: {name}，可用: {valid}")
        with _manager_lock:
            # 已保存的新账户不能再取得旧实例，即使关闭或构造期间抛错。
            previous, self._current = self._current, None
            self._active = name
            if previous is not None:
                previous.close()
            self._create_source()

    def _create_source(self) -> None:
        """根据 _active 创建数据源实例"""
        if not _SOURCE_MAP:
            # 惰性注册内置数据源：独立脚本/工具直接使用 DataSourceManager 时
            # 也不会落到空桩（此前各入口各自 import 注册，容易遗漏）。
            import client.services.qmt_shared_source  # noqa: F401
        cls = _SOURCE_MAP.get(self._active)
        if cls is None:
            # 尚未注册，使用空桩
            self._current = _StubSource()
            return
        source = cls()
        # 部分数据源需要后台启动逻辑（如 QMT 共享内存自动注入）
        starter = getattr(source, "start_auto_inject", None)
        if callable(starter):
            try:
                starter()
            except Exception:
                source.close()
                raise
        self._current = source


class _StubSource(DataSource):
    """当数据源实现尚未注册时的临时桩"""

    def check_connection(self) -> bool:
        return False

    def get_kline(self, code: str, period: str = "1d", count: int = 100,
                  dividend_type: str = "front") -> Optional[dict]:
        return None

    def get_realtime_quote(self, code: str) -> Optional[dict]:
        return None

    def get_account_info(self) -> Optional[dict]:
        return None

    def get_positions(self) -> list[dict]:
        return []

    def place_order(self, stock_code: str, side: str, qty: int,
                     price: float = 0.0, stock_name: str = "") -> Optional[dict]:
        return None

    def cancel_order(self, order_id: str) -> bool:
        return False
