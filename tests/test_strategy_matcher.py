"""模拟盘 AI 策略匹配服务测试（spec 67）

覆盖 recommend_strategies：注入 fake llm_call 与 fake build_snapshot，
验证 score 降序 / top_n 截断 / name 补齐 / 非法 key 丢弃 / score 归一化 /
空结果 / 非 JSON 上抛 / 特征不足上抛。不连真实 LLM 与 MySQL。
"""
import pytest

pytestmark = pytest.mark.unit

from client.services import strategy_matcher as sm

SNAPSHOT = {
    "stock_code": "600519.SH", "close": 1500.0, "change_pct": 1.2,
    "trend": "up",
    "market_env": {"label": "趋势市", "trending_ratio": 40, "avg_adx": 28},
    "factors": {"rsi": 62.0, "adx": 30.0},
    "percentiles": {"rsi": 70, "adx": 80},
    "patterns": {"锤子线": 60},
}


def _patch_snapshot(monkeypatch):
    """把 build_snapshot 换成返回固定快照（stock_code 取入参）"""
    monkeypatch.setattr(sm, "build_snapshot",
                        lambda code, *a, **k: dict(SNAPSHOT, stock_code=code))


def test_recommend_sorts_truncates_fills_name(monkeypatch):
    """score 降序 + top_n 截断 + 补中文名"""
    _patch_snapshot(monkeypatch)

    def llm(system, user):
        return {"market_view": "趋势向上", "recommended": [
            {"strategy_key": "rsi-14", "score": 60, "reason": "震荡回归"},
            {"strategy_key": "macd-cross", "score": 90, "reason": "趋势共振"},
            {"strategy_key": "donchian-channel", "score": 75, "reason": "突破"},
        ]}

    r = sm.recommend_strategies("600519", top_n=2, llm_call=llm)
    assert r["stock_code"] == "600519.SH"
    assert r["market_view"] == "趋势向上"
    recs = r["recommendations"]
    assert [x["strategy_key"] for x in recs] == ["macd-cross", "donchian-channel"]
    assert recs[0]["name"] and recs[0]["score"] == 90
    assert recs[0]["reason"] == "趋势共振"


def test_invalid_key_dropped(monkeypatch):
    """不在策略库中的 strategy_key 被丢弃"""
    _patch_snapshot(monkeypatch)

    def llm(system, user):
        return {"recommended": [
            {"strategy_key": "no-such-strategy", "score": 99, "reason": "x"},
            {"strategy_key": "rsi-14", "score": 50, "reason": "y"},
        ]}

    r = sm.recommend_strategies("600519", llm_call=llm)
    assert [x["strategy_key"] for x in r["recommendations"]] == ["rsi-14"]


def test_score_clamped_and_coerced(monkeypatch):
    """score 越界钳制到 0-100；字符串数字转 int；非数丢弃"""
    _patch_snapshot(monkeypatch)

    def llm(system, user):
        return {"recommended": [
            {"strategy_key": "rsi-14", "score": 150, "reason": "y"},
            {"strategy_key": "kdj", "score": "40", "reason": "z"},
            {"strategy_key": "cci", "score": "abc", "reason": "w"},
        ]}

    r = sm.recommend_strategies("600519", llm_call=llm)
    scores = {x["strategy_key"]: x["score"] for x in r["recommendations"]}
    assert scores["rsi-14"] == 100
    assert scores["kdj"] == 40
    assert "cci" not in scores   # 非数丢弃


def test_empty_recommended(monkeypatch):
    """LLM 返回空 recommended → 空列表（不报错）"""
    _patch_snapshot(monkeypatch)
    r = sm.recommend_strategies("600519", llm_call=lambda s, u: {"recommended": []})
    assert r["recommendations"] == []


def test_non_json_raises(monkeypatch):
    """LLM 输出不含 JSON → ValueError 上抛"""
    _patch_snapshot(monkeypatch)

    def llm(system, user):
        raise ValueError("LLM 输出不含 JSON 对象")

    with pytest.raises(ValueError):
        sm.recommend_strategies("600519", llm_call=llm)


def test_snapshot_value_error_propagates(monkeypatch):
    """特征不足（build_snapshot 抛 ValueError）→ 上抛"""
    def boom(code, *a, **k):
        raise ValueError("K 线数据不足（需要 ≥30 根）: 600519.SH")

    monkeypatch.setattr(sm, "build_snapshot", boom)
    with pytest.raises(ValueError):
        sm.recommend_strategies("600519", llm_call=lambda s, u: {})


def test_prompt_contains_candidate_keys(monkeypatch):
    """user prompt 含候选策略清单（key/name）与股票特征"""
    _patch_snapshot(monkeypatch)
    captured = {}

    def llm(system, user):
        captured["system"] = system
        captured["user"] = user
        return {"recommended": []}

    sm.recommend_strategies("600519", llm_call=llm)
    assert "rsi-14" in captured["user"] and "donchian-channel" in captured["user"]
    assert "600519.SH" in captured["user"]
    assert "JSON" in captured["system"]


def test_default_llm_uses_large_max_tokens(monkeypatch):
    """默认 llm_call 用 max_tokens=8192（避免 reasoning 模型把预算吃光致 content 空）"""
    _patch_snapshot(monkeypatch)
    seen = {}

    def fake(system, user, **kw):
        seen["max_tokens"] = kw.get("max_tokens")
        return {"recommended": []}

    monkeypatch.setattr(sm, "_default_llm_call", fake)
    sm.recommend_strategies("600519")
    assert seen["max_tokens"] == 8192
