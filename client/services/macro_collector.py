"""宏观经济数据采集器（§17）

通过央行月表采集社融，通过 AkShare 采集其余宏观指标，
幂等写入 MySQL `macro_indicators` 表（同指标同期间更新），
作为 AI 盘后分析与行情回答的宏观上下文。

用法:
    from client.services.macro_collector import MacroDataCollector
    result = MacroDataCollector().collect_all()
"""
from __future__ import annotations

import re
import warnings
from datetime import date, datetime
from io import BytesIO
from typing import Any, Callable, Optional
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from bs4 import BeautifulSoup

from client.services.collection_progress import CollectionProgressCallback, publish_collection_progress
from client.services.local_db import get_db

_PBC_SOCIAL_INDEX = (
    "https://www.pbc.gov.cn/diaochatongjisi/116219/116319/{year}ntjsj/shrzgm/index.html"
)
COLLECTION_LABELS = {
    "cpi": "CPI 同比",
    "ppi": "PPI 同比",
    "pmi": "制造业 PMI",
    "m2": "M2 同比",
    "social_financing": "社融单月增量",
    "lpr": "LPR（1 年期及 5 年期以上）",
    "bond_yield": "10 年期国债收益率（中国及美国）",
}


class MacroDataCollector:
    """宏观经济数据采集器"""

    INDICATOR_LABELS: dict[str, str] = {
        "cpi": "CPI同比",
        "ppi": "PPI同比",
        "pmi": "PMI制造业指数",
        "m2": "M2同比",
        "social_financing": "社会融资规模增量",
        "lpr_1y": "LPR1年期",
        "lpr_5y": "LPR5年期",
        "bond_cn_10y": "中国10年期国债收益率",
        "bond_us_10y": "美国10年期国债收益率",
    }

    def __init__(self) -> None:
        self._db = get_db("live")

    # ── 内部工具 ──────────────────────────────────────

    def _insert(self, indicator: str, value: float, period: str, unit: str = "%") -> None:
        """幂等写入：同指标同期间则更新，避免重复采集产生冗余行"""
        self._db.execute_update(
            "INSERT INTO macro_indicators (indicator, value, unit, period) VALUES (%s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE "
            "value=VALUES(value), unit=VALUES(unit), fetched_at=NOW()",
            (indicator, float(value), unit, period),
        )

    @staticmethod
    def _normalize_period(text: str) -> Optional[str]:
        """把各种月份格式统一为 YYYY-MM

        支持: 2026年06月份 / 2026.6 / 201501 / 2026-06
        """
        s = str(text).strip()
        m = re.search(r"(\d{4})年(\d{1,2})月", s)
        if m:
            return f"{m.group(1)}-{int(m.group(2)):02d}"
        m = re.search(r"(\d{4})[.\-/](\d{1,2})", s)
        if m:
            return f"{m.group(1)}-{int(m.group(2)):02d}"
        m = re.match(r"^(\d{4})(\d{2})$", s)
        if m:
            return f"{m.group(1)}-{m.group(2)}"
        return None

    @staticmethod
    def _find_col(cols: Any, *keys: str) -> Optional[str]:
        """按子串匹配列名，返回第一个命中列"""
        for c in cols:
            if all(k in str(c) for k in keys):
                return str(c)
        return None

    @staticmethod
    def _num(value: Any) -> Optional[float]:
        """安全转 float，NaN/None/非数字返回 None"""
        if value is None:
            return None
        try:
            v = float(value)
        except (TypeError, ValueError):
            return None
        if v != v or pd.isna(v):  # NaN
            return None
        return v

    # ── 各指标采集 ────────────────────────────────────

    def collect_cpi(self) -> int:
        """采集 CPI 同比（月频）"""
        import akshare as ak
        df = ak.macro_china_cpi()
        col = self._find_col(df.columns, "全国", "同比")
        n = 0
        for _, row in df.iterrows():
            period = self._normalize_period(row["月份"])
            val = self._num(row[col]) if col else None
            if period and val is not None:
                self._insert("cpi", val, period)
                n += 1
        return n

    def collect_ppi(self) -> int:
        """采集 PPI 同比（月频）"""
        import akshare as ak
        df = ak.macro_china_ppi()
        col = self._find_col(df.columns, "同比")
        n = 0
        for _, row in df.iterrows():
            period = self._normalize_period(row["月份"])
            val = self._num(row[col]) if col else None
            if period and val is not None:
                self._insert("ppi", val, period)
                n += 1
        return n

    def collect_pmi(self) -> int:
        """采集 PMI 制造业指数（月频，指数点非百分比）"""
        import akshare as ak
        df = ak.macro_china_pmi()
        col = self._find_col(df.columns, "制造业", "指数")
        n = 0
        for _, row in df.iterrows():
            period = self._normalize_period(row["月份"])
            val = self._num(row[col]) if col else None
            if period and val is not None:
                self._insert("pmi", val, period, unit="")
                n += 1
        return n

    def collect_m2(self) -> int:
        """采集 M2 同比增速（月频）"""
        import akshare as ak
        df = ak.macro_china_supply_of_money()
        col = self._find_col(df.columns, "M2", "同比")
        n = 0
        for _, row in df.iterrows():
            period = self._normalize_period(row["统计时间"])
            val = self._num(row[col]) if col else None
            if period and val is not None:
                self._insert("m2", val, period)
                n += 1
        return n

    def collect_social_financing(self) -> int:
        """读取央行年度索引中的最新月表，未发布的空月份不入库。"""
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        # 年初数据发布有时滞，先补齐上一年度，二月起再读取本年度月表。
        year = today.year - (today.month == 1)
        index_url = _PBC_SOCIAL_INDEX.format(year=year)
        index = requests.get(index_url, timeout=15)
        index.raise_for_status()
        soup = BeautifulSoup(index.content, "html.parser")
        link = next((a for row in soup.select("tr")
                     if "社会融资规模增量统计表" in row.get_text()
                     for a in row.select("a[href]") if a.get_text(strip=True).lower() == "htm"), None)
        if link is None:
            raise ValueError(f"央行 {year} 年统计页没有社融增量月表链接")
        table = requests.get(urljoin(index_url, str(link["href"])), timeout=15)
        table.raise_for_status()
        frame = pd.read_html(BytesIO(table.content), encoding="gb18030",
                             match="社会融资规模增量统计表")[0]
        if not re.search(r"AFRE\s*\(flow\)", " ".join(frame.iloc[:, 1].dropna().astype(str)), re.I):
            raise ValueError("央行社融月表缺少当月增量列")
        records: dict[str, float] = {}
        for raw_month, raw_value in frame.iloc[:, :2].itertuples(index=False, name=None):
            month = re.fullmatch(rf"{year}\.(0[1-9]|1[0-2])", str(raw_month).strip())
            if not month or pd.isna(raw_value) or not str(raw_value).strip():
                continue
            value = self._num(str(raw_value).replace(",", ""))
            if value is None or month[1] in records:
                raise ValueError(f"央行社融月表的 {year}-{month[1]} 数据无效或重复")
            records[month[1]] = value
        if not records:
            raise ValueError(f"央行 {year} 年社融月表没有已发布的月度值")
        for month_key, value in records.items():
            self._insert("social_financing", value, f"{year}-{month_key}", unit="亿元")
        return len(records)

    def collect_lpr(self) -> int:
        """采集 LPR（1 年期 / 5 年期，月频）"""
        import akshare as ak
        df = ak.macro_china_lpr()
        n = 0
        for _, row in df.iloc[::-1].iterrows():  # 从最新往前找非空
            period = str(row["TRADE_DATE"])[:7]
            v1 = self._num(row["LPR1Y"])
            v5 = self._num(row["LPR5Y"])
            if period and v1 is not None:
                self._insert("lpr_1y", v1, period)
                n += 1
            if period and v5 is not None:
                self._insert("lpr_5y", v5, period)
                n += 1
            if v1 is not None and v5 is not None:
                break  # 两个都有了即可停止
        return n

    def collect_bond_yield(self) -> int:
        """分别保存中美市场最近有效交易日的收益率。"""
        import akshare as ak
        df = ak.bond_zh_us_rate().sort_values("日期", ascending=False)
        records = []
        for market, key in (("中国", "bond_cn_10y"), ("美国", "bond_us_10y")):
            col = next((c for c in df.columns if str(c).endswith("10年") and market in str(c)), None)
            if col is None:
                raise ValueError(f"数据源缺少{market}10年期国债收益率列")
            for raw_date, raw_value in df[["日期", col]].itertuples(index=False, name=None):
                value = self._num(raw_value)
                if value is not None:
                    records.append((key, value, date.fromisoformat(str(raw_date)[:10]).isoformat()))
                    break
            else:
                raise ValueError(f"数据源没有{market}10年期国债收益率")
        for key, value, period in records:
            self._insert(key, value, period)
        return len(records)

    # ── 汇总 ─────────────────────────────────────────

    def collect_all(self, cancel_event: Optional[Any] = None,
                    progress_cb: Optional[Callable[[str], None]] = None, *,
                    indicator: str | None = None,
                    progress_update: CollectionProgressCallback | None = None) -> dict[str, Any]:
        """采集全部或指定一组宏观指标，返回 {指标名: 新增/更新条数}。

        Args:
            cancel_event: threading.Event，置位后当前指标完成即提前退出
            progress_cb: 回调(msg)，每项完成上报一次进度
            indicator: 指定指标组，缺省表示全部
        """
        collectors: dict[str, Callable[[], int]] = {
            "cpi": self.collect_cpi,
            "ppi": self.collect_ppi,
            "pmi": self.collect_pmi,
            "m2": self.collect_m2,
            "social_financing": self.collect_social_financing,
            "lpr": self.collect_lpr,
            "bond_yield": self.collect_bond_yield,
        }
        if indicator is not None and indicator not in collectors:
            raise ValueError("请选择已接入的宏观指标")
        names = [indicator] if indicator is not None else list(collectors)
        result: dict[str, Any] = {}
        cancelled = False
        failures: dict[str, str] = {}
        written = 0

        def publish(phase: str, current: str | None = None) -> None:
            publish_collection_progress(progress_update, phase, "项", done=len(result) - len(failures),
                                        total=len(names), current=current, metrics={
                                            "处理记录": (written, "条"), "失败指标组": (len(failures), "项"),
                                        })

        for i, name in enumerate(names, 1):
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            publish("按组采集宏观指标", COLLECTION_LABELS[name])
            try:
                # RL10：警告压制限定在采集范围（AkShare/pandas 噪声），不全局关警告
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    count = collectors[name]()
                    if count == 0:
                        raise ValueError("上游未返回可入库的数据")
                    result[name] = count
                    written += count
            except Exception as e:
                result[name] = -1
                failures[name] = str(e)
                print(f"[macro] 采集 {name} 失败: {e}")
            if progress_cb:
                progress_cb(f"宏观采集 {i}/{len(names)}: {name}")
        publish("本轮采集结束")
        result["cancelled"] = cancelled
        if failures:
            result["failed"] = len(failures)
            result["reason"] = "宏观采集失败项：" + "；".join(
                f"{name}（{error}）" for name, error in failures.items()
            )
        return result
