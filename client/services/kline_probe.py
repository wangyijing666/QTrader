"""日K源端就绪探测与自动补下载(kline_probe)

## 背景

QMT 的 `market_data_ex` 只读终端本地缓存、不回源:缺缓存的日期返回占位数据
(量额全 0 且四价相等)。全市场日K采集(15:30)曾因此把占位行当真实行情入库
(2026-09-24 事故,spec 18 §2.1.1),修复后依赖 `download_history` 补下载——
但下载能力此前只有"逐只回退"一条慢路径(伪并发,服务端串行,300 只约 10~50 分钟)。

用户已在 QMT 终端启用「收盘清盘」自动补数据(日线 + 除权,全市场约 1 分钟)。
本模块作为**第 2 层保障**:每日 15:20(采集前 10 分钟)抽样探测源端是否就绪;
未就绪(终端没开够/清盘失败/漏补)时,程序化对全市场按缺口窗口补下载兜底,
复测通过即止——用户无需再手动去 QMT 终端补数据。

三层防线(自上而下,上层失败下层兜底):
  1. QMT 收盘清盘(终端自动,主通道)
  2. 本模块 15:20 探测 + 程序化补下载(未就绪才动手)
  3. 15:30 采集内 repair_placeholder 定向补下载 + kline_quality 日级闸门(拒写坏日)

用法:
    from client.services.kline_probe import run_probe
    run_probe()                    # 探测 + 按需补下载 + 复测
    run_probe(repair=False)        # 只探测不动手(诊断用)
"""
from __future__ import annotations

import logging
import random
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional

from client.services.kline_quality import REAL_BAR_SQL, placeholder_flags
from client.services.qmt_utils import DIVIDEND_TYPE

logger = logging.getLogger(__name__)

#: 判定单日就绪的真实数据占比下限(正常日仅 ~0.2% 停牌占位,95% 留足余量)
MIN_REAL_RATIO = 0.95
#: 补下载窗口起点相对最早坏日再往前推的自然日数(给非交易日留余量)
WINDOW_PAD_DAYS = 5
#: 抽样股票数(与 demo/check_kline_source.py 一致,约 10~30 秒)
SAMPLE_SIZE = 200
SAMPLE_SEED = 20260924


def pick_sample_codes(sample: int = SAMPLE_SIZE,
                      seed: int = SAMPLE_SEED) -> list[str]:
    """从库内最新交易日的股票清单中稳定抽样（仅用于历史缓存探测）

    Returns:
        抽样后的代码列表；库内无股票返回空列表
    """
    from client.services.db_pool import execute_query

    rows = execute_query(
        "SELECT DISTINCT stock_code AS c FROM trade_stock_daily "
        "WHERE trade_date = (SELECT MAX(trade_date) FROM trade_stock_daily) "
        "ORDER BY stock_code")
    codes = [r["c"] for r in rows]
    if not codes:
        return []
    return sample_codes(codes, sample, seed)


def sample_codes(codes: list[str], count: int = SAMPLE_SIZE,
                 seed: int = SAMPLE_SEED) -> list[str]:
    """在完整标的清单上稳定抽样，避免局部入库改变样本。"""
    unique = sorted(set(codes))
    return random.Random(seed).sample(unique, min(len(unique), max(0, count)))


def probe_recent(days: int = 5, codes: Optional[list[str]] = None,
                 sample: int = SAMPLE_SIZE) -> dict[str, Any]:
    """探测最近 N 个交易日源端(QMT 本地缓存)是否就绪

    只读抽样:直接调 `get_batch_kline_strict`，不触发下载，
    按占位判据统计每日真实/占位比例。某日**整体无数据**(抽样全拿不到)也判坏——
    探测遵循"宁可误报多补一次幂等下载,不可漏报让占位入库"。

    Args:
        days: 探测最近多少个交易日(交易日取自库内日K日历)
        codes: 指定抽样代码(测试/复测复用同一批);None 时自动抽样
        sample: 自动抽样时的股票数

    Returns:
        {"ready": bool, "real_ratio": float, "bad_days": [YYYY-MM-DD],
         "per_day": {day: {"real": n, "ph": n}}, "sampled": int,
         "days": [探测的交易日]}

    Raises:
        ValueError: 库内无任何交易日(无法确定探测区间)
    """
    from client.services.data_source import DataSourceManager
    from client.services.db_pool import execute_query

    rows = execute_query(
        "SELECT DISTINCT trade_date AS d FROM trade_stock_daily "
        "ORDER BY trade_date DESC LIMIT %s", (int(days),))
    day_list = sorted(str(r["d"])[:10] for r in rows)
    if not day_list:
        raise ValueError("库内无交易日记录,无法确定探测区间")

    if codes is None:
        codes = pick_sample_codes(sample)
    if not codes:
        raise ValueError("库内无股票可抽样")

    count = min(800, len(day_list) * 2 + 30)
    kmap = DataSourceManager().get_active().get_batch_kline_strict(
        codes, count, DIVIDEND_TYPE)

    stat: dict[str, dict[str, int]] = {d: {"real": 0, "ph": 0} for d in day_list}
    for code in codes:
        k = kmap.get(code)
        if not k:
            continue
        flags = placeholder_flags(k)
        for i, d in enumerate(k.get("dates") or []):
            key = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
            if key in stat and i < len(flags):
                stat[key]["ph" if flags[i] else "real"] += 1

    bad_days: list[str] = []
    total_real = 0
    total_all = 0
    for d in day_list:
        real, ph = stat[d]["real"], stat[d]["ph"]
        total = real + ph
        total_real += real
        total_all += total
        if total == 0 or real / total < MIN_REAL_RATIO:
            bad_days.append(d)

    return {
        "ready": not bad_days,
        "real_ratio": round(total_real / total_all, 4) if total_all else 0.0,
        "bad_days": bad_days,
        "per_day": stat,
        "sampled": len(codes),
        "days": day_list,
    }


def download_window(bad_days: list[str]) -> tuple[str, str]:
    """按最早坏日计算补下载窗口 [start, end](YYYYMMDD)

    起点 = 最早坏日往前推 WINDOW_PAD_DAYS 自然日(给节假日/半日缺口留余量,
    幂等重复下载代价低);终点 = 今天。
    """
    if not bad_days:
        raise ValueError("bad_days 为空,无需计算下载窗口")
    earliest = min(datetime.strptime(d[:10], "%Y-%m-%d").date() for d in bad_days)
    start = (earliest - timedelta(days=WINDOW_PAD_DAYS)).strftime("%Y%m%d")
    end = date.today().strftime("%Y%m%d")
    return start, end


def run_probe(repair: bool = True,
              progress_cb: Optional[Callable[[str], None]] = None) -> dict[str, Any]:
    """就绪探测全流程:探测 → 未就绪则全市场按缺口补下载 → 复测

    Args:
        repair: 未就绪时是否触发程序化补下载(False = 只探测,诊断用)
        progress_cb: 进度回调(msg),定时任务页日志

    Returns:
        探测结果(见 probe_recent);补下载时附加:
        {"downloaded": 成功只数, "window": [start, end],
         "recheck": 复测结果, "ready": 以复测为准}
        库内无股票(首次部署)时返回 {"skipped": True}
    """
    start_ts = time.time()

    def _emit(msg: str) -> None:
        logger.info("日K探测: %s", msg)
        if progress_cb:
            progress_cb(msg)

    codes = pick_sample_codes()
    if not codes:
        _emit("库内无股票(首次部署?),跳过探测")
        return {"skipped": True}

    first = probe_recent(days=5, codes=codes)
    _emit(f"历史缓存探测 {first['sampled']} 只，检查日期 {', '.join(first['days'])}:"
          f"总体真实占比 {first['real_ratio']*100:.1f}%"
          + (f",未就绪坏日 {first['bad_days']}" if first["bad_days"] else ",已就绪"))

    if first["ready"] or not repair:
        return {**first, "elapsed_ms": int((time.time() - start_ts) * 1000)}

    from client.services.data_source import DataSourceManager

    src = DataSourceManager().get_active()
    download = getattr(src, "download_history_batch", None)
    if not callable(download):
        _emit("当前数据源不支持程序化补下载；请在 QMT 终端补充数据，"
              "或使用通达信本地文件导入补齐日K")
        return {**first, "repair_supported": False,
                "elapsed_ms": int((time.time() - start_ts) * 1000)}

    codes_all = src.get_all_stock_codes()
    if not codes_all:
        raise RuntimeError("get_all_stock_codes 返回空,无法补下载(检查当前数据源)")

    start, end = download_window(first["bad_days"])
    _emit(f"未就绪 → 全市场 {len(codes_all)} 只补下载 {start}~{end}")
    downloaded = download(codes_all, "1d", start, end)
    _emit(f"补下载完成:成功 {downloaded} 只")

    recheck = probe_recent(days=5, codes=codes)
    _emit(f"复测:真实占比 {recheck['real_ratio']*100:.1f}%"
          + (f",坏日 {recheck['bad_days']}" if recheck["bad_days"] else ",已就绪")
          + ("" if recheck["ready"] else " —— 剩余缺口由 15:30 采集日级闸门拒写兜底"))

    return {**first,
            "downloaded": downloaded,
            "window": [start, end],
            "recheck": recheck,
            "ready": recheck["ready"],
            "elapsed_ms": int((time.time() - start_ts) * 1000)}


# ── 当日就绪判定（spec 98 §4.3）────────────────────────────────────

#: 当日就绪抽样的股票数
TODAY_SAMPLE_SIZE = 200
#: 抽样中允许「当天无真实数据」的最大只数（200 × 5%，正常停牌约 0.2%）
TODAY_MAX_BAD = 10


def probe_today(now: Optional[datetime] = None,
                codes: Optional[list[str]] = None,
                sample: int = TODAY_SAMPLE_SIZE,
                fetch_fn: Optional[Callable[[list[str]], dict]] = None) -> dict:
    """判断**当日**日K是否就绪（只看最新一根，不看历史占位）

    「当天无 K 线」与「当天是占位行」都计入 bad：
    前者说明源端还没生成当日数据，后者说明有数据但内容不可用。

    Returns:
        {"ready": bool, "sampled": int, "today": "YYYYMMDD",
         "ph_count": int, "placeholder": int, "missing": int}
    """
    now = now or datetime.now()
    today = now.strftime("%Y%m%d")
    if codes is None:
        from client.services.data_source import DataSourceManager
        codes = sample_codes(DataSourceManager().get_active().get_kline_stock_codes(), sample)
    codes = list(codes or [])
    if not codes:
        return {"ready": False, "sampled": 0, "today": today,
                "ph_count": 0, "placeholder": 0, "missing": 0}

    if fetch_fn is None:
        from client.services.data_source import DataSourceManager

        def fetch_fn(cs: list[str]) -> dict:
            count = 1 + max(0, (date.today() - now.date()).days)
            return DataSourceManager().get_active().get_batch_kline_strict(
                cs, count, DIVIDEND_TYPE)

    fetch_status = "ok"
    try:
        kmap = fetch_fn(codes)
    except TimeoutError:
        kmap, fetch_status = {}, "timeout"
    except ConnectionError:
        kmap, fetch_status = {}, "upstream_error"
    if not kmap and fetch_status == "ok":
        fetch_status = "empty_response"
    placeholder = 0
    missing = 0
    missing_code = 0
    for code in codes:
        k = kmap.get(code)
        if not k:
            missing += 1
            missing_code += 1
            continue
        dates = [str(d)[:8] for d in (k.get("dates") or [])]
        if today not in dates:
            missing += 1
            continue
        idx = len(dates) - 1 - dates[::-1].index(today)  # 同日重复时取最后一根
        flags = placeholder_flags(k)
        closes = k.get("close") or []
        if idx >= len(closes) or not closes[idx] or float(closes[idx]) <= 0 or flags[idx]:
            placeholder += 1

    bad = placeholder + missing
    max_bad = len(codes) * TODAY_MAX_BAD // TODAY_SAMPLE_SIZE
    return {"ready": fetch_status == "ok" and bad < len(codes) and bad <= max_bad,
            "sampled": len(codes),
            "today": today, "ph_count": bad, "placeholder": placeholder,
            "missing": missing, "missing_code": missing_code, "fetch_status": fetch_status,
            "max_bad": max_bad}


#: 采集完成自检：当日写入数 / 前一交易日覆盖数 的完整阈值
COVERAGE_MIN_RATIO = 0.95


def stock_latest_dates(now: Optional[datetime] = None,
                       query_fn: Optional[Callable[..., list[dict]]] = None,
                       ) -> dict[str, date]:
    """每只股票在库中的最新交易日（= 逐股「采到哪儿了」的真相）

    与 `today_coverage` 的区别：后者看全市场整体覆盖率，会把个股缺口平均掉
    （6928/6936 = 99.88% 判完整，但 8 只股票其实停在前一交易日，后续每轮采集
    都被"已完整"跳过，永远补不回来）。本函数给出个股粒度的事实。

    Returns:
        {stock_code: 最新交易日}；max_date 为空的行跳过
    """
    if query_fn is None:
        from client.services.db_pool import execute_query
        query_fn = execute_query

    rows = query_fn(
        "SELECT stock_code, MAX(trade_date) AS max_date "
        "FROM trade_stock_daily GROUP BY stock_code")
    out: dict[str, date] = {}
    for r in rows or []:
        code = (r or {}).get("stock_code")
        raw = (r or {}).get("max_date")
        if not code or raw is None:
            continue
        if isinstance(raw, datetime):
            out[code] = raw.date()
        elif isinstance(raw, date):
            out[code] = raw
        else:
            try:
                out[code] = datetime.strptime(str(raw)[:10], "%Y-%m-%d").date()
            except ValueError:
                continue
    return out


def missing_target_stocks(target: date, *, codes: list[str], with_total: bool = False
                          ) -> list[str] | tuple[list[str], int]:
    """对源端标的清单逐只核对目标日有效行。"""
    from client.services.db_pool import execute_query

    known = set(codes)
    real = execute_query(
        "SELECT stock_code FROM trade_stock_daily WHERE trade_date=%s AND " + REAL_BAR_SQL,
        (target,))
    missing = sorted(known - {r["stock_code"] for r in real})
    return (missing, len(known)) if with_total else missing



def today_coverage(now: Optional[datetime] = None,
                   query_fn: Optional[Callable[..., list[dict]]] = None) -> dict:
    """当日日K覆盖率自检（spec 98 §4.9）

    只看「当日实际写入的股票数」，不看 `MAX(trade_date)` —— 这是补上
    「日期最大但覆盖不全」盲区的关键。无当日数据或前一交易日无数据时
    ratio=None、complete=True（没有基准可比，不误报）。

    Returns:
        {"today", "today_stocks", "prev_date", "prev_stocks",
         "ratio": float|None, "complete": bool}
    """
    now = now or datetime.now()
    today = now.date()
    if query_fn is None:
        from client.services.db_pool import execute_query

        query_fn = execute_query

    rows = query_fn(
        "SELECT COUNT(DISTINCT stock_code) AS n FROM trade_stock_daily "
        "WHERE trade_date=%s AND " + REAL_BAR_SQL, (today,))
    today_stocks = int((rows[0] or {}).get("n") or 0) if rows else 0

    rows = query_fn(
        "SELECT MAX(trade_date) AS d FROM trade_stock_daily "
        "WHERE trade_date < %s", (today,))
    prev_date = (rows[0] or {}).get("d") if rows else None

    # 基准取「最近 5 个交易日覆盖峰值」而非最近一日：若最近一日本身残缺
    # （如 10-19 只剩 2311 只），用它会把自己唯一的覆盖量判成 100% 完整。
    rows = query_fn(
        "SELECT COUNT(DISTINCT stock_code) AS n FROM trade_stock_daily "
        "WHERE trade_date IN ("
        "  SELECT trade_date FROM ("
        "    SELECT DISTINCT trade_date FROM trade_stock_daily "
        "    WHERE trade_date < %s ORDER BY trade_date DESC LIMIT 5"
        "  ) t"
        ") AND " + REAL_BAR_SQL + " GROUP BY trade_date", (today,))
    recent = [int((r or {}).get("n") or 0) for r in rows or []]
    prev_stocks = max(recent) if recent else 0

    ratio = (today_stocks / prev_stocks) if prev_stocks else None
    return {
        "today": today.isoformat(),
        "today_stocks": today_stocks,
        "prev_date": str(prev_date)[:10] if prev_date else None,
        "prev_stocks": prev_stocks,
        "ratio": round(ratio, 4) if ratio is not None else None,
        "complete": ratio is None or ratio >= COVERAGE_MIN_RATIO,
    }
