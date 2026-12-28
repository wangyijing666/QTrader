"""行情类 AI 工具覆盖补测（45-全量审查修复SPEC P2-6）

覆盖 `client/tools/market_tools.py` 中此前无测试的 12 个工具：
    get_5day_intraday / get_market_overview / get_market_status / get_stock_news /
    get_sector / get_sector_list / get_sector_members / get_sector_sentiment /
    get_macro_indicators / 个股财务指标 / get_calendar_events / get_catalyst_events

全部用例纯 mock，不依赖 QMT 桥接 / MySQL / 网络 / LLM：
  - 数据源：patch `client.tools.market_tools._get_source`
  - MySQL：patch `local_db.get_db` / `*_storage.query_*`
  - 新闻采集与 LLM 精析：patch `news_storage` / `news_analyzer` / `news_service`

用例分三类：缺参/非法参 → error dict；正常路径 → 关键字段；空数据/失败 → 断言真实返回。
「静默返回空但无 error」的行为用 〔发现〕 注释就地标注，对应交付报告中列出的源码问题
（本文件不修改 client/ 源码）。
"""
import pytest

pytestmark = pytest.mark.unit

from unittest.mock import MagicMock, patch

import client.tools.market_tools as mt
from client.tools.market_tools import (
    get_5day_intraday,
    get_market_overview,
    get_market_status,
    get_stock_news,
    get_sector,
    get_sector_list,
    get_sector_members,
    get_sector_sentiment,
    get_macro_indicators,
    get_calendar_events,
    get_catalyst_events,
)


def test_sector_rotation_action_preserves_momentum_and_detail_history() -> None:
    """普通行和两类分组都按查询契约保留动能，明细轨迹也可传递。"""
    summary = {"consecutive_days": 2, "streak_is_lower_bound": True, "appearances": 4, "observed_sessions": 8,
               "lookback_sessions": 15, "rank_change": -1, "since": "2026-11-30", "rank_threshold": 3}
    history = [{"trade_date": "2026-12-01", "rank": 9}]
    board = {"name": "CPO概念", "momentum": summary, "momentum_history": history, "evidence": {"windows": {}}}
    query_result = {"rows": [board], "groups": {"concept": {"rows": [board]}}}

    with patch("client.services.sector_rotation.query_sector_rotation", return_value=query_result):
        action_result = mt.get_sector_rotation(board_id="concept-BK1128")["data"]

    for row in (action_result["rows"][0], action_result["groups"]["concept"]["rows"][0]):
        assert row["momentum"] == summary and row["momentum_history"] == history
        assert "evidence" not in row


def _source(methods: dict) -> MagicMock:
    """构造 mock 数据源：dict 中出现的属性才有确定的返回值"""
    src = MagicMock()
    for name, retval in methods.items():
        getattr(src, name).return_value = retval
    return src


def _patch_source(methods: dict):
    """patch market_tools 模块内引用的 _get_source，返回 (patcher, src)"""
    src = _source(methods)
    return patch.object(mt, "_get_source", return_value=src), src


@pytest.mark.parametrize("bar", [[10, 9, 8, 10, 100, 50], [10, 11, 9, float("nan"), 100, 50],
                                 [10, 11, 9, 10, 0, 50], None])
def test_unusable_original_bars_have_no_delivered_price(bar: list[float] | None) -> None:
    from datetime import date
    from client.services.stock_indicators import price_point

    result = price_point(bar, "close", date(2026, 11, 13), "通达信测试记录")
    assert result["status"] == "unavailable" and result["value"] is None


# ── 1. get_5day_intraday ──────────────────────────────────────────────

_5DAY = {
    "code": "600519.SH",
    "pre_close": 1198.0,
    "days": [{
        "date": "0811", "weekday": "周一",
        "prices": [1200.0] * 240, "avg_prices": [1199.5] * 240,
        "volumes": [100] * 240,
    }],
}


class TestGet5DayIntraday:
    def test_missing_code(self):
        """缺 code → error，且不触碰数据源"""
        patcher, _ = _patch_source({})
        with patcher:
            result = get_5day_intraday(code="")
        assert result == {"error": "缺少参数: code"}

    def test_blank_code(self):
        """纯空白 code → error（strip 后为空）"""
        patcher, _ = _patch_source({})
        with patcher:
            result = get_5day_intraday(code="   ")
        assert "error" in result

    def test_6digit_code_normalized(self):
        """6 位代码自动补后缀后再查数据源"""
        patcher, src = _patch_source({"get_5day_intraday": _5DAY})
        with patcher:
            result = get_5day_intraday(code="600519")
        src.get_5day_intraday.assert_called_once_with("600519.SH")
        assert "error" not in result

    def test_structure_passthrough(self):
        """正常路径：data 原样透传（code/pre_close/days 结构与数据源契约一致）"""
        patcher, _ = _patch_source({"get_5day_intraday": _5DAY})
        with patcher:
            result = get_5day_intraday(code="600519.SH")
        data = result["data"]
        assert data["code"] == "600519.SH"
        assert data["pre_close"] == 1198.0
        assert len(data["days"]) == 1
        assert len(data["days"][0]["prices"]) == 240
        assert data["days"][0]["weekday"] == "周一"

    def test_source_none_returns_error(self):
        """数据源返回 None（无有效交易日）→ error"""
        patcher, _ = _patch_source({"get_5day_intraday": None})
        with patcher:
            result = get_5day_intraday(code="600519.SH")
        assert result == {"error": "未找到 600519.SH 的 5 日分时数据", "reason_code": "intraday_unavailable"}

    def test_none_argument_returns_error_dict(self):
        """〔原发现 F-1，2026-09-23 已修复〕code=None 应返回 error dict

        原实现 `code = code.strip()` 在 LLM 显式传 `null` 时抛 AttributeError，
        被上层报成"工具执行异常"，模型无法据此纠正参数。现统一走
        `client.tools.deps.as_str`，None → 空串 → 走"缺少参数"分支。
        """
        result = get_5day_intraday(code=None)
        assert isinstance(result, dict)
        assert "error" in result, f"应返回 error dict，实际: {result!r}"


# ── 2. get_market_overview ────────────────────────────────────────────

_OVERVIEW = {
    "timestamp": "14:30:00",
    "indices": [{"code": "000001.SH", "name": "上证指数", "last_price": 3200.5,
                 "change_pct": 0.85}],
    "up_count": 2500, "down_count": 1800,
}
_LIMIT_STATS = {"limit_up_count": 42, "limit_down_count": 5,
                "blown_up_count": 8, "total": 5000}


class TestGetMarketOverview:
    def test_structure(self):
        """正常路径：overview + limit_up_down 两段都在 data 内"""
        patcher, src = _patch_source({"get_market_overview": _OVERVIEW,
                                      "get_limit_up_down_stats": _LIMIT_STATS})
        with patcher:
            result = get_market_overview()
        assert "error" not in result
        assert result["data"]["overview"]["indices"][0]["last_price"] == 3200.5
        assert result["data"]["limit_up_down"]["limit_up_count"] == 42
        src.get_limit_up_down_stats.assert_called_once_with()

    def test_overview_none_returns_error(self):
        """概览为 None → error（涨跌停统计不再查询）"""
        patcher, src = _patch_source({"get_market_overview": None})
        with patcher, patch("client.services.market_cache.get_latest_cached_snapshot", return_value=None):
            result = get_market_overview()
        assert result["reason_code"] == "market_overview_unavailable"
        assert "无历史" in result["error"]
        src.get_limit_up_down_stats.assert_not_called()

    def test_limit_stats_none_is_silent(self):
        """〔发现 F-2〕涨跌停统计为 None 时静默塞进 data，无 error / note

        模型会看到 limit_up_down: null，无法区分「今日无涨跌停」与「统计失败」。
        """
        patcher, _ = _patch_source({"get_market_overview": _OVERVIEW,
                                    "get_limit_up_down_stats": None})
        with patcher:
            result = get_market_overview()
        assert "error" not in result
        assert result["data"]["limit_up_down"] is None


# ── 3. get_market_status ──────────────────────────────────────────────

_SENTIMENT = {"composite_score": 62.5, "composite_label": "偏多",
              "up_count": 2500, "down_count": 1800}


class TestGetMarketStatus:
    def test_sentiment_and_env(self):
        """正常路径：sentiment + environment 都在 data 内"""
        env = {"label": "趋势市", "stock_count": 5000, "avg_adx": 28.6}
        patcher, _ = _patch_source({"get_market_sentiment": _SENTIMENT})
        with patcher, patch("client.services.market_env.get_market_env",
                            return_value=env):
            result = get_market_status()
        assert "error" not in result
        assert result["data"]["sentiment"]["composite_label"] == "偏多"
        assert result["data"]["environment"]["label"] == "趋势市"

    def test_env_without_stock_count_treated_as_none(self):
        """环境数据无 stock_count（未扫描）→ environment 置 None，但仍返回 data"""
        patcher, _ = _patch_source({"get_market_sentiment": _SENTIMENT})
        with patcher, patch("client.services.market_env.get_market_env",
                            return_value={"label": ""}):
            result = get_market_status()
        assert "error" not in result
        assert result["data"]["environment"] is None

    def test_env_exception_swallowed(self):
        """环境计算异常被吞（只记日志），sentiment 仍可用 → 不抛异常"""
        patcher, _ = _patch_source({"get_market_sentiment": _SENTIMENT})
        with patcher, patch("client.services.market_env.get_market_env",
                            side_effect=RuntimeError("ADX 计算失败")):
            result = get_market_status()
        assert "error" not in result
        assert result["data"]["environment"] is None

    def test_all_missing_returns_error(self):
        """情绪与环境都拿不到 → error"""
        patcher, _ = _patch_source({"get_market_sentiment": None})
        with patcher, patch("client.services.market_env.get_market_env",
                            return_value=None):
            result = get_market_status()
        assert result == {"error": "获取市场状态失败，数据源未就绪"}


# ── 4. get_stock_news ─────────────────────────────────────────────────

_NEWS_PAGE = {
    "total": 1, "page": 1, "page_size": 10,
    "items": [{"id": 1, "stock_code": "600519.SH", "title": "茅台发布年报",
               "sentiment": "bullish", "publish_time": "2026-08-11 09:00:00"}],
}


class TestGetStockNews:
    def test_missing_code(self):
        """缺 code → error"""
        result = get_stock_news(code="")
        assert result == {"error": "缺少参数: code"}

    def test_6digit_normalized_and_queried(self):
        """即使库里已有新闻，第一页也先请求共用的按需刷新服务。"""
        with patch("client.services.news_storage.query_stock_news",
                   return_value=dict(_NEWS_PAGE)) as q, \
             patch("client.services.news_refresh.request_stock_news_refresh",
                   return_value={"status": "completed"}) as refresh:
            result = get_stock_news(code="600519", page=1, page_size=10)
        assert "error" not in result
        assert result["data"]["items"][0]["sentiment"] == "bullish"
        assert q.call_args[0][0] == "600519.SH"
        refresh.assert_called_once_with("600519.SH", wait_seconds=8)

    def test_page_and_size_clamped(self):
        """page/page_size 字符串与越界值被强制转换并收敛到 1~50"""
        with patch("client.services.news_storage.query_stock_news",
                   return_value=dict(_NEWS_PAGE)) as q, \
             patch("client.services.news_refresh.request_stock_news_refresh", return_value={"status": "completed"}):
            get_stock_news(code="600519.SH", page="0", page_size="999")
        assert q.call_args.kwargs == {"page": 1, "page_size": 50}

    def test_non_numeric_page_falls_back(self):
        """page/page_size 非数字 → 回落 1/10"""
        with patch("client.services.news_storage.query_stock_news",
                   return_value=dict(_NEWS_PAGE)) as q, \
             patch("client.services.news_refresh.request_stock_news_refresh", return_value={"status": "completed"}):
            get_stock_news(code="600519.SH", page="abc", page_size=None)
        assert q.call_args.kwargs == {"page": 1, "page_size": 10}

    def test_confirmed_empty_is_not_a_tool_failure(self) -> None:
        """成功核查且仍为空时，保留空结果和采集状态。"""
        empty = {"total": 0, "page": 1, "page_size": 10, "items": []}
        with patch("client.services.news_storage.query_stock_news",
                   return_value=dict(empty)) as q, \
             patch("client.services.news_refresh.request_stock_news_refresh",
                   return_value={"status": "completed"}) as refresh:
            result = get_stock_news(code="600519.SH")
        assert "error" not in result
        assert result["data"]["items"] == []
        assert result["data"]["refresh"]["status"] == "completed"
        refresh.assert_called_once_with("600519.SH", wait_seconds=8)
        assert q.call_count == 1

    def test_source_failure_preserves_existing_news_but_fails_fresh_query(self) -> None:
        """已收录新闻可供查看，不能把上游失败计为完成最新查询。"""
        with patch("client.services.news_storage.query_stock_news",
                   return_value=dict(_NEWS_PAGE)), \
             patch("client.services.news_refresh.request_stock_news_refresh",
                   return_value={"status": "failed", "error_kind": "upstream_timeout"}):
            result = get_stock_news(code="600519.SH")
        assert result["reason_code"] == "upstream_timeout"
        assert "未完成" in result["error"]
        assert result["data"]["total"] == 1
        assert result["data"]["refresh"]["status"] == "failed"

    def test_mismatched_news_cannot_be_displayed(self) -> None:
        """新闻条目的所属代码不符时，拒绝整页结果。"""
        wrong = {**_NEWS_PAGE, "items": [{**_NEWS_PAGE["items"][0], "stock_code": "600036.SH"}]}
        with patch("client.services.news_storage.query_stock_news", return_value=wrong), \
             patch("client.services.news_refresh.request_stock_news_refresh", return_value={"status": "completed"}):
            result = get_stock_news(code="600519")
        assert result["reason_code"] == "news_symbol_mismatch"
        assert "data" not in result

    def test_unresolvable_name_returns_error(self):
        """〔发现 F-3〕中文名称查新闻恒失败：先补后缀再解析名称

        工具在调用 resolve_stock_code 之前执行「无后缀则补 .SH」，
        于是 "贵州茅台" 变成 "贵州茅台.SH" 才交给 resolve_stock_code，
        后者只能走东财 suggest（拼错的输入）→ ValueError → error。
        注释里的「支持中文名称（如"贵州茅台"）自动转成代码」实际不可达。
        修复后本用例应断言 suggest 收到 "贵州茅台" 并成功返回行情数据。
        """
        with patch("client.services.news_service._suggest_stock_code",
                   return_value=""), \
             patch("client.services.news_storage.query_stock_news") as q:
            result = get_stock_news(code="贵州茅台")
        assert "error" in result
        assert "无法识别股票代码或名称" in result["error"]
        q.assert_not_called()

    def test_resolve_value_error_message_passthrough(self):
        """无法识别的输入 → ValueError 文案透传为 error"""
        with patch("client.services.news_service.resolve_stock_code",
                   side_effect=ValueError("无法识别股票代码或名称: ???")):
            result = get_stock_news(code="???.SH")
        assert result == {"error": "无法识别股票代码或名称: ???"}


# ── 5. get_sector_list / get_sector_members ───────────────────────────

_SECTORS = [{"name": "半导体", "type": "行业"}, {"name": "白酒", "type": "行业"}]


class TestGetSectorList:
    def test_passthrough(self):
        """正常路径：板块列表原样透传"""
        patcher, _ = _patch_source({"get_sector_list": _SECTORS})
        with patcher:
            result = get_sector_list()
        assert "error" not in result
        assert [s["name"] for s in result["data"]] == ["半导体", "白酒"]

    def test_empty_is_silent(self):
        """〔发现 F-4〕板块缓存为空时返回 data=[]，无 error / note"""
        patcher, _ = _patch_source({"get_sector_list": []})
        with patcher:
            assert get_sector_list() == {"data": []}

    def test_none_is_silent(self):
        """〔发现 F-4〕数据源返回 None 时返回 data=None，无 error"""
        patcher, _ = _patch_source({"get_sector_list": None})
        with patcher:
            assert get_sector_list() == {"data": None}


class TestGetSectorMembers:
    def test_missing_name(self):
        """缺 sector_name → error，且不触碰数据源"""
        patcher, src = _patch_source({})
        with patcher:
            result = get_sector_members(sector_name="  ")
        assert result == {"error": "缺少参数: sector_name"}
        src.get_sector_members.assert_not_called()

    def test_members_passthrough(self):
        """正常路径：成分股代码列表透传"""
        patcher, src = _patch_source({"get_sector_members": ["600519.SH", "000858.SZ"]})
        with patcher:
            result = get_sector_members(sector_name="白酒")
        assert result["data"] == ["600519.SH", "000858.SZ"]
        src.get_sector_members.assert_called_once_with("白酒")

    def test_unknown_sector_is_silent(self):
        """〔发现 F-5〕板块不存在（数据源返回 []）→ data=[]，无 error

        与 get_sector(name) 的行为不一致：后者查不到时会返回
        {"error": "未找到板块: X"}。模型会把「板块名写错」读成「该板块无成分股」。
        """
        patcher, _ = _patch_source({"get_sector_members": []})
        with patcher:
            assert get_sector_members(sector_name="不存在的板块") == {"data": []}


# ── 6. get_sector ─────────────────────────────────────────────────────

_SECTOR_PERF = {
    "name": "半导体", "member_count": 100, "avg_change_pct": 2.35,
    "up_count": 70, "down_count": 25, "flat_count": 5,
    "total_amount": 1.2e10,
    "top_gainers": [{"code": "688001.SH", "change_pct": 9.98, "last_price": 55.0}],
}
_SECTOR_RANK = [
    {"name": "半导体", "type": "行业", "change_pct": 2.35, "up_count": 70,
     "down_count": 25, "amount": 1.2e10},
    {"name": "白酒", "type": "行业", "change_pct": -1.1, "up_count": 5,
     "down_count": 15, "amount": 3.4e9},
]


class TestGetSector:
    def test_named_sector_detail(self):
        """传名称 → 板块实时聚合透传"""
        patcher, src = _patch_source({"query_sector": {"data": _SECTOR_PERF}})
        with patcher:
            result = get_sector(sector_name="半导体")
        assert "error" not in result
        assert result["data"]["avg_change_pct"] == 2.35
        assert result["data"]["top_gainers"][0]["code"] == "688001.SH"
        src.query_sector.assert_called_once_with(sector_name="半导体")

    def test_named_sector_not_found(self):
        """未知板块保留服务层错误码。"""
        patcher, _ = _patch_source({"query_sector": {"error": "板块不存在", "reason_code": "sector_not_found"}})
        with patcher:
            result = get_sector(sector_name="不存在板块")
        assert result["reason_code"] == "sector_not_found"

    def test_no_name_returns_ranking(self):
        """工具按 top_n 裁剪涨跌幅榜，来源仍能向页面提供完整榜单。"""
        patcher, src = _patch_source({"query_sector": {"data": _SECTOR_RANK}})
        with patcher:
            result = get_sector(sector_name="", top_n=1)
        assert "error" not in result
        assert result["data"][0]["name"] == "半导体"
        assert result["data"] == _SECTOR_RANK[:1]
        assert len(_SECTOR_RANK) > 1
        assert src.query_sector.call_args.kwargs == {"top_n": 1}

    def test_top_n_clamped(self):
        """top_n 收敛到 1~100，非数字回落 20"""
        for given, expected in ((0, 1), (999, 100), ("abc", 20), (None, 20)):
            patcher, src = _patch_source({"query_sector": {"data": _SECTOR_RANK}})
            with patcher:
                get_sector(sector_name="", top_n=given)
            assert src.query_sector.call_args.kwargs == {
                "top_n": expected}, f"top_n={given!r} 应收敛为 {expected}"

    def test_ranking_no_quotes_is_explicit(self):
        """无可用行情时不返回成功空榜。"""
        patcher, _ = _patch_source({"query_sector": {"error": "无行情", "reason_code": "sector_no_quotes"}})
        with patcher:
            assert get_sector(sector_name="")["reason_code"] == "sector_no_quotes"


# ── 7. get_sector_sentiment ───────────────────────────────────────────

_SECTOR_SENTIMENT = [
    {"name": "半导体", "type": "行业", "score": 78.5, "label": "强势",
     "up_count": 70, "down_count": 25, "change_pct": 2.35},
]


class TestGetSectorSentiment:
    def test_passthrough_with_direction(self):
        """正常路径：data 透传 + 顶层 direction 回带"""
        patcher, src = _patch_source({"query_sector": {"data": _SECTOR_SENTIMENT}})
        with patcher:
            result = get_sector_sentiment(top_n=5, direction="top")
        assert result["data"][0]["score"] == 78.5
        assert result["direction"] == "top"
        assert src.query_sector.call_args.kwargs == {"top_n": 5, "direction": "top", "dated": True}

    def test_invalid_direction_coerced_to_top(self):
        """非法 direction 静默回落 top（不报错）"""
        patcher, src = _patch_source({"query_sector": {"data": _SECTOR_SENTIMENT}})
        with patcher:
            result = get_sector_sentiment(direction="UPPER")
        assert result["direction"] == "top"
        assert src.query_sector.call_args.kwargs["direction"] == "top"

    def test_bottom_direction_kept(self):
        """bottom 原样透传（最弱板块）"""
        patcher, src = _patch_source({"query_sector": {"data": _SECTOR_SENTIMENT}})
        with patcher:
            result = get_sector_sentiment(direction="bottom")
        assert result["direction"] == "bottom"
        assert src.query_sector.call_args.kwargs["direction"] == "bottom"

    def test_top_n_clamped(self):
        """top_n 收敛到 1~50，非数字回落 10"""
        for given, expected in ((0, 1), (999, 50), ("x", 10)):
            patcher, src = _patch_source({"query_sector": {"data": _SECTOR_SENTIMENT}})
            with patcher:
                get_sector_sentiment(top_n=given)
            assert src.query_sector.call_args.kwargs["top_n"] == expected

    def test_offline_returns_error(self):
        """断线时保留错误码，不能返回成功空榜。"""
        patcher, _ = _patch_source({"query_sector": {"error": "QMT 未连接", "reason_code": "sector_source_unavailable"}})
        with patcher:
            assert get_sector_sentiment() == {"error": "QMT 未连接",
                                              "reason_code": "sector_source_unavailable", "direction": "top"}


# ── 8. get_macro_indicators ───────────────────────────────────────────

_MACRO_ROWS = [
    {"indicator": "cpi", "value": 0.5, "unit": "%", "period": "2026-07",
     "fetched_at": "2026-08-01 09:00:00"},
    {"indicator": "pmi", "value": 49.8, "unit": "", "period": "2026-07",
     "fetched_at": "2026-08-01 09:00:00"},
]


def _patch_db(rows):
    db = MagicMock()
    db.execute.return_value = rows
    return patch("client.services.local_db.get_db", return_value=db), db


class TestGetMacroIndicators:
    def test_missing_table_returns_empty(self):
        """〔发现 F-6〕无宏观数据 → data=[] / total=0，无 error / note

        对比 get_financial_data / get_calendar_events 会附 note 说明「可先触发采集」，
        本工具什么都不说，模型无法区分「未采集」与「采集了但没有」。
        """
        patcher, db = _patch_db([])
        with patcher:
            result = get_macro_indicators()
        assert result == {"data": [], "total": 0}

    def test_single_indicator_query(self):
        """指定 indicator → 按 period 倒序取 limit 条，参数绑定正确"""
        patcher, db = _patch_db(_MACRO_ROWS[:1])
        with patcher:
            result = get_macro_indicators(indicator="cpi", limit=3)
        assert result["total"] == 1
        assert result["data"][0]["indicator"] == "cpi"
        sql, params = db.execute.call_args[0]
        assert "WHERE indicator=%s" in sql
        assert "ORDER BY period DESC LIMIT %s" in sql
        assert params == ("cpi", 3)

    def test_no_indicator_returns_latest_per_indicator(self):
        """不传 indicator → 每个指标取最新一期（SQL 走 MAX(period) 子查询，无绑定参数）"""
        patcher, db = _patch_db(_MACRO_ROWS)
        with patcher:
            result = get_macro_indicators()
        assert result["total"] == 2
        sql = db.execute.call_args[0][0]
        assert "MAX(period)" in sql and "GROUP BY indicator" in sql
        assert len(db.execute.call_args[0]) == 1  # 未传 params

    def test_indicator_stripped(self):
        """indicator 前后空白被去掉"""
        patcher, db = _patch_db([])
        with patcher:
            get_macro_indicators(indicator="  lpr_1y  ")
        assert db.execute.call_args[0][1] == ("lpr_1y", 1)

    def test_limit_clamped(self):
        """limit 收敛到 1~30，非数字回落 1"""
        for given, expected in ((0, 1), (999, 30), ("abc", 1)):
            patcher, db = _patch_db([])
            with patcher:
                get_macro_indicators(indicator="cpi", limit=given)
            assert db.execute.call_args[0][1] == ("cpi", expected)


# ── 9. get_financial_data ─────────────────────────────────────────────

_FIN_ITEM = {
    "stock_code": "600519.SH", "report_date": "2026-06-30", "report_type": "Q2",
    "revenue": 8.9e10, "net_profit": 4.5e10, "roe": 17.2, "eps": 35.8,
}


class TestFinancialIndicators:
    @pytest.mark.parametrize("period", ["2026-09-29", "20260930", "最近"])
    def test_report_period_rejects_invalid_date(self, period: str) -> None:
        from client.services.stock_indicators import fin_base_stock_indicator_query
        result = fin_base_stock_indicator_query([{"symbols": ["600519.SH"], "metrics": ["revenue"],
                                                  "time": {"mode": "report_period", "end_date": period}}])
        assert result["status"] == "invalid_request"

    @pytest.mark.parametrize("in_database", [True, False])
    def test_lookup_matches_report_and_symbol(self, in_database: bool) -> None:
        """每股收益覆盖财务原值路径。营业收入原文核验由财报计算测试覆盖。"""
        from client.services.stock_indicators import fin_base_stock_indicator_query
        period = _FIN_ITEM["report_date"]
        proof = {"data": {"items": [{"title": "2026年半年度报告", "report_period": period,
                                     "date": "2026-08-28", "url": "原文"}]}}
        source = _source({"read_financial_period": [_FIN_ITEM]})
        with patch("client.services.stock_indicator_filings.query_stock_financial",
                   return_value={"items": [_FIN_ITEM] if in_database else []}) as query, patch(
                   "client.tools.deps._get_source", return_value=source), patch(
                   "client.services.stock_indicator_filings.lookup_disclosure_index", return_value=proof):
            result = fin_base_stock_indicator_query([{"symbols": ["600519.SH"], "metrics": ["eps_basic"],
                                                     "time": {"mode": "report_period", "end_date": period}}])
        query.assert_called_once_with("600519.SH", report_type="", report_period=period, include_provenance=True)
        assert result["results"][0]["value"] == _FIN_ITEM["eps"]
        if in_database:
            source.read_financial_period.assert_not_called()
        else:
            source.read_financial_period.assert_called_once_with("600519.SH", period)

    @pytest.mark.parametrize("code,quarter,expected", [("", "", 400), ("600519.SH", "H1", 400),
                                                       ("600519.SH", "Q2", 200), ("600519.SH", "", 200)])
    def test_financial_page_contract(self, code: str, quarter: str, expected: int) -> None:
        from flask import Flask
        from client.app.market_api import market_bp
        app = Flask(__name__)
        app.register_blueprint(market_bp, url_prefix="/api/local/market")
        with patch("client.services.financial_storage.query_stock_financial",
                   return_value={"items": [_FIN_ITEM], "total": 1}) as query:
            result = app.test_client().get("/api/local/market/financial", query_string={"code": code, "report_type": quarter}).get_json()
        assert result["code"] == expected
        if expected == 200:
            query.assert_called_once_with(code, report_type=quarter)
            assert result["data"] == [_FIN_ITEM] and result["total"] == 1
        else:
            query.assert_not_called()


# ── 10. get_calendar_events ───────────────────────────────────────────

_CAL_EVENTS = [
    {"event_date": "2026-09-18", "event_time": "02:00", "title": "FOMC 利率决议",
     "country": "美国", "category": "interest_rate", "importance": 3,
     "forecast_value": "5.00%", "actual_value": None, "previous_value": "4.75%"},
]


class TestGetCalendarEvents:
    def test_passthrough_and_text_importance(self):
        """importance=high → 3 传给存储层；data + total 透传"""
        with patch("client.services.calendar_storage.query_calendar_events",
                   return_value=_CAL_EVENTS) as q:
            result = get_calendar_events(days_ahead=60, importance="high")
        assert result["total"] == 1
        assert result["data"][0]["title"] == "FOMC 利率决议"
        assert q.call_args.kwargs == {"days_ahead": 60, "country": "",
                                      "importance": 3, "category": ""}

    def test_numeric_importance_passthrough(self):
        """importance="2" → 2"""
        with patch("client.services.calendar_storage.query_calendar_events",
                   return_value=[]) as q:
            get_calendar_events(importance="2")
        assert q.call_args.kwargs["importance"] == 2

    def test_unknown_importance_ignored(self):
        """〔发现 F-8〕无法识别的 importance 静默变成「不过滤」

        importance="urgent" 不是 high/medium/low 也不是数字 → importance_level=None，
        存储层于是返回全部重要性的事件；调用方以为按 important 过滤了。
        """
        with patch("client.services.calendar_storage.query_calendar_events",
                   return_value=_CAL_EVENTS) as q:
            result = get_calendar_events(importance="urgent")
        assert q.call_args.kwargs["importance"] is None
        assert "error" not in result

    def test_filters_stripped(self):
        """country/category 去空白后透传"""
        with patch("client.services.calendar_storage.query_calendar_events",
                   return_value=[]) as q:
            get_calendar_events(country=" 美国 ", category=" interest_rate ")
        assert q.call_args.kwargs["country"] == "美国"
        assert q.call_args.kwargs["category"] == "interest_rate"

    def test_days_ahead_clamped(self) -> None:
        """days_ahead 为 0 时只查当天，非数字使用既有默认值 30。"""
        for given, expected in ((0, 0), (-1, 0), (999, 120), ("abc", 30), (None, 30)):
            with patch("client.services.calendar_storage.query_calendar_events",
                       return_value=[]) as q:
                get_calendar_events(days_ahead=given)
            assert q.call_args.kwargs["days_ahead"] == expected

    def test_empty_returns_note(self):
        """无事件 → data=[] + total=0 + note"""
        with patch("client.services.calendar_storage.query_calendar_events",
                   return_value=[]):
            result = get_calendar_events()
        assert result == {"data": [], "total": 0,
                          "note": "暂无财经日历事件，可先触发采集"}


# ── 11. get_catalyst_events ───────────────────────────────────────────

_CAT_EVENTS = [
    {"event_date": "2026-10-15", "title": "三季度 GDP 公布", "category": "policy",
     "importance": 3, "impact": "影响顺周期板块", "ai_prompt": "分析影响"},
]


class TestGetCatalystEvents:
    def test_passthrough(self):
        """正常路径：days_ahead/importance 透传 + total"""
        with patch("client.services.catalyst_storage.query_catalyst_events",
                   return_value=_CAT_EVENTS) as q:
            result = get_catalyst_events(days_ahead=90, importance="medium")
        assert result["total"] == 1
        assert result["data"][0]["event_date"] == "2026-10-15"
        assert q.call_args.kwargs == {"days_ahead": 90, "importance": 2}

    def test_days_ahead_clamped(self):
        """days_ahead 收敛到 1~365，非数字回落 180"""
        for given, expected in ((0, 1), (999, 365), ("abc", 180)):
            with patch("client.services.catalyst_storage.query_catalyst_events",
                       return_value=[]) as q:
                get_catalyst_events(days_ahead=given)
            assert q.call_args.kwargs["days_ahead"] == expected

    def test_unknown_importance_ignored(self):
        """〔发现 F-8，同 calendar〕非法 importance 静默不过滤"""
        with patch("client.services.catalyst_storage.query_catalyst_events",
                   return_value=[]) as q:
            get_catalyst_events(importance="P0")
        assert q.call_args.kwargs["importance"] is None

    def test_empty_returns_note(self):
        """无催化剂 → data=[] + total=0 + note"""
        with patch("client.services.catalyst_storage.query_catalyst_events",
                   return_value=[]):
            result = get_catalyst_events()
        assert result == {"data": [], "total": 0,
                          "note": "暂无催化剂事件，可先触发采集"}
