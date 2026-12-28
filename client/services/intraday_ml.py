"""个股详情的分时 ML 拐点。按图表交易日和已完成分钟读取真实 QMT 行情。"""
from __future__ import annotations

import json
import math
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from hashlib import sha256
from importlib import import_module, util
from pathlib import Path
from threading import Lock
from typing import Any, Callable, Literal, TypedDict

import pandas as pd
import yaml

from client.services.app_config import section
from client.services.data_source import DataSourceManager, normalize_stock_code
from client.services.qmt_shared_source import QmtSharedSource
from client.services.report_dates import BEIJING
from client.services.trading_calendar import get_calendar

_ROOT = Path(__file__).resolve().parents[2]
_INDEX = "000001.SH"
_STOCK = re.compile(r"(?:(?:60|68)[0-9]{4}\.SH|(?:00|30)[0-9]{4}\.SZ)")
_FIELDS = ("open", "high", "low", "close", "volume", "amount")
_RANK_BATCH_SIZE = 40
_MODEL_LOCK = Lock()
_RANK_LOCK = Lock()


class IntradayMlUnsupported(ValueError):
    """标的或请求日期超出模型适用范围。"""


class IntradayMlUnavailable(RuntimeError):
    """模型或所需行情尚未就绪。"""


class MlMarker(TypedDict):
    """达到模型阈值并通过筛选的分钟候选。"""

    time: str
    signal: Literal["buy", "sell"]
    score: float


class MlProbabilityPoint(TypedDict):
    """单个已完成分钟的双向模型输出，范围为 0 到 1。"""

    time: str
    buy_prob: float
    sell_prob: float


class MlProbability(TypedDict):
    """用于分时概率副图的完整推理序列和训练阈值。"""

    buy_threshold: float
    sell_threshold: float
    points: list[MlProbabilityPoint]


class MlSignals(TypedDict):
    """可与个股详情分时图对齐的一次推理结果。"""

    code: str
    trade_date: str
    through: str
    in_training_pool: bool
    markers: list[MlMarker]
    probability: MlProbability


@dataclass(frozen=True)
class _ModelBundle:
    """成套训练产物、特征配置与推理函数。"""

    config: dict[str, Any]
    universe: tuple[str, ...]
    features: list[str]
    buy: Any
    sell: Any
    buy_threshold: float
    sell_threshold: float
    assemble_stock: Callable[..., pd.DataFrame]
    index_features: Callable[..., pd.DataFrame]
    generate_signals: Callable[..., pd.DataFrame]
    limit_pct: Callable[[str], float]


def _load_training_package(project: Path) -> None:
    """从已配置的项目目录加载训练包，校验现有同名包来源。"""
    package_file = project / "src" / "__init__.py"
    loaded = sys.modules.get("src")
    if loaded is not None:
        existing = getattr(loaded, "__file__", None)
        if not existing or Path(existing).resolve() != package_file:
            raise ImportError("分时 ML 训练包名称与当前进程的包冲突")
        return
    spec = util.spec_from_file_location("src", package_file)
    if spec is None or spec.loader is None:
        raise ImportError("无法读取分时 ML 训练包")
    package = util.module_from_spec(spec)
    sys.modules["src"] = package
    try:
        spec.loader.exec_module(package)
    except Exception:
        del sys.modules["src"]
        raise


def _trusted_text(directory: Path, side: str, approved: str) -> str:
    """核对本机独立配置的可信摘要，只解码本次核验过的字节。"""
    path = directory / f"{side}_model.txt"
    if not isinstance(approved, str) or not re.fullmatch("[0-9a-fA-F]{64}", approved):
        raise IntradayMlUnavailable("请先配置已核实来源的分时模型 SHA-256")
    if path.resolve() != path or not path.is_file():
        raise IntradayMlUnavailable("分时模型缺失或指向其他位置")
    data = path.read_bytes()
    if sha256(data).hexdigest() != approved.lower():
        raise IntradayMlUnavailable("分时模型摘要与可信配置不一致")
    return data.decode("utf-8")


def _load_models(project: Path) -> _ModelBundle:
    """信任配置发生变化后不能沿用旧模型。"""
    settings = section("intraday_ml")
    return _cached_models(project, settings.get("buy_sha256", ""), settings.get("sell_sha256", ""))


@lru_cache(maxsize=1)
def _cached_models(project: Path, buy_hash: str, sell_hash: str) -> _ModelBundle:
    """从同一训练目录读取特征配置、股票池和两侧模型，校验模型接口。"""
    from lightgbm import Booster

    model_dir = project / "models"
    texts = (_trusted_text(model_dir, "buy", buy_hash), _trusted_text(model_dir, "sell", sell_hash))
    config = yaml.safe_load((model_dir / "config_snapshot.yaml").read_text(encoding="utf-8"))
    config["signal"] = yaml.safe_load((project / "config.yaml").read_text(encoding="utf-8"))["signal"]
    buy_meta, sell_meta = [json.loads((model_dir / f"{side}_meta.json").read_text(encoding="utf-8"))
                           for side in ("buy", "sell")]
    # Windows 下用 Python 打开模型文本，确保训练目录可包含中文。
    buy, sell = [Booster(model_str=value) for value in texts]
    features = buy_meta["features"]
    if features != sell_meta["features"] or features != buy.feature_name() or features != sell.feature_name():
        raise ValueError("买卖模型的特征名称或顺序与训练元数据不一致")
    buy_threshold, sell_threshold = float(buy_meta["threshold"]), float(sell_meta["threshold"])
    if not (0 < buy_threshold <= 1 and 0 < sell_threshold <= 1):
        raise ValueError("分时 ML 模型阈值无效")
    universe_path = project / config["paths"]["data_cache"] / "universe.parquet"
    universe = tuple(normalize_stock_code(str(code)) for code in pd.read_parquet(universe_path, columns=["code"])["code"])
    if len(set(universe)) != config["universe"]["n"] or not all(_STOCK.fullmatch(code) for code in universe):
        raise ValueError("分时 ML 训练股票池与模型配置不一致")

    _load_training_package(project)
    return _ModelBundle(
        config, universe, features, buy, sell, buy_threshold, sell_threshold,
        import_module("src.pipeline.build").assemble_stock,
        import_module("src.features.index_ctx").add_index_features,
        import_module("src.inference.signal").generate_signals,
        import_module("src.data.universe").board_limit_pct,
    )


def _bar_frame(code: str, series: dict, *, minute: bool) -> pd.DataFrame:
    """将 QMT 列式行情转换成训练用的未复权价格、股数和成交额。"""
    timestamps = pd.to_datetime(series["dates"], format="%Y%m%d%H%M%S" if minute else "%Y%m%d")
    if timestamps.has_duplicates:
        raise IntradayMlUnavailable("QMT 行情包含重复时间")
    bars = pd.DataFrame({field: series[field] for field in _FIELDS}, dtype=float)
    bars["date"] = timestamps.normalize()
    bars["code"] = code
    # QMT 股票分钟成交量以手为单位，训练模型的成交量字段为股。
    bars["volume"] *= 100
    if minute:
        bars["minute"] = timestamps.hour * 60 + timestamps.minute
        bars["hhmm"] = timestamps.strftime("%H:%M")
    return bars.sort_values(["date", "minute"] if minute else "date").reset_index(drop=True)


def _minute_session(bars: pd.DataFrame, day: date, cutoff: int) -> pd.DataFrame:
    """选择目标日截至指定时刻的连续竞价分钟，匹配训练时刻。"""
    minute = bars["minute"]
    session = minute.between(571, 690) | minute.between(781, 900)
    return bars.loc[(bars["date"] == pd.Timestamp(day)) & session & (minute <= cutoff)].copy()


def _completed_cutoff(trade_date: date, until: str, now: datetime) -> int:
    """当前交易日取已结束的分钟，历史日取图表请求的分钟。"""
    requested = int(until[:2]) * 60 + int(until[2:])
    return min(requested, now.hour * 60 + now.minute) if trade_date == now.date() else requested


@lru_cache(maxsize=4)
def _reference_amounts(source: QmtSharedSource, universe: tuple[str, ...], prior: date) -> dict[str, float]:
    """缓存训练股票池上一交易日的真实成交额供各标的比较。"""
    day_key = prior.strftime("%Y%m%d")
    amounts: dict[str, float] = {}
    # 共享通道需持续处理行情和账户请求，全池日线拆成小批读取。
    for offset in range(0, len(universe), _RANK_BATCH_SIZE):
        codes = universe[offset:offset + _RANK_BATCH_SIZE]
        data = source.get_unadjusted_bars(list(codes), "1d", 5)
        if not data:
            raise IntradayMlUnavailable("训练股票池的 QMT 成交额查询未完成")
        amounts.update({
            code: float(amount) for code, row in data.items()
            for stamp, amount in zip(row["dates"], row["amount"], strict=True)
            if stamp == day_key and amount is not None and math.isfinite(amount) and amount > 0
        })
    if not amounts:
        raise IntradayMlUnavailable("上一交易日训练股票池成交额尚未就绪")
    return amounts


def _amount_rank(reference: dict[str, float], code: str, prior_amount: float) -> float:
    """池内沿用原排名，池外用自身真实成交额加入参照截面计算同口径分位。"""
    if code not in reference:
        if not math.isfinite(prior_amount) or prior_amount <= 0:
            raise IntradayMlUnavailable("该股票上一交易日成交额不可用")
        reference = {**reference, code: prior_amount}
    return float(pd.Series(reference).rank(pct=True).at[code])


def _predict(bundle: _ModelBundle, stock: pd.DataFrame, index: pd.DataFrame, daily: pd.DataFrame,
             trade_date: date, rank: float) -> tuple[pd.DataFrame, pd.DataFrame]:
    """返回逐分钟模型输出和按训练规则筛选的拐点候选。"""
    config = bundle.config
    live_config = {**config, "quality": {**config["quality"], "min_bars_per_day": 1}}
    labels = config["labels"]
    features = bundle.assemble_stock(
        stock, daily, live_config, threshold=labels["zigzag_threshold"], K=labels["tolerance_bars"],
        tol=labels["tolerance_price"], limit_pct=bundle.limit_pct(stock["code"].iat[-1]),
        index_feats=bundle.index_features(index, config),
    )
    if features.empty:
        raise IntradayMlUnavailable("分时样本尚不满足模型特征计算条件")
    current = features.loc[features["date"] == pd.Timestamp(trade_date)].copy()
    if current.empty or current["minute"].iat[-1] != stock["minute"].iat[-1]:
        raise IntradayMlUnavailable("最新分时样本未通过模型数据质量检查")
    current["d_amount_rank"] = rank
    inputs = current[bundle.features].astype("float32")
    with _MODEL_LOCK:
        current["buy_prob"] = bundle.buy.predict(inputs, num_threads=1, validate_features=True)
        current["sell_prob"] = bundle.sell.predict(inputs, num_threads=1, validate_features=True)
    signal = config["signal"]
    candidates = bundle.generate_signals(
        current, bundle.buy_threshold, bundle.sell_threshold, nms_bars=signal["nms_bars"], top_k=signal["top_k"],
    )
    return current, candidates


def get_intraday_ml_markers(code: str, trade_date: date, until: str) -> MlSignals:
    """返回当日拐点候选与逐分钟模型概率，两者共用同一轮推理。"""
    if not _STOCK.fullmatch(code):
        raise IntradayMlUnsupported("当前模型适用于沪深 A 股")
    now = datetime.now(BEIJING)
    if trade_date > now.date():
        raise IntradayMlUnsupported("分时日期超过当前交易日")
    try:
        sessions = get_calendar().verified_days().through(trade_date)
    except ValueError as exc:
        raise IntradayMlUnavailable(str(exc)) from exc
    if len(sessions) < 2:
        raise IntradayMlUnavailable("交易日历尚未覆盖上一交易日")
    prior = sessions[-2]
    project = (_ROOT / section("intraday_ml").get("project_dir", "../分时ML训练")).resolve()
    with _MODEL_LOCK:
        bundle = _load_models(project)
    in_training_pool = code in bundle.universe
    source = DataSourceManager().get_active()
    if not isinstance(source, QmtSharedSource):
        raise IntradayMlUnavailable("分时 ML 拐点需要 QMT 共享行情")

    cutoff = _completed_cutoff(trade_date, until, now)
    minutes = source.get_unadjusted_bars([code, _INDEX], "1m", 490)
    daily = source.get_unadjusted_bars([code], "1d", 32)
    if code not in minutes or _INDEX not in minutes or code not in daily:
        raise IntradayMlUnavailable("QMT 个股、指数分钟线或日线尚未就绪")
    stock = _bar_frame(code[:6], minutes[code], minute=True)
    today = _minute_session(stock, trade_date, cutoff)
    previous = _minute_session(stock, prior, 900)
    index = _minute_session(_bar_frame(_INDEX, minutes[_INDEX], minute=True), trade_date, cutoff)
    if today.empty or not set(today["minute"]).issubset(index["minute"]):
        raise IntradayMlUnavailable("等待同交易日的个股和上证指数分钟线对齐")
    if len(previous) < bundle.config["quality"]["min_bars_per_day"]:
        raise IntradayMlUnavailable("上一交易日个股分钟线不足")
    history = _bar_frame(code[:6], daily[code], minute=False)
    context = history.loc[history["date"] < pd.Timestamp(trade_date)]
    if len(context) < 21 or context["date"].iat[-1] != pd.Timestamp(prior):
        raise IntradayMlUnavailable("模型所需的未复权日线尚未更新到上一交易日")
    # 当日行只提供开盘及截至当前的实况；其余日线特征从上一交易日及更早计算。
    current_day = {"date": pd.Timestamp(trade_date), "code": code[:6], "open": today["open"].iat[0],
                   "close": today["close"].iat[-1], "high": today["high"].max(), "low": today["low"].min(),
                   "volume": today["volume"].sum(), "amount": today["amount"].sum()}
    with _RANK_LOCK:
        reference = _reference_amounts(source, bundle.universe, prior)
    rank = _amount_rank(reference, code, float(context["amount"].iat[-1]))
    scores, signals = _predict(bundle, pd.concat([previous, today], ignore_index=True), index,
                               pd.concat([context, pd.DataFrame([current_day])], ignore_index=True), trade_date, rank)
    markers: list[MlMarker] = [
        {"time": row.time, "signal": row.signal, "score": round(float(row.buy_prob if row.signal == "buy" else row.sell_prob), 6)}
        for row in signals.itertuples(index=False)
    ]
    points: list[MlProbabilityPoint] = [
        {"time": time, "buy_prob": round(float(buy_prob), 6), "sell_prob": round(float(sell_prob), 6)}
        for time, buy_prob, sell_prob in scores[["hhmm", "buy_prob", "sell_prob"]].itertuples(index=False, name=None)
    ]
    return {"code": code, "trade_date": trade_date.isoformat(), "through": points[-1]["time"],
            "in_training_pool": in_training_pool, "markers": markers,
            "probability": {"buy_threshold": bundle.buy_threshold, "sell_threshold": bundle.sell_threshold, "points": points}}
