"""股票、板块与指数查询的公开字段、时间口径及参数校验。"""
from __future__ import annotations

import re
from datetime import date, datetime, time
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from client.services.report_dates import BEIJING


TOOL = "fin_base_market_indicator_query"
NAMES = {
    "last_price": "最新价", "prev_close": "前收", "open": "开盘", "high": "最高", "low": "最低", "close": "收盘",
    "volume": "成交量", "amount": "成交额", "change": "涨跌额", "change_pct": "涨跌幅", "amplitude_pct": "振幅",
    "turnover_rate": "换手率", "return_pct": "区间涨跌幅", "excess_return_pp": "相对涨跌差",
    "ma": "简单均线", "ema": "指数均线", "boll_mid": "布林中轨", "boll_upper": "布林上轨", "boll_lower": "布林下轨",
    "macd_dif": "DIF", "macd_dea": "DEA", "macd_hist": "MACD 柱", "macd_cross": "MACD 交叉",
    "rsi": "RSI", "ppo": "PPO", "kdj_k": "KDJ 的 K", "kdj_d": "KDJ 的 D", "kdj_j": "KDJ 的 J",
    "atr": "ATR", "atr_pct": "ATR%", "plus_di": "+DI", "minus_di": "−DI", "adx": "ADX",
    "max_drawdown_pct": "最大回撤", "same_time_volume_ratio": "同刻成交量倍数",
    "same_time_amount_ratio": "同刻成交额倍数", "vwap": "成交均价", "vwap_deviation_pct": "现价偏离成交均价",
    "advancers": "上涨家数", "decliners": "下跌家数", "unchanged": "平盘家数", "limit_up": "涨停家数",
    "limit_down": "跌停家数", "leaders": "领涨股", "above_ma_ratio": "站上均线的比例",
    "main_net_inflow": "主力净额", "large_net_inflow": "大单净额", "super_large_net_inflow": "超大单净额",
    "financing_balance": "融资余额", "financing_buy_amount": "融资买入额", "financing_repaid_amount": "融资偿还额",
    "short_balance_shares": "融券余量", "short_balance_amount": "融券余额",
}
SNAPSHOT_FIELDS = {"last_price", "prev_close", "open", "high", "low", "volume", "amount", "change",
                   "change_pct", "amplitude_pct", "turnover_rate"}
PERIODS = {"snapshot", "5m", "15m", "30m", "60m", "1d", "1w"}
ALIASES = {label.casefold(): key for key, label in NAMES.items()}
ALIASES.update({"macd_eda": "macd_dea", "macd_histogram": "macd_hist", "dif": "macd_dif",
                "dea": "macd_dea", "macd柱": "macd_hist", "红绿柱": "macd_hist", "均线": "ma"})


def timestamp(value: str, *, end: bool = True) -> datetime:
    """日界使用北京时间，分钟时刻须带时区，拒绝无法定位的时间。"""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return datetime.combine(date.fromisoformat(value), time.max if end else time.min, BEIJING)
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("精确行情时刻需要带时区，如 +08:00")
    return parsed.astimezone(BEIJING)


class MarketTarget(BaseModel):
    """已解析的证券或带发布目录的板块。"""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    type: Literal["stock", "index", "industry", "concept"]
    code: str = Field(min_length=1, max_length=80, description="完整证券代码、发布方 BK 代码，或冻结行业目录的名称或编号")
    catalog: Literal["eastmoney_board", "industry_archive"] | None = None

    @model_validator(mode="after")
    def check_identity(self) -> Self:
        """验证代码所属目录，防止跨市场或同名板块混用。"""
        if self.type in {"stock", "index"}:
            self.code = self.code.upper()
            if self.catalog or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", self.code):
                raise ValueError("股票与宽基需要带交易所后缀的六位代码")
        elif self.catalog == "eastmoney_board":
            self.code = self.code.upper().removeprefix("90.")
            if not re.fullmatch(r"BK[0-9]{4}", self.code):
                raise ValueError("东方财富板块需要已解析的 BK 代码")
        elif self.catalog != "industry_archive" or self.type != "industry":
            raise ValueError("板块需要明确的指数或行业归档目录")
        return self


class MarketMetric(BaseModel):
    """一个指标及其对外允许的窗口、数量或事件方向。"""
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80, description="指标名与中文含义。" + "，".join(f"{k} {v}" for k, v in NAMES.items()))
    params: dict[str, Any] = Field(default_factory=dict, description="窗口根数 n、领涨家数 top_n 或交叉方向 direction，按所问指标填写")

    @field_validator("name")
    @classmethod
    def normalize(cls, value: str) -> str:
        """只归一同义字段，保留标的不支持的明确请求。"""
        key = value.strip().casefold()
        return ALIASES.get(key, ALIASES.get(key.replace("-", "_"), key.replace("-", "_")))


class MarketTime(BaseModel):
    """最新、指定时刻或含两端的时间窗口。"""
    model_config = ConfigDict(extra="forbid")
    mode: Literal["latest", "at", "range"] = "latest"
    at: str | None = None
    start: str | None = None
    end: str | None = None

    @model_validator(mode="after")
    def check_window(self) -> Self:
        """只接受当前模式实际消费的字段。"""
        supplied = {k for k in ("at", "start", "end") if getattr(self, k) is not None}
        if supplied != {"latest": set(), "at": {"at"}, "range": {"start", "end"}}[self.mode]:
            raise ValueError("时间模式与所填的时点或起止字段不一致")
        if self.at:
            timestamp(self.at)
        if self.start and self.end and timestamp(self.start, end=False) > timestamp(self.end):
            raise ValueError("起点晚于终点")
        return self


class MarketGroup(BaseModel):
    """同一个标的、周期及截止条件下的多个指标。"""
    model_config = ConfigDict(extra="forbid")
    target: MarketTarget
    metrics: list[MarketMetric] = Field(min_length=1, description="只列用户所问的指标和窗口参数")
    period: str | None = Field(default=None, description="当前报价用 snapshot。指标周期用 5m、15m、30m、60m、1d 或 1w。")
    time: MarketTime = Field(default_factory=MarketTime)
    known_at: str | None = Field(default=None, description="仅用户明确要求还原当时已知资料时传入")
    price_basis: Literal["raw", "forward_adjusted"] = "raw"
    include_partial: bool = Field(default=False, strict=True)
    output: Literal["value", "series", "events"] | None = None
    limit: Annotated[int, Field(gt=0, strict=True)] | None = None
    benchmark: MarketTarget | None = None

    @model_validator(mode="after")
    def normalize_defaults(self) -> Self:
        """根据单值或时间范围取默认值，避免无界序列。"""
        if self.known_at is not None:
            timestamp(self.known_at)
        if self.period is None:
            self.period = "snapshot" if all(m.name in {"last_price", "prev_close"} for m in self.metrics) else "1d"
        if self.output is None:
            self.output = "series" if self.time.mode == "range" else "value"
        if self.output in {"series", "events"} and self.time.mode != "range" and self.limit is None:
            raise ValueError("序列或事件查询需要起止区间或正整数 limit")
        return self


class MarketIndicatorInput(BaseModel):
    """普通聊天与角色共用的唯一模型入参，来源限制由宿主注入。"""
    model_config = ConfigDict(extra="forbid")
    requests: list[MarketGroup] = Field(min_length=1, description="按原问将标的、周期、输出及截止条件分别分组")
