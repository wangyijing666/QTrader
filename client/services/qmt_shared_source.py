# -*- coding: utf-8 -*-
"""QMT 共享内存数据源（qmt_shared / QMT共享）

通过 `qmt_shared_client.QmtSharedClient` 与 QMT 内运行的服务通信，
提供只读行情、账户、持仓、委托与成交查询。HTTP 桥接通道已退役。

边界：
- 未就绪时返回 None/空，**不做 MySQL 兜底**，健康检查如实报离线；
- 下单/撤单不支持（返回 None/False）；
- 财务按 QMT 缓存中的原始报告期读取，不伪造数据。
"""
from __future__ import annotations

import logging
import math
import threading
import time
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal, Optional

from client.services import market_data_fallback as market_fallback
from client.services.app_config import mask_secret
from client.services.collection_progress import CollectionProgressCallback, publish_collection_progress
from client.services.data_source import DataSource, _load_config, _register_source, normalize_stock_code
from client.services.market_aggregate import MarketAggregator, latest_dated_ticks
from client.services.market_quote_time import BEIJING
from client.services.market_review import INDEX_CODES
from client.services.qmt_shared_client import QmtSharedClient
from client.services.qmt_utils import _build_quote_from_tick, _f, _normalize_code, _quote_number, _tick_datetime
from client.services.trading_calendar import get_calendar

if TYPE_CHECKING:
    from client.services.broker_settlement import SettlementTrade
    from client.services.report_analysis import PositionSnapshot

logger = logging.getLogger(__name__)

_WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

# 标准 240 分钟交易时间轴（HHMM）
_FULL_TIMES = []
for _m in range(1, 121):
    _total = 9 * 60 + 30 + _m
    _h, _mm = divmod(_total, 60)
    _FULL_TIMES.append("%02d%02d" % (_h, _mm))
for _m in range(1, 121):
    _total = 13 * 60 + _m
    _h, _mm = divmod(_total, 60)
    _FULL_TIMES.append("%02d%02d" % (_h, _mm))


def _shared_config() -> dict:
    """读取 data_source.qmt_shared。"""
    cfg = _load_config() or {}
    return dict(cfg.get("qmt_shared") or {})


def _digits(value: Any) -> str:
    return "".join(ch for ch in str(value) if ch.isdigit())


def _bar_date(value: Any) -> str:
    digits = _digits(value)
    return digits[:8]


def _name_ok(text: str) -> bool:
    """QMT Python 3.6 在 GBK 环境下返回的中文可能已损坏（含替换字符）。"""
    return bool(text) and "\ufffd" not in text


def _account_source_time(record: dict[str, Any]) -> str | None:
    """保留 QMT 响应记录的源读取时点，包括确认为空的持仓响应。"""
    ts = record.get("ts")
    if type(ts) not in (int, float) or not math.isfinite(ts):
        return None
    try:
        return datetime.fromtimestamp(ts, BEIJING).isoformat()
    except (ValueError, OSError, OverflowError):
        return None


def _apply_position_tick(item: dict[str, Any], tick: Any) -> None:
    """补全持仓或清仓行的行情及快照日期。"""
    if not isinstance(tick, dict):
        return
    for key, field in (("last_price", "lastPrice"), ("pre_close", "lastClose")):
        price = _f(tick.get(field))
        if math.isfinite(price) and price > 0:
            item[key] = price
    if stamp := _tick_datetime(tick):
        item["quote_date"] = stamp.date().isoformat()
        item["quote_as_of"] = stamp.isoformat()


def _position_day_profit(
    position: dict[str, Any], deals: list[dict[str, Any]], trade_date: str,
    *, buy_fees: Decimal = Decimal(0), sell_fees: Decimal = Decimal(0),
) -> tuple[Decimal | None, float | None]:
    """以昨收持仓市值和当日成交现金流计算该证券的参考盈亏。"""
    volume = position["volume"]
    opening_volume = volume
    buys, sells = buy_fees, -sell_fees
    for deal in deals:
        side, quantity = deal["side"], deal["volume"]
        amount = (Decimal(deal["gross_amount"]) if "gross_amount" in deal
                  else Decimal(str(deal["price"])) * quantity)
        if side == "买入":
            opening_volume -= quantity
            buys += amount
        elif side == "卖出":
            opening_volume += quantity
            sells += amount
        else:
            return None, None
    pre, last = _f(position.get("pre_close")), _f(position.get("last_price"))
    if opening_volume < 0 or ((opening_volume or volume) and position.get("quote_date") != trade_date):
        return None, None
    if (opening_volume and pre <= 0) or (volume and last <= 0):
        return None, None
    opening_value = Decimal(str(pre)) * opening_volume
    closing_value = Decimal(str(last)) * volume
    reference = opening_value + buys
    profit = closing_value - opening_value + sells - buys
    return round(profit, 2), float(round(profit * 100 / reference, 3)) if reference > 0 else None


def _apply_settlement(
    row: dict[str, Any], live: list[dict[str, Any]], history: list[SettlementTrade],
    today: list[SettlementTrade], trade_date: str, *, activity_ok: bool, load_error: str,
) -> Decimal | None:
    """用交割单填净盈亏，保留未核验成交、累计成本或行情的原因。"""
    from client.services import broker_settlement

    reason = load_error
    if not reason and live and not broker_settlement.matches_fills(today, live):
        reason = "待券商实收流水对账" if not today else "实收记录与 QMT 当日成交待核对"
    if not reason and not activity_ok and not today:
        reason = "当日成交待核对"
    profit = today_ratio = cumulative = cumulative_ratio = fees = None
    if not reason:
        profit, today_ratio = _position_day_profit(
            row, [trade.as_deal() for trade in today], trade_date,
            buy_fees=sum((trade.fees for trade in today if trade.side == "买入"), Decimal(0)),
            sell_fees=sum((trade.fees for trade in today if trade.side == "卖出"), Decimal(0)),
        )
        volume, last_price = row["volume"], _f(row.get("last_price"))
        if volume == 0 or math.isfinite(last_price) and last_price > 0:
            mark = Decimal(0) if volume == 0 else Decimal(str(last_price)) * volume
            cumulative, cumulative_ratio = broker_settlement.cumulative_net(history, volume, mark)
        fees = broker_settlement.fee_details(today) if today else None
    row.update(
        today_net_profit=float(profit) if profit is not None else None,
        today_net_profit_ratio=today_ratio,
        today_net_profit_reason=reason or ("缺少可核对的当日行情" if profit is None else ""),
        cumulative_net_profit=cumulative, cumulative_net_profit_ratio=cumulative_ratio,
        cumulative_net_profit_reason=reason or ("待核对本轮买卖实收记录" if cumulative is None else ""),
        today_settlement_fees=fees,
        today_settlement_source="、".join(sorted({trade.evidence for trade in today})) if fees is not None else "",
    )
    return profit


def _closed_position_profit_ratio(profit: float, deals: list[dict[str, Any]]) -> float | None:
    """按本轮卖出净额还原清仓前的摊薄成本，当日成交按时间倒序传入。"""
    if not deals or deals[0]["side"] != "卖出":
        return None
    proceeds = Decimal(0)
    volume = 0
    for deal in deals:
        if deal["side"] == "卖出":
            net = deal.get("sell_net_amount")
            if type(net) not in (int, float) or not math.isfinite(net):
                return None
            proceeds += Decimal(str(net))
            volume += deal["volume"]
        elif deal["side"] == "买入":
            volume -= deal["volume"]
        else:
            return None
        # 倒推至上一轮的零仓位，或回到当日开盘前的持仓。
        if volume == 0:
            break
        if volume < 0:
            return None

    realized = Decimal(str(profit))
    cost = proceeds - realized
    return float(round(realized * 100 / cost, 3)) if cost > 0 else None


def _position_cumulative_profit(
    record: dict[str, Any], is_closed: bool, deals: list[dict[str, Any]],
) -> tuple[float | None, float | None]:
    """取券商累计盈亏，并按在持或已清仓的状态换算百分比。"""
    profit = record.get("position_profit")
    if type(profit) not in (int, float) or not math.isfinite(profit):
        return None, None
    if is_closed:
        ratio = _closed_position_profit_ratio(profit, deals)
    else:
        rate = record.get("position_profit_rate")
        ratio = round(rate * 100, 3) if type(rate) in (int, float) and math.isfinite(rate * 100) else None
    return round(profit, 2), ratio


def _align_dates(index: list[str]) -> list[str]:
    """分钟级保留完整时间戳，日线保留 YYYYMMDD。"""
    return [str(item) if len(str(item)) > 8 else str(item)[:8] for item in index]


_NAME_BATCH_SIZE = 400
# 共享响应区为 16 MiB，长历史分片限制总分钟数，给索引和六列行情留足空间。
_INTRADAY_BATCH_BARS = 24_000
_LONG_KLINE_MONTHS = {"1M": 1, "1Q": 3, "1Y": 12}
_QMT_BAR_LIMIT = 5000


def _kline_request(period: str, count: int) -> tuple[str, int]:
    """长周期使用日线，额外读取一个周期以覆盖起始边界。"""
    months = _LONG_KLINE_MONTHS.get(period)
    if months is None:
        return period, count
    return "1d", min((count + 1) * months * 23, _QMT_BAR_LIMIT)


def _group_daily_kline(kline: dict, months: int, count: int) -> Optional[dict]:
    """按自然月、季度或年度合成日线，日期取该组最后一个有数据的交易日。"""
    dates = kline["dates"]
    fields = ("open", "high", "low", "close", "volume", "amount")
    if any(len(kline[key]) != len(dates) or None in kline[key] for key in fields):
        return None
    groups: dict[tuple[str, int], list[int]] = {}
    previous_day = ""
    for i, value in enumerate(dates):
        day = _bar_date(value)
        if len(day) != 8 or day <= previous_day:
            return None
        group = (day[:4], (int(day[4:6]) - 1) // months)
        groups.setdefault(group, []).append(i)
        previous_day = day

    windows = list(groups.values())
    if len(dates) == _QMT_BAR_LIMIT:
        # 协议上限截断的首组无法确认完整性，不作为整期返回。
        windows = windows[1:]
    windows = windows[-count:]
    return {
        "code": kline["code"], "period": kline["period"],
        "dates": [_bar_date(dates[group[-1]]) for group in windows],
        "open": [kline["open"][group[0]] for group in windows],
        "high": [max(kline["high"][i] for i in group) for group in windows],
        "low": [min(kline["low"][i] for i in group) for group in windows],
        "close": [kline["close"][group[-1]] for group in windows],
        "volume": [sum(kline["volume"][i] for i in group) for group in windows],
        "amount": [sum(kline["amount"][i] for i in group) for group in windows],
    }


class QmtSharedSource(DataSource):
    """基于共享内存通道的 QMT 数据源（只读，不支持实盘交易）。"""

    supports_trading = False

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        cfg = _shared_config() if config is None else dict(config)
        self._account_id = str(cfg.get("account_id") or "")
        self._client = QmtSharedClient(cfg)
        self._name_cache: dict[str, str] = {}
        self._available_cache = False
        self._available_at = 0.0
        self._tick_cache: dict[str, dict] = {}
        self._tick_cached_at = 0.0

    def start_auto_inject(self) -> None:
        """启动后台自动注入（由 DataSourceManager 在创建实例后调用）。"""
        self._client.ensure_auto_inject()

    # ── 连接管理 ──
    def check_connection(self) -> bool:
        return self._client.requests_ready()

    def _available(self) -> bool:
        """带 2 秒缓存的可用性判断。

        批量路径（分时/名称/K线）会连续调用几十次；不缓存就会反复读响应
        文件。缓存也保证断线时**快速失败**，而不是每次都等 15 秒请求超时。
        """
        now = time.monotonic()
        if now - self._available_at < 2.0:
            return self._available_cache
        available = self.check_connection()
        self._available_cache = available
        self._available_at = now
        return available

    def ensure_connected(self) -> bool:
        return self.check_connection()

    def close(self) -> None:
        self._client.close()

    # ── 实时行情 ──
    @property
    def quote_enabled(self) -> bool:
        """读取共享通道的用户停用开关。"""
        return self._client.enabled

    def get_realtime_quote(self, code: str) -> Optional[dict]:
        quotes = self.get_realtime_quotes([code])
        return quotes.get(code)

    def get_quote(self, code: str) -> Optional[dict]:
        """单只行情别名（模拟盘等旧调用点使用）。"""
        return self.get_realtime_quote(code)

    #: 流通股本变化低频（送转/增发），本地缓存 7 天，避免每轮逐只查询。
    _FLOAT_CACHE_TTL = 7 * 24 * 3600

    @staticmethod
    def _float_cache_path():
        from pathlib import Path
        return Path.home() / ".qtrader" / "cache" / "float_shares.json"

    def _load_float_cache(self) -> dict:
        import json
        try:
            data = json.loads(self._float_cache_path().read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001 — 缓存损坏按空缓存处理
            return {}

    def _save_float_cache(self, cache: dict) -> None:
        import json
        import os
        try:
            path = self._float_cache_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except Exception as e:  # noqa: BLE001 — 缓存失败不影响采集
            logger.debug("保存流通股本缓存失败: %s", e)

    def get_float_volumes(self, codes: list[str]) -> dict[str, int]:
        """批量查询流通股本（本地缓存 7 天，缺项合并成 QMT 请求）。"""
        result: dict[str, int] = {}
        if not codes or not self._available():
            return result

        now = time.time()
        cache = self._load_float_cache()
        missing: list[str] = []
        for code in codes:
            item = cache.get(code)
            try:
                value = int((item or {}).get("v") or 0)
                ts = float((item or {}).get("ts") or 0)
            except (TypeError, ValueError):
                value, ts = 0, 0.0
            if value > 0 and now - ts < self._FLOAT_CACHE_TTL:
                result[code] = value
            else:
                missing.append(code)

        changed = False
        for offset in range(0, len(missing), 50):
            batch = missing[offset:offset + 50]
            volumes = self._client.query("get_float_volumes", [batch], timeout=10)
            if not isinstance(volumes, dict):
                logger.warning("QMT 流通股本批量查询失败: %d 只，换手率留空", len(batch))
                continue
            for code in batch:
                value = volumes.get(code)
                if isinstance(value, int) and value > 0:
                    result[code] = value
                    cache[code] = {"v": value, "ts": now}
                    changed = True
        if changed:
            self._save_float_cache(cache)
        return result

    def get_realtime_quotes(self, codes: list[str]) -> dict[str, dict]:
        return self._read_quotes(codes)

    def read_native_quotes(self, codes: list[str], timeout: float) -> dict[str, dict]:
        """按只读主备共有截止时间读取 QMT 原始快照。"""
        return self._read_quotes(codes, timeout=timeout)

    def _read_quotes(self, codes: list[str], timeout: float | None = None) -> dict[str, dict]:
        if not codes or not self._available():
            return {}
        if timeout is not None:
            result = self._client.query("get_full_tick", [list(codes)], timeout=timeout, strict=True)
        else:
            result = self._client.query("get_full_tick", [list(codes)])
        if not isinstance(result, dict):
            return {}
        missing_names = [code for code in codes if not self._name_cache.get(code)]
        if missing_names:
            if timeout is None:
                self.get_stock_names(missing_names)
            else:
                self._name_cache.update(market_fallback.stock_names(missing_names))
        quotes = {}
        for code in codes:
            tick = result.get(code)
            if not isinstance(tick, dict):
                continue
            name = self._name_cache.get(code, "")
            quote = _build_quote_from_tick(code, tick, name)
            if quote:
                quote["source"] = "qmt_shared"
                quotes[code] = quote
        if quotes:
            from client.services.market_quote_time import BEIJING
            from client.services.stock_quote_archive import save_quotes
            save_quotes(quotes, datetime.now(BEIJING))
        return quotes

    def get_price_tick(self, code: str) -> str | None:
        """读取证券合约的最小报价单位，无法核验时不猜测。"""
        from client.services.plan_conditions import positive_decimal

        detail = self._client.query("get_instrumentdetail", [code])
        tick = positive_decimal(detail.get("PriceTick")) if isinstance(detail, dict) else None
        if tick is None or not Decimal("0.00000001") <= tick <= 1:
            return None
        tick = tick.normalize()
        return format(tick, "f") if tick.as_tuple().exponent >= -8 else None

    def read_share_capital(self, code: str) -> dict[str, Any]:
        """取得本证券的当日股本合约原值，保留交易所、交易日和原始字段名。"""
        value = self._client.query("get_instrumentdetail", [code], timeout=3, strict=True)
        if not isinstance(value, dict) or (value.get("InstrumentID"), value.get("ExchangeID")) != tuple(code.split(".")):
            raise ValueError("QMT 股本合约的证券或市场不匹配")
        return {k: value[k] for k in ("InstrumentID", "ExchangeID", "TradingDay", "TotalVolume", "TotalVolumn",
                                      "FloatVolume", "FloatVolumn") if k in value}

    def read_instrument_limits(self, codes: list[str]) -> dict[str, dict]:
        """从国金 QMT 合约资料批量读取当日实际涨跌停。"""
        values = self._client.query("get_instrument_limits", [codes], timeout=2.5, strict=True)
        if not isinstance(values, dict):
            raise ValueError("QMT 涨跌停价响应格式错误")
        return {code: row for code, row in values.items() if code in codes and isinstance(row, dict)}

    def get_position_volumes(self) -> dict[str, int] | None:
        """监控仅使用同一请求内核验过账户和完整性的持仓，不额外查名称或行情。"""
        records, _, verified = self._read_position_records()
        if records is None or not verified:
            return None
        result: dict[str, int] = {}
        for item in records:
            code = normalize_stock_code(item["code"])
            result[code] = result.get(code, 0) + item["volume"]
        return result

    def get_market_ticks(self, codes: list[str], *, strict: bool = False) -> dict[str, dict]:
        """全市场标准 tick（分批请求 + 10 秒进程内缓存）。

        概览/涨跌停/情绪/板块排名会在短时间内请求同一批代码；缓存避免
        连续多次把 5000+ 只 tick 经共享内存拉一遍。
        """
        if not codes:
            return {}
        if not self._available():
            if strict:
                raise ConnectionError("QMT 共享通道不可用")
            return {}
        now = time.monotonic()
        if (self._tick_cache and now - self._tick_cached_at < 10.0
                and all(code in self._tick_cache for code in codes)):
            return {code: self._tick_cache[code] for code in codes}

        result: dict[str, dict] = {}
        deadline = time.monotonic() + self._client.request_timeout
        for start in range(0, len(codes), 800):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if strict:
                    raise TimeoutError("QMT 全市场行情请求超时")
                return {}
            chunk = codes[start:start + 800]
            data = self._client.query("get_full_tick", [chunk], timeout=remaining, strict=strict)
            if isinstance(data, dict):
                result.update(data)
            elif strict:
                raise ValueError("QMT 行情响应格式错误")
            elif data is None:
                return {}
        if result:
            self._tick_cache = result
            self._tick_cached_at = now
        return result

    def get_auction_history(self, code: str, day: date) -> list[dict[str, Any]]:
        """订阅单只证券的当日竞价分笔，返回带源时间的原始记录。"""
        stamp = day.strftime("%Y%m%d")
        fields = ["time", "openInt", "bidPrice", "askPrice", "lastPrice", "open", "volume"]
        result = self._client.query(
            "get_market_data_ex",
            [fields, [code], "tick", stamp + "091500", stamp + "092559", -1, "none"],
            {"fill_data": False, "subscribe": True}, timeout=3.0, strict=True,
        )
        columns = result.get(code) if isinstance(result, dict) else None
        if not isinstance(columns, dict) or not isinstance(columns.get("time"), dict):
            raise ValueError("QMT 竞价分笔响应格式错误")
        return [
            {field: values.get(index) for field, values in columns.items()
             if field in fields and isinstance(values, dict)}
            for index in columns["time"]
        ]

    # ── K 线 ──
    def get_kline(self, code: str, period: str = "1d", count: int = 100,
                  dividend_type: str = "front") -> Optional[dict]:
        if period in {"1d", "day", "daily", "1w", "1M", "1Q", "1Y"}:
            return market_fallback.kline(code, period, count, dividend_type, tdx_only=True)
        available = self.check_connection()
        if available:
            qmt_period, qmt_count = _kline_request(period, count)
            bars = self._client.bars(code, qmt_period, qmt_count, dividend_type)
            kline = self._map_bars(code, period, bars, count)
            if kline:
                return {**kline, "source": "qmt_shared", "dividend_type": dividend_type}
        if available:
            logger.info("[兜底] qmt_shared %s %s 取数为空，回落库内数据", code, period)
        return market_fallback.kline(code, period, count, dividend_type)

    @staticmethod
    def _map_bars(code: str, period: str, bars: Optional[dict], count: int) -> Optional[dict]:
        """把 QMT 侧列式 bars 映射为统一结构，长周期按日线归并。"""
        if not bars:
            return None
        fields = bars.get("fields") or {}
        index = bars.get("index") or []
        closes = fields.get("close") or []
        if not closes:
            return None
        kline = {
            "code": code,
            "period": period,
            "dates": _align_dates(index),
            "open": fields.get("open") or [],
            "high": fields.get("high") or [],
            "low": fields.get("low") or [],
            "close": closes,
            "volume": fields.get("volume") or [],
            "amount": fields.get("amount") or [],
        }
        months = _LONG_KLINE_MONTHS.get(period)
        return _group_daily_kline(kline, months, count) if months is not None else kline

    def get_batch_kline(self, codes: list[str], period: str = "1d", count: int = 100,
                        dividend_type: str = "front",
                        repair_placeholder: bool = False,
                        progress_cb: Optional[Any] = None,
                        repair_budget: Optional[Any] = None) -> dict[str, dict]:
        """批量 K 线：一次请求多只，避免连板计算时逐只往返。

        `repair_placeholder` / `progress_cb` / `repair_budget` 仅为兼容
        `kline_collector` 的调用签名；共享通道不提供程序化补下载，
        占位数据由调用方的日级质量闸门拒写（日志会提示补数据）。
        """
        if not codes:
            return {}
        if period in {"1d", "day", "daily", "1w", "1M", "1Q", "1Y"}:
            return {code: kline for code in codes if (kline := self.get_kline(code, period, count, dividend_type))}
        if self._available():
            mapped = self._read_batch_kline(codes, period, count, dividend_type)
            if mapped:
                return mapped
        result = {}
        for code in codes:
            kline = market_fallback.kline(code, period, count, dividend_type)
            if kline:
                result[code] = kline
        return result

    def _read_batch_kline(self, codes: list[str], period: str, count: int,
                          dividend_type: str, *, strict: bool = False) -> dict[str, dict]:
        qmt_period, qmt_count = _kline_request(period, count)
        args = (codes, qmt_period, qmt_count, dividend_type)
        raw = self._client.bars_many(*args, strict=True) if strict else self._client.bars_many(*args)
        return {code: kline for code in codes if code in raw
                and (kline := self._map_bars(code, period, raw[code], count))}

    def get_batch_kline_strict(self, codes: list[str], count: int,
                               dividend_type: str) -> dict[str, dict]:
        """只读 QMT 日K；通道故障抛异常，未返回的股票不出现在结果中。"""
        if not codes:
            return {}
        if not self._available():
            raise ConnectionError("QMT 共享通道不可用")
        return self._read_batch_kline(codes, "1d", count, dividend_type, strict=True)

    def get_unadjusted_bars(self, codes: list[str], period: str, count: int) -> dict[str, dict]:
        """读取 QMT 原始价行情，支持订阅读取当日分钟线和近期日线。"""
        if not self._available():
            raise ConnectionError("QMT 共享通道不可用")
        return self._read_batch_kline(codes, period, count, "none")

    # ── 分时 ──
    def read_native_minutes(self, code: str, count: int, timeout: float, *, live_day: str = "") -> dict:
        """用严格批量通道关闭填充，保留原始分钟列以核对缺口。"""
        from client.services.market_read_budget import MarketReadError

        if not self.quote_enabled:
            raise MarketReadError("qmt_disabled")
        if not self.check_connection():
            raise MarketReadError("source_unavailable")
        result = self._client.bars_many([code], "1m", count, "none", timeout=timeout, strict=True,
                                        check_suspension=True, live_day=live_day)
        return result.get(code) or {}

    def read_live_minutes(self, code: str, count: int, timeout: float, day: date) -> dict:
        """盘中查看单个证券时，取经受控订阅更新的原生分钟。"""
        return self.read_native_minutes(code, count, timeout, live_day=day.strftime("%Y%m%d"))

    def get_intraday(self, code: str, use_db_cache: bool = True) -> Optional[dict]:
        if self._available():
            data = self._read_qmt_intraday(code, count=480)
            if data:
                return data
            logger.info("[兜底] qmt_shared %s 分时为空，尝试 TDX/缓存", code)
        return market_fallback.intraday(code, use_db_cache)

    def get_intraday_by_date(self, code: str, date: str) -> Optional[dict]:
        target = _digits(date)[:8]
        if len(target) != 8:
            return None
        if self._available():
            data = self._read_qmt_intraday(code, count=2400, target=target)
            if data:
                return data
        return market_fallback.intraday_by_date(code, target)

    def _read_qmt_intraday(self, code: str, count: int, target: str = "") -> Optional[dict]:
        """日期缺省时读最新交易日；指定日期时只读该日，并核对昨收的日期。"""
        bars = self._client.bars(code, "1m", count, "none")
        return self._map_qmt_intraday(code, bars, target)

    @staticmethod
    def _tick_pre_close(code: str, target: str, ticks: dict | None) -> float | None:
        """仅取目标交易日已观测的有效昨收。"""
        tick = ticks.get(code) if isinstance(ticks, dict) else None
        if not isinstance(tick, dict):
            return None
        stamp = _tick_datetime(tick)
        if stamp is None or stamp.strftime("%Y%m%d") != target or stamp > datetime.now(BEIJING):
            return None
        return _quote_number(tick.get("lastClose"))

    def _map_qmt_intraday(
        self, code: str, bars: dict | None, target: str, ticks: dict | None = None,
    ) -> Optional[dict]:
        """单只、批量共用同一套交易日和昨收校验，批量已取过快照时不再单查。"""
        if not isinstance(bars, dict) or not isinstance(fields := bars.get("fields"), dict):
            return None
        if any(name in fields and not isinstance(fields[name], list)
               for name in ("close", "volume", "amount", "open", "high", "low")):
            return None
        closes = fields.get("close") or []
        index = bars.get("index") or []
        if not isinstance(index, list) or not index or len(index) != len(closes):
            return None
        latest = _bar_date(index[-1])
        target = target or latest
        if len(target) != 8 or not any(_bar_date(ts) == target for ts in index):
            return None

        pre_close = None
        if target == latest:
            if ticks is None:
                ticks = self._client.query("get_full_tick", [[code]])
            pre_close = self._tick_pre_close(code, target, ticks)
        data = self._build_intraday(code, bars, pre_close, target)
        return {**data, "source": "qmt_shared"} if data else None

    def get_intraday_batch(
        self, codes: list[str], use_db_cache: bool = True,
        count: int = 480, date: str = "", backfill: bool = False,
    ) -> dict[str, dict]:
        """批量分时（sparkline / 持仓表用）。

        同批分钟线与昨收共用通道时间预算。按每只的实际交易日独立组装，
        缺少可核验的分时仍按原路径查询本地数据。保留 count 和 backfill 调用签名，
        分时窗口与单只接口一致，共享通道不提供程序化补下载。
        """
        if not codes:
            return {}
        codes = list(dict.fromkeys(codes))
        if not self._available():
            return market_fallback.intraday_batch(codes, use_db_cache, date)
        requested_date = str(date).replace("-", "").strip()
        bars_per_code = 2400 if requested_date else 480
        batch_size = _INTRADAY_BATCH_BARS // bars_per_code
        deadline = time.monotonic() + self._client.request_timeout
        out: dict[str, dict] = {}
        for start in range(0, len(codes), batch_size):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("QMT 批量分时请求超时，尚有 %d 只未读取", len(codes) - start)
                break
            chunk = codes[start:start + batch_size]
            bars = self._client.bars_many(chunk, "1m", bars_per_code, "none", timeout=remaining)
            tick_codes = [
                code for code in chunk if isinstance(item := bars.get(code), dict)
                and isinstance(index := item.get("index"), list) and index
                and (not requested_date or _bar_date(index[-1]) == requested_date)
            ]
            remaining = deadline - time.monotonic()
            ticks: dict[str, dict] = {}
            if tick_codes and remaining > 0:
                ticks = self._client.query("get_full_tick", [tick_codes], timeout=remaining) or {}
            for code in chunk:
                data = self._map_qmt_intraday(code, bars.get(code), requested_date, ticks)
                if data:
                    out[code] = data
        for code in codes:
            if code in out:
                continue
            data = (market_fallback.intraday_by_date(code, requested_date) if requested_date
                    else market_fallback.intraday(code, use_db_cache))
            if data:
                out[code] = data
        return out

    def get_5day_intraday(self, code: str) -> Optional[dict]:
        """以已闭合分钟对齐最近五个有效交易日，开盘初段和有量一字板均可展示。"""
        from client.services.readonly_intraday import combine_minute_views, expected_minutes, native_minute_sessions

        if not self._available():
            return market_fallback.five_day_intraday(code)
        bars = self._client.bars(code, "1m", 1800, "none")
        if not bars:
            return market_fallback.five_day_intraday(code)
        now = datetime.now(BEIJING)
        sessions = native_minute_sessions(bars, now.date())
        days = []
        latest = None
        last_minute = None
        for key in sorted(sessions, reverse=True):
            day = date.fromisoformat(key)
            expected = expected_minutes(day, now)
            if not expected or not any(moment in sessions[key].points for moment in expected):
                continue
            view, _ = combine_minute_views(code, day, expected, [sessions[key]])
            if not view:
                continue
            if latest is None:
                latest, last_minute = day, view["as_of"]
            indexes = {moment: i for i, moment in enumerate(view["times"])}
            aligned = {
                field: [view[field][indexes[minute]] if minute in indexes else None for minute in _FULL_TIMES]
                for field in ("prices", "avg_prices", "volumes")
            }
            days.append({"date": key[4:], "trade_date": key, "weekday": _WEEKDAY_CN[day.weekday()], **aligned})
            if len(days) == 5:
                break
        if latest is None:
            return None

        target = latest.strftime("%Y%m%d")
        pre_close = self._tick_pre_close(code, target, self._client.query("get_full_tick", [[code]]))
        if pre_close is None:
            try:
                calendar = get_calendar().verified_days().through(latest)
            except ValueError as exc:
                logger.info("QMT 五日分时 %s 无法核验前一交易日: %s", target, exc)
            else:
                previous = sessions.get(calendar[-2].strftime("%Y%m%d")) if len(calendar) > 1 else None
                if previous:
                    pre_close = previous.points.get("1500", {}).get("close")
        return {"code": code, "trade_date": target, "source": "qmt_shared", "pre_close": pre_close,
                "days": list(reversed(days)), "last_minute_at": last_minute}

    @staticmethod
    def _build_intraday(code: str, bars: dict, pre_close: float | None,
                        target_date: str) -> Optional[dict]:
        """只组装目标交易日分时，昨收与指标预热共用已核验的前一交易日。"""
        from client.services.intraday_cache import is_placeholder_volume, valid_intraday_values, valid_minute_text
        from client.services.readonly_intraday import native_minute_series

        index = bars.get("index") or []
        fields = bars.get("fields") or {}
        closes = fields.get("close") or []
        volumes = fields.get("volume") or []
        amounts = fields.get("amount") or []
        opens = fields.get("open") or []
        highs = fields.get("high") or []
        lows = fields.get("low") or []
        if not closes or len(index) != len(closes):
            return None

        # 先核对全部分钟，再截取目标日和指标预热价格，避免乱序时混入未来数据。
        valid: list[int] = []
        times: list[str] = []
        previous = ""
        prior_start = 0
        now = datetime.now(BEIJING)
        today = now.date()
        latest_minute = now.strftime("%Y%m%d%H%M")
        for i, raw in enumerate(index):
            stamp = _digits(raw)
            minute = stamp[8:12]
            if (len(stamp) not in (12, 14) or not valid_minute_text(minute)
                    or stamp[12:] >= "60" or stamp[:12] <= previous):
                return None
            if stamp[:8] != previous[:8]:
                if stamp[:8] < target_date:
                    prior_start = i
                try:
                    if date.fromisoformat(stamp[:8]) > today:
                        return None
                except ValueError:
                    return None
            previous = stamp[:12]
            if stamp[:8] == target_date and stamp[:12] <= latest_minute:
                valid.append(i)
                times.append(minute)
        if not valid:
            return None

        def pick(values: list) -> list[float]:
            return [values[i] for i in valid if i < len(values)]

        day_closes = pick(closes)
        day_volumes = pick(volumes)
        day_amounts = pick(amounts)
        day_opens = pick(opens)
        day_highs = pick(highs)
        day_lows = pick(lows)
        n = len(day_closes)
        for column, values in ((opens, day_opens), (highs, day_highs), (lows, day_lows)):
            if column and (len(values) != n or not valid_intraday_values(values)):
                return None
        if not valid_intraday_values(day_closes):
            return None
        if any(h < p for column in (day_closes, day_opens) for h, p in zip(day_highs, column)):
            return None
        if any(low > p for column in (day_closes, day_opens) for low, p in zip(day_lows, column)):
            return None
        if any(len(values) != n or not valid_intraday_values(values, allow_zero=True)
               for values in (day_volumes, day_amounts)):
            return None
        if is_placeholder_volume(day_volumes):
            return None

        cum_vol: float = 0
        cum_amt: float = 0
        # 指数点位并非每股成交价，指数成分的累计量额不能推导均价点位。
        avg_prices: list[float | None] = [None] * n
        if code not in dict(INDEX_CODES):
            for i, (volume, amount) in enumerate(zip(day_volumes, day_amounts)):
                cum_vol += volume
                cum_amt += amount
                shares = cum_vol * 100
                avg_prices[i] = round(cum_amt / shares, 3) if shares > 0 else 0

        # 仅复用紧邻目标日的已读片段，不扩大分钟读取范围，也不跨缺日凑满 60 点。
        seed_closes: list[float] = []
        first_index = valid[0]
        if first_index > 0:
            target = date.fromisoformat(target_date)
            try:
                days = get_calendar().verified_days().through(target)
            except ValueError as exc:
                logger.info("QMT %s %s 无法核验前一交易日: %s", code, target_date, exc)
            else:
                if len(days) >= 2 and _bar_date(index[prior_start]) == days[-2].strftime("%Y%m%d"):
                    prior = slice(prior_start, first_index)
                    series = native_minute_series({
                        "index": index[prior],
                        "fields": {"close": closes[prior], "volume": volumes[prior]},
                    }, target, days[-2])
                    if pre_close is None:
                        pre_close = series.pre_close
                    seed_closes = [round(v, 3) for v in series.seed_prices]
        if pre_close is None or not math.isfinite(pre_close) or pre_close <= 0:
            logger.info("QMT %s %s 未取到对应的昨收", code, target_date)
            return None

        return {
            "code": code,
            "trade_date": target_date,
            "pre_close": pre_close,
            "times": times,
            "prices": [round(p, 3) for p in day_closes],
            "avg_prices": avg_prices,
            "volumes": day_volumes,
            "amounts": day_amounts,
            "opens": [round(p, 3) for p in day_opens],
            "highs": [round(p, 3) for p in day_highs],
            "lows": [round(p, 3) for p in day_lows],
            "seed_prices": seed_closes,
        }

    # ── 资料 ──
    def get_stock_name(self, code: str) -> Optional[str]:
        if code in self._name_cache:
            return self._name_cache[code]
        result = self._client.query("get_stock_name", [code])
        if isinstance(result, str) and _name_ok(result):
            self._name_cache[code] = result
            return result
        # QMT 侧名称编码损坏时用库内真实名称补齐，不编造
        fallback = market_fallback.stock_names([code]).get(code)
        if fallback:
            self._name_cache[code] = fallback
            return fallback
        return None

    def get_stock_names(self, codes: list[str]) -> dict[str, str]:
        """批量名称：按共享内存上限分片请求，乱码/缺失再用库内真实名称补。"""
        if not codes:
            return {}
        result: dict[str, str] = {}
        if self._available():
            for start in range(0, len(codes), _NAME_BATCH_SIZE):
                chunk = codes[start:start + _NAME_BATCH_SIZE]
                for code, name in (self._client.names(chunk) or {}).items():
                    if _name_ok(name):
                        result[code] = name
                        self._name_cache[code] = name
        missing = [code for code in codes if code not in result]
        if missing:
            for code, name in market_fallback.stock_names(missing).items():
                if name:
                    result[code] = name
        return result

    def get_all_stock_codes(self) -> list[str]:
        if self._available():
            codes: list[str] = []
            for sector in ("沪深A股", "沪深ETF"):
                result = self._client.query("get_stock_list_in_sector", [sector])
                if isinstance(result, list):
                    codes.extend(item for item in result if isinstance(item, str))
            if codes:
                return list(dict.fromkeys(codes))
            logger.info("[兜底] qmt_shared 全市场代码为空，回落 MySQL")
        return market_fallback.stock_codes()

    def get_kline_stock_codes(self) -> list[str]:
        """严格读取沪深 A 股、沪深 ETF 和北交所 A 股三个板块。"""
        if not self._available():
            raise ConnectionError("QMT 共享通道不可用")
        codes: dict[str, None] = {}
        for sector in ("沪深A股", "沪深ETF", "京市A股"):
            result = self._client.query("get_stock_list_in_sector", [sector], strict=True)
            if not isinstance(result, list) or not result or not all(
                isinstance(code, str) and code for code in result
            ):
                raise ConnectionError(f"QMT 日K板块清单无效: {sector}")
            codes.update(dict.fromkeys(result))
        return list(codes)

    def get_index_stocks(self, index_name: str) -> list[str]:
        result = self._client.query("get_stock_list_in_sector", [index_name])
        if isinstance(result, list):
            return [item for item in result if isinstance(item, str)]
        return []

    # ── 全市场聚合（实现统一在 market_aggregate） ──
    def _market_members(self, sector: str) -> list[str]:
        """保留源端证券类别，未取得有效名录时不能宣称统计了整个板块。"""
        codes = self.get_index_stocks(sector)
        if not codes or any(not code for code in codes):
            raise ValueError(f"QMT {sector} 名录缺失，无法核实统计范围")
        return list(dict.fromkeys(codes))

    def get_market_overview(self) -> Optional[dict]:
        if not self.check_connection():
            return None
        stocks = self._market_members("沪深A股")
        funds = self._market_members("沪深ETF")
        if not set(stocks).isdisjoint(funds):
            raise ValueError("QMT 股票与 ETF 名录重叠，无法区分证券类别")
        overview = MarketAggregator(self).market_overview(listings=(stocks, funds))
        return {**overview, "source": "qmt_shared"} if overview else None

    def get_limit_up_down_stats(self) -> Optional[dict]:
        if not self.check_connection():
            return None
        return MarketAggregator(self).limit_up_down(self._market_members("沪深A股"))

    def get_market_sentiment(self) -> Optional[dict]:
        if not self.check_connection():
            return None
        return MarketAggregator(self).market_sentiment(self._market_members("沪深A股"))

    def get_sector_list(self) -> list[dict]:
        return MarketAggregator(self).sector_list()

    def get_sector_members(self, sector_name: str) -> list[str]:
        return MarketAggregator(self).sector_members(sector_name)

    def get_sector_realtime_performance(self, sector_name: str) -> Optional[dict]:
        return MarketAggregator(self).sector_realtime_performance(sector_name)

    def get_all_sectors_performance(self, top_n: int = 20) -> list[dict]:
        return MarketAggregator(self).all_sectors_performance(top_n)

    def get_sector_sentiment(self, top_n: int = 10, direction: str = "top") -> list[dict]:
        return MarketAggregator(self).sector_sentiment(top_n, direction)

    def query_sector(self, sector_name: str = "", top_n: int = 20,
                     direction: str = "", *, dated: bool = False, trade_date: str = "",
                     start_date: str = "", daily_count: int = 20,
                     view: Literal["auto", "index_daily", "snapshot", "daily_only", "local_snapshot"] = "auto") -> dict:
        """按取证口径选来源。指数日线按公开板块代码读取，行业成分股快照使用 QMT。"""
        from client.services.market_concepts import query_concept_sector, sector_name_key
        from client.services.market_service import MarketService

        def failure(reason: str, message: str) -> dict:
            return {"error": message, "reason_code": reason}

        if view not in {"auto", "index_daily", "snapshot", "daily_only", "local_snapshot"} or (view in {"index_daily", "snapshot", "daily_only"} and not sector_name):
            raise ValueError("指定板块查询口径需要有效名称，支持 auto、index_daily、snapshot、daily_only 和 local_snapshot")
        if view == "snapshot":
            return query_concept_sector(sector_name, trade_date=trade_date, snapshot_only=True)
        if view == "daily_only":
            return query_concept_sector(sector_name, trade_date=trade_date, start_date=start_date, daily_count=daily_count, daily_only=True)
        if view == "index_daily":
            return query_concept_sector(sector_name, trade_date=trade_date, start_date=start_date, daily_count=daily_count)
        disconnected = "实时板块行情暂不可用：QMT 未连接、已停用或正在恢复"
        if not sector_name and not self.check_connection():
            return failure("sector_source_unavailable", disconnected)
        service = MarketService()
        catalog_options = {"strict": True, "allow_refresh": False} if view == "local_snapshot" else {"strict": True}
        try:
            sectors = service.get_sector_list(**catalog_options)
        except (OSError, ValueError, KeyError):
            logger.exception("行业板块目录读取失败")
            sectors = []
        if sector_name:
            key = sector_name_key(sector_name)
            selected = [item for item in sectors if key == sector_name_key(item["name"])]
            if not selected:
                if view == "local_snapshot":
                    return (failure("sector_not_found", "本地行业目录未收录该名称") if sectors else
                            failure("sector_catalog_unavailable", "本地行业目录未就绪"))
                result = query_concept_sector(sector_name, trade_date=trade_date, start_date=start_date,
                                              daily_count=daily_count)
                if not sectors and result.get("reason_code") == "sector_not_found":
                    return failure("sector_catalog_unavailable", "行业板块目录未就绪，东方财富也未找到该名称")
                return result
            sector_name = selected[0]["name"]
            if not self.check_connection():
                return failure("sector_source_unavailable", disconnected)
        else:
            selected = sectors
            if not selected:
                return failure("sector_catalog_unavailable", "板块目录未就绪")
        try:
            members: dict[str, list[int]] = {}
            for index, item in enumerate(selected):
                for code in service.get_sector_members(item["name"], **catalog_options):
                    members.setdefault(code, []).append(index)
        except (OSError, ValueError, KeyError):
            logger.exception("板块目录读取失败")
            return failure("sector_catalog_unavailable", "板块目录读取失败")

        try:
            ticks = self.get_market_ticks(list(members), strict=True)
        except (OSError, ValueError):
            return failure("sector_request_failed", "QMT 板块行情请求失败，请稍后重试")
        metadata = {}
        if dated:
            as_of, ticks = latest_dated_ticks(ticks)
            if as_of is None:
                return failure("sector_date_unavailable", "板块行情缺少可核对的日期")
            metadata = {"as_of": as_of.isoformat(), "source": "qmt_shared"}
        if sector_name:
            data = service.compute_sector_performance(sector_name, list(members), ticks)
            if data:
                data.update(code=selected[0]["code"], type=selected[0].get("type", "industry"))
        else:
            data = service.compute_sector_rankings(selected, members, ticks, top_n)
            if data and direction:
                data = service.compute_sector_sentiment(data, top_n, direction)
        return {"data": data, **metadata} if data else failure("sector_no_quotes", "未取得可用于计算的板块行情")

    def get_sentiment_history(self, days: int = 30) -> list[dict]:
        return MarketAggregator(self).sentiment_history(days)

    # ── 股票搜索（源数据来自共享通道，索引落本地 JSON） ──
    _SEARCH_INDEX_TTL = 3600.0
    _search_index_cache: Optional[list[dict]] = None
    _search_index_ts: float = 0.0
    _build_lock = threading.Lock()

    @staticmethod
    def _search_index_path():
        from pathlib import Path
        return Path.home() / ".qtrader" / "cache" / "search_index.json"

    def _get_search_index(self) -> list[dict]:
        """构建/加载全市场代码-名称索引（软过期 + 后台刷新）。

        与旧 HTTP 实现共用同一落盘路径，切换数据源后旧缓存仍可直接使用。
        """
        import json as _json
        now = time.time()
        cache = self._search_index_cache
        if cache is not None and now - self._search_index_ts < self._SEARCH_INDEX_TTL:
            return cache
        if cache is None:
            cache_path = self._search_index_path()
            if cache_path.exists():
                try:
                    with open(cache_path, encoding="utf-8") as f:
                        items = _json.load(f)
                    if items:
                        self._search_index_cache = items
                        self._search_index_ts = cache_path.stat().st_mtime
                        cache = items
                except Exception as e:  # noqa: BLE001 — 缓存损坏时重建
                    logger.debug("读取搜索索引缓存失败: %s", e)
        if cache is None or now - self._search_index_ts >= self._SEARCH_INDEX_TTL:
            self._trigger_rebuild()
        return self._search_index_cache or []

    def _trigger_rebuild(self) -> None:
        """后台重建全市场搜索索引（锁可用时启动线程，不阻塞当前请求）。"""
        if not self._build_lock.acquire(blocking=False):
            return

        def _build():
            try:
                import json as _json
                codes = self.get_all_stock_codes()
                names = self.get_stock_names(codes)
                items = [{"code": c, "name": n} for c, n in names.items()]
                if not items:
                    # 通道与库都取不到数据时保留旧缓存，避免把空索引缓存 1 小时
                    logger.warning("搜索索引构建为空（通道与库均无数据），保留现有缓存")
                    return
                items.sort(key=lambda x: x["code"])
                self._search_index_cache = items
                self._search_index_ts = time.time()
                try:
                    cache_path = self._search_index_path()
                    cache_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(cache_path, "w", encoding="utf-8") as f:
                        _json.dump(items, f, ensure_ascii=False)
                except Exception as e:  # noqa: BLE001 — 落盘失败不影响内存索引
                    logger.debug("保存搜索索引到文件失败: %s", e)
            finally:
                self._build_lock.release()

        threading.Thread(target=_build, daemon=True).start()

    def search_stocks(self, query: str, limit: int = 10) -> list[dict]:
        """按代码前缀或名称关键词搜索股票。"""
        q = query.strip().upper()
        if not q:
            return []
        code = _normalize_code(q)
        if code:
            name = self.get_stock_name(code)
            if name:
                return [{"code": code, "name": name}]
        from client.services.market_service import MarketService
        return MarketService._filter_search(self._get_search_index(), query, limit)

    # ── 财务采集（共享内存读取原始报告期） ──
    _FIN_START = "20230101"
    _FIN_BATCH_SIZE = 50
    _FIN_PROGRESS_VERSION = 2
    _FIN_COLLECT_LOCK = threading.Lock()

    @staticmethod
    def _is_fund_code(code: str) -> bool:
        """基金/ETF 代码段（无财报，财务采集应排除）。"""
        if code.endswith(".SH"):
            return code[:1] == "5"
        if code.endswith(".SZ"):
            return code[:2] in ("15", "16", "18")
        return False

    # ── 断点续采（同日中断后可继续） ──
    @staticmethod
    def _progress_path() -> Path:
        return Path.home() / ".qtrader" / "cache" / "financial_progress.json"

    @classmethod
    def _load_progress(cls, path: Path, today: str) -> set[str]:
        import json
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return set()
        except (OSError, ValueError) as exc:
            logger.warning("读取财务断点失败: %s", exc)
            return set()
        if (isinstance(data, dict) and data.get("version") == cls._FIN_PROGRESS_VERSION
                and data.get("date") == today):
            done = data.get("done")
            if isinstance(done, list) and all(isinstance(code, str) for code in done):
                return set(done)
        return set()

    @classmethod
    def _save_progress(cls, path: Path, today: str, done: set[str]) -> None:
        import json
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"version": cls._FIN_PROGRESS_VERSION,
                            "date": today, "done": sorted(done)}, ensure_ascii=False),
                encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            logger.warning("保存财务断点失败: %s", exc)

    @staticmethod
    def _clear_progress(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("清理财务断点失败: %s", exc)

    def _fetch_financial_map(
        self, codes: list[str], timeout: float = 15,
    ) -> tuple[dict[str, list[dict]], list[str]]:
        """一次读取整批原始报告期；显式空结果与缺失标的分开计数。"""
        from client.services.financial_storage import (
            CTX_FIELDS, parse_raw_financial_reports)

        raw = self._client.query(
            "get_raw_financial_data",
            [list(CTX_FIELDS), codes, self._FIN_START, datetime.now().strftime("%Y%m%d"),
             "report_time"],
            timeout=timeout, strict=True,
        )
        if not isinstance(raw, dict):
            raise ValueError("QMT 财务响应不是股票映射")
        out: dict[str, list[dict]] = {}
        failed: list[str] = []
        for code in codes:
            fields = raw.get(code)
            if not isinstance(fields, dict) or any(
                    not isinstance(series, dict) for series in fields.values()):
                failed.append(code)
                continue
            try:
                out[code] = parse_raw_financial_reports(code, fields)
            except (TypeError, ValueError, OverflowError, OSError) as exc:
                logger.warning("[财务] %s 报告期数据无法解析: %s", code, exc)
                failed.append(code)
        return out, failed

    def read_financial_period(self, code: str, period: str) -> list[dict[str, Any]]:
        """只读取该证券已指定报告期的 QMT 原始指标，不启动入库任务。"""
        records, failures = self._fetch_financial_map([code])
        if failures:
            raise ValueError(f"QMT 未返回 {code} 的可核验财务记录")
        return [{**row, "stock_code": code} for row in records.get(code, []) if row["report_date"] == period]

    def collect_financial(self, code: str, *, strict: bool = False) -> int:
        """采集单只股票财务数据入库，返回写入/更新记录数。"""
        if not self._available():
            if strict:
                raise ConnectionError("QMT 财务共享通道未就绪")
            return 0
        try:
            records_map, failed = self._fetch_financial_map([code])
            if code in failed:
                raise ValueError(f"QMT 未返回 {code} 的可核验财务记录")
        except (ConnectionError, TimeoutError, ValueError) as exc:
            if strict:
                raise
            logger.warning("[财务] %s 共享通道查询失败: %s", code, exc)
            return 0
        records = records_map.get(code) or []
        if not records:
            return 0
        from client.services.financial_storage import save_financial_records
        return save_financial_records(code, records, data_source="qmt_shared")

    def collect_all_financial(
        self, codes: Optional[list[str]] = None,
        cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        *,
        progress_update: CollectionProgressCallback | None = None,
    ) -> dict[str, Any]:
        """全市场财务批量采集：调度与手动入口共用同一个断点和运行锁。"""
        if not self._FIN_COLLECT_LOCK.acquire(blocking=False):
            return {"collected": 0, "skipped": 0, "failed": 0,
                    "cancelled": True, "reason": "已有全市场财务采集在运行"}
        try:
            return self._collect_financial_batches(codes, cancel_event, progress_cb, progress_update)
        finally:
            self._FIN_COLLECT_LOCK.release()

    def _collect_financial_batches(
        self, codes: Optional[list[str]], cancel_event: Optional[threading.Event],
        progress_cb: Optional[Callable[[str], None]],
        progress_update: CollectionProgressCallback | None,
    ) -> dict[str, Any]:
        """每 50 只批量读取并写库，在批次之间检查取消并保存已完成标的。"""
        from client.services.db_pool import execute_query
        from client.services.financial_storage import save_financial_records_many

        publish_collection_progress(progress_update, "读取财务标的和断点", "只")
        if not self._available():
            return {"collected": 0, "skipped": 0, "failed": 0,
                    "cancelled": True, "reason": "共享通道未就绪"}
        if codes is None:
            try:
                codes = []
                for sector in ("沪深A股", "京市A股"):
                    sector_codes = self._client.query("get_stock_list_in_sector", [sector], strict=True)
                    if not isinstance(sector_codes, list) or not sector_codes or not all(
                        isinstance(code, str) and code for code in sector_codes
                    ):
                        raise ValueError(f"{sector}清单为空或格式不正确")
                    codes.extend(sector_codes)
            except (ConnectionError, TimeoutError, ValueError) as exc:
                return {"collected": 0, "skipped": 0, "failed": 0,
                        "cancelled": True, "reason": f"未取得完整财务采集清单: {exc}"}
        codes = list(dict.fromkeys(c for c in codes if not self._is_fund_code(c)))
        total = len(codes)
        if not codes:
            return {"collected": 0, "skipped": 0, "failed": 0,
                    "cancelled": False}

        today = datetime.now().strftime("%Y%m%d")
        progress_path = self._progress_path()
        done = self._load_progress(progress_path, today)
        if done:
            codes = [c for c in codes if c not in done]
            logger.info("[财务] 断点续采：跳过今日已完成 %d 只，剩余 %d 只",
                        len(done), len(codes))
            if not codes:
                self._clear_progress(progress_path)
                publish_collection_progress(progress_update, "断点标的已全部核对", "只", done=total, total=total)
                return {"collected": 0, "skipped": 0, "failed": 0,
                        "cancelled": False, "resumed": len(done)}

        def _db_latest() -> Optional[str]:
            try:
                rows = execute_query(
                    "SELECT MAX(report_date) AS d FROM trade_stock_financial")
                d = (rows[0] or {}).get("d") if rows else None
                return str(d)[:10] if d else None
            except Exception as e:  # noqa: BLE001 — 对比失败不影响采集
                logger.debug("查询财务最新报告期失败: %s", e)
                return None

        batches = [codes[i:i + self._FIN_BATCH_SIZE]
                   for i in range(0, len(codes), self._FIN_BATCH_SIZE)]
        resumed = total - len(codes)
        collected = 0
        skipped = 0
        failed = 0
        cancelled = False
        consecutive_errors = 0

        def publish(phase: str, current: str | None = None) -> None:
            publish_collection_progress(
                progress_update, phase, "只", done=resumed + collected + skipped, total=total,
                current=current, metrics={
                    "断点已核对": (resumed, "只"), "写入或更新": (collected, "只"),
                    "无可用财报": (skipped, "只"), "失败标的": (failed, "只"),
                })

        publish("准备 QMT 财务批次")
        before_latest = _db_latest()
        for i, batch in enumerate(batches, 1):
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            batch_label = f"第 {i} / {len(batches)} 批（{len(batch)} 只）"
            publish("从 QMT 读取报告期", batch_label)
            try:
                recs_map, fetch_failed = self._fetch_financial_map(batch)
            except (ConnectionError, TimeoutError, ValueError) as exc:
                logger.warning("财务批量拉取失败（%d 只）: %s", len(batch), exc)
                recs_map, fetch_failed = {}, batch

            finished = {code for code, rows in recs_map.items() if not rows}
            skipped += len(finished)
            batch_failed = len(fetch_failed)
            items = [(code, rows) for code, rows in recs_map.items() if rows]
            if items:
                publish("写入本批财报", batch_label)
                try:
                    res = save_financial_records_many(items, data_source="qmt_shared")
                    if res["collected"] != len(items) or res["failed"]:
                        raise RuntimeError("财务写库结果与批次股票数不一致")
                except Exception as exc:  # noqa: BLE001 — 写库失败保留该批待处理股票
                    logger.warning("财务批量写库失败（%d 只）: %s", len(items), exc)
                    batch_failed += len(items)
                else:
                    collected += res["collected"]
                    finished.update(code for code, _ in items)
            failed += batch_failed

            if finished:
                done.update(finished)
                self._save_progress(progress_path, today, done)
                consecutive_errors = 0
            else:
                consecutive_errors += 1
                if consecutive_errors >= 3:
                    publish("本轮核对中止")
                    return {"collected": collected, "skipped": skipped,
                            "failed": failed, "cancelled": True,
                            "resumed": len(done),
                            "reason": "连续 3 批财务读取或写库失败，已中止"}

            if progress_cb and (i % 10 == 0 or i == len(batches)):
                progress_cb(f"财务采集 {i}/{len(batches)} 批：入库 {collected} 只, "
                            f"无财报 {skipped} 只, 失败 {failed} 只")

        publish("核对库内最新报告期")
        after_latest = _db_latest()
        result: dict = {
            "collected": collected, "skipped": skipped, "failed": failed,
            "cancelled": cancelled}
        if after_latest:
            result["latest_report_date"] = after_latest
            if before_latest and not cancelled and not failed:
                result["report_period_advanced"] = after_latest > before_latest
        if not cancelled and not failed:
            self._clear_progress(progress_path)
        else:
            result["resumed"] = len(done)
        return result

    # ── 账户 / 持仓 ──
    def get_account_info(self) -> Optional[dict]:
        if not self._available():
            return None
        record = self._client.account()
        if not record or record.get("error"):
            return None
        account = record.get("account") or {}
        raw = account.get("raw") or {}
        return {
            "account_id": mask_secret(self._client.account_id),
            "source_read_at": _account_source_time(record),
            "total_asset": _f(account.get("total_asset")),
            "cash": _f(account.get("cash")),
            "market_value": _f(account.get("market_value")),
            "frozen_cash": _f(account.get("frozen")),
            "position_profit": _f(raw["m_dPositionProfit"]) if raw.get("m_dPositionProfit") is not None else None,
            "close_profit": _f(raw.get("m_dCloseProfit")),
            "total_profit_account": round(
                (_f(raw.get("m_dPositionProfit")) or 0.0)
                + (_f(raw.get("m_dCloseProfit")) or 0.0), 2),
        }

    def read_position_snapshot(self) -> PositionSnapshot:
        """读取完整的本次 QMT 持仓；不请求实时快照或读取缓存。"""
        from client.services.report_dates import BEIJING
        from client.services.report_positions import snapshot_from_response

        if not self._available():
            raise ConnectionError("QMT 持仓通道不可用")
        account = self._client.account_id
        if not account:
            raise ValueError("QMT 未配置账户")
        record = self._client.positions(account=account)
        received = datetime.now(BEIJING)
        if not record or record.get("error"):
            raise ConnectionError("QMT 持仓读取失败")
        return snapshot_from_response(account, record, received)

    def get_positions(self) -> Optional[list[dict]]:
        """查询当前非零持仓。"""
        return self.get_positions_with_time()[0]

    def get_positions_with_time(self) -> tuple[list[dict[str, Any]] | None, str | None]:
        """给业务读取同一份持仓及其源时间。"""
        records, stamp, _ = self._read_position_records()
        return (None if records is None else self._map_active_positions(records)), stamp

    def _read_position_records(self) -> tuple[list[dict[str, Any]] | None, str | None, bool]:
        """读取全部持仓和源时点。旧帧可以展示，不能据此自动作废计划。"""
        if not self._available():
            return None, None, False
        record = self._client.positions()
        if (not isinstance(record, dict) or record.get("error")
                or record.get("complete", True) is not True
                or record.get("account_verified", True) is not True):
            return None, None, False
        raw_positions = record.get("positions")
        if (not isinstance(raw_positions, list)
                or "count" in record and (type(record["count"]) is not int or record["count"] != len(raw_positions))
                or any(not isinstance(row, dict) or not isinstance(row.get("code"), str)
                       or not row["code"].strip() or type(row.get("volume")) is not int
                       or not 0 <= row["volume"] <= 1_000_000_000 for row in raw_positions)):
            logger.warning("QMT 持仓数量或证券明细不完整，暂停持仓核对")
            return None, None, False
        verified = (record.get("account_verified") is True and record.get("complete") is True
                    and "count" in record and all(normalize_stock_code(row["code"]).endswith(
                        (".SH", ".SZ", ".BJ")) for row in raw_positions))
        return raw_positions, _account_source_time(record), verified

    def _map_active_positions(self, raw_positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """投影非零持仓并补齐行情，供账户和业务工具复用。"""
        result = []
        for item in raw_positions:
            code = item.get("code") or ""
            volume = int(item.get("volume") or 0)
            if not code or volume == 0:
                continue
            avg_price = _f(item.get("cost")) or 0.0
            market_value = _f(item.get("market_value")) or 0.0
            result.append({
                "stock_code": code,
                "stock_name": item.get("name") or "",
                "volume": volume,
                "can_use_volume": int(item.get("can_use") or 0),
                "avg_price": avg_price,
                "last_price": 0.0,
                "pre_close": 0.0,
                "market_value": market_value,
                "profit": round(_f(item.get("pnl")) or 0.0, 2),
                "profit_ratio": round((market_value / (avg_price * volume) - 1) * 100, 2)
                if avg_price and volume else 0,
            })

        if result:
            codes = [item["stock_code"] for item in result]
            tick = self._client.query("get_full_tick", [codes])
            if isinstance(tick, dict):
                for item in result:
                    _apply_position_tick(item, tick.get(item["stock_code"]))
                    if item["last_price"]:
                        item["profit"] = round(
                            (item["last_price"] - item["avg_price"]) * item["volume"], 2)

        missing_names = [item["stock_code"] for item in result
                         if not _name_ok(item.get("stock_name") or "")]
        if missing_names:
            resolved_names = self.get_stock_names(missing_names)
            for item in result:
                if not _name_ok(item.get("stock_name") or ""):
                    item["stock_name"] = resolved_names.get(item["stock_code"], "")
        return result

    def get_portfolio_summary(self, *, include_settlement: bool = False) -> Optional[dict]:
        """组合摘要；持仓页可附交割单净盈亏，并从交割单恢复当日清仓行。"""
        from client.services.report_dates import BEIJING, resolve_account_trade_date

        trade_date = resolve_account_trade_date(datetime.now(BEIJING)).isoformat()
        account = self.get_account_info()
        if not account:
            return None
        records, position_time, positions_verified = self._read_position_records()
        source_read_times = {"asset": account.get("source_read_at"), "positions": position_time}
        positions_ok = records is not None
        positions = self._map_active_positions(records) if records is not None else []
        broker_positions = {item["code"]: item for item in records or [] if item.get("code")}
        history: dict[str, list[SettlementTrade]] = {}
        settlement_error = ""
        if include_settlement:
            from pymysql import MySQLError

            from client.services import broker_settlement

            try:
                history = broker_settlement.load_trades(self._account_id, trade_date)
            except MySQLError:
                logger.exception("读取券商交割单失败")
                settlement_error = "交割单存储不可用"
        today_settled = {code: [trade for trade in trades if trade.day == trade_date]
                         for code, trades in history.items()}

        total_asset = _f(account.get("total_asset")) or 0.0
        cash = _f(account.get("cash")) or 0.0
        market_value = _f(account.get("market_value")) or 0.0
        total_profit = _f(account.get("total_profit_account")) or 0.0
        total_mv = sum((_f(item.get("market_value")) or 0.0) for item in positions)
        holding_rows = [item.copy() for item in positions]
        deals_by_code: dict[str, list[dict[str, Any]]] = {}
        reason = "" if positions_ok else "持仓数据不可用"
        if positions_ok:
            try:
                activity = self.get_trade_activity("deal")
                if activity["trade_date"] != trade_date:
                    raise ConnectionError("查询期间交易日期切换")
                source_read_times["deals"] = activity["read_at"]
                for deal in activity["rows"]:
                    deals_by_code.setdefault(deal["stock_code"], []).append(deal)
            except ConnectionError:
                reason = "当日成交数据不可用"

        held_codes = {item["stock_code"] for item in positions}
        settled_deals = {code: [trade.as_deal() for trade in trades]
                         for code, trades in today_settled.items() if trades}
        display_deals = {**settled_deals, **deals_by_code}
        closed_codes = [code for code, deals in display_deals.items()
                        if positions_ok and code not in held_codes and any(deal["side"] == "卖出" for deal in deals)]
        closed_ticks = self._client.query("get_full_tick", [closed_codes]) if closed_codes else None
        for code in closed_codes:
            item = {
                "stock_code": code, "stock_name": display_deals[code][0]["stock_name"], "volume": 0,
                "can_use_volume": 0, "market_value": 0.0, "avg_price": None,
                "last_price": None, "pre_close": None, "profit": None, "profit_ratio": None,
            }
            if isinstance(closed_ticks, dict):
                _apply_position_tick(item, closed_ticks.get(code))
            holding_rows.append(item)

        total_today = Decimal(0)
        total_net = Decimal(0)
        missing_profit = False
        net_reason = reason or settlement_error
        for item in holding_rows:
            code = item["stock_code"]
            deals = display_deals.get(code, [])
            item["is_closed"] = item["volume"] == 0
            item["cumulative_profit"], item["cumulative_profit_ratio"] = _position_cumulative_profit(
                broker_positions.get(item["stock_code"], {}), item["is_closed"], deals,
            )
            item["today_deals"] = deals
            profit, ratio = (None, None) if reason else _position_day_profit(item, deals, trade_date)
            item["today_profit"] = float(profit) if profit is not None else None
            item["today_profit_ratio"] = ratio
            if profit is None:
                missing_profit = True
            else:
                total_today += profit
            if include_settlement:
                net = _apply_settlement(
                    item, deals_by_code.get(code, []), history.get(code, []), today_settled.get(code, []),
                    trade_date, activity_ok=not reason, load_error=settlement_error,
                )
                if net is None:
                    net_reason = net_reason or item["today_net_profit_reason"]
                else:
                    total_net += net
            item["weight_pct"] = round(
                (item.get("market_value") or 0.0) / total_mv * 100, 1) if total_mv else 0
            item["position_ratio"] = round(
                (item.get("market_value") or 0.0) / total_asset * 100, 1) if total_asset else None
        if not reason and (missing_profit or any(code not in held_codes and code not in closed_codes
                                                 for code in deals_by_code)):
            reason = "部分标的缺少可核对的当日行情或成交"
        if any(code not in held_codes and code not in closed_codes for code in display_deals):
            net_reason = net_reason or "部分成交的持仓数量待核对"
        profits = [item["today_profit"] for item in holding_rows if item["today_profit"] is not None]
        weight_base = sum(abs(profit) for profit in profits) or 1
        for item in holding_rows:
            profit = item["today_profit"]
            item["today_weight_pct"] = round(abs(profit) / weight_base * 100, 1) if profit is not None else None
        for position, row in zip(positions, holding_rows):
            position.update({key: row[key] for key in (
                "weight_pct", "today_profit", "today_profit_ratio", "today_weight_pct",
            )})

        denominator = total_asset - market_value + total_mv
        today_reference = Decimal(str(total_asset)) - total_today
        summary = {
            "total_asset": total_asset,
            "cash": cash,
            "market_value": market_value,
            "total_profit": round(total_profit, 2),
            "total_profit_ratio": round(
                total_profit / denominator * 100, 2) if denominator else 0,
            "position_profit": account["position_profit"],
            "today_profit": float(total_today) if not reason else None,
            "today_profit_ratio": float(round(total_today * 100 / today_reference, 2))
            if not reason and total_asset > 0 and today_reference > 0 else None,
            "today_profit_reason": reason,
            "holding_count": len(positions),
            "profit_count": sum(
                1 for item in positions if (_f(item.get("profit")) or 0.0) >= 0),
            "loss_count": sum(
                1 for item in positions if (_f(item.get("profit")) or 0.0) < 0),
            "today_profit_count": sum(profit >= 0 for profit in profits),
            "today_loss_count": sum(profit < 0 for profit in profits),
            "position_ratio": round(
                market_value / total_asset * 100, 1) if total_asset else 0,
            "positions": positions,
            "positions_ok": positions_ok,
            "positions_verified": positions_verified,
            "holding_rows": holding_rows,
            "trade_date": trade_date,
            "source": "qmt_shared",
            "read_at": datetime.now(BEIJING).isoformat(timespec="seconds"),
            "source_read_times": source_read_times,
        }
        if include_settlement:
            net_reference = Decimal(str(total_asset)) - total_net
            summary.update(
                today_net_profit=None if net_reason else float(total_net),
                today_net_profit_ratio=float(round(total_net * 100 / net_reference, 2))
                if not net_reason and total_asset > 0 and net_reference > 0 else None,
                today_net_profit_reason=net_reason,
            )
        return summary

    # ── 只读交易记录 ──
    def get_trade_activity(self, kind: Literal["order", "deal"]) -> dict[str, Any]:
        """只接受日期一致且已核验的 QMT 缓存响应。"""
        from client.services.report_dates import BEIJING, resolve_account_trade_date

        if kind not in ("order", "deal"):
            raise ValueError("只能读取委托或成交")
        day = resolve_account_trade_date(datetime.now(BEIJING)).isoformat()
        if not self._available():
            raise ConnectionError("QMT 交易记录通道不可用")
        record = self._client.trade_activity(kind, day)
        if (not record or record.get("error") or record.get("trade_date") != day
                or not isinstance(record.get("rows"), list) or type(record.get("ts")) not in (int, float)):
            raise ConnectionError("未取得可核验的 QMT 当日交易记录")
        try:
            read_at = datetime.fromtimestamp(record["ts"], BEIJING)
        except (ValueError, OverflowError, OSError) as exc:
            raise ConnectionError("QMT 交易记录时间无效") from exc
        if resolve_account_trade_date(read_at).isoformat() != day:
            raise ConnectionError("QMT 交易记录读取期间日期已切换")
        return {"source": "qmt_shared", "trade_date": day,
                "read_at": read_at.isoformat(timespec="seconds"), "rows": record["rows"]}

    def get_orders(self) -> list[dict]:
        return self.get_trade_activity("order")["rows"]

    def get_deals(self) -> list[dict]:
        return self.get_trade_activity("deal")["rows"]

    # ── 实盘下单和撤单未接入 ──
    def place_order(self, stock_code: str, side: str, qty: int,
                    price: float = 0.0, stock_name: str = "") -> Optional[dict]:
        return None

    def cancel_order(self, order_id: str) -> bool:
        return False

_register_source("qmt_shared", QmtSharedSource)
