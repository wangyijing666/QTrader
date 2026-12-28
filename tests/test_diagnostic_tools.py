"""近期能力工具化（spec 62）特征测试

覆盖 spec 62 新增的 4 个纯读 Action：
`get_morning_brief` / `get_news_sentiment` / `get_data_health` /
`get_system_health`。
（原第 5 个 `check_strategy_health` 已于 2026-09-24 随"参数优化 + 验证"整体下线。）

锁定的契约（spec 62 §2）：

- **纯读**：5 个工具都不写库、不触发采集、不发通知；
- **C3 结果预算**：单条结果 ≤ 14,400 字符（`client/app/chat_budget.py:25`）。
  序列化口径与 `client/app/chat_api.py:1109` 一致，即
  `json.dumps(..., ensure_ascii=False, default=str)`（**不是** Flask
  `jsonify` 的转义口径——转义会把中文放大到约 3 倍，两者不可混用）；
- **降级安全**：服务层报错 / 抛异常 / 无数据 → 结构化返回，不抛异常；
- **口径诚实**：新闻情绪保留 `basis` / `analyzed_ratio`；数据体检保留
  "只告知不补采"语义。

服务层依赖一律 monkeypatch，测试不碰 MySQL / 网络。
"""
from __future__ import annotations

import json

import pytest

pytestmark = pytest.mark.unit

from client.tools import manager

BUDGET = 14400  # chat_budget.DEFAULT_TOOL_RESULT_MAX_CHARS


def _size(obj) -> int:
    """按 chat_api 的真实口径量字符数（中文按 1 字符计）"""
    return len(json.dumps(obj, ensure_ascii=False, default=str))


def _fake_brief() -> dict:
    """合成一份与真实 `build_brief` 同形的晨报（122 个行业 ≈ 实测规模）

    真实实测（2026-09-24）：`ensure_ascii=False` 下 **17,885 字符**，
    其中 `sectors` 块 11,128（主要就是 `industries` 122 条）、`picks` 5,716
    —— 均超过 14,400 预算，故本 fixture 的规模必须贴近真实，否则
    裁剪断言会失去意义。
    """
    industries = [{"industry": f"测试行业{i:03d}", "change_pct": round(i * 0.01 - 1.2, 3),
                   "stocks": 40 + i % 7, "up_ratio": 0.51} for i in range(122)]
    picks = [{"stock_code": f"6000{i:02d}.SH", "stock_name": f"测试股票{i:02d}",
              "industry": f"测试行业{i:03d}", "score": round(2.5 - i * 0.03, 4),
              "momentum_pct": round(8.8 - i * 0.05, 4), "turnover": 1.23,
              "roe": 12.34, "volatility": 0.321}
             for i in range(30)]
    return {
        "date": "2026-09-23",
        "generated_at": "2026-09-24 08:45:00",
        "overview": {
            "date": "2026-09-23", "prev_date": "2026-09-22",
            "advancers": 880, "decliners": 4135, "flat": 85, "total": 5100,
            "median_change_pct": -1.088, "mean_change_pct": -1.234,
            "up_ratio": 0.1725, "total_amount_yi": 8123.45,
            "covered": 5100, "uncovered": 12, "flat_ratio": 0.0167,
            "suspicious": False, "data_warning": None,
            "note": "涨跌以当日收盘 vs 上一交易日收盘计；无前收（新股/停牌）不计入",
        },
        "sectors": {
            "date": "2026-09-23", "prev_date": "2026-09-22",
            "industries": industries, "count": len(industries),
            "top": industries[:20], "bottom": industries[-20:][::-1],
            "dropped": [], "min_stocks": 5,
            "note": "行业=东财二级；涨幅=行业内等权平均；样本<5 的行业已剔除",
        },
        "picks": {
            "date": "2026-09-23", "factors": ["momentum", "low_vol", "turnover", "roe"],
            "weights": {"momentum": 0.4, "low_vol": 0.2, "turnover": 0.2, "roe": 0.2},
            "picks": picks, "picks_total": len(picks), "universe": 5100,
            "industries": 28, "coverage": {"momentum": 0.91, "low_vol": 0.88},
            "excluded_no_industry": 0,
            "window": {"start": "2026-08-25", "end": "2026-09-23", "bars": 20},
            "disclaimer": "本晨报由规则化引擎生成，不构成投资建议",
            "note": "行业中性化多因子打分，非买入建议",
        },
        "freshness": {"expected_date": "2026-09-23", "summary": {"fresh": 6, "warn": 0}},
        "plans": ["600519.SH 止盈 1300 / 止损 1150"],
        "disclaimer": "本晨报由规则化引擎生成，不构成投资建议",
    }


def _fake_sentiment(code: str = "600519.SH") -> dict:
    return {
        "stock_code": code, "stock_name": "贵州茅台", "days": 7,
        "window_start": "2026-09-17", "news_count": 12,
        "positive": 2, "negative": 3, "neutral": 7,
        "analyzed": 5, "analyzed_ratio": 0.4167, "important": 1,
        "avg_score": -0.32, "score": -0.32, "basis": "llm_analyzed",
        "label": "slightly_bearish",
        "event_counts": {"reduce_holding": 3, "buyback": 1},
        "events_by_direction": {"positive": 1, "negative": 3},
        "top_events": [{"type": "reduce_holding", "label": "减持", "direction": "negative",
                        "evidence": "拟减持不超过2%", "title": "股东减持计划", "published_at": "2026-09-22"}],
        "note": "score 来自 LLM 已分析行或规则事件方向比；analyzed_ratio 为真实覆盖率",
    }


def _fake_events(code: str = "600519.SH") -> dict:
    return {
        "stock_code": code, "days": 7, "window_start": "2026-09-17",
        "events": [{"type": "reduce_holding", "label": "减持", "direction": "negative",
                    "evidence": f"原文片段{i}", "title": f"公告标题{i}"[:100],
                    "published_at": "2026-09-22", "is_important": 0} for i in range(50)],
        "count": 50, "event_counts": {"reduce_holding": 50},
        "note": "规则抽取（EVENT_RULES），evidence 为命中原文片段，可人工核对",
    }


def _fake_ranking() -> dict:
    return {
        "days": 7, "min_news": 3, "counted": 40, "skipped": 12,
        "bullish": [{"stock_code": f"0000{i:02d}.SZ", "stock_name": f"看多股{i}",
                     "score": 1.0, "label": "bullish", "basis": "llm_analyzed",
                     "news_count": 5, "analyzed_ratio": 1.0,
                     "event_counts": {"increase_holding": 5}} for i in range(10)],
        "bearish": [{"stock_code": f"6000{i:02d}.SH", "stock_name": f"看空股{i}",
                     "score": -1.0, "label": "bearish", "basis": "llm_analyzed",
                     "news_count": 8, "analyzed_ratio": 1.0,
                     "event_counts": {"reduce_holding": 8}} for i in range(10)],
        "note": "只统计窗口内新闻数 ≥ 3 的股票；skipped 即为被门槛排除的股票数",
    }


def _fake_gaps(has_gap: bool = True) -> dict:
    return {
        "checked_at": "2026-09-24 12:52:55", "expected_date": "2026-09-23",
        "has_gap": has_gap, "gap_count": 2 if has_gap else 0,
        "gaps": ([{"expected_date": "2026-09-24", "kind": "task", "last_date": "2026-09-23",
                   "message": "宏观经济数据采集缺 1 个交易日（2026-09-24），最后入库 2026-09-23",
                   "missing_count": 1, "missing_days": ["2026-09-24"],
                   "suggest": "到「定时任务」页触发「宏观经济数据采集」补齐",
                   "task_key": "macro", "task_name": "宏观经济数据采集", "truncated": False}]
                 if has_gap else []),
        "message": ("检测到 2 项数据待补充（软件关闭期间漏采），请到「定时任务」页手动触发采集补全。"
                    if has_gap else "数据完整"),
    }


def _fake_inventory() -> dict:
    return {
        "checked_at": "2026-09-24 12:52:55", "expected_date": "2026-09-23",
        "summary": {"total": 7, "fresh": 6, "warn": 1, "stale": 0, "idle": 0, "unknown": 0},
        "tasks": [{"task_key": f"t{i}", "task_name": f"采集任务{i}", "table": f"trade_t{i}",
                   "fresh_mode": "trade_day", "row_count": 200000 + i, "row_count_estimated": True,
                   "entity_count": 5100, "latest_date_rows": 5100, "latest_date_stocks": 5100,
                   "data_min_date": "2024-01-02", "data_max_date": "2026-09-23",
                   "last_success_at": "2026-09-23 15:30:00", "expected_date": "2026-09-23",
                   "fresh": "fresh", "lag_days": 0, "note": None, "error": None}
                  for i in range(7)],
    }


def _fake_history() -> list:
    return [{"id": i, "task_key": "kline", "task_name": "全市场日K采集",
             "status": "completed", "started_at": "2026-09-24 00:16:33",
             "finished_at": "2026-09-24 00:18:20", "result": {"written": 206670},
             "error": None} for i in range(20)]


def _fake_health() -> dict:
    items = [{"item": k, "label": k, "status": "ok", "value": "0ms", "detail": ""}
             for k in ("mysql", "qmt", "datasource", "scheduler", "data",
                       "alerts", "llm", "logs", "ws")]
    return {"checked_at": "2026-09-24 13:00:00", "overall": "ok",
            "summary": {"ok": 9, "warn": 0, "error": 0, "unknown": 0}, "items": items}


def _fake_alert_stats() -> dict:
    return {
        "counters": {"by_level": {"critical": 1, "fatal": 0, "info": 0, "warn": 1},
                     "failed": 2, "retried": 1, "sent": 0, "suppressed": 0},
        "info_buffer": 0,
        "pending": [{"ts": "2026-09-24 12:52:32", "level": "warn", "title": "数据补充告警"}],
        "fingerprints": [{"fingerprint": "0be2d3b6fb8c", "level": "warn",
                          "title": "数据补充告警", "count": 1, "pushed": False}],
    }


# ── 注册与 schema 契约 ────────────────────────────────────────────

NEW_TOOLS = ["get_morning_brief", "get_news_sentiment", "get_data_health",
             "get_system_health"]


class TestRegistration:
    @pytest.mark.parametrize("name", NEW_TOOLS)
    def test_registered(self, name):
        assert manager.has(name), f"{name} 未注册"

    @pytest.mark.parametrize("name", NEW_TOOLS)
    def test_has_params_with_description(self, name):
        props = manager.get_info(name)["args"]["properties"]
        assert props, f"{name} 没有任何参数（注解推导可能失效）"
        bad = [p for p, v in props.items() if not v.get("description")]
        assert not bad, f"{name} 缺少参数描述: {bad}"

    def test_data_health_desc_states_no_autofill(self):
        """spec 46 的设计：只告知不自动补采 —— 必须写进工具描述，否则模型会声称已补采"""
        desc = manager.get_info("get_data_health")["desc"]
        assert "只告知" in desc or "不自动补采" in desc or "不补采" in desc


# ── 工具 1：盘前晨报 ──────────────────────────────────────────────

class TestMorningBrief:
    def _patch(self, monkeypatch, brief=None, record=None):
        def fake_build(date=None, *a, **kw):
            if record is not None:
                record["date"] = date
            return brief if brief is not None else _fake_brief()

        monkeypatch.setattr("client.services.morning_brief.build_brief", fake_build)

    def test_digest_drops_full_industry_list(self, monkeypatch):
        """裁剪的核心：丢掉 sectors.industries（实测占 11,128 字符）"""
        self._patch(monkeypatch)
        from client.tools.diagnostic_tools import get_morning_brief

        data = get_morning_brief(scope="digest")["data"]
        assert "industries" not in data["sectors"], "digest 仍带全量行业列表"
        assert len(data["sectors"]["top"]) <= 10
        assert len(data["sectors"]["bottom"]) <= 10

    def test_digest_trims_picks(self, monkeypatch):
        self._patch(monkeypatch)
        from client.tools.diagnostic_tools import get_morning_brief

        data = get_morning_brief(scope="digest", top_n=5)["data"]
        assert len(data["picks"]["picks"]) == 5
        # 其余元信息（coverage/weights/window 等）必须保留，只裁列表
        assert data["picks"]["coverage"]
        assert data["picks"]["weights"]

    def test_digest_within_budget(self, monkeypatch):
        """C3：默认参数下不得超过 14,400 字符"""
        self._patch(monkeypatch)
        from client.tools.diagnostic_tools import get_morning_brief

        assert _size(get_morning_brief(scope="digest")) <= BUDGET

    def test_digest_under_half_of_full(self, monkeypatch):
        """裁剪有效性：digest 体积 < 全量的 50%"""
        self._patch(monkeypatch)
        from client.tools.diagnostic_tools import get_morning_brief

        full = _size(get_morning_brief(scope="full"))
        digest = _size(get_morning_brief(scope="digest"))
        assert digest < full * 0.5, f"digest={digest} full={full} 未有效裁剪"

    def test_full_scope_returns_everything(self, monkeypatch):
        self._patch(monkeypatch)
        from client.tools.diagnostic_tools import get_morning_brief

        data = get_morning_brief(scope="full")["data"]
        assert len(data["sectors"]["industries"]) == 122

    @pytest.mark.parametrize("scope,key", [("sectors", "industries"), ("picks", "picks")])
    def test_single_block_scope(self, monkeypatch, scope, key):
        self._patch(monkeypatch)
        from client.tools.diagnostic_tools import get_morning_brief

        out = get_morning_brief(scope=scope)
        assert "data" in out and out["data"] is not None

    def test_unknown_scope_returns_error(self, monkeypatch):
        self._patch(monkeypatch)
        from client.tools.diagnostic_tools import get_morning_brief

        assert "error" in get_morning_brief(scope="nope")

    def test_date_passed_through(self, monkeypatch):
        rec: dict = {}
        self._patch(monkeypatch, record=rec)
        from client.tools.diagnostic_tools import get_morning_brief

        get_morning_brief(date="2026-09-18", scope="digest")
        assert rec["date"] == "2026-09-18"

    def test_service_error_passthrough(self, monkeypatch):
        self._patch(monkeypatch, brief={"error": "找不到交易日", "date": None})
        from client.tools.diagnostic_tools import get_morning_brief

        out = get_morning_brief(scope="digest")
        assert "error" in out and "找不到交易日" in out["error"]

    def test_default_brief_reuses_the_public_report(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from datetime import date
        from unittest.mock import Mock

        from client.services import morning_brief, report_brief
        from client.tools.diagnostic_tools import get_morning_brief

        archive = {"trade_date": "2026-12-02", "market_as_of": "2026-12-01",
                   "rotation": {"trade_date": "2026-12-01", "status": "ready"}}
        public = Mock(return_value=archive)
        legacy = Mock(side_effect=AssertionError("正式晨报应走公开报表入口"))
        monkeypatch.setattr(report_brief, "build_report_brief", public)
        monkeypatch.setattr(morning_brief, "build_brief", legacy)

        assert get_morning_brief(date="2026-12-02") == {"data": archive}
        assert "error" in get_morning_brief(scope="plans")
        public.assert_called_once_with(date(2026, 12, 2), include_picks=False)
        legacy.assert_not_called()


# ── 工具 2：新闻情绪 ──────────────────────────────────────────────

class TestNewsSentiment:
    def _patch(self, monkeypatch, rec: dict):
        import client.services.news_events as ne

        monkeypatch.setattr(ne, "stock_sentiment",
                            lambda code, days=7, **kw: rec.update({"code": code, "days": days}) or _fake_sentiment(code))
        monkeypatch.setattr(ne, "stock_events",
                            lambda code, days=7, **kw: _fake_events(code))
        monkeypatch.setattr(ne, "sentiment_ranking",
                            lambda days=7, top_n=10, min_news=3, **kw: rec.update(
                                {"days": days, "top_n": top_n, "min_news": min_news}) or _fake_ranking())

    def test_auto_with_code_returns_stock(self, monkeypatch):
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_news_sentiment

        out = get_news_sentiment(code="600519")
        assert "error" not in out
        assert out["data"]["stock"]["stock_code"] == "600519.SH"  # 6 位自动补后缀
        assert "events" in out["data"]

    def test_auto_without_code_returns_ranking(self, monkeypatch):
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_news_sentiment

        out = get_news_sentiment()
        assert "bullish" in out["data"] and "bearish" in out["data"]

    def test_preserves_basis_and_coverage(self, monkeypatch):
        """口径诚实：basis / analyzed_ratio 不得被裁剪掉"""
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_news_sentiment

        stock = get_news_sentiment(code="600519.SH")["data"]["stock"]
        assert stock["basis"] == "llm_analyzed"
        assert stock["analyzed_ratio"] == pytest.approx(0.4167)

    def test_ranking_passes_thresholds(self, monkeypatch):
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_news_sentiment

        get_news_sentiment(days=14, top_n=5, min_news=4)
        assert rec == {"days": 14, "top_n": 5, "min_news": 4}

    @pytest.mark.parametrize("scope", ["sentiment", "events"])
    def test_stock_scope_requires_code(self, monkeypatch, scope):
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_news_sentiment

        assert "error" in get_news_sentiment(scope=scope)

    def test_unknown_scope_returns_error(self, monkeypatch):
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_news_sentiment

        assert "error" in get_news_sentiment(code="600519.SH", scope="nope")

    def test_events_capped_for_budget(self, monkeypatch):
        """服务层最多给 50 条事件（单条 ~250 字符），50 条可逼近/超预算 → 工具侧必须截断"""
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_news_sentiment

        data = get_news_sentiment(code="600519.SH", scope="events")["data"]
        assert len(data["events"]) <= 30
        assert data["count"] == 50, "count 应保留服务层的真实总数，便于模型知道被截断"

    def test_within_budget(self, monkeypatch):
        """50 条事件是最坏情况，仍须在预算内"""
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_news_sentiment

        assert _size(get_news_sentiment(code="600519.SH", scope="events")) <= BUDGET
        assert _size(get_news_sentiment()) <= BUDGET

    def test_service_error_passthrough(self, monkeypatch):
        import client.services.news_events as ne

        monkeypatch.setattr(ne, "stock_sentiment",
                            lambda code, days=7, **kw: {"stock_code": code, "error": "DB down"})
        monkeypatch.setattr(ne, "stock_events", lambda code, days=7, **kw: _fake_events(code))
        from client.tools.diagnostic_tools import get_news_sentiment

        out = get_news_sentiment(code="600519.SH")
        assert "error" in out and "DB down" in out["error"]


# ── 工具 3：数据体检 ──────────────────────────────────────────────

class TestDataHealth:
    def _patch(self, monkeypatch, rec: dict):
        monkeypatch.setattr("client.services.data_gap_alert.detect_data_gaps",
                            lambda *a, **kw: rec.update({"gaps": True}) or _fake_gaps())
        monkeypatch.setattr("client.services.data_inventory.build_inventory",
                            lambda *a, **kw: _fake_inventory())
        monkeypatch.setattr("client.services.task_history_storage.query_history",
                            lambda task_key=None, limit=50, **kw: rec.update(
                                {"task_key": task_key, "limit": limit}) or _fake_history())

    def test_all_returns_three_blocks(self, monkeypatch):
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_data_health

        data = get_data_health()["data"]
        assert set(data) == {"gaps", "inventory", "tasks"}

    @pytest.mark.parametrize("scope,key", [("gaps", "gaps"),
                                          ("inventory", "inventory"),
                                          ("tasks", "tasks")])
    def test_single_scope(self, monkeypatch, scope, key):
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_data_health

        out = get_data_health(scope=scope)
        assert "error" not in out
        assert key in (out["data"] if scope != "gaps" else out["data"])

    def test_note_states_no_autofill(self, monkeypatch):
        """必须让模型看到"只告知不补采"，避免它声称已补采"""
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_data_health

        out = get_data_health(scope="gaps")
        assert "补采" in out.get("note", "")

    def test_task_query_args_passed(self, monkeypatch):
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_data_health

        get_data_health(scope="tasks", task_key="kline", limit=5)
        assert rec["task_key"] == "kline" and rec["limit"] == 5

    def test_untouched_block_is_none(self, monkeypatch):
        """scope=gaps 时不应触发 inventory / history 查询（避免无谓冷路径开销）"""
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_data_health

        data = get_data_health(scope="gaps")["data"]
        assert "inventory" not in data and "tasks" not in data

    def test_unknown_scope_returns_error(self, monkeypatch):
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_data_health

        assert "error" in get_data_health(scope="nope")

    def test_block_failure_does_not_break_others(self, monkeypatch):
        """单块失败降级：inventory 抛异常不影响 gaps / tasks"""
        rec: dict = {}
        self._patch(monkeypatch, rec)

        def boom(*a, **kw):
            raise RuntimeError("inventory boom")

        monkeypatch.setattr("client.services.data_inventory.build_inventory", boom)
        from client.tools.diagnostic_tools import get_data_health

        data = get_data_health()["data"]
        assert "error" in data["inventory"]
        assert "has_gap" in data["gaps"]
        assert isinstance(data["tasks"], list)

    def test_within_budget(self, monkeypatch):
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_data_health

        assert _size(get_data_health()) <= BUDGET


# ── 工具 4：系统体检 ──────────────────────────────────────────────

class TestSystemHealth:
    def _patch(self, monkeypatch, rec: dict):
        def fake_check(probes=None, now=None):
            rec["check_args"] = (probes, now)
            return _fake_health()

        monkeypatch.setattr("client.services.system_health.check_health", fake_check)
        monkeypatch.setattr("client.services.alert_router.get_stats",
                            lambda: rec.update({"stats": True}) or _fake_alert_stats())

    def test_all_has_overall_and_alerts(self, monkeypatch):
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_system_health

        data = get_system_health()["data"]
        assert data["overall"] == "ok"
        assert len(data["items"]) == 9
        assert "pending" in data["alerts"]

    def test_probes_scope_skips_alerts(self, monkeypatch):
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_system_health

        data = get_system_health(scope="probes")["data"]
        assert data["overall"] == "ok"
        assert "stats" not in rec, "scope=probes 不该读告警统计"

    def test_alerts_scope_skips_probes(self, monkeypatch):
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_system_health

        data = get_system_health(scope="alerts")["data"]
        assert "counters" in data
        assert "check_args" not in rec, "scope=alerts 不该触发体检探测"

    def test_probes_called_without_side_effect_overrides(self, monkeypatch):
        """spec 53：探测点纯观察 —— 必须以缺省 PROBES 执行（不注入、不初始化别的模块）"""
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_system_health

        get_system_health()
        assert rec["check_args"] == (None, None)

    def test_unknown_scope_returns_error(self, monkeypatch):
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_system_health

        assert "error" in get_system_health(scope="nope")

    def test_within_budget(self, monkeypatch):
        rec: dict = {}
        self._patch(monkeypatch, rec)
        from client.tools.diagnostic_tools import get_system_health

        assert _size(get_system_health()) <= BUDGET
