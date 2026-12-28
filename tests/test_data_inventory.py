"""数据完整性看板测试（spec 47）

覆盖：
- `TASK_DATA_META` 与 `task_registry.TASKS` 的 key 集合一致（元数据不漂移）
- 标识符白名单校验（非法表名/字段名抛 ValueError）
- `build_inventory`：trade_day 按交易日数 / run 按日历天数 的三档判定、idle≠stale、
  查询异常逐项兜底、coverage 字段、summary 计数、只读、估算行数走 information_schema
- `GET /api/local/tasks/inventory`：200 + 字段齐全 + 既有端点不受影响
- 真实库冒烟：7 表全部返回且与手工 SQL 口径一致
"""
from __future__ import annotations

from datetime import date, datetime

import pytest

from client.services import data_inventory as di

pytestmark = pytest.mark.unit

WED = date(2026, 9, 23)
TUE = date(2026, 9, 22)
FRI = date(2026, 9, 18)


def make_is_td(holidays: tuple[date, ...] = ()):
    hol = set(holidays)

    def _is_td(d: date) -> bool:
        return d.weekday() < 5 and d not in hol

    return _is_td


IS_TD = make_is_td()


def make_query(*, rows_est: dict | None = None, facts: dict | None = None,
               coverage: dict | None = None, last_success: dict | None = None,
               macro_latest: list[dict] | None = None,
               boom_tables: tuple[str, ...] = (), boom_all: bool = False):
    """假 DB：按 SQL 形态分派（估算 / 表事实 / 覆盖率 / 采集历史）"""
    calls: list[tuple[str, tuple]] = []

    def _q(sql: str, params: tuple = ()):
        calls.append((sql, params))
        if boom_all:
            raise RuntimeError("db down")
        norm = " ".join(sql.split())
        if "information_schema.TABLES" in norm:
            return [{"t": t, "n": n} for t, n in (rows_est or {}).items()]
        if "task_run_history" in norm:
            return [{"k": k, "t": v, "finished_at": v} for k, v in (last_success or {}).items()]
        if "COUNT(DISTINCT" in norm and " AS n_stocks" in norm:
            if coverage is None:
                raise RuntimeError("no coverage mock")
            return [coverage]
        # 表事实：从 SQL 里取表名，判断是否要爆
        for t in boom_tables:
            if f"FROM {t}" in norm:
                raise RuntimeError(f"table {t} boom")
        if "SELECT indicator, period, value, unit FROM macro_indicators" in norm:
            return macro_latest or []
        return [facts or {}]

    _q.calls = calls  # type: ignore[attr-defined]
    return _q


def all_fresh_rows():
    """让所有表都判 fresh 的估算行数（非 0 即可）"""
    return {meta["table"]: 100 for meta in di.TASK_DATA_META.values()}


FRESH_FACTS = {"n_entity": 6889, "d_min": date(2026, 1, 5), "d_max": WED,
               "p_max": "2026-09-23", "i_max": datetime(2026, 9, 23, 17, 28, 26), "published_count": 9}
FRESH_SUCCESS = {k: "2026-09-23 15:31:02" for k in di.TASK_DATA_META}
COVERAGE = {"n_rows": 6889, "n_stocks": 6889, "n_stocks_valid": 6889}
#: 占位行场景（QMT 无本地缓存时写入"量额全 0"的假行）：当日 6889 只里只有 1004 只有量
COVERAGE_PLACEHOLDER = {"n_rows": 6889, "n_stocks": 6889, "n_stocks_valid": 1004}


def build(**over):
    kwargs = dict(now=datetime(2026, 9, 23, 18, 55), is_td=IS_TD,
                  query_fn=make_query(rows_est=all_fresh_rows(), facts=FRESH_FACTS,
                                      coverage=COVERAGE, last_success=FRESH_SUCCESS))
    kwargs.update(over)
    return di.build_inventory(**kwargs)


# ── 元数据 ───────────────────────────────────────────


class TestMeta:
    def test_元数据覆盖全部任务key(self) -> None:
        """七类原始表各有库存元数据，独立月历和维护任务显式归类。"""
        from client.services.task_registry import TASKS
        all_keys = {t["key"] for t in TASKS}
        collectors = all_keys - di.NON_COLLECTOR_TASKS
        assert set(di.TASK_DATA_META) == collectors
        # 排除项必须真实存在（防拼写错误导致"看起来全覆盖"）
        assert di.NON_COLLECTOR_TASKS <= all_keys

    def test_每项元数据字段齐全(self):
        for key, meta in di.TASK_DATA_META.items():
            assert meta["table"], key
            assert meta["fresh_mode"] in ("trade_day", "run"), key
            assert "coverage" in meta and "note" in meta, key
            # 表名/字段名必须能通过白名单校验
            di._identifier_guard(meta["table"])
            for f in ("date_field", "entity_field", "period_field"):
                if meta.get(f):
                    di._identifier_guard(meta[f])

    def test_日期口径不代表新鲜度的表必须走run(self):
        """财务/宏观/研报/日历/催化剂 → run（含季度、月度与未来日期）"""
        for key in ("financial", "macro", "report", "calendar", "catalyst"):
            assert di.TASK_DATA_META[key]["fresh_mode"] == "run", key

    def test_仅日频网格表开启覆盖率(self):
        enabled = [k for k, m in di.TASK_DATA_META.items() if m["coverage"]]
        assert enabled == ["tdx_import"]

    def test_催化剂库存仅统计已核实且未撤回(self) -> None:
        query = make_query(rows_est=all_fresh_rows(), facts=FRESH_FACTS, coverage=COVERAGE,
                           last_success=FRESH_SUCCESS)
        report = build(query_fn=query)
        item = next(task for task in report["tasks"] if task["task_key"] == "catalyst")
        assert item["row_count"] == 9 and item["row_count_estimated"] is False
        assert any("FROM trade_calendar_catalyst WHERE source_url IS NOT NULL AND retired_at IS NULL" in sql
                   for sql, _ in query.calls)

    def test_关注快讯区分无扫描记录与没有待补区间(self) -> None:
        def query(sql: str, _params: tuple) -> list[dict]:
            if "trade_fast_news_progress" in sql:
                return []
            return [{"total": 12, "latest": datetime(2026, 11, 13, 14, 44, 2)}]

        facts = di._fast_news_facts(query)
        assert facts["row_count"] == 12
        assert facts["scan_date"] is None
        assert facts["pending_windows"] is None

    def test_标识符校验拒绝非法输入(self):
        for bad in ("trade; drop table x", "trade-stock", "1abc", "", None, "Trade_Stock"):
            with pytest.raises(ValueError):
                di._identifier_guard(bad)  # type: ignore[arg-type]

    def test_元数据列名与真实库一致(self):
        """真实库核对：在当前库存在的表，其 date/entity/period 字段必须真实存在

        测试库（QTrader_test）只建齐部分业务表，未建的表跳过；至少校验到一张表
        才算有效（否则 skip），避免"元数据写错列名"这类错误溜过去。
        """
        try:
            from client.services.db_pool import execute_query
            names = {list(r.values())[0] for r in execute_query("SHOW TABLES")}
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"DB 不可用: {e}")

        verified = 0
        for key, meta in di.TASK_DATA_META.items():
            if meta["table"] not in names:
                continue
            cols = {r["Field"] for r in execute_query(f"DESCRIBE {meta['table']}")}
            for field in ("date_field", "entity_field", "period_field"):
                if meta.get(field):
                    assert meta[field] in cols, f"{key}.{field}={meta[field]} 不在 {meta['table']}"
            verified += 1
        if verified == 0:
            pytest.skip("当前库没有任何采集表")


# ── 判定：trade_day / run ────────────────────────────


class TestClassify:
    def test_日频数据领先应采集日判fresh(self):
        state, lag = di._classify("trade_day", WED, WED, IS_TD, 100, None)
        assert (state, lag) == ("fresh", 0)

    def test_日频数据缺1个交易日判warn且lag为交易日数(self):
        # 9/18(五) → 9/23(三)：缺失 9/21、9/22、9/23 = 3 个交易日（跳过周末）
        state, lag = di._classify("trade_day", FRI, WED, IS_TD, 100, None)
        assert state == "warn"
        assert lag == 3

    def test_日频数据缺超过阈值判stale(self):
        state, lag = di._classify("trade_day", date(2026, 8, 3), WED, IS_TD, 100, None)
        assert state == "stale"
        assert lag is not None and lag > di.WARN_LAG_TRADING_DAYS

    def test_run口径按日历天数(self):
        assert di._classify("run", WED, WED, IS_TD, 100, None) == ("fresh", 0)
        assert di._classify("run", date(2026, 9, 20), WED, IS_TD, 100, None) == ("warn", 3)
        assert di._classify("run", date(2026, 9, 1), WED, IS_TD, 100, None) == ("stale", 22)

    def test_空表判idle而非stale(self):
        assert di._classify("trade_day", None, WED, IS_TD, 0, None) == ("idle", None)
        assert di._classify("run", None, WED, IS_TD, 0, None) == ("idle", None)

    def test_查询异常判stale(self):
        state, lag = di._classify("trade_day", WED, WED, IS_TD, 100, "boom")
        assert state == "stale" and lag is None

    def test_无应采集日或无基准判unknown(self):
        assert di._classify("run", None, None, IS_TD, 100, None) == ("unknown", None)
        assert di._classify("run", None, WED, IS_TD, 100, None) == ("unknown", None)


# ── build_inventory ──────────────────────────────────


class TestBuildInventory:
    def test_返回结构完整(self):
        r = build()
        assert set(r) == {"checked_at", "expected_date", "summary", "tasks"}
        assert r["checked_at"] == "2026-09-23 18:55:00"
        assert r["expected_date"] == "2026-09-23"
        assert len(r["tasks"]) == 7

    def test_任务项字段完整(self):
        item = next(t for t in build()["tasks"] if t["task_key"] == "tdx_import")
        for field in ("task_key", "task_name", "table", "date_field", "entity_field",
                      "fresh_mode", "row_count", "row_count_estimated", "entity_count",
                      "latest_date_rows", "latest_date_stocks", "data_min_date",
                      "data_max_date", "data_max_period", "last_ingest_at",
                      "last_success_at", "expected_date", "fresh", "lag_days",
                      "note", "error"):
            assert field in item, field
        assert item["row_count_estimated"] is True
        assert item["table"] == "trade_stock_daily"
        assert item["latest_date_rows"] == 6889
        assert item["latest_date_stocks"] == 6889
        assert item["data_max_date"] == "2026-09-23"
        assert item["last_ingest_at"] is None          # trade_day 表不查无索引的入库时间

    def test_覆盖率只算有成交量的标的(self):
        """占位行不得算作覆盖：QMT 对无本地缓存的历史写入"量额全 0、四价相等"的假行

        2026-09-24 实测：09-23 当日 6889 行里 5885 行量为 0，老口径 COUNT(DISTINCT) 会
        报 6889/6889「正常」（假绿）；新口径只把有量的 1004 只算有效覆盖。
        """
        q = make_query(rows_est=all_fresh_rows(), facts=FRESH_FACTS,
                       coverage=COVERAGE_PLACEHOLDER, last_success=FRESH_SUCCESS)
        r = di.build_inventory(now=datetime(2026, 9, 23, 17, 55), is_td=IS_TD, query_fn=q)
        item = next(t for t in r["tasks"] if t["task_key"] == "tdx_import")
        assert item["latest_date_stocks"] == 1004     # 有效覆盖（有量）
        assert item["latest_date_rows"] == 6889       # 当日全部标的（分母）
        cov_sql = next(s for s, _ in q.calls if "n_stocks_valid" in s)
        assert "volume > 0" in cov_sql, cov_sql       # 质量字段参与过滤

    def test_仅run模式表采集入库时间(self):
        """性能红线：只在 run 模式（小表）查 ingest_field

        trade_stock_daily.created_at / trade_stock_news.created_at 无索引，
        MAX() 全表扫描实测 3.14s / 0.75s，禁止对其发 SQL。
        """
        q = make_query(rows_est=all_fresh_rows(), facts=FRESH_FACTS, coverage=COVERAGE,
                       last_success=FRESH_SUCCESS)
        r = di.build_inventory(now=datetime(2026, 9, 23, 17, 55), is_td=IS_TD, query_fn=q)
        for key, meta in di.TASK_DATA_META.items():
            if meta["fresh_mode"] == "run":
                assert meta["ingest_field"], f"{key} 应采集入库时间（用于对照任务是否真的写数据）"
            else:
                assert not meta["ingest_field"], key

        for s, _ in q.calls:
            for table, col in (("trade_stock_daily", "created_at"),
                               ("trade_stock_news", "created_at")):
                assert not (f"FROM {table}" in s and f"MAX({col})" in s), s

        fin = next(t for t in r["tasks"] if t["task_key"] == "financial")
        assert fin["last_ingest_at"] == "2026-09-23 17:28:26"

    def test_大表跳过全表COUNT_DISTINCT(self):
        """性能红线：trade_stock_daily 不得跑**未加过滤**的 COUNT(DISTINCT)（实测 2.23s）

        覆盖率查询带 `WHERE trade_date = (SELECT MAX(...))` 走索引（0.016s）是允许的。
        """
        q = make_query(rows_est=all_fresh_rows(), facts=FRESH_FACTS, coverage=COVERAGE,
                       last_success=FRESH_SUCCESS)
        r = di.build_inventory(now=datetime(2026, 9, 23, 17, 55), is_td=IS_TD, query_fn=q)
        kline_sqls = [s for s, _ in q.calls if "FROM trade_stock_daily" in s]
        assert kline_sqls
        for s in kline_sqls:
            if "COUNT(DISTINCT stock_code)" in s:
                assert "WHERE" in s, f"出现未加过滤的全表 COUNT(DISTINCT): {s}"
        facts_sql = next(s for s in kline_sqls if "d_max" in s)   # 事实查询（含 MIN/MAX 日期）
        assert "n_entity" not in facts_sql, facts_sql
        item = next(t for t in r["tasks"] if t["task_key"] == "tdx_import")
        assert item["entity_count"] is None
        assert item["latest_date_stocks"] == 6889      # 覆盖率照样给出"覆盖多少只"

    def test_小表仍统计去重标的数(self):
        q = make_query(rows_est=all_fresh_rows(), facts=FRESH_FACTS, coverage=COVERAGE,
                       last_success=FRESH_SUCCESS)
        di.build_inventory(now=datetime(2026, 9, 23, 17, 55), is_td=IS_TD, query_fn=q)
        news_sqls = [s for s, _ in q.calls if "FROM trade_stock_news" in s]
        assert any("COUNT(DISTINCT stock_code)" in s for s in news_sqls), news_sqls

    def test_手动补采不纳入定时新鲜度(self) -> None:
        report = build()
        assert report["summary"] == {"total": 7, "fresh": 6, "warn": 0, "stale": 0, "idle": 0, "unknown": 1}
        news = next(t for t in report["tasks"] if t["task_key"] == "news")
        assert news["expected_date"] is None
        assert news["lag_days"] is None

    def test_未开启覆盖率的表无覆盖率字段(self):
        item = next(t for t in build()["tasks"] if t["task_key"] == "news")
        assert item["latest_date_rows"] is None
        assert item["latest_date_stocks"] is None

    def test_run口径表用采集时间作基准(self):
        """financial 数据日期是季度（2026-06-30），但采集时间新 → 不应误判落后"""
        q = make_query(rows_est=all_fresh_rows(),
                       facts={"n_entity": 5178, "d_min": date(2026, 3, 31),
                              "d_max": date(2026, 6, 30)},
                       coverage=COVERAGE,
                       last_success={**FRESH_SUCCESS, "financial": "2026-09-23 15:40:11"})
        r = di.build_inventory(now=datetime(2026, 9, 23, 17, 55), is_td=IS_TD, query_fn=q)
        item = next(t for t in r["tasks"] if t["task_key"] == "financial")
        assert item["fresh"] == "fresh"
        assert item["data_max_date"] == "2026-06-30"   # 数据日期照实呈现
        assert "report_date" in (item["note"] or "")

    def test_任务落后判warn并给出日历天数(self):
        q = make_query(rows_est=all_fresh_rows(), facts=FRESH_FACTS, coverage=COVERAGE,
                       last_success={**FRESH_SUCCESS, "calendar": "2026-09-20 09:00:00"})
        r = di.build_inventory(now=datetime(2026, 9, 23, 17, 55), is_td=IS_TD, query_fn=q)
        item = next(t for t in r["tasks"] if t["task_key"] == "calendar")
        assert item["fresh"] == "warn" and item["lag_days"] == 3
        assert r["summary"]["warn"] == 1

    def test_从未成功采集判unknown(self):
        q = make_query(rows_est=all_fresh_rows(), facts=FRESH_FACTS, coverage=COVERAGE,
                       last_success={"tdx_import": "2026-09-23 15:31:02"})
        r = di.build_inventory(now=datetime(2026, 9, 23, 17, 55), is_td=IS_TD, query_fn=q)
        item = next(t for t in r["tasks"] if t["task_key"] == "macro")
        assert item["fresh"] == "unknown"
        assert item["last_success_at"] is None

    def test_空表判idle(self):
        q = make_query(rows_est={**all_fresh_rows(), "macro_indicators": 0}, facts=FRESH_FACTS,
                       coverage=COVERAGE, last_success=FRESH_SUCCESS)
        r = di.build_inventory(now=datetime(2026, 9, 23, 17, 55), is_td=IS_TD, query_fn=q)
        item = next(t for t in r["tasks"] if t["task_key"] == "macro")
        assert item["fresh"] == "idle"
        assert r["summary"]["idle"] == 1

    def test_单表查询失败不影响整体(self):
        q = make_query(rows_est=all_fresh_rows(), facts=FRESH_FACTS, coverage=COVERAGE,
                       last_success=FRESH_SUCCESS, boom_tables=("trade_stock_news",))
        r = di.build_inventory(now=datetime(2026, 9, 23, 17, 55), is_td=IS_TD, query_fn=q)
        assert len(r["tasks"]) == 7
        item = next(t for t in r["tasks"] if t["task_key"] == "news")
        assert item["fresh"] == "stale" and "boom" in item["error"]

    def test_整体DB不可用不抛异常(self):
        r = di.build_inventory(now=datetime(2026, 9, 23, 17, 55), is_td=IS_TD,
                               query_fn=make_query(boom_all=True))
        assert len(r["tasks"]) == 7
        assert r["summary"]["stale"] == 7
        assert all(t["error"] for t in r["tasks"])

    def test_只读且不跑全表COUNT(self):
        q = make_query(rows_est=all_fresh_rows(), facts=FRESH_FACTS, coverage=COVERAGE,
                       last_success=FRESH_SUCCESS)
        di.build_inventory(now=datetime(2026, 9, 23, 17, 55), is_td=IS_TD, query_fn=q)
        sqls = [" ".join(s.split()) for s, _ in q.calls]
        assert sqls
        assert all(s.upper().startswith("SELECT") for s in sqls), sqls
        # 行数必须来自 information_schema 估算，而不是 COUNT(*) 全表扫描
        assert any("information_schema.TABLES" in s for s in sqls)
        for s in sqls:
            if s.upper().startswith("SELECT COUNT(*) AS N_ROWS"):
                assert "WHERE" in s.upper(), f"出现全表 COUNT(*): {s}"

    def test_估算行数一次批量查询(self):
        q = make_query(rows_est=all_fresh_rows(), facts=FRESH_FACTS, coverage=COVERAGE,
                       last_success=FRESH_SUCCESS)
        di.build_inventory(now=datetime(2026, 9, 23, 17, 55), is_td=IS_TD, query_fn=q)
        info_calls = [s for s, _ in q.calls if "information_schema.TABLES" in s]
        assert len(info_calls) == 1
        hist_calls = [s for s, _ in q.calls if "task_run_history" in s]
        assert len(hist_calls) == 1

    def test_macro用period展示(self):
        latest = [
            {"indicator": "social_financing", "period": "2026-08", "value": 16581, "unit": "亿元"},
            {"indicator": "bond_cn_10y", "period": "2026-09-23", "value": 1.623, "unit": "%"},
        ]
        r = build(query_fn=make_query(rows_est=all_fresh_rows(), facts=FRESH_FACTS,
                                     coverage=COVERAGE, macro_latest=latest))
        item = next(t for t in r["tasks"] if t["task_key"] == "macro")
        assert item["data_max_period"] == "2026-09-23"
        assert item["macro_latest"] == latest
        assert item["data_max_date"] is None
        assert item["entity_field"] is None
        assert item["entity_count"] is None

    def test_结果可重复(self):
        assert build() == build()


# ── API ──────────────────────────────────────────────


class TestInventoryApi:
    @pytest.fixture
    def client(self):
        from flask import Flask

        from client.app.task_api import task_bp
        app = Flask(__name__)
        app.register_blueprint(task_bp, url_prefix="/api/local")
        app.config["TESTING"] = True
        return app.test_client()

    def test_端点返回200与结构(self, client, monkeypatch):
        fake = build()
        monkeypatch.setattr(di, "build_inventory", lambda **kw: fake)
        resp = client.get("/api/local/tasks/inventory")
        assert resp.status_code == 200
        data = resp.get_json()["data"]
        assert set(data) == {"checked_at", "expected_date", "summary", "tasks"}
        assert len(data["tasks"]) == 7

    def test_既有端点不受影响(self, client):
        for path in ("/api/local/tasks", "/api/local/tasks/history?limit=1"):
            assert client.get(path).status_code == 200


# ── 真实库冒烟 ───────────────────────────────────────


def _has_table(name: str) -> bool:
    try:
        from client.services.db_pool import execute_query
        return len(execute_query("SHOW TABLES LIKE %s", (name,))) > 0
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _has_table("trade_stock_daily"),
                    reason="需要 trade_stock_daily 表（测试库未建，走生产库手工核对）")
class TestRealDb:
    def test_真实库构建且与手工SQL一致(self):
        try:
            from client.services.db_pool import execute_query
            r = di.build_inventory()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"DB 不可用: {e}")

        assert len(r["tasks"]) == 7
        assert all(t["fresh"] in ("fresh", "warn", "stale", "idle", "unknown", "running")
                   for t in r["tasks"])
        kline = next(t for t in r["tasks"] if t["task_key"] == "tdx_import")
        if not kline.get("row_count"):
            pytest.skip("测试库 trade_stock_daily 为空；数据量/新鲜度请在真实库手工核对")
        # 真实库数据日期可能落后于当前时间（未跑采集），fresh 允许 idle；
        # 本用例的目的是结构/口径一致性，不把“数据是否最新”当代码断言。
        assert kline["fresh"] in ("fresh", "warn", "stale", "idle")
        assert kline["row_count"] > 1_000_000          # 估算行数合理量级
        assert kline["latest_date_stocks"] and kline["latest_date_stocks"] > 1000
        # 口径不同：stocks=有成交量的有效标的数，rows=当日全部标的数（含停牌占位行），
        # 前者只可能小于等于后者（2026-10-21 实测 1626 vs 1637）
        assert kline["latest_date_stocks"] <= kline["latest_date_rows"]
        assert kline["entity_count"] is None           # 大表已关闭全表 COUNT(DISTINCT)

        real_max = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")[0]["d"]
        assert kline["data_max_date"] == str(real_max)
        assert r["summary"]["fresh"] + r["summary"]["warn"] + r["summary"]["stale"] \
            + r["summary"]["idle"] + r["summary"]["unknown"] == 7

    def test_真实库冷路径在目标内(self):
        """性能红线：7 表整体冷路径 < 1.5s（参考项目会因全表 COUNT(*) 卡页面）"""
        import time
        t0 = time.monotonic()
        di.build_inventory()
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5, f"数据看板冷路径 {elapsed:.2f}s 超过 1.5s 目标"
