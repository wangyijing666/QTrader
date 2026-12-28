"""源端日K数据就绪探测（只读抽样，不写库、不触发下载）

## 用途

日K采集曾把 QMT **占位数据**（四价相等、量额全 0）当真实行情入库（2026-08/09 共 18 个交易日
约 85% 的行），根因：`market_data_ex` 只读终端**本地缓存**，对缺失日期不回源、直接返回占位行。

修数据前必须先确认**源端（QMT 终端本地缓存）已经补齐**——否则回补只会把占位行再写一遍。
本脚本对指定日期区间抽样 N 只股票，直接问桥接要数据，报告每个交易日的"真实/占位"比例与结论。

## 用法

    .venv\\Scripts\\python.exe demo\\check_kline_source.py                    # 默认区间 08-12 ~ 最新
    .venv\\Scripts\\python.exe demo\\check_kline_source.py --start 2026-08-01 --sample 300
    .venv\\Scripts\\python.exe demo\\check_kline_source.py --min-real 0.95    # 就绪阈值

退出码：0 = 源端就绪（可以回补）；1 = 仍有大量占位（先让终端补数据）
"""
from __future__ import annotations

import argparse
import random
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from client.services.db_pool import execute_query as q          # noqa: E402
from client.services.kline_quality import placeholder_flags      # noqa: E402
from client.services.qmt_http_source import QmtHttpSource        # noqa: E402


def trading_days(start: date, end: date) -> list[str]:
    """库内已存在的交易日（作为日历，避免自己算节假日）"""
    rows = q("SELECT DISTINCT trade_date AS d FROM trade_stock_daily "
             "WHERE trade_date BETWEEN %s AND %s ORDER BY trade_date", (start, end))
    return [str(r["d"]) for r in rows]


def sample_codes(n: int, seed: int = 20260924) -> list[str]:
    """等距抽样全市场代码（避免只命中某个板块/前缀）"""
    rows = q("SELECT DISTINCT stock_code AS c FROM trade_stock_daily "
             "WHERE trade_date = (SELECT MAX(trade_date) FROM trade_stock_daily) "
             "ORDER BY stock_code")
    codes = [r["c"] for r in rows]
    if not codes:
        return []
    step = max(1, len(codes) // max(1, n))
    picked = codes[::step][:n]
    random.Random(seed).shuffle(picked)
    return picked


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-08-12", help="起始交易日 YYYY-MM-DD")
    ap.add_argument("--sample", type=int, default=200, help="抽样股票数")
    ap.add_argument("--min-real", type=float, default=0.95, help="判定就绪的真实数据占比下限")
    args = ap.parse_args()

    start = datetime.strptime(args.start, "%Y-%m-%d").date()
    days = trading_days(start, date.today())
    if not days:
        print(f"库内没有 {start} 之后的交易日，无法探测")
        return 1
    codes = sample_codes(args.sample)
    print(f"探测区间 {days[0]} ~ {days[-1]}（{len(days)} 个交易日），抽样 {len(codes)} 只股票")
    print("说明：直接读 QMT 桥接，不触发 download_history；占位=量额全 0 且四价相等\n")

    src = QmtHttpSource()
    # count 取足够覆盖整个区间（日K 约 21 根/月）+ 余量
    count = min(800, max(60, len(days) * 2 + 30))
    kmap = src.get_batch_kline(codes, "1d", count, "front")   # 不传 repair_placeholder

    stat: dict[str, list[int]] = {d: [0, 0] for d in days}    # 日 -> [真实, 占位]
    for code in codes:
        k = kmap.get(code)
        if not k:
            continue
        flags = placeholder_flags(k)
        for i, d in enumerate(k.get("dates") or []):
            key = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
            if key in stat and i < len(flags):
                stat[key][1 if flags[i] else 0] += 1

    print(f"{'交易日':<12}{'抽样命中':>9}{'真实':>7}{'占位':>7}{'真实占比':>10}")
    bad_days = []
    for d in days:
        real, ph = stat[d]
        total = real + ph
        ratio = (real / total) if total else 0.0
        flag = "" if ratio >= args.min_real else "  <== 未就绪"
        if total and ratio < args.min_real:
            bad_days.append(d)
        print(f"{d:<12}{total:>9}{real:>7}{ph:>7}{ratio*100:>9.1f}%{flag}")

    total_real = sum(v[0] for v in stat.values())
    total_all = sum(sum(v) for v in stat.values())
    overall = (total_real / total_all) if total_all else 0.0
    print(f"\n总体真实占比 {overall*100:.1f}%（阈值 {args.min_real*100:.0f}%）")
    if bad_days:
        print(f"结论：源端仍未就绪，{len(bad_days)} 个交易日需先在 QMT 终端补数据：{', '.join(bad_days)}")
        return 1
    print("结论：源端已就绪 → 可以回补（POST /api/local/market/kline/collect-all?backfill_start="
          f"{days[0]}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
