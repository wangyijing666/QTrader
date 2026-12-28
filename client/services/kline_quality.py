"""日K数据质量护栏 —— 占位行识别与日级闸门

## 背景（2026-09-24 实测发现）

QMT 的 `get_market_data_ex` 对**本地无缓存的历史**会返回"占位数据"：价格四价相等、
量额全 0（QMT 共享服务侧注释与共享源的分钟 K 线实现均已写明）。
日K批量快路径 `get_batch_kline` 起初没有 `download_history` 预下载，也不做校验，
于是占位行被当作真实行情写进 `trade_stock_daily`：

| 交易日 | volume=0 行 | 占比 |
|--------|-------------|------|
| 2026-09-21 | 5,887 / 6,869 | 85.7% |
| 2026-09-23 | 5,885 / 6,889 | 85.4% |
| 2026-09-17/18/22 | 13 / 6,867 | 0.2%（真实停牌） |

后果：盘后复盘涨跌幅全 `+0.00%`、数据完整性看板覆盖率假绿（`6889/6889`）、
指标/回测/形态扫描在那两天全部不可信。

## 判据

- **单行**：`volume<=0` 且四价相等 → 占位行。注意**真实停牌股也是这个形态**，
  所以单行判据不能直接用来丢弃。
- **日级闸门**：某交易日待写入行里占位率超阈值（默认 20%，且有 10 行最小样本量，
  避免小批次噪声）→ 判定"源端未就绪"，**整日拒绝入库**。
  正常交易日只有 ~0.2% 停牌股，远低于阈值；异常日 85% 会被拦下。
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable, Optional, Sequence

#: 日级闸门：占位行占比超过该值 → 该交易日整日拒绝入库
PLACEHOLDER_DAY_MAX_RATIO = 0.2
#: 日级闸门最小样本量：不足该行数时不判定（避免小批次/小样本误杀）
PLACEHOLDER_MIN_SAMPLE = 10

# 与目标日采集判据一致：收盘价有效，且非零量等价占位。
REAL_BAR_SQL = (
    "close_price > 0 AND NOT (COALESCE(volume, 0) <= 0 "
    "AND open_price = high_price AND high_price = low_price AND low_price = close_price)"
)


def is_real_bar(row: Sequence[Any]) -> bool:
    """目标日仅接受有效收盘价且不呈占位形态的行情。"""
    return row[4] > 0 and not row_is_placeholder(row)


def is_placeholder_bar(open_: Any, high: Any, low: Any, close: Any,
                       volume: Any) -> bool:
    """单行是否占位形态：成交量 0 且四价相等（真实停牌股亦满足此形态）

    **不要加 `close > 0`**：QMT 的占位行有两种形态——"四价全 0"与"四价全等于
    昨收"。此前要求 `c > 0` 把前者排除在外，实测某日 19/20 行全 0 占位仍全部
    放行入库（与 2026-09 的占位数据事故同类）。四价相等 + 量 0 已足够判定。
    """
    try:
        o, h, l, c = float(open_), float(high), float(low), float(close)
        v = float(volume or 0)
    except (TypeError, ValueError):
        return False
    return v <= 0 and o == h and h == l and l == c


def placeholder_flags(kline: Optional[dict[str, Any]]) -> list[bool]:
    """按 K 线列式结构的索引返回占位标记（供源端定向补下载使用）"""
    if not kline:
        return []
    opens = kline.get("open") or []
    highs = kline.get("high") or []
    lows = kline.get("low") or []
    closes = kline.get("close") or []
    vols = kline.get("volume") or []
    n = len(kline.get("dates") or [])
    flags: list[bool] = []
    for i in range(n):
        flags.append(is_placeholder_bar(
            opens[i] if i < len(opens) else None,
            highs[i] if i < len(highs) else None,
            lows[i] if i < len(lows) else None,
            closes[i] if i < len(closes) else None,
            vols[i] if i < len(vols) else None,
        ))
    return flags


def row_is_placeholder(row: Sequence[Any]) -> bool:
    """原始行 (trade_date, open, high, low, close, volume, amount) 是否占位"""
    if not row or len(row) < 6:
        return False
    return is_placeholder_bar(row[1], row[2], row[3], row[4], row[5])


def split_refused_days(
    rows: Iterable[Sequence[Any]],
    max_ratio: float = PLACEHOLDER_DAY_MAX_RATIO,
    min_sample: int = PLACEHOLDER_MIN_SAMPLE,
) -> tuple[list[Sequence[Any]], dict[str, int], int]:
    """按交易日分组应用日级闸门

    判定与处置（2026-09-24 细化）：
    - 正常交易日（占位率 ≤ 阈值）：全部保留——少量占位是**真实停牌股**，写它才是对的
    - 异常交易日（占位率 > 阈值 且 样本 ≥ min_sample）：判定"源端当日未就绪"，
      **丢弃该日占位行、保留真实行**（写假值最差；整日都不写会丢掉本来正确的数据），
      丢弃行数计入 refused，配合 `placeholder_days` 上报与 `[WARN]` 告警。
      如此多次采集可**单调推进**：每轮把新补齐的行写进去，剩下继续拒写，绝不写假数据。

    Args:
        rows: 原始行序列，row[0] 为 trade_date（date 或 'YYYY-MM-DD'）
        max_ratio: 占位率阈值
        min_sample: 最小样本行数（不足则不判定，全部保留）

    Returns:
        (保留的行, {交易日: 被丢弃的占位行数}, 被丢弃总行数)
    """
    grouped: dict[str, list[Sequence[Any]]] = defaultdict(list)
    for r in rows:
        day = str(r[0])[:10]
        grouped[day].append(r)

    kept: list[Sequence[Any]] = []
    refused: dict[str, int] = {}
    refused_total = 0
    for day, items in grouped.items():
        ph = sum(1 for r in items if row_is_placeholder(r))
        ratio = ph / len(items) if items else 0.0
        if len(items) >= min_sample and ratio > max_ratio:
            refused[day] = ph
            refused_total += ph
            kept.extend(r for r in items if not row_is_placeholder(r))
        else:
            kept.extend(items)
    kept.sort(key=lambda r: str(r[0])[:10])   # 按日稳定排序（同日内保持原顺序）
    return kept, refused, refused_total
