"""为行业轮动缺口重建同一截止口径的真实行情，原始记录随归档取证。"""

from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from client.services.market_read_budget import MarketReadError, public_response, read_public_capability, within_read_budget
from client.services.report_analysis import AnalysisInput, Bar, PriceProof, security_kind
from client.services.report_dates import BEIJING
from client.services.sector_rotation_tdx import _stable_bars
from client.services.sector_rotation_trade_status import TradeState, read_trade_states
from client.services.tdx_file_parser import DailyBar, apply_qfq, is_a_share
from client.services.tdx_import_service import TdxImportService, _XdxrSession, _valid_daily_values, load_tdx_config


def _raw_bar(value: Any, fields: tuple[Any, ...]) -> DailyBar | None:
    """验证指定日的不复权量价；零成交和无效价不算作行情。"""
    day = str(value)
    if len(day) >= 8 and day[:8].isdigit():
        day = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
    try:
        parsed = date.fromisoformat(day[:10])
        opening, high, low, close, volume, amount = map(float, fields)
        if not all(0 < value < float("inf") for value in (opening, high, low, close, volume, amount)):
            return None
        lots = int(round(volume))
        if not _valid_daily_values(opening, high, low, close, amount, lots):
            return None
        return DailyBar(parsed, opening, high, low, close, lots, amount)
    except (TypeError, ValueError, OverflowError):
        return None


def aligned_backup(raw: dict[date, DailyBar], backup: dict[date, DailyBar]) -> dict[date, DailyBar]:
    """原始重叠日 OHLC 须一致，成交量按手或股核对，成交额考虑披露精度。"""
    overlap = raw.keys() & backup.keys()
    if not overlap:
        return {}
    for day in overlap:
        a, b = raw[day], backup[day]
        if tuple(round(getattr(a, field), 2) for field in ("open_price", "high_price", "low_price", "close_price")) != tuple(
                round(getattr(b, field), 2) for field in ("open_price", "high_price", "low_price", "close_price")):
            return {}
        if abs(a.amount - b.amount) > max(100, a.amount * 0.0001):
            return {}
    for unit in (1, 100):
        if all(abs(raw[day].volume_hand - backup[day].volume_hand / unit) <= 1 for day in overlap):
            return {day: replace(bar, volume_hand=int(round(bar.volume_hand / unit)))
                    for day, bar in backup.items() if bar.volume_hand >= unit / 2}
    return {}


def _read_qmt(codes: list[str], first: date, last: date) -> dict[str, dict[date, DailyBar]]:
    """按实际日期范围走共享通道读取 QMT 不复权日线，禁用向后填充。"""
    from client.services.qmt_shared_source import QmtSharedSource

    source = QmtSharedSource()
    fields = ("open", "high", "low", "close", "volume", "amount")
    try:
        data = source._client.query("get_market_data_ex", [list(fields), codes, "1d", first.strftime("%Y%m%d"),
                                    last.strftime("%Y%m%d"), -1, "none"],
                                    {"fill_data": False, "subscribe": False}, timeout=6, strict=True)
    finally:
        source._client.close()
    if not isinstance(data, dict):
        raise ValueError("QMT 日线响应缺少代码字典")
    result: dict[str, dict[date, DailyBar]] = {}
    for code in codes:
        cols = data.get(code) or {}
        if not isinstance(cols, dict):
            raise ValueError(f"{code} 的 QMT 日线响应缺少行情字段")
        rows = {}
        if all(isinstance(cols.get(field), dict) for field in fields):
            for index in cols["close"]:
                bar = _raw_bar(index, tuple(cols[field].get(index) for field in fields))
                if bar and first <= bar.trade_date <= last:
                    rows[bar.trade_date] = bar
        result[code] = rows
    return result


def _read_tencent(code: str, first: date, last: date) -> dict[date, DailyBar]:
    """按已知缺口直读腾讯原始日线，由重叠日核验成交量单位后交给归档。"""
    symbol, market = code.split(".")
    if not is_a_share(symbol, market.lower()) or first > last:
        raise ValueError("板块轮动需要真实股票代码和有效日线范围")
    tag = f"{market.lower()}{symbol}"

    def fetch() -> dict[date, DailyBar]:
        rows: dict[date, DailyBar] = {}
        start = first
        while start <= last:
            end = min(last, start + timedelta(days=639))
            size = (end - start).days + 1
            response = public_response(
                "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get", 4.0, upstream="tencent",
                params={"param": f"{tag},day,{start},{end},{size},"},
            )
            try:
                body = response.json()
                payload = body["data"][tag]
                daily = payload["day"]
                if type(body["code"]) is not int or body["code"] != 0 or not isinstance(daily, list):
                    raise ValueError("缺少有效的原始日线")
                if payload["qt"][tag][2] != symbol:
                    raise ValueError("证券代码与日线不一致")
                for row in daily:
                    if not isinstance(row, list) or len(row) < 9:
                        raise ValueError("日线列不完整")
                    day = date.fromisoformat(row[0])
                    # 源端按条数返回，周末与节假日可能多带起点之前的交易。
                    if not start <= day <= end:
                        continue
                    opening, close, high, low, volume = row[1:6]
                    if any(isinstance(value, bool) for value in (*row[1:6], row[8])):
                        raise ValueError("日线量价不能为布尔值")
                    amount = float(row[8]) * 10_000
                    if float(volume) == 0 and amount == 0:
                        continue
                    bar = _raw_bar(day, (opening, high, low, close, volume, amount))
                    if bar is None or day in rows:
                        raise ValueError("日线量价无效或交易日重复")
                    rows[day] = bar
            except (IndexError, KeyError, TypeError, ValueError, OverflowError) as error:
                raise MarketReadError("source_payload_invalid") from error
            start = end + timedelta(days=1)
        return rows

    return read_public_capability("tencent", "sector_rotation_daily", lambda: within_read_budget(fetch, 6))


def _read_akshare_tencent(code: str, first: date, last: date) -> dict[date, DailyBar]:
    """个股涨跌解读继续使用已核验的 AkShare 腾讯日线。"""
    from akshare import stock_zh_a_hist_tx  # type: ignore[import-untyped]

    symbol, market = code.split(".")

    def fetch() -> dict[date, DailyBar]:
        try:
            data = stock_zh_a_hist_tx(symbol=f"{market.lower()}{symbol}", start_date=first.strftime("%Y%m%d"),
                                     end_date=last.strftime("%Y%m%d"), adjust="", timeout=4)
            if data.empty:
                return {}
            fields = ["date", "open", "high", "low", "close", "volume", "amount"]
            return {bar.trade_date: bar for day, *values in data[fields].itertuples(index=False, name=None)
                    if (bar := _raw_bar(day, tuple(values))) and first <= bar.trade_date <= last}
        except Exception as error:
            raise MarketReadError("source_unavailable") from error

    return read_public_capability("tencent", "sector_rotation_daily", lambda: within_read_budget(fetch, 6))


class IndustryRotationRepair:
    """单次补全复用各股票的原始行情和除权记录，按目标日重建价格。"""

    def __init__(self, first: date, last: date, *, cancel: Callable[[], bool], log: Callable[[str], None]) -> None:
        self.first, self.last = first, last
        self.cancel, self.log = cancel, log
        self.config = load_tdx_config()
        self.files: dict[str, tuple[str, Path]] | None = None
        self.raw: dict[str, dict[date, DailyBar]] = {}
        self.qmt: dict[str, dict[date, DailyBar]] = {}
        self.tencent: dict[str, dict[date, DailyBar]] = {}
        self.actions: dict[str, list[dict[str, Any]]] = {}

    def _local_bars(self, code: str) -> dict[date, DailyBar]:
        """每只成分只读取一次稳定的通达信原始行情。"""
        if code not in self.raw:
            if self.files is None:
                self.files = {symbol: (market, path) for symbol, market, path in TdxImportService(self.config)._daily_files()}
            bars = []
            if code in self.files:
                market, path = self.files[code]
                try:
                    bars = _stable_bars(path, market, self.config.stable_seconds)
                except (OSError, ValueError) as error:
                    self.log(f"{code} 通达信原始日线读取失败：{type(error).__name__}")
            self.raw[code] = {bar.trade_date: bar for bar in bars if self.first <= bar.trade_date <= self.last
                              and TdxImportService._traded(bar)}
        return self.raw[code]

    def _qmt_batch(self, codes: list[str]) -> None:
        """只查当批仍缺交易行情的股票，每次最多 25 只。"""
        for offset in range(0, len(codes), 25):
            if self.cancel():
                return
            batch = codes[offset:offset + 25]
            try:
                rows = _read_qmt(batch, self.first, self.last)
            except (OSError, RuntimeError, ValueError) as error:
                self.log(f"QMT 严格日线未取得：{type(error).__name__}")
                self.qmt.update(dict.fromkeys(codes[offset:], {}))
                return
            self.qmt.update({code: aligned_backup(self.raw[code], rows.get(code, {})) for code in batch})

    def prepare(self, inputs: AnalysisInput, windows: tuple[int, ...]) -> tuple[
        AnalysisInput, dict[str, dict[date, TradeState]], dict[str, dict[date, str]],
    ]:
        """给本次未完成窗口装配交易状态和按缺核验的同批价格。"""
        periods = [inputs.days[-(w + 1):] for w in sorted(windows, reverse=True) if len(inputs.days) > w]
        if not periods or self.cancel():
            return inputs, {}, {}
        largest = periods[0]
        traded = {code: {day for day in largest if (bar := inputs.stocks.get(code, {}).get(day)) and bar.traded}
                  for code in inputs.industry if security_kind(code) == "a_share"}
        gaps = {code: set(largest) - days for code, days in traded.items() if len(days) < len(largest)}
        states = read_trade_states(gaps, log=self.log, cancel=self.cancel)
        if not (self.config.enabled and self.config.online and self.config.fetch_xdxr_online) or self.cancel():
            return inputs, states, {}
        plan: dict[str, list[tuple[date, ...]]] = {}
        needs_backup = []
        for code, available in traded.items():
            if not available:
                continue
            state = states.get(code, {})
            needed = [tuple(day for day in days if day not in state) for days in periods
                      if days[0] not in state and days[-1] not in state]
            targets = [days for days in needed if not set(days) <= available or inputs.matching_proof(code, days) is None]
            if not targets:
                continue
            raw = self._local_bars(code)
            if not raw:
                continue
            plan[code] = targets
            if code not in self.qmt and set(targets[0]) - raw.keys():
                needs_backup.append(code)
        self._qmt_batch(needs_backup)
        stocks = inputs.stocks.copy()
        proofs = inputs.proofs.copy()
        origins: dict[str, dict[date, str]] = {}
        end = inputs.days[-1]
        stamp = inputs.known_by or datetime.now(BEIJING)
        session = _XdxrSession()
        try:
            for code, targets in plan.items():
                if self.cancel():
                    break
                raw = self.raw[code]
                missing = set(targets[0]) - raw.keys()
                qmt = self.qmt.get(code, {})
                if missing - qmt.keys() and code not in self.tencent:
                    try:
                        self.tencent[code] = aligned_backup(raw, _read_tencent(code, self.first, self.last))
                    except MarketReadError as error:
                        self.log(f"{code} 腾讯日线未取得：{error.reason}")
                        self.tencent[code] = {}
                backup = {**self.tencent.get(code, {}), **qmt}
                combined = {**backup, **raw}
                required = next((days for days in targets if set(days) <= combined.keys()), ())
                if not required:
                    continue
                try:
                    if code not in self.actions:
                        symbol, market = code.split(".")
                        self.actions[code] = session.read(symbol, market.lower())
                    adjusted = apply_qfq([combined[day] for day in required], self.actions[code], as_of=end)
                except ConnectionError as error:
                    self.log(f"通达信除权记录未就绪：{error}")
                    break
                except ValueError as error:
                    self.log(f"{code} 同批复权失败：{error}")
                    continue
                # 先验收整批，再把本窗口的行与凭据一起交给归档。
                valid = {bar.trade_date: Bar(Decimal(str(round(bar.close_price, 2))), bar.volume_hand,
                                             Decimal(str(bar.amount))) for bar in adjusted if TdxImportService._traded(bar)}
                if set(valid) != set(required):
                    continue
                stocks[code] = {**stocks[code], **valid}
                closes = {day: bar.close for day, bar in valid.items() if bar.close is not None}
                stamp = max(stamp, datetime.now(BEIJING))
                proofs[code] = [PriceProof(stamp, closes), *proofs.get(code, [])]
                origins[code] = {day: "tdx" if day in raw else "qmt_shared" if day in qmt else "tencent"
                                 for day in required}
        finally:
            session.close()
        if origins:
            self.log(f"本日同批复权重建 {len(origins)} 只成分股")
        return replace(inputs, stocks=stocks, proofs=proofs, known_by=max(stamp, datetime.now(BEIJING))), states, origins
