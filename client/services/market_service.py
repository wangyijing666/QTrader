from __future__ import annotations

"""
行情计算与行业/板块缓存服务 — 数据源无关的共享算法层

QMT 共享内存数据源（qmt_shared）复用本模块的纯计算逻辑与本地缓存：
  - limit_pct / _get_limit_prices：A 股涨跌幅限制与涨跌停价口径
  - _filter_search：全市场搜索排序
  - 行业映射（MySQL trade_stock.industry 优先，东财 API 回退）
  - 板块缓存（东财行业成分 → 本地 JSON，运行时零东财依赖）
  - compute_sector_performance / compute_sector_rankings：板块聚合
  - compute_market_sentiment / compute_sector_sentiment：市场/板块情绪评分

历史说明：miniQMT/xtdata 直连与 HTTP 桥接数据源均已下线，其行情 I/O 方法不再保留；
实时行情、K 线、分时等数据能力统一由 QmtSharedSource 提供。
"""
import logging
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from client.services.market_quote_time import BEIJING, LIVE_AGE, TRADING_SESSIONS

logger = logging.getLogger(__name__)


def limit_pct(code: str) -> int:
    """按代码前缀返回 A 股涨跌幅限制（%）：科创板/创业板 20、北交所 30、其余 10

    H5：北交所代码前缀 4/8/92 统一 ±30%（4 前缀原被误判为 ±5%）。
    全模块涨跌停价计算/炸板判定共用此函数，保证口径一致。
    """
    if code.startswith(("30", "68")):
        return 20
    if code.startswith(("4", "8", "92")):
        return 30
    return 10


#: 全市场行业映射缓存 TTL（行业由采集任务每日维护，10 分钟足够新）
_INDUSTRY_CACHE_TTL = 600.0


class MarketService:
    """行情共享计算服务（行业/板块缓存 + 情绪/板块聚合算法）"""

    # 进程级行业映射缓存（**全市场**映射 + TTL + 锁；见 _get_industry_map）
    _industry_cache: dict[str, str] | None = None
    _industry_fetched_at: float = 0.0
    _industry_lock = threading.Lock()
    @staticmethod
    def _filter_search(items: list[dict], query: str, limit: int) -> list[dict]:
        """按代码前缀优先、名称包含次之过滤搜索"""
        q = query.upper().strip()
        if not q:
            return []
        code_matches, name_matches = [], []
        for it in items:
            code, name = it["code"], it["name"]
            code_raw = code.replace(".SH", "").replace(".SZ", "").replace(".BJ", "")
            if code_raw.startswith(q) or code.startswith(q):
                code_matches.append(it)
            elif q in name.upper():
                name_matches.append(it)
            if len(code_matches) >= limit and len(name_matches) >= limit:
                break
        return (code_matches + name_matches)[:limit]

    @staticmethod
    def _get_limit_prices(code: str, last_close: float) -> tuple[float, float]:
        """根据板块规则计算涨跌停价格

        仅计算常规板块限价。涉及特殊交易状态时以行情源的实际限价为准。
        """
        from client.services.matching import limit_prices

        if not last_close:
            return 0, 0
        return limit_prices(last_close, code)

    @staticmethod
    def _get_board_type(code: str) -> str:
        """根据代码前缀判断所属板块"""
        if code.startswith('30'):
            return '创业板'
        elif code.startswith('68'):
            return '科创板'
        elif code.startswith(('4', '8', '92')):
            return '北交所'
        elif code.startswith('6'):
            return '沪主板'
        elif code.startswith(('00', '02')):
            return '深主板'
        return '其他'

    @staticmethod
    def _is_etf(code: str) -> bool:
        """判断是否为 ETF"""
        # 单代码识别与本地 QMT 分类名录同步。在线广度统计按名录精确分组。
        return (
            (code.endswith(".SH") and code.startswith(("51", "52", "530", "551", "560", "561", "562", "563", "588", "589")))
            or (code.endswith(".SZ") and code[:2] in ("15", "16"))
        )

    # ── 行业映射 ──────────────────────────────────────

    def _get_industry_map(self, codes: list[str] | None = None) -> dict[str, str]:
        """获取股票→行业名称映射

        优先从本地 MySQL trade_stock.industry 读取（零网络，由采集任务维护全市场映射），
        缺失时回退东财个股API（f100=行业），再缺失返回空字典。

        缓存语义（六轮 B2-2 修复）：缓存的是**全市场映射**并带 TTL，且只做
        「并集合并」。原实现把**首次调用传入的那批 codes** 的结果直接当成全局
        缓存（`self._industry_cache = result`，键里没有入参维度）—— 实测第一次
        用一个小代码子集调用后，之后任何不同的代码集都不再查库，全部拿不到行业
        （板块/情绪/复盘里行业字段静默缺失）。
        """
        now = time.time()
        with self._industry_lock:
            cache = self._industry_cache
            fresh = (cache is not None and self._industry_fetched_at
                     and now - self._industry_fetched_at < _INDUSTRY_CACHE_TTL)
            if not fresh:
                # 全市场一次读库（不带 IN 子句），而不是按本次入参的子集建缓存
                full = self._fetch_industry_all_from_db()
                if full:
                    self._industry_cache = {**(cache or {}), **full}
                    self._industry_fetched_at = now
                    cache = self._industry_cache

        if not codes:
            return dict(self._industry_cache or {})

        missing = [c for c in codes if c and c not in (self._industry_cache or {})]
        merged: dict[str, str] = {}
        # 1) 先用缓存里的全市场映射回答
        cached_map = self._industry_cache or {}
        merged.update({c: cached_map[c] for c in codes if c in cached_map})

        # 2) 仍缺的代码：定向读库（可能有新采集的行），再回退东财
        if missing:
            from_db = self._fetch_industry_from_db(missing)
            merged.update(from_db)
            still = [c for c in missing if c not in from_db]
            if still:
                try:
                    merged.update(self._fetch_industry_from_eastmoney(still))
                except Exception as e:
                    logger.exception("东财行业映射获取失败: %s", str(e))

        # 3) 把新拿到的行业**并入**缓存（只在真的取到值时），不覆盖全市场结果
        new_items = {k: v for k, v in merged.items()
                     if v and (self._industry_cache or {}).get(k) != v}
        if new_items:
            with self._industry_lock:
                self._industry_cache = {**(self._industry_cache or {}), **new_items}
                if not self._industry_fetched_at:
                    self._industry_fetched_at = now
        return merged

    def _fetch_industry_all_from_db(self) -> dict[str, str]:
        """一次性读取全市场行业映射（trade_stock，零网络）"""
        try:
            from client.services.db_pool import execute_query
        except ImportError:
            import sys
            _root = Path(__file__).resolve().parent.parent.parent
            sys.path.insert(0, str(_root / "qmt_collect"))
            from client.services.db_pool import execute_query
        try:
            rows = execute_query(
                "SELECT stock_code, industry FROM trade_stock "
                "WHERE industry IS NOT NULL AND industry != ''")
        except Exception as e:
            logger.exception("MySQL 全市场行业映射查询失败: %s", str(e))
            return {}
        return {r["stock_code"]: r["industry"] for r in rows or []}

    def _fetch_industry_from_db(self, codes: list[str] | None = None) -> dict[str, str]:
        """从本地 MySQL trade_stock.industry 查询行业映射（零网络，优先于东财）

        industry 由采集任务写入 trade_stock 表（全市场约 5500 只），
        MySQL 不可用时返回空字典，调用方回退东财。
        """
        if not codes:
            return {}
        try:
            from client.services.db_pool import execute_query
        except ImportError:
            import sys
            _root = Path(__file__).resolve().parent.parent.parent
            sys.path.insert(0, str(_root / "qmt_collect"))
            from client.services.db_pool import execute_query
        placeholders = ",".join(["%s"] * len(codes))
        sql = (f"SELECT stock_code, industry FROM trade_stock "
               f"WHERE stock_code IN ({placeholders}) "
               f"AND industry IS NOT NULL AND industry != ''")
        try:
            rows = execute_query(sql, tuple(codes))
        except Exception as e:
            logger.exception("MySQL行业映射查询失败: %s", str(e))
            return {}
        return {r["stock_code"]: r["industry"] for r in rows}

    def _fetch_industry_from_eastmoney(self, stock_codes: list[str]) -> dict[str, str]:
        """从东方财富批量行情API获取行业板块

        使用 push2.eastmoney.com/api/qt/ulist.np/get:
          - f100 = 行业板块（通信设备、白酒Ⅱ、银行…）
          一次请求查所有股票，比逐个查询更稳定（避开单股API的502问题）
        """
        import requests

        if not stock_codes:
            return {}

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://quote.eastmoney.com/",
        }
        url = "http://push2.eastmoney.com/api/qt/ulist.np/get"
        result: dict[str, str] = {}

        # 构造 secids 参数：market.code
        # 0=深交所(SZ), 1=上交所(SH)
        secids: list[str] = []
        for code in stock_codes:
            raw = code.replace('.SH', '').replace('.SZ', '').replace('.BJ', '').strip()
            if raw and raw.isdigit():
                market = '1' if raw.startswith(('6', '68', '5')) else '0'
                secids.append(f'{market}.{raw}')

        if not secids:
            return result

        params: dict[str, str | int] = {
            'fltt': 2, 'invt': 2,
            'fields': 'f12,f100',
            'secids': ','.join(secids),
        }
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=15)
            items = resp.json().get('data', {}).get('diff', [])
            for item in items:
                code_raw = str(item.get('f12', '') or '')
                industry = str(item.get('f100', '') or '').strip()
                if code_raw and industry:
                    # 转回完整代码格式（加后缀）
                    for suffix in ('.SH', '.SZ', '.BJ'):
                        candidate = code_raw + suffix
                        if candidate in stock_codes:
                            result[candidate] = industry
                            break
                    else:
                        # 都匹配不上，用原始 code 作为 key
                        result[code_raw] = industry
        except Exception as e:
            logger.exception("东财批量行情API调用失败: %s", str(e))
        return result

    def _get_industry(self, code: str, codes_pool: list[str] | None = None) -> str:
        """获取股票所属行业/概念板块（如：通信设备、白酒、银行、5G概念）"""
        return self._get_industry_map(codes_pool).get(code, "")

    # ── 板块缓存（东财行业 → 本地 JSON） ──────────────────
    # 缓存由 _refresh_sector_cache() 从东财个股API聚合生成
    # 运行时零东财依赖，仅读本地 JSON

    # 进程级内存缓存（性能优化 #10：避免重复磁盘 I/O）
    _sector_list_cache: Optional[list[dict]] = None
    _sector_members_cache: dict[str, list[str]] = {}

    @property
    def _sector_cache_dir(self) -> Path:
        p = Path.home() / ".qtrader" / "cache" / "sectors"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def _sector_list_path(self) -> Path:
        return self._sector_cache_dir / "list.json"

    def _ensure_sector_cache(self) -> bool:
        """确保板块缓存存在"""
        if self._sector_list_path.exists():
            return True
        return self._refresh_sector_cache()

    def _refresh_sector_cache(self) -> bool:
        """从东财个股接口聚合行业数据，缓存到本地 JSON

        通过查全市场股票的行业归属(f100)，反推行业→成分股映射。
        使用 urllib（requests 库连东财会 SSL 中断）。
        """
        self._sector_cache_dir.mkdir(parents=True, exist_ok=True)
        members_dir = self._sector_cache_dir / "members"
        members_dir.mkdir(exist_ok=True)
        import json, time as _time, urllib.request

        # 获取全市场 A 股代码（走当前激活数据源：QMT HTTP 桥接）
        try:
            from client.services.data_source import DataSourceManager
            all_codes = DataSourceManager().get_active().get_all_stock_codes() or []
        except Exception as e:
            logger.exception("获取全市场股票代码失败: %s", str(e))
            all_codes = []
        if not all_codes:
            return False

        # 分批查询行业归属（东财 f100=行业）
        industry_map = {}  # code -> industry_name
        chunk_size = 100
        url_template = "http://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2&fields=f12,f100&secids={}"
        headers = {"User-Agent": "Mozilla/5.0"}
        for i in range(0, len(all_codes), chunk_size):
            chunk = all_codes[i:i + chunk_size]
            secids: list[str] = []
            for code in chunk:
                raw = code.replace(".SH", "").replace(".SZ", "").replace(".BJ", "").strip()
                if raw and raw.isdigit():
                    market = "1" if raw.startswith(("6", "68", "5")) else "0"
                    secids.append(f"{market}.{raw}")
            try:
                req = urllib.request.Request(
                    url_template.format(",".join(secids)),
                    headers=headers
                )
                resp = urllib.request.urlopen(req, timeout=10)
                items = json.loads(resp.read()).get("data", {}).get("diff", [])
                for item in items:
                    raw_code = str(item.get("f12") or "")
                    industry = str(item.get("f100") or "").strip()
                    if raw_code and industry:
                        suffix = ".SH" if raw_code.startswith(("6", "68", "5")) else ".SZ"
                        industry_map[raw_code + suffix] = industry
            except Exception as e:
                logger.exception("东财批量查询行业归属失败 (批次 %d-%d): %s", i, i + chunk_size, str(e))
                continue
            _time.sleep(0.1)

        if not industry_map:
            return False

        # 反转：industry -> [codes]
        sectors: dict[str, dict[str, str | list[str]]] = {}
        for code, ind_name in industry_map.items():
            if ind_name not in sectors:
                sectors[ind_name] = {"type": "industry", "codes": []}
            sectors[ind_name]["codes"].append(code)  # type: ignore[union-attr]

        # 写入缓存（每行业一个 json，外加 list.json 索引）
        sector_list: list[dict[str, str]] = []
        for ind_name, info in sectors.items():
            code_key = f"IND_{len(sector_list)}"
            sector_list.append({"name": ind_name, "type": "industry", "code": code_key})
            with open(members_dir / f"{code_key}.json", "w", encoding="utf-8") as f:
                json.dump(info["codes"], f)

        with open(self._sector_list_path, "w", encoding="utf-8") as f:
            json.dump(sector_list, f, ensure_ascii=False)

        return bool(sector_list)

    def get_sector_list(self, *, strict: bool = False, allow_refresh: bool = True) -> list[dict]:
        """读取板块目录，仅在允许刷新时联网建立缺失的缓存。"""
        # 优先返回内存缓存
        if self._sector_list_cache is not None:
            return self._sector_list_cache

        # 从磁盘加载
        if allow_refresh:
            self._ensure_sector_cache()
        try:
            import json
            with open(self._sector_list_path, encoding="utf-8") as f:
                data = json.load(f)
                if not isinstance(data, list) or any(
                    not isinstance(item, dict) or not item.get("name") or not item.get("code") for item in data
                ):
                    raise ValueError("板块目录格式错误")
                self._sector_list_cache = data
                return self._sector_list_cache
        except Exception as e:
            if strict:
                raise
            logger.exception("读取板块列表缓存失败: %s", str(e))
            return []

    def get_sector_members(self, sector_name: str, *, strict: bool = False, allow_refresh: bool = True) -> list[str]:
        """按目录读取成分股，仅本地模式沿用已有缓存。"""
        if not sector_name:
            return []

        # 优先返回内存缓存
        if sector_name in self._sector_members_cache:
            return self._sector_members_cache[sector_name]

        if allow_refresh:
            self._ensure_sector_cache()
        # 从缓存列表找板块代码
        sectors = self.get_sector_list(strict=strict, allow_refresh=allow_refresh)
        code = ""
        for s in sectors:
            if s["name"] == sector_name:
                code = s["code"]
                break
        if not code:
            return []

        # 读缓存文件
        member_path = self._sector_cache_dir / "members" / f"{code}.json"
        try:
            import json
            with open(member_path, encoding="utf-8") as f:
                members = json.load(f)
                if not isinstance(members, list) or any(not isinstance(code, str) for code in members):
                    raise ValueError("板块成分股格式错误")
                # 缓存到内存
                self._sector_members_cache[sector_name] = members
                return members
        except Exception as e:
            if strict:
                raise
            logger.exception("读取板块成分股缓存失败 [%s]: %s", sector_name, str(e))
            return []

    # ── 共享板块聚合计算 ────────────────────────────────

    def compute_sector_performance(self, sector_name: str, members: list[str], tick: dict) -> Optional[dict]:
        """共享板块实时聚合计算（供各数据源复用，算法唯一）"""
        if not members:
            return None
        up = down = flat = 0
        total_change = 0.0
        total_amount = 0.0
        change_stocks = []
        for code in members:
            d = tick.get(code)
            if not d:
                continue
            lp = d.get("lastPrice", 0)
            lc = d.get("lastClose", lp)
            if not lp or not lc or lc <= 0:
                continue
            raw_pct = (lp / lc - 1) * 100
            if abs(raw_pct) > 35:
                continue
            total_change += raw_pct
            total_amount += d.get("amount", 0) or 0
            if raw_pct > 0:
                up += 1
            elif raw_pct < 0:
                down += 1
            else:
                flat += 1
            change_stocks.append({
                "code": code,
                "change_pct": round(raw_pct, 2),
                "last_price": round(lp, 2),
            })
        if not change_stocks:
            return None
        change_stocks.sort(key=lambda x: x["change_pct"], reverse=True)
        n = len(change_stocks)
        return {
            "name": sector_name,
            "member_count": n,
            "avg_change_pct": round(total_change / n, 2) if n else 0,
            "up_count": up,
            "down_count": down,
            "flat_count": flat,
            "total_amount": round(total_amount, 2),
            "top_gainers": change_stocks[:5],
            "top_losers": change_stocks[-5:] if n > 5 else [],
        }

    def compute_sector_rankings(self, sectors: list[dict], all_members: dict[str, list[int]], tick: dict, top_n: int) -> list[dict]:
        """共享板块涨跌幅排名计算（供各数据源复用，算法唯一）"""
        sector_data = [{"up": 0, "down": 0, "change_sum": 0.0, "amount": 0.0, "count": 0}
                       for _ in sectors]
        for code, member_of in all_members.items():
            d = tick.get(code)
            if not d:
                continue
            lp = d.get("lastPrice", 0)
            lc = d.get("lastClose", lp)
            if not lp or not lc or lc <= 0:
                continue
            raw_pct = (lp / lc - 1) * 100
            if abs(raw_pct) > 35:
                continue
            for idx in member_of:
                sd = sector_data[idx]
                sd["change_sum"] += raw_pct
                sd["amount"] += d.get("amount", 0) or 0
                sd["count"] += 1
                if raw_pct > 0:
                    sd["up"] += 1
                elif raw_pct < 0:
                    sd["down"] += 1
        result = []
        for i, s in enumerate(sectors):
            sd = sector_data[i]
            if sd["count"] == 0:
                continue
            result.append({
                "name": s["name"],
                "type": s["type"],
                "change_pct": round(sd["change_sum"] / sd["count"], 2),
                "up_count": sd["up"],
                "down_count": sd["down"],
                "amount": round(sd["amount"], 2),
            })
        result.sort(key=lambda x: x.get("change_pct") or 0, reverse=True)
        # 返回所有板块（不限制 top_n，让前端分页显示）
        return result

    # ── 市场情绪指标（§12.3） ──────────────────────────

    @staticmethod
    def _clamp_score(value: float, zero: float = 50.0, slope: float = 50.0) -> float:
        """把指标值线性映射到 0~100 情绪分

        zero: 指标中性值对应的分；slope: 每单位指标变化对应的分变化。
        """
        return max(0.0, min(100.0, zero + slope * value))

    @staticmethod
    def _composite_label(score: float) -> str:
        """情绪综合分 → 标签（恐慌/低迷/正常/活跃/狂热）"""
        if score < 20:
            return "恐慌"
        if score < 40:
            return "低迷"
        if score < 60:
            return "正常"
        if score < 80:
            return "活跃"
        return "狂热"

    @staticmethod
    def _ratio_signal(value: float, high: float, low: float, hi_txt: str, lo_txt: str) -> str:
        """按阈值给出信号文本"""
        if value > high:
            return hi_txt
        if value < low:
            return lo_txt
        return "均衡"

    def compute_market_sentiment(self, records: list[tuple], limit_ratio: Optional[float], volume_change: Optional[float]) -> Optional[dict]:
        """共享市场情绪计算（供各数据源复用，算法唯一，保证结果一致）

        数据源只需构建 records（[(code, 涨跌幅%, 成交额, 流通市值)]）并传入
        limit_ratio（涨跌停比）与 volume_change（成交额变化率），本方法完成
        市值分层、指标评分与情绪综合分。历史比较由聚合器按源端时间执行。

        Args:
            records: 全市场扫描结果，由数据源从各自 tick 构建
            limit_ratio: 涨跌停比，None 表示无数据
            volume_change: 成交额变化率，None 表示无数据

        Returns:
            与 get_market_sentiment 一致的返回结构；records 为空返回 None
        """
        if not records:
            return None
        timestamp = datetime.now(BEIJING).strftime("%H:%M:%S")

        total_traded = len(records)
        up_count = sum(1 for _, p, _, _ in records if p > 0)
        down_count = sum(1 for _, p, _, _ in records if p < 0)
        amounts = [a for _, _, a, _ in records if a is not None and a >= 0]
        amount_missing = total_traded - len(amounts)

        up_ratio = up_count / total_traded if total_traded else 0.0
        count_ratio = up_count / down_count if down_count else None

        # 市值分层：TOP100 大盘 / 后 50% 中小盘
        # 注意：QMT HTTP API 的 full_tick 不返回 float_volume，无法高效计算市值分层
        # 暂时移除此指标，避免显示 None
        big_cap_ratio = small_cap_ratio = None

        indicators: dict[str, dict[str, float | str | None]] = {
            "up_down_ratio": {
                "value": round(up_ratio, 2),
                "signal": self._ratio_signal(up_ratio, 0.7, 0.3, "普涨", "普跌"),
                "score": round(self._clamp_score(up_ratio, 0.0, 100.0), 1),
            },
            "up_down_count_ratio": {
                "value": round(count_ratio, 2) if count_ratio is not None else None,
                "signal": self._ratio_signal(count_ratio, 2.0, 0.5, "多头", "空头") if count_ratio is not None else None,
                "score": round(self._clamp_score(count_ratio - 1.0, 50.0, 25.0), 1) if count_ratio is not None else None,
            },
            "volume_change": {
                "value": round(volume_change, 2) if volume_change is not None else None,
                "signal": self._ratio_signal(volume_change, 0.3, -0.3, "放量", "缩量") if volume_change is not None else None,
                "score": round(self._clamp_score(volume_change, 50.0, 100.0), 1) if volume_change is not None else None,
            },
            "limit_up_down_ratio": {
                "value": round(limit_ratio, 2) if limit_ratio is not None else None,
                "signal": self._ratio_signal(limit_ratio, 3.0, 1.0, "强势", "弱势") if limit_ratio is not None else None,
                "score": round(self._clamp_score(limit_ratio, 0.0, 20.0), 1) if limit_ratio is not None else None,
            },
            "big_cap_up_ratio": {
                "value": round(big_cap_ratio, 2) if big_cap_ratio is not None else None,
                "signal": self._ratio_signal(big_cap_ratio, 0.6, 0.4, "权重强", "权重弱") if big_cap_ratio is not None else None,
                "score": round(self._clamp_score(big_cap_ratio, 0.0, 100.0), 1) if big_cap_ratio is not None else None,
            },
            "small_cap_up_ratio": {
                "value": round(small_cap_ratio, 2) if small_cap_ratio is not None else None,
                "signal": self._ratio_signal(small_cap_ratio, 0.6, 0.4, "题材活跃", "题材低迷") if small_cap_ratio is not None else None,
                "score": round(self._clamp_score(small_cap_ratio, 0.0, 100.0), 1) if small_cap_ratio is not None else None,
            },
            "market_breadth": {
                "value": round(up_ratio, 2),
                "signal": self._ratio_signal(up_ratio, 0.6, 0.4, "健康", "偏弱"),
                "score": round(self._clamp_score(up_ratio, 0.0, 100.0), 1),
            },
            "yesterday_limit_up_avg": {"value": None, "signal": None, "score": None},
            "continue_rate": {"value": None, "signal": None, "score": None},
            "new_high_ratio": {"value": None, "signal": None, "score": None},
            "new_low_ratio": {"value": None, "signal": None, "score": None},
        }

        weights = {
            "up_down_ratio": 0.25,
            "volume_change": 0.15,
            "limit_up_down_ratio": 0.20,
            "big_cap_up_ratio": 0.10,
            "small_cap_up_ratio": 0.10,
            "market_breadth": 0.20,
        }
        wsum = 0.0
        score_sum = 0.0
        for key, w in weights.items():
            s = indicators[key]["score"]
            if s is not None:
                score_sum += float(s) * w
                wsum += w
        composite_score = round(score_sum / wsum, 1) if wsum > 0 else 0.0
        composite_label = self._composite_label(composite_score)

        return {
            "timestamp": timestamp,
            "composite_score": composite_score,
            "composite_label": composite_label,
            "indicators": indicators,
            "market_breadth": round(up_ratio, 2),
            "trend": "待比较",
            "total_amount": None if amount_missing else round(sum(amounts), 2),
            "amount_missing": amount_missing,
        }

    @staticmethod
    def _sentiment_slot(stamp: datetime) -> datetime:
        """按源时间对齐固定五分钟窗口，数据库以北京时间存储。"""
        local = stamp.astimezone(BEIJING) if stamp.tzinfo else stamp
        return local.replace(minute=local.minute // 5 * 5, second=0, microsecond=0, tzinfo=None)

    @staticmethod
    def sentiment_sample_time(stamp: datetime) -> bool:
        """只识别连续竞价及两个时段的收盘分钟，排除旧版查询留下的盘前和深夜记录。"""
        local = stamp.astimezone(BEIJING) if stamp.tzinfo else stamp
        minute = local.time().replace(second=0, microsecond=0)
        return any(start <= minute <= close for start, close in TRADING_SESSIONS)

    def _record_sentiment_snapshot(self, data: dict, *, now: datetime | None = None) -> None:
        """仅由预热任务记录当日新鲜行情，旧记录不能覆盖新值，也不能无限推迟下一采样。"""
        from client.services.local_db import get_db
        from client.services.trading_calendar import get_calendar

        if data.get("universe") != "沪深A股" or not data.get("sample_count") or not data.get("latest_as_of"):
            return
        current = (now or datetime.now(BEIJING)).astimezone(BEIJING)
        stamp = datetime.fromisoformat(data["latest_as_of"])
        if stamp.tzinfo is None:
            return
        stamp = stamp.astimezone(BEIJING)
        if (str(stamp.date()) != data.get("trade_date") or stamp.date() != current.date()
                or not timedelta(0) <= current - stamp <= LIVE_AGE or not self.sentiment_sample_time(stamp)):
            return
        calendar = get_calendar().verified_days()
        if stamp.date() not in calendar.days:
            if not calendar.days or not calendar.days[0] <= stamp.date() <= calendar.days[-1]:
                raise ValueError("交易日历未覆盖情绪采样时间")
            return
        slot = self._sentiment_slot(stamp)
        source_at = stamp.replace(tzinfo=None, microsecond=0)
        score, label = data["composite_score"], data["composite_label"]
        db = get_db("live")
        rows = db.execute(
            "SELECT id, recorded_at FROM market_sentiment_history WHERE recorded_at >= %s AND recorded_at < %s "
            "ORDER BY recorded_at DESC, id DESC LIMIT 1", (slot, slot + timedelta(minutes=5)),
        )
        if not rows:
            db.execute_update(
                "INSERT INTO market_sentiment_history (recorded_at, composite_score, composite_label) VALUES (%s, %s, %s)",
                (source_at, score, label),
            )
        elif rows[0]["recorded_at"] < source_at:
            db.execute_update(
                "UPDATE market_sentiment_history SET composite_score=%s, composite_label=%s, recorded_at=%s "
                "WHERE id=%s AND recorded_at < %s", (score, label, source_at, rows[0]["id"], source_at),
            )

    def _last_sentiment_score(self, before: datetime) -> Optional[float]:
        """趋势只和同一交易日更早窗口的记录比较，不读未来和午休记录。"""
        from client.services.local_db import get_db

        slot = self._sentiment_slot(before)
        rows = get_db("live").execute(
            "SELECT composite_score FROM market_sentiment_history WHERE recorded_at >= %s AND recorded_at < %s "
            "AND (TIME(recorded_at) < '11:31:00' OR TIME(recorded_at) >= '13:00:00' AND TIME(recorded_at) < '15:01:00') "
            "ORDER BY recorded_at DESC, id DESC LIMIT 1",
            (slot.replace(hour=9, minute=30), slot),
        )
        return float(rows[0]["composite_score"]) if rows else None

    def compute_sector_sentiment(self, sectors: list[dict], top_n: int, direction: str) -> list[dict]:
        """共享板块情绪评分（供各数据源复用，算法唯一）"""
        if not sectors:
            return []
        mean_change = sum(s.get("change_pct") or 0.0 for s in sectors) / len(sectors)

        result = []
        for s in sectors:
            up, down = s["up_count"], s["down_count"]
            total = up + down
            up_ratio = up / total if total else 0.0
            change = s.get("change_pct") or 0.0
            rel_change = change - mean_change
            # 评分 = 基准 50 + 相对涨幅贡献 + 上涨广度贡献（相对 50% 中性）
            score = max(0.0, min(100.0, 50 + rel_change * 5 + (up_ratio - 0.5) * 30))
            result.append({
                "name": s["name"],
                "type": s.get("type", ""),
                "score": round(score, 1),
                "label": self._composite_label(score),
                "up_count": up,
                "down_count": down,
                "change_pct": change,
            })
        result.sort(key=lambda x: x["score"], reverse=True)
        if direction == "bottom":
            result.reverse()
        return result[:top_n]


# 全局单例
_market_service: Optional[MarketService] = None


def get_market_service() -> MarketService:
    global _market_service
    if _market_service is None:
        _market_service = MarketService()
    return _market_service
