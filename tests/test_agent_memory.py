"""Agent 记忆与 RAG（agent_memory）测试 — spec 43"""
import pytest

from client.services.local_db import get_db
from client.services import agent_memory as M


@pytest.fixture(autouse=True)
def clean():
    get_db("live").execute_update("DELETE FROM agent_knowledge")
    yield
    get_db("live").execute_update("DELETE FROM agent_knowledge")


def test_save_and_list():
    kid = M.save_knowledge("insight", "茅台估值偏高，等待回调", "600519.SH", "白酒,估值")
    assert kid > 0
    r = M.list_knowledge()
    assert r["total"] == 1
    assert r["items"][0]["content"].startswith("茅台")
    assert r["items"][0]["kind"] == "insight"


def test_kind_invalid_defaults_summary():
    M.save_knowledge("bogus", "x")
    assert M.list_knowledge()["items"][0]["kind"] == "summary"


def test_empty_content_raises():
    with pytest.raises(ValueError):
        M.save_knowledge("insight", "   ")


def test_list_filter_and_paging():
    M.save_knowledge("rule", "止损 8%", "600519.SH")
    M.save_knowledge("rule", "不追高", "000001.SZ")
    M.save_knowledge("lesson", "追高教训", "000001.SZ")
    assert M.list_knowledge(kind="rule")["total"] == 2
    assert M.list_knowledge(stock_code="000001.SZ")["total"] == 2
    assert M.list_knowledge(page=1, page_size=1)["items"].__len__() == 1


def test_search_keyword_hit():
    M.save_knowledge("insight", "光伏产能过剩，硅料价格下行", "600438.SH", "光伏")
    M.save_knowledge("insight", "茅台动销良好", "600519.SH", "白酒")
    hits = M.search_knowledge("光伏")
    assert hits and "光伏" in hits[0]["content"]


def test_search_stock_weighting():
    M.save_knowledge("insight", "银行板块估值修复", "000001.SZ", "银行")
    hits = M.search_knowledge("银行", stock_code="000001.SZ")
    assert hits and hits[0]["stock_code"] == "000001.SZ"


def test_search_empty_query():
    assert M.search_knowledge("") == []


# ── 归档判官（注入 extractor，免 LLM）──

def test_archive_sessions_with_extractor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(M, "_recent_sessions",
                        lambda limit, **kwargs: [{"id": "s1", "messages": [
                            {"role": "user", "content": "茅台怎么样"},
                            {"role": "assistant", "content": "估值偏高"},
                            {"role": "user", "content": "联网搜索：本次关键词", "routing_text": "用户曾独立查询公开网页。"},
                            {"role": "assistant", "content": "仅供界面展示的候选链接", "routing_text": "已完成公网查询。"},
                        ]}])

    def fake_extract(text: str) -> list[dict[str, str]]:
        assert "茅台" in text
        assert "本次关键词" not in text and "候选链接" not in text
        return [{"kind": "insight", "content": "茅台估值偏高", "stock_code": "600519.SH", "tags": "白酒"}]

    n = M.archive_sessions(limit=1, extractor=fake_extract)
    assert n == 1
    assert M.list_knowledge()["total"] == 1
    assert M.list_knowledge()["items"][0]["source"] == "archivist"


def test_archive_sessions_no_sessions(monkeypatch):
    monkeypatch.setattr(M, "_recent_sessions", lambda limit, **kwargs: [])
    assert M.archive_sessions(limit=1, extractor=lambda t: []) == 0


def test_parse_knowledge_json():
    assert M._parse_knowledge_json('[{"kind":"rule","content":"x"}]')[0]["content"] == "x"
    assert M._parse_knowledge_json("```json\n[{\"content\":\"y\"}]\n```")[0]["content"] == "y"
    assert M._parse_knowledge_json("no json") == []


# ── 记忆时效（2026-12-12）──

def test_expiry_set_for_time_bound_kinds_only():
    """观点/结论带过期时间，规则/教训永久保留。"""
    insight = M.save_knowledge("insight", "当前持仓四只，累计浮亏 18%")
    rule = M.save_knowledge("rule", "单只不超过 15%")
    rows = {item["id"]: item for item in M.list_knowledge()["items"]}
    assert rows[insight]["expires_at"]
    assert rows[rule]["expires_at"] is None


def test_expired_hidden_from_list_and_search():
    kid = M.save_knowledge("summary", "光伏产能过剩，硅料价格下行", tags="光伏")
    get_db("live").execute_update(
        "UPDATE agent_knowledge SET expires_at=NOW() - INTERVAL 1 DAY WHERE id=%s", (kid,))
    assert M.list_knowledge()["total"] == 0
    assert M.search_knowledge("光伏") == []


def test_purge_expired_knowledge_deletes_and_keeps_rules():
    expired = M.save_knowledge("insight", "过期的观点")
    keep = M.save_knowledge("rule", "永久规则")
    get_db("live").execute_update(
        "UPDATE agent_knowledge SET expires_at=NOW() - INTERVAL 1 DAY WHERE id=%s", (expired,))
    assert M.purge_expired_knowledge() == 1
    assert [item["id"] for item in M.list_knowledge()["items"]] == [keep]


def test_portfolio_fact_change_expires_memory(monkeypatch):
    """持仓构成变化后，保存时记下的指纹不一致 → 该条记忆立即过期并进回收站。"""
    state = {"hash": "portfolio-a"}
    monkeypatch.setattr(M, "_FACT_FINGERPRINTS",
                        {M.FACT_SCOPE_PORTFOLIO: lambda: state["hash"]})

    kid = M.save_knowledge("summary", "当前持仓四只，累计浮亏 18%", fact_scope="portfolio")
    assert M.list_knowledge()["total"] == 1

    state["hash"] = "portfolio-b"
    assert M.list_knowledge()["total"] == 0, "事实变化后不应再出现在列表"
    assert M.purge_expired_knowledge() == 1
    row = get_db("live").execute(
        "SELECT deleted_at, expire_reason FROM agent_knowledge WHERE id=%s", (kid,))[0]
    assert row["deleted_at"] is not None
    assert row["expire_reason"] == "fact_changed"


def test_stock_level_fact_expiry_keeps_other_symbols(monkeypatch):
    """只失效持仓发生变化的那只股票，其他标的与组合级记忆分开判定。"""
    state = {"000001.SZ": "a1", "600000.SH": "b1", "": "acc1"}
    monkeypatch.setattr(M, "_portfolio_fingerprints", lambda: dict(state))
    a = M.save_knowledge("summary", "当前持仓 A 浮亏", "000001.SZ", fact_scope="portfolio")
    b = M.save_knowledge("summary", "当前持仓 B 浮亏", "600000.SH", fact_scope="portfolio")
    account = M.save_knowledge("summary", "当前总仓位六成", fact_scope="portfolio")

    state["000001.SZ"] = "a2"
    items = {item["id"] for item in M.list_knowledge()["items"]}
    assert a not in items and b in items and account in items
    row = get_db("live").execute(
        "SELECT expire_reason FROM agent_knowledge WHERE id=%s", (a,))[0]
    assert row["expire_reason"] == "fact_changed"


def test_soft_delete_restore_and_hard_delete(monkeypatch):
    kid = M.save_knowledge("insight", "过期后进入回收站")
    get_db("live").execute_update(
        "UPDATE agent_knowledge SET expires_at=NOW() - INTERVAL 1 DAY WHERE id=%s", (kid,))
    assert M.purge_expired_knowledge() == 1
    assert M.list_knowledge()["total"] == 0
    assert M.restore_knowledge(kid) is True
    item = M.list_knowledge()["items"][0]
    assert item["deleted_at"] is None and item["expires_at"]
    assert item["fact_scope"] == ""
    # 回收期设为 0 天后再次过期并维护，应硬删
    get_db("live").execute_update(
        "UPDATE agent_knowledge SET expires_at=NOW() - INTERVAL 1 DAY WHERE id=%s", (kid,))
    monkeypatch.setattr(M, "memory_recycle_days", lambda: 0)
    counts = M.memory_maintenance()
    assert counts["purged"] == 1 and counts["hard_deleted"] == 1
    assert get_db("live").execute(
        "SELECT id FROM agent_knowledge WHERE id=%s", (kid,)) == []


def test_fingerprint_unavailable_does_not_expire_existing(monkeypatch):
    """数据源离线时不清空事实型记忆；恢复后按新指纹正常判定。"""
    state = {"value": "h1"}
    monkeypatch.setattr(M, "_portfolio_fingerprints", lambda: state["value"] and {"": state["value"]})
    kid = M.save_knowledge("summary", "当前总仓位六成", fact_scope="portfolio")
    state["value"] = None
    assert kid in {item["id"] for item in M.list_knowledge()["items"]}
    assert M.purge_expired_knowledge() == 0
    state["value"] = "h2"
    assert kid not in {item["id"] for item in M.list_knowledge()["items"]}


def test_fact_scope_dropped_when_fingerprint_unavailable(monkeypatch):
    """指纹拿不到（数据源离线）时不记 scope，避免把‘查不到’当成‘空仓’。"""
    monkeypatch.setattr(M, "_FACT_FINGERPRINTS",
                        {M.FACT_SCOPE_PORTFOLIO: lambda: None})
    M.save_knowledge("summary", "持仓描述", fact_scope="portfolio")
    item = M.list_knowledge()["items"][0]
    assert item["fact_scope"] == ""
    assert item["expires_at"]


def test_present_portfolio_claim_inferred_as_fact_scope(monkeypatch):
    """提取器漏填 fact_scope 时，'当前 + 持仓/账户' 的结论仍自动绑定持仓事实。"""
    monkeypatch.setattr(M, "_FACT_FINGERPRINTS",
                        {M.FACT_SCOPE_PORTFOLIO: lambda: "hash-a"})
    M.save_knowledge("summary", "当前账户四只持仓均浮亏，累计 -18%")
    item = M.list_knowledge()["items"][0]
    assert item["fact_scope"] == M.FACT_SCOPE_PORTFOLIO


def test_rules_with_position_words_are_not_fact_bound(monkeypatch):
    """规则提到仓位也不应绑定持仓事实（长期纪律，不随持仓变化失效）。"""
    monkeypatch.setattr(M, "_FACT_FINGERPRINTS",
                        {M.FACT_SCOPE_PORTFOLIO: lambda: "hash-a"})
    M.save_knowledge("rule", "当前仓位纪律：总仓位不超过 60%")
    item = M.list_knowledge()["items"][0]
    assert item["fact_scope"] == ""
    assert item["expires_at"] is None
