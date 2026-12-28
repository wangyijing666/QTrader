"""
分时走势分析（07-02-SPEC）测试

被测：client/services/intraday_analysis.py

覆盖契约要点：
- session 判定（盘中 / 收盘）
- 倾向首行解析（格式容错，异常置 None 不崩）
- 日K 列式 → daily_metrics 行式 字段映射
- 新闻窗口过滤（最近 2 交易日近似 + ≤8 条）
- analyze_intraday：LLM 可注入、降级、盘中语义（不称"尾盘"）、分时缺失仍出结论
"""
import pytest
pytestmark = pytest.mark.unit


# ── 数据构造 ──

def _kline(n: int = 90) -> dict:
    """列式日K（DataSource.get_kline 返回结构），升序"""
    close = [10.0 + i * 0.01 for i in range(n)]
    return {
        "dates": [f"2026{(i // 28) + 1:02d}{(i % 28) + 1:02d}" for i in range(n)],
        "open": [c - 0.05 for c in close],
        "high": [c + 0.10 for c in close],
        "low": [c - 0.10 for c in close],
        "close": close,
        "volume": [10000.0] * n,
        "amount": [100000.0] * n,
    }


def _intraday(n: int = 60, pre_close: float = 10.0, last_hhmm: str = "1035") -> dict:
    """分时（DataSource.get_intraday 返回结构）"""
    times, prices, avg, vols, amts = [], [], [], [], []
    hh, mm = 9, 31
    for i in range(n):
        times.append(f"{hh:02d}{mm:02d}")
        prices.append(pre_close + i * 0.01)
        avg.append(pre_close + i * 0.005)
        vols.append(100.0)
        amts.append(1000.0)
        mm += 1
        if mm >= 60:
            hh, mm = hh + 1, 0
    times[-1] = last_hhmm
    return {
        "pre_close": pre_close,
        "times": times,
        "prices": prices,
        "avg_prices": avg,
        "volumes": vols,
        "amounts": amts,
        "seed_prices": [],
    }


def _quote() -> dict:
    return {
        "code": "600519.SH", "name": "贵州茅台",
        "last_price": 10.6, "last_close": 10.0, "change_pct": 6.0,
        "turnover_rate": 1.2, "amount": 3.5e8, "volume": 1.0e6,
        "high": 10.7, "low": 10.1, "open": 10.05,
    }


class FakeSource:
    """注入用数据源替身"""

    def __init__(self, intraday=None, kline=None, quote=None, five_day=None):
        self._intraday = intraday
        self._kline = kline
        self._quote = quote
        self._five_day = five_day

    def get_intraday(self, code, use_db_cache=True):
        return self._intraday

    def get_kline(self, code, period="1d", count=100, dividend_type=None):
        return self._kline

    def get_realtime_quote(self, code):
        return self._quote

    def get_5day_intraday(self, code):
        return self._five_day


def _fake_llm(text: str):
    """固定返回文本、并收集入参的 fake llm_call"""
    captured = []

    def _call(system: str, user: str, **kw) -> str:
        captured.append((system, user))
        return text

    _call.captured = captured
    return _call


# ── session 判定 ──

class TestSessionOf:
    def test_morning_is_intraday(self):
        from client.services.intraday_analysis import _session_of
        assert _session_of("1035") == "intraday"

    def test_afternoon_before_close_is_intraday(self):
        from client.services.intraday_analysis import _session_of
        assert _session_of("1459") == "intraday"

    def test_close_is_closed(self):
        from client.services.intraday_analysis import _session_of
        assert _session_of("1500") == "closed"

    def test_late_is_closed(self):
        from client.services.intraday_analysis import _session_of
        assert _session_of("1530") == "closed"

    def test_unknown_defaults_intraday(self):
        from client.services.intraday_analysis import _session_of
        assert _session_of(None) == "intraday"


# ── 倾向解析 ──

class TestParseVerdict:
    def test_strong(self):
        from client.services.intraday_analysis import _parse_verdict
        assert _parse_verdict("倾向：偏强\n\n一、走势形态\n...") == "偏强"

    def test_weak(self):
        from client.services.intraday_analysis import _parse_verdict
        assert _parse_verdict("倾向：偏弱\n...") == "偏弱"

    def test_neutral(self):
        from client.services.intraday_analysis import _parse_verdict
        assert _parse_verdict("倾向：中性\n...") == "中性"

    def test_missing_line_is_none(self):
        from client.services.intraday_analysis import _parse_verdict
        assert _parse_verdict("一、走势形态\n今日走高") is None

    def test_empty_is_none(self):
        from client.services.intraday_analysis import _parse_verdict
        assert _parse_verdict("") is None
        assert _parse_verdict(None) is None

    def test_illegal_word_is_none(self):
        from client.services.intraday_analysis import _parse_verdict
        assert _parse_verdict("倾向：看多\n...") is None


# ── 日K 列式 → 行式 ──

class TestToDailyBars:
    def test_field_mapping(self):
        from client.services.intraday_analysis import _to_daily_bars
        bars = _to_daily_bars(_kline(5))
        assert len(bars) == 5
        b = bars[-1]
        assert b["close_price"] == pytest.approx(10.04)
        assert b["open_price"] == pytest.approx(9.99)
        assert b["high_price"] == pytest.approx(10.14)
        assert b["low_price"] == pytest.approx(9.94)
        assert b["volume"] == 10000.0

    def test_empty(self):
        from client.services.intraday_analysis import _to_daily_bars
        assert _to_daily_bars({}) == []
        assert _to_daily_bars(None) == []


# ── 新闻窗口 ──

class TestSelectNews:
    def _items(self):
        return [
            {"title": "今日利好", "publish_time": "2026-09-29 10:00:00", "sentiment": "bullish"},
            {"title": "昨日公告", "publish_time": "2026-09-28 15:00:00", "sentiment": "neutral"},
            {"title": "上周旧闻", "publish_time": "2026-09-20 09:00:00", "sentiment": "bearish"},
            {"title": "今日午间", "publish_time": "2026-09-29 12:30:00", "sentiment": "bullish"},
        ]

    def test_old_news_filtered(self):
        from client.services.intraday_analysis import _select_news
        from datetime import date
        picked = _select_news(self._items(), today=date(2026, 9, 29), days=2, limit=8)
        titles = [n["title"] for n in picked]
        assert "上周旧闻" not in titles
        assert "今日利好" in titles

    def test_limit_applied(self):
        from client.services.intraday_analysis import _select_news
        from datetime import date
        many = [{"title": f"n{i}", "publish_time": "2026-09-29 10:00:00", "sentiment": "neutral"}
                for i in range(20)]
        picked = _select_news(many, today=date(2026, 9, 29), days=2, limit=8)
        assert len(picked) == 8

    def test_missing_time_kept(self):
        """无发布时间不因过滤丢弃（缺时间视为未知，保留待 LLM 判断）"""
        from client.services.intraday_analysis import _select_news
        from datetime import date
        picked = _select_news([{"title": "无时间", "publish_time": None}],
                              today=date(2026, 9, 29), days=2, limit=8)
        assert len(picked) == 1


# ── analyze_intraday 主流程 ──

class TestAnalyzeIntraday:
    _TEXT = ("倾向：偏强\n\n一、走势形态\n高开高走，最高 10.6 出现在 10:20（+6.0%）。\n\n"
             "二、量能特征\n放量拉升，量比 1.8。\n\n三、消息面\n暂无有效消息面信息。\n\n"
             "四、结论\n日内偏强。截至 10:35，盘中结论会变，仅供当日交易参考。")

    def _src(self, **kw):
        return FakeSource(
            intraday=kw.get("intraday", _intraday()),
            kline=kw.get("kline", _kline()),
            quote=kw.get("quote", _quote()),
        )

    def test_happy_path(self):
        from client.services.intraday_analysis import analyze_intraday
        llm = _fake_llm(self._TEXT)
        r = analyze_intraday("600519", source=self._src(), llm_call=llm,
                             news_loader=lambda code: [], today=None)
        assert r["available"] is True
        assert r["session"] == "intraday"
        assert r["verdict"] == "偏强"
        assert "倾向：偏强" in r["text"]
        assert r["as_of"]  # 有截至时间
        assert r["code"]

    def test_llm_unavailable_degrades(self):
        """LLM 返回空串（未配置/失败）→ available=False, text='', 不抛"""
        from client.services.intraday_analysis import analyze_intraday
        r = analyze_intraday("600519", source=self._src(), llm_call=lambda s, u, **kw: "",
                             news_loader=lambda code: [], today=None)
        assert r["available"] is False
        assert r["text"] == ""
        assert r["verdict"] is None

    def test_intraday_prompt_has_no_tail_wording(self):
        """盘中 prompt 不得出现'尾盘'（应表述为'最近 30 分钟'）"""
        from client.services.intraday_analysis import analyze_intraday
        llm = _fake_llm(self._TEXT)
        analyze_intraday("600519", source=self._src(), llm_call=llm,
                         news_loader=lambda code: [], today=None)
        _, user = llm.captured[-1]
        assert "尾盘" not in user

    def test_closed_session_prompt_uses_tail_wording(self):
        """收盘后（最后分时 15:00）可用'尾盘'"""
        from client.services.intraday_analysis import analyze_intraday
        llm = _fake_llm(self._TEXT)
        r = analyze_intraday("600519", source=self._src(intraday=_intraday(last_hhmm="1500")),
                             llm_call=llm, news_loader=lambda code: [], today=None)
        assert r["session"] == "closed"
        _, user = llm.captured[-1]
        assert "尾盘" in user

    def test_missing_intraday_still_concludes(self):
        """分时缺失（停牌/无数据）仍按日K+行情出结论；session 按当前时间判定"""
        from client.services.intraday_analysis import analyze_intraday
        llm = _fake_llm(self._TEXT)
        r = analyze_intraday("600519", source=self._src(intraday=None),
                             llm_call=llm, news_loader=lambda code: [], today=None)
        assert r["available"] is True
        assert r["session"] in ("intraday", "closed")
        assert r["as_of"]   # 无分时时用当前时间兜底，仍有截至时间

    def test_default_llm_disables_reasoning_fallback(self, monkeypatch):
        """默认 LLM 调用须给足 token 且禁用思考兜底（防英文思考过程被当答案）"""
        import client.services.intraday_analysis as ia
        captured = {}

        def _fake(system, user, **kw):
            captured.update(kw)
            return self._TEXT

        monkeypatch.setattr('client.services.llm_client.call_llm', _fake)
        ia.analyze_intraday("600519", source=self._src(),
                            news_loader=lambda code: [], today=None)
        assert captured.get("fallback_to_reasoning") is False
        assert captured.get("max_tokens", 0) >= 2048

    def test_disclaimer_matches_session(self):
        """收盘后不该写'盘中结论会变'（当日已定型）；盘中必须写"""
        from client.services.intraday_analysis import analyze_intraday
        llm_open = _fake_llm(self._TEXT)
        analyze_intraday("600519", source=self._src(), llm_call=llm_open,
                         news_loader=lambda c: [], today=None)
        assert "盘中结论会变" in llm_open.captured[-1][0]

        llm_closed = _fake_llm(self._TEXT)
        analyze_intraday("600519", source=self._src(intraday=_intraday(last_hhmm="1500")),
                         llm_call=llm_closed, news_loader=lambda c: [], today=None)
        assert "盘中结论会变" not in llm_closed.captured[-1][0]
        assert "已收盘" in llm_closed.captured[-1][0]

    def test_news_injected_into_prompt(self):
        """新闻标题进入 prompt（供 LLM 判断），且带时间"""
        from client.services.intraday_analysis import analyze_intraday
        from datetime import date
        llm = _fake_llm(self._TEXT)
        news = [{"title": "公司中标大单", "publish_time": "2026-09-29 09:00:00", "sentiment": "bullish"}]
        analyze_intraday("600519", source=self._src(), llm_call=llm,
                         news_loader=lambda code: news, today=date(2026, 9, 29))
        _, user = llm.captured[-1]
        assert "公司中标大单" in user
        assert "2026-09-29" in user

    def test_prompt_contains_constraints(self):
        """prompt 必须含'不得编造'与'仅供当日交易参考'约束"""
        from client.services.intraday_analysis import analyze_intraday
        llm = _fake_llm(self._TEXT)
        analyze_intraday("600519", source=self._src(), llm_call=llm,
                         news_loader=lambda code: [], today=None)
        system, user = llm.captured[-1]
        joined = system + user
        assert "编造" in joined
        assert "仅供" in joined


# ── API 接线 ─────────────────────────────────────────

@pytest.mark.integration
class TestApi:
    def _client(self):
        from flask import Flask
        from client.app.market_api import market_bp
        app = Flask(__name__)
        app.register_blueprint(market_bp, url_prefix="/api/local/market")
        return app.test_client()

    def test_蓝图已在create_app注册(self):
        """回归：写完 API 必须真的挂到 create_app 上，否则前端 404"""
        from client.app.server import create_app
        app = create_app()
        rules = {str(r) for r in app.url_map.iter_rules()}
        assert "/api/local/market/intraday-analysis" in rules

    def test_GET_200(self, monkeypatch):
        import client.services.intraday_analysis as ia
        monkeypatch.setattr(ia, "analyze_intraday",
                            lambda code: {"code": code, "available": True, "text": "x",
                                          "verdict": "偏强", "session": "intraday",
                                          "as_of": "2026-09-29 10:35", "metrics": {}})
        r = self._client().get("/api/local/market/intraday-analysis?code=600519")
        assert r.status_code == 200
        assert r.get_json()["data"]["verdict"] == "偏强"

    def test_缺code返回400(self):
        r = self._client().get("/api/local/market/intraday-analysis")
        assert r.status_code == 400
