"""研报数据采集器（东方财富、同花顺 → MySQL）。

数据源：
  1. 东方财富个股研报：机构评级、发布日期、当年与次年 EPS。
  2. 同花顺盈利预测页：按年度读取净利润均值，单位为亿元。

加载方式（双通道）：
  - 每个交易日 08:00：先扫最近 7 个自然日的发布清单，再采集对应标的。
  - 按需触发：POST /report/collect（单只异步）+ /report/collect-all（全市场手动触发）

去重核心：只保存"观点变化"——同一机构对同一股票的评级变化才写入
（deduplicate_recommend 采集内去重 + save_recommend_records 库内增量去重两级）。
近 7 天内发布新研报的股票均会重新核对，历史入库记录不作为跳过依据。

用法:
    from client.services.report_collector import ReportDataCollector
    ReportDataCollector().collect_for_stock('600519.SH')
    ReportDataCollector().collect_all()
    # 定时由 task_scheduler 每日 08:00 触发（spec 20 APScheduler cron）
"""
from __future__ import annotations

import logging
import math
import threading
import time
from datetime import date, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import StringIO
from typing import Any, Callable, Optional

import pandas as pd
import requests
from bs4 import BeautifulSoup

from client.services import report_storage
from client.services.collection_progress import CollectionProgressCallback, publish_collection_progress

logger = logging.getLogger("report_collector")

NUM_WORKERS = 3                # 研报采集线程数
REQ_INTERVAL = 0.5             # 每只股票处理后的限速间隔（秒），防反爬
LOOKBACK_DAYS = 7              # 每轮核对的自然日数，包含今天
KEEP_YEARS = 3                 # 只收录近 3 年以内的研报（超出清理）
COLLECT_TIMES = [(8, 0)]       # 每日定时采集时间点（盘前 8:00 更新当日研报）
_EASTMONEY_REPORT_URL = "https://reportapi.eastmoney.com/report/list"
_MARKET_SUFFIX = {"SHANGHAI": "SH", "SHENZHEN": "SZ", "BEIJING": "BJ"}
_REQUEST_TIMEOUT = 10


def _eastmoney_reports(start: date, end: date, code: str = "") -> tuple[int, list[dict[str, Any]]]:
    """读取指定区间的个股研报并核对分页、日期、标的与唯一编号。"""
    rows: list[dict[str, Any]] = []
    page = 1
    expected = None
    while True:
        response = requests.get(
            _EASTMONEY_REPORT_URL,
            params={"qType": 0, "code": code, "pageSize": 100, "pageNo": page,
                    "p": page, "pageNum": page, "pageNumber": page,
                    "beginTime": start.isoformat(), "endTime": end.isoformat()},
            timeout=_REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
        facts = (payload["currentYear"], payload["hits"], payload["TotalPage"])
        batch = payload["data"]
        if expected is None:
            expected = facts
        if (facts != expected or payload["pageNo"] != page or not isinstance(batch, list)
                or (not batch and facts[1]) or (facts[1] and not 1 <= facts[2] <= 100)):
            raise ValueError("东方财富研报清单的分页在读取中发生变化")
        rows.extend(batch)
        if page >= facts[2]:
            break
        page += 1
    if len(rows) != facts[1] or len({row["infoCode"] for row in rows if row["infoCode"]}) != len(rows):
        raise ValueError("东方财富研报条数或唯一编号与发布清单不一致")
    if any(not start <= date.fromisoformat(row["publishDate"][:10]) <= end
           or (code and row["stockCode"] != code) for row in rows):
        raise ValueError("东方财富研报不在请求的日期或股票范围内")
    return facts[0], rows


def _cutoff_date() -> date:
    """研报保留截止日期：今天往前 KEEP_YEARS 年（只收录其后的研报）

    闰日回退：today=2028-02-29 时 `date(2025, 2, 29)` 抛 ValueError，而本函数在
    采集入口被调用 → 当天全市场研报任务整体失败。回退到当月最后一天。
    """
    import calendar

    today = date.today()
    year = today.year - KEEP_YEARS
    day = min(today.day, calendar.monthrange(year, today.month)[1])
    return date(year, today.month, day)


class ReportDataCollector:
    """研报数据采集器"""

    # ── 采集：东财研报列表 ──────────────────────────

    def fetch_research_report(self, stock_code: str) -> pd.DataFrame:
        """从东方财富获取研报列表（评级 + EPS 预测 + 日期）

        Args:
            stock_code: 股票代码（含后缀，如 "600519.SH"）

        Returns:
            DataFrame，包含股票、标题、评级、机构、行业、日期、PDF 链接和各年度 EPS；
            只保留近 KEEP_YEARS（3）年以内的研报（按日期过滤）；
            接口异常向上抛出；无数据返回空 DataFrame
        """
        year, rows = _eastmoney_reports(_cutoff_date(), date.today(), stock_code.split(".")[0])
        if not rows:
            return pd.DataFrame()
        if any(f"{row['stockCode']}.{_MARKET_SUFFIX[row['market']]}" != stock_code for row in rows):
            raise ValueError(f"东方财富研报市场与请求股票不符：{stock_code}")
        df = pd.DataFrame(rows)
        df["日期"] = pd.to_datetime(df["publishDate"]).dt.date
        df["报告PDF链接"] = "https://pdf.dfcfw.com/pdf/H3_" + df["infoCode"] + "_1.pdf"
        eps = {f"{year + i}-盈利预测-收益": f"predict{label}YearEps"
               for i, label in enumerate(("This", "Next", "NextTwo"))}
        for label, field in eps.items():
            df[label] = pd.to_numeric(df[field].replace({"": None, "-": None, "--": None}))
        df = df.rename(columns={"stockCode": "股票代码", "stockName": "股票简称",
                                "title": "报告名称", "emRatingName": "东财评级",
                                "orgSName": "机构", "industryName": "行业"})
        return df[["股票代码", "股票简称", "报告名称", "东财评级", "机构", "行业",
                   "日期", "报告PDF链接", *eps]]

    # ── 观点变化去重 ────────────────────────────────

    @staticmethod
    def deduplicate_recommend(df: pd.DataFrame) -> pd.DataFrame:
        """观点变化去重：同一机构仅保留评级变化的记录

        按日期从旧到新遍历，当评级与该机构上一条不同才保留，
        过滤机构反复发布但评级不变的研报；无评级（东财评级为空）的行剔除。

        Returns:
            去重后的 DataFrame（按日期升序）
        """
        if df is None or len(df) == 0:
            return pd.DataFrame()
        # 每机构每天只留清单中最新一篇有效评级，与库内唯一键一致。
        rated = df[df["东财评级"].map(lambda rating: pd.notna(rating) and bool(str(rating).strip()))]
        df_sorted = (rated.drop_duplicates(["机构", "日期"], keep="first")
                     .sort_values("日期", kind="stable").reset_index(drop=True))

        last_rating: dict = {}
        keep_indices: list = []
        for idx, row in df_sorted.iterrows():
            rating = str(row["东财评级"]).strip()
            if not rating or rating in ("nan", "None") or not str(row["机构"]).strip():
                continue
            broker = str(row["机构"])
            prev = last_rating.get(broker)
            if prev != rating:
                keep_indices.append(idx)
                last_rating[broker] = rating
        return df_sorted.loc[keep_indices]

    # ── 入库转换 ────────────────────────────────────

    @staticmethod
    def _report_url(pdf_url: Any) -> Optional[str]:
        """PDF 直链 → 东财研报网页地址

        东财研报接口返回的 PDF 链接形如
        https://pdf.dfcfw.com/pdf/H3_AP202607231827290069_1.pdf，
        反推 infoCode 拼研报详情页地址（网页可正常跳转，不被 PDF 插件拦截）：
        https://data.eastmoney.com/report/info/{infoCode}.html
        非东财 PDF 链接 / 无法提取 infoCode 返回 None。
        """
        if not pdf_url:
            return None
        s = str(pdf_url)
        marker = "/pdf/H3_"
        if marker not in s:
            return None
        tail = s.split(marker, 1)[1]          # AP202607231827290069_1.pdf
        info_code = tail.rsplit("_", 1)[0]     # AP202607231827290069
        if not info_code:
            return None
        return f"https://data.eastmoney.com/report/info/{info_code}.html"

    @staticmethod
    def _recommend_rows(df: pd.DataFrame) -> list[dict[str, Any]]:
        """去重后的研报 DataFrame → 入库行 [{broker, report_date, rating, target_price, title, url}]"""
        rows = []
        for _, row in df.iterrows():
            report_date = pd.to_datetime(row["日期"], errors="coerce")
            report_date = report_date.strftime("%Y-%m-%d") if pd.notna(report_date) else None
            rows.append({
                "broker": str(row["机构"])[:50],
                "report_date": report_date,
                "rating": str(row["东财评级"])[:20],
                "target_price": None,  # 东财研报源无独立目标价字段
                "title": str(row.get("报告名称", ""))[:500] or None,
                "url": ReportDataCollector._report_url(row.get("报告PDF链接", "")),
            })
        return rows

    @staticmethod
    def _consensus_values(df: pd.DataFrame) -> Optional[dict[str, float | int | None]]:
        """从研报列表提取 EPS 一致预期（当年/次年均值）

        东财研报每行带 2026/2027/2028-盈利预测-收益（单篇研报的 EPS 预测），
        取最早两个预测年度列的非空均值作为当年/次年 EPS 一致预期。

        Returns:
            {"eps_current", "eps_next", "forecast_year"}；
            无可解析的 EPS 预测时返回 None
        """
        if df is None or len(df) == 0:
            return None
        eps_cols = sorted(
            [c for c in df.columns if "盈利预测-收益" in c and "-市盈率" not in c],
            key=lambda c: int(str(c)[:4]),
        )
        if not eps_cols:
            return None
        eps_current = float(df[eps_cols[0]].dropna().mean()) if len(df[eps_cols[0]].dropna()) > 0 else None
        eps_next = float(df[eps_cols[1]].dropna().mean()) if len(eps_cols) > 1 and len(df[eps_cols[1]].dropna()) > 0 else None
        if eps_current is None and eps_next is None:
            return None
        return {
            "eps_current": eps_current,
            "eps_next": eps_next,
            "forecast_year": int(str(eps_cols[0])[:4]),
        }

    # ── 采集：同花顺净利润一致预期 ──────────────────

    def fetch_profit_forecast(self, stock_code: str, forecast_year: int) -> Optional[float]:
        """从同花顺读取指定年度的净利润预测均值（亿元）；请求或格式异常向上抛出。"""
        from akshare.utils.cons import headers

        code_num = stock_code.split(".")[0]
        response = requests.get(f"https://basic.10jqka.com.cn/new/{code_num}/worth.html",
                                headers=headers, timeout=_REQUEST_TIMEOUT)
        response.raise_for_status()
        response.encoding = "gbk"
        page = BeautifulSoup(response.text, "html.parser")
        title = page.title.get_text(strip=True) if page.title else ""
        if f"({code_num})" not in title or "盈利预测" not in title:
            raise ValueError(f"同花顺未返回请求标的的盈利预测页：{stock_code}")
        if "本年度暂无机构做出业绩预测" in response.text:
            return None
        table, = [item for item in page.select("table")
                  if "汇总--预测年报净利润" in item.get_text(strip=True)]
        if "单位：亿元" not in table.get_text(strip=True):
            raise ValueError(f"同花顺净利润预测单位不符：{stock_code}")
        df = pd.read_html(StringIO(str(table)))[0]
        values = df.loc[pd.to_numeric(df["年度"]) == forecast_year, "均值"]
        if values.empty or (values.size == 1 and pd.isna(values.iloc[0])):
            return None
        value = float(values.item())
        if not math.isfinite(value):
            raise ValueError(f"同花顺净利润预测不是有效数值：{stock_code}")
        return value

    # ── 单只采集 ────────────────────────────────────

    def collect_for_stock(self, stock_code: str) -> dict[str, int]:
        """采集单只股票的研报数据（东财评级 + EPS/净利润一致预期）入库

        Returns:
            {"recommend": int, "forecast": int} —— 评级新增条数 / 一致预期写入数
        """
        recommend_count = 0
        forecast_count = 0

        df = self.fetch_research_report(stock_code)
        if len(df) > 0:
            # 先清理过期基线，让第一次运行即可对照保留期内的评级。
            report_storage.delete_old_reports(stock_code, _cutoff_date())
            deduped_df = self.deduplicate_recommend(df)
            if len(deduped_df) > 0:
                recommend_count = report_storage.save_recommend_records(
                    stock_code, self._recommend_rows(deduped_df))
            values = self._consensus_values(df)
            if values:
                try:
                    profit = self.fetch_profit_forecast(stock_code, int(values["forecast_year"]))
                except (requests.RequestException, ValueError, KeyError) as exc:
                    raise RuntimeError(f"同花顺净利润预测读取失败：{exc}") from exc
                forecast_count = report_storage.save_consensus_record(
                    stock_code, values["eps_current"], values["eps_next"],
                    profit, values["forecast_year"])

        # 单股采集成功才记录时间；记录只作查询，不用来跳过近期新研报。
        report_storage.mark_collected(stock_code)

        time.sleep(REQ_INTERVAL)
        return {"recommend": recommend_count, "forecast": forecast_count}

    # ── 全市场采集 ──────────────────────────────────

    def collect_all(
        self, cancel_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[str], None]] = None, *,
        progress_update: CollectionProgressCallback | None = None,
    ) -> dict[str, int | bool | str]:
        """按近期研报发布清单采集；接口确认无发布可正常结束，异常不能视为无数据。

        Args:
            cancel_event: threading.Event，置位后取消未开始任务并退出
            progress_cb: 回调(msg)，每 100 只上报一次进度

        Returns:
            发布清单区间与篇数、已处理标的数、评级新增数、预测变化数及失败原因。
        """
        end = date.today()
        start_date = end - timedelta(days=LOOKBACK_DAYS - 1)
        publish_collection_progress(progress_update, "读取近期研报发布清单", "只")
        _, reports = _eastmoney_reports(start_date, end)
        todo = sorted({f"{row['stockCode']}.{_MARKET_SUFFIX[row['market']]}" for row in reports})
        total = len(todo)
        done = failed = total_recommend = total_forecast = 0
        cancelled = False
        start = time.time()
        first_failure = ""

        def publish(phase: str, current: str | None = None) -> None:
            publish_collection_progress(progress_update, phase, "只", done=done - failed, total=total,
                                        current=current, metrics={
                                            "来源发布": (len(reports), "篇"), "新增评级": (total_recommend, "条"),
                                            "更新预测": (total_forecast, "只"), "失败标的": (failed, "只"),
                                        })

        def collect(code: str) -> dict[str, int]:
            if cancel_event is not None and cancel_event.is_set():
                return {}
            return self.collect_for_stock(code)

        publish("并行核对评级和预测")
        with ThreadPoolExecutor(max_workers=NUM_WORKERS) as executor:
            futures = {executor.submit(collect, c): c for c in todo}
            for future in as_completed(futures):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    for f in futures:
                        f.cancel()
                    break
                try:
                    result = future.result()
                    done += 1
                    total_recommend += result.get("recommend", 0)
                    total_forecast += result.get("forecast", 0)
                except Exception as e:
                    done += 1
                    failed += 1
                    if not first_failure:
                        first_failure = f"{futures[future]}：{e}"
                    logger.warning("[report] 采集失败 [%s]: %s", futures[future], e)
                publish("并行核对评级和预测", f"最近处理 {futures[future]}")
                if done % 100 == 0 or done == total:
                    elapsed = time.time() - start
                    speed = done / elapsed if elapsed > 0 else 0
                    eta = (total - done) / speed if speed > 0 else 0
                    print(f"  [{done}/{total}] {done/total*100:.1f}% | {speed:.1f}只/s | "
                          f"ETA {eta:.0f}s | 评级 {total_recommend} 一致预期 {total_forecast}")
                    if progress_cb:
                        progress_cb(f"研报采集 {done}/{total}: 评级 {total_recommend}, "
                                    f"一致预期 {total_forecast}, 失败 {failed} 只")

        publish("本轮核对结束")
        if cancelled and progress_cb:
            progress_cb("研报采集已中断，剩余任务取消")
        print(f"\n[研报采集完成] 处理 {done}/{total}，源清单 {len(reports)} 篇，"
              f"评级新增 {total_recommend}，一致预期 {total_forecast}，失败 {failed}")
        result: dict[str, int | bool | str] = {
            "window_start": start_date.isoformat(), "window_end": end.isoformat(),
            "published": len(reports), "total": total, "done": done,
            "recommend": total_recommend, "forecast": total_forecast,
            "failed": failed, "cancelled": cancelled,
        }
        if first_failure:
            result["reason"] = f"{failed} 只处理失败，首个失败 {first_failure}"
        return result


# ── 全市场定时采集守护线程（每日 8:00 盘前） ──────────

PROGRESS_EVERY = 100          # 每 N 只打印一次进度（由 ReportDataCollector.collect_all 控制）

_collecting = False
_collect_lock = threading.Lock()


def _next_collect_seconds() -> float:
    """距下一个采集时间点的秒数（当天已过则次日）"""
    now = time.localtime()
    now_ts = time.mktime(now)
    for hour, minute in sorted(COLLECT_TIMES):
        target = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, hour, minute, 0, 0, 0, -1))
        if now_ts < target:
            return target - now_ts
    # 当天时间点都已过 → 次日第一个时间点
    h, m = COLLECT_TIMES[0]
    target = time.mktime((now.tm_year, now.tm_mon, now.tm_mday + 1, h, m, 0, 0, 0, -1))
    return target - now_ts


def _collect_round() -> Optional[dict[str, int | bool | str]]:
    """执行一轮全市场研报采集（防止重入）"""
    global _collecting
    with _collect_lock:
        if _collecting:
            print("[全市场研报采集] 上一轮未完成，跳过本次")
            return
        _collecting = True
    try:
        print(f"\n[全市场研报采集] {time.strftime('%Y-%m-%d %H:%M:%S')} 开始")
        result = ReportDataCollector().collect_all()
        print(f"[全市场研报采集完成] 评级 {result.get('recommend')}，"
              f"一致预期 {result.get('forecast')}，失败 {result.get('failed')}")
        return result
    except Exception as e:
        print(f"[全市场研报采集] 轮次异常: {e}")
        raise
    finally:
        _collecting = False
