"""新闻事件抽取与情绪聚合测试（spec 56）

覆盖：
- `extract_events` 纯函数：利好/利空/中性、同义词归一、同 type 只出一次、
  金额归一化（亿/万）、百分比、evidence 原文片段、空文本不抛
- `stock_sentiment`：basis 三态（llm_analyzed / rule_events / insufficient_data）、
  label 阈值边界、analyzed_ratio 如实、无新闻不报错
- `sentiment_ranking`：min_news 门槛与 skipped 计数、多空两侧
- `stock_events`：事件列表与计数
- API 三端点 + 缺 code 400 + **create_app 真实装配断言**（防"写了没接线"）
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from client.services import news_events as ne

pytestmark = pytest.mark.unit


def _now():
    return datetime.now()


def _news(code="600519.SH", name="贵州茅台", title="", summary="", sentiment="neutral",
          score=None, important=0, days_ago=0):
    return {"stock_code": code, "stock_name": name, "title": title, "summary": summary,
            "sentiment": sentiment, "sentiment_score": score, "is_important": important,
            "published_at": _now() - timedelta(days=days_ago)}


# ── 事件抽取（纯函数） ───────────────────────────────


class TestExtractEvents:
    def test_利好_回购与金额(self):
        evs = ne.extract_events("公司拟回购不超过 3.5亿元股份")
        types = {e["type"]: e for e in evs}
        assert "buyback" in types
        assert types["buyback"]["direction"] == "positive"
        assert types["buyback"]["numbers"]["amount_yi"] == pytest.approx(3.5)

    def test_金额万元归一化(self):
        evs = ne.extract_events("拟回购 8000万元")
        assert evs[0]["numbers"]["amount_yi"] == pytest.approx(0.8)

    def test_利空_减持(self):
        evs = ne.extract_events("控股股东拟减持不超过 2% 股份")
        assert evs[0]["type"] == "reduce_holding"
        assert evs[0]["direction"] == "negative"
        assert evs[0]["numbers"]["pct"] == pytest.approx(2.0)

    def test_利空_立案与商誉(self):
        types = {e["type"] for e in ne.extract_events("因涉嫌信息披露违规被立案，并计提商誉减值")}
        assert "violation" in types and "goodwill" in types

    def test_同义词归一到同一type(self):
        for text in ("预计业绩预增 50%", "净利润增长 30%", "成功扭亏为盈"):
            evs = ne.extract_events(text)
            assert any(e["type"] == "earnings_up" for e in evs), text

    def test_同type只出一次(self):
        evs = ne.extract_events("公司回购，同时公告回购进展，回购金额 1亿元")
        assert [e["type"] for e in evs].count("buyback") == 1

    def test_中性文本无事件(self):
        assert ne.extract_events("公司召开年度股东大会") == []

    def test_股权变动_H股好仓(self):
        """实测召回缺口：最近的非中性新闻大量是「XX 在 YY 的 H 股好仓比例下降」"""
        down = ne.extract_events("摩根大通在潍柴动力的H股好仓比例下降0.77%至7.80%")
        assert down[0]["type"] == "stake_down" and down[0]["direction"] == "negative"
        up = ne.extract_events("贝莱德在美的集团的H股好仓比例上升至6.1%")
        assert up[0]["type"] == "stake_up" and up[0]["direction"] == "positive"

    def test_evidence是原文片段(self):
        evs = ne.extract_events("公司拟回购不超过 3.5亿元股份")
        assert "回购" in evs[0]["evidence"]

    @pytest.mark.parametrize("text", ["", None, "   "])
    def test_空文本不抛(self, text):
        assert ne.extract_events(text) == []


# ── 个股情绪聚合 ─────────────────────────────────────


def _q(rows):
    return lambda *a, **k: rows


class TestStockSentiment:
    def test_basis_llm_analyzed(self):
        rows = [_news(score=0.8, sentiment="positive"), _news(score=0.6, sentiment="positive"),
                _news(score=0.1), _news(score=0.0), _news(score=-0.05)]
        r = ne.stock_sentiment("600519.SH", query_fn=_q(rows))
        assert r["basis"] == "llm_analyzed"
        assert r["score"] == pytest.approx(0.29, abs=0.01)
        assert r["label"] == "slightly_bullish"      # 0.1 ≤ 0.29 < 0.3
        assert r["analyzed_ratio"] == 1.0

    def test_basis_rule_events_当分析不足(self):
        """只有 2 条有分数（< MIN_ANALYZED=3）→ 退回规则事件口径"""
        rows = [_news(title="控股股东拟减持 2%", sentiment="negative", score=-0.5),
                _news(title="公司拟回购 1亿元", sentiment="positive", score=0.5),
                _news(title="中标重大项目", sentiment="neutral"),
                _news(title="收到问询函", sentiment="neutral")]
        r = ne.stock_sentiment("600519.SH", query_fn=_q(rows))
        assert r["basis"] == "rule_events"
        # 规则事件：pos = buyback + win_bid = 2；neg = reduce_holding + inquiry = 2 → 0
        assert r["score"] == 0.0
        assert r["analyzed_ratio"] == pytest.approx(0.5)
        assert r["event_counts"]["buyback"] == 1

    def test_basis_insufficient_data(self):
        r = ne.stock_sentiment("600519.SH", query_fn=_q([_news(title="股东大会")]))
        assert r["basis"] == "insufficient_data" and r["score"] == 0.0
        assert r["label"] == "neutral"

    @pytest.mark.parametrize("score,label", [
        (0.5, "bullish"), (0.3, "bullish"), (0.29, "slightly_bullish"),
        (0.1, "slightly_bullish"), (0.09, "neutral"), (0.0, "neutral"),
        (-0.09, "neutral"), (-0.1, "slightly_bearish"), (-0.3, "bearish"),
    ])
    def test_label阈值边界(self, score, label):
        rows = [_news(score=score) for _ in range(4)]
        assert ne.stock_sentiment("600519.SH", query_fn=_q(rows))["label"] == label

    def test_无新闻不报错(self):
        r = ne.stock_sentiment("000000.SZ", query_fn=_q([]))
        assert r["news_count"] == 0 and r["score"] == 0.0
        assert r["analyzed_ratio"] == 0.0 and r["top_events"] == []

    def test_计数与重要标记(self):
        rows = [_news(sentiment="positive"), _news(sentiment="negative"),
                _news(sentiment="negative"), _news(important=1)]
        r = ne.stock_sentiment("600519.SH", query_fn=_q(rows))
        assert (r["positive"], r["negative"], r["neutral"]) == (1, 2, 1)
        assert r["important"] == 1

    def test_查询异常如实返回(self):
        def _boom(*a, **k):
            raise RuntimeError("db down")
        assert "error" in ne.stock_sentiment("600519.SH", query_fn=_boom)

    def test_top_events带原始标题(self):
        rows = [_news(title="公司拟回购不超过 3.5亿元股份")]
        r = ne.stock_sentiment("600519.SH", query_fn=_q(rows))
        assert r["top_events"][0]["type"] == "buyback"
        assert "回购" in r["top_events"][0]["title"]

    def test_note声明覆盖率局限(self):
        r = ne.stock_sentiment("600519.SH", query_fn=_q([_news(score=0.5)] * 4))
        assert "24%" in r["note"] and "analyzed_ratio" in r["note"]


# ── 榜单 ─────────────────────────────────────────────


class TestRanking:
    def test_门槛与skipped(self):
        rows = ([_news(code="A1", score=0.9)] * 4 +          # 4 条 → 计入
                [_news(code="B1", score=-0.9)] * 3 +         # 3 条 → 计入
                [_news(code="C1", score=0.5)] * 2)           # 2 条 → 被门槛排除
        r = ne.sentiment_ranking(days=7, min_news=3, query_fn=_q(rows))
        assert r["counted"] == 2 and r["skipped"] == 1
        assert r["bullish"][0]["stock_code"] == "A1"
        assert r["bearish"][0]["stock_code"] == "B1"

    def test_多空两侧不重叠(self):
        rows = [_news(code=f"S{i}", score=(0.9 - i * 0.3)) for i in range(4) for _ in range(3)]
        r = ne.sentiment_ranking(days=7, top_n=1, min_news=3, query_fn=_q(rows))
        bull = {x["stock_code"] for x in r["bullish"]}
        bear = {x["stock_code"] for x in r["bearish"]}
        assert not (bull & bear)

    def test_查询异常返回error(self):
        def _boom(*a, **k):
            raise RuntimeError("x")
        assert "error" in ne.sentiment_ranking(query_fn=_boom)


# ── 事件列表 ─────────────────────────────────────────


class TestStockEvents:
    def test_事件列表与计数(self):
        rows = [_news(title="拟回购 1亿元"), _news(title="股东拟减持 3%"),
                _news(title="无事件标题")]
        r = ne.stock_events("600519.SH", query_fn=_q(rows))
        assert r["count"] == 2
        assert r["event_counts"] == {"buyback": 1, "reduce_holding": 1}
        assert "evidence" in r["events"][0]

    def test_空新闻(self):
        r = ne.stock_events("600519.SH", query_fn=_q([]))
        assert r["count"] == 0 and r["events"] == []


# ── API ──────────────────────────────────────────────


class TestApi:
    @pytest.fixture
    def client(self):
        from flask import Flask

        from client.app.news_event_api import news_event_bp
        app = Flask(__name__)
        app.register_blueprint(news_event_bp, url_prefix="/api/local/news")
        app.config["TESTING"] = True
        return app.test_client()

    def test_sentiment端点(self, client, monkeypatch):
        monkeypatch.setattr(ne, "stock_sentiment",
                            lambda code, days=7, **k: {"stock_code": code, "score": 0.2})
        r = client.get("/api/local/news/sentiment?code=600519.SH&days=7")
        assert r.status_code == 200
        assert r.get_json()["data"]["score"] == 0.2

    def test_events端点(self, client, monkeypatch):
        monkeypatch.setattr(ne, "stock_events",
                            lambda code, days=7, **k: {"stock_code": code, "count": 1})
        assert client.get("/api/local/news/events?code=600519.SH").status_code == 200

    def test_ranking端点(self, client, monkeypatch):
        monkeypatch.setattr(ne, "sentiment_ranking",
                            lambda days=7, top_n=10, min_news=3, **k: {"counted": 5})
        r = client.get("/api/local/news/ranking?days=7&top_n=5")
        assert r.status_code == 200
        assert r.get_json()["data"]["counted"] == 5

    def test_缺code返回400(self, client):
        assert client.get("/api/local/news/sentiment").status_code == 400
        assert client.get("/api/local/news/events").status_code == 400

    def test_蓝图已在create_app注册(self):
        """防"写了 API 却忘记接线"（55-SPEC 踩过：真实服务 404/405）"""
        from client.app.server import create_app

        app = create_app()
        rules = {str(r) for r in app.url_map.iter_rules()}
        for path in ("/api/local/news/sentiment", "/api/local/news/events",
                     "/api/local/news/ranking"):
            assert path in rules, f"{path} 未在 create_app 中注册"
