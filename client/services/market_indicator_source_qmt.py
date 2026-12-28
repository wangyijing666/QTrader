"""读取关闭填充的 QMT 原价行情，逐根核对成交记录与数量口径。"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from client.services.market_indicator_source_grid import COLUMNS
from client.services.market_read_budget import MarketReadError
from client.services.qmt_shared_client import QmtSharedClient


def read_qmt_bars(kind: str, code: str, period: str, count: int) -> tuple[pd.DataFrame, dict[str, Any]]:
    """只读原始批量接口，剔除零量零额的占位行情并保留真实时标。"""
    client = QmtSharedClient()
    if not client.enabled:
        raise MarketReadError("qmt_disabled", attempted=False)
    native = "1h" if period == "60m" else period
    count = min(max(count, 1), 5000)
    try:
        result = client.bars_many([code], native, count, "none", timeout=3.0, strict=True)
    except (OSError, RuntimeError) as exc:
        raise MarketReadError("QMT 严格原价行情通道暂不可用") from exc
    payload = result.get(code) or {}
    labels, fields = payload.get("index"), payload.get("fields")
    if not labels or not isinstance(fields, dict) or any(
            not isinstance(fields.get(col), list) or len(fields[col]) != len(labels) for col in COLUMNS):
        raise MarketReadError("QMT 严格原价行情缺少时标或量价字段")
    daily = period == "1d"
    index = pd.DatetimeIndex(pd.to_datetime(labels, format="%Y%m%d" if daily else "%Y%m%d%H%M%S"))
    if daily:
        index += pd.Timedelta(hours=15)
    frame = pd.DataFrame({col: fields[col] for col in COLUMNS}, index=index, dtype=float)
    frame.loc[frame.volume.eq(0) & frame.amount.eq(0), :] = np.nan
    proof = {"source": "QMT", "upstream": "迅投行情", "ref": f"bars_many/strict/{code}/{native}",
             "rows_received": len(frame), "source_limit": count, "qmt_requests": 1,
             "http_requests": 0, "basis": "raw", "volume_unit": "股" if kind == "stock" else None}
    if kind == "stock":
        shares = frame.volume * 100
        mean_price = frame.amount.div(shares.where(shares > 0))
        frame["volume"] = shares.where(mean_price.between(frame.low - 0.02, frame.high + 0.02))
        proof["field_notes"] = {"volume": "QMT 原始手数按每手 100 股换算，以同根成交额和价格区间核对"}
    else:
        frame["volume"] = np.nan
        proof["field_notes"] = {"volume": "QMT 宽基指数成交量统计范围待核实"}
    return frame, proof
