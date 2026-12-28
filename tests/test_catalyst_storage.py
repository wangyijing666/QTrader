"""催化剂事件存储测试 — trade_calendar_catalyst 幂等写入 + 查询过滤

覆盖: save_catalyst_events 批量幂等 / query_catalyst_events 窗口与过滤 / 同事件去重。
测试走 QTrader_test 隔离库（conftest 设置 QTRADER_SQL_DB），用例结束清理测试数据。
"""
import pytest

pytestmark = pytest.mark.integration
from datetime import date, timedelta

from client.services.catalyst_storage import save_catalyst_events, query_catalyst_events, sync_catalyst_source
from db_config import get_connection

# 测试专用标题前缀，避免与生产数据冲突
_PREFIX = "__TEST_CAT__"


def _make_event(**overrides) -> dict:
    # 查询只返回今天起的事件，日期必须相对今天（曾固定 2026-10-01 导致时间炸弹）
    base = {
        "event_date": (date.today() + timedelta(days=30)).isoformat(),
        "title": f"{_PREFIX}中央经济工作会议",
        "category": "policy",
        "importance": 3,
        "impact": "稳增长政策定调，利好基建与消费板块",
        "ai_prompt": "分析中央经济工作会议对A股的影响",
        "source": "test_official",
        "source_url": "https://example.com/announcements",
    }
    base.update(overrides)
    return base


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    conn = get_connection()
    with conn.cursor() as cur:
        cur.execute(f"DELETE FROM trade_calendar_catalyst WHERE title LIKE '{_PREFIX}%'")
    conn.commit()
    conn.close()


def test_save_and_query():
    """写入后可按未来窗口查询到"""
    save_catalyst_events([_make_event()])
    items = query_catalyst_events(days_ahead=180)
    assert any(i["title"] == f"{_PREFIX}中央经济工作会议" for i in items)


def test_upsert_no_duplicate() -> None:
    """相同排期再次采到后仍是一行，影响说明和源核验时间同时更新。"""
    from client.tools.query_freshness import qualify

    event = _make_event()
    save_catalyst_events([event])
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE trade_calendar_catalyst SET fetched_at=NOW()-INTERVAL 8 DAY WHERE title=%s",
                        (event["title"],))
        conn.commit()
    finally:
        conn.close()
    old = [row for row in query_catalyst_events() if row["title"] == event["title"]]
    assert qualify("get_catalyst_events", {}, {"data": old})["freshness"]["status"] == "stale"

    save_catalyst_events([_make_event(impact="更新后的影响判断")])
    items = query_catalyst_events(days_ahead=180)
    rows = [row for row in items if row["title"] == event["title"]]
    assert len(rows) == 1
    assert rows[0]["impact"] == "更新后的影响判断"
    assert qualify("get_catalyst_events", {}, {"data": rows})["freshness"]["status"] == "fresh"


def test_ai_prompt_not_overwritten_by_none():
    """已有 ai_prompt 时再写 None 不覆盖旧值（COALESCE 语义）"""
    save_catalyst_events([_make_event(ai_prompt="已有提问")])
    save_catalyst_events([_make_event(ai_prompt=None)])
    rows = query_catalyst_events(days_ahead=180)
    row = next(i for i in rows if i["title"] == f"{_PREFIX}中央经济工作会议")
    assert row["ai_prompt"] == "已有提问"


def test_filter_by_importance():
    """按重要性过滤"""
    save_catalyst_events([
        _make_event(title=f"{_PREFIX}高重要事件", importance=3),
        _make_event(title=f"{_PREFIX}低重要事件", importance=1),
    ])
    items = query_catalyst_events(importance=3)
    assert items and all(i["importance"] == 3 for i in items)


def test_filter_by_category():
    """按分类过滤"""
    save_catalyst_events([
        _make_event(title=f"{_PREFIX}政策会议", category="policy"),
        _make_event(title=f"{_PREFIX}解禁高峰", category="lockup"),
    ])
    items = query_catalyst_events(category="lockup")
    assert items and all(i["category"] == "lockup" for i in items)


def test_days_ahead_window():
    """只返回今天起未来 N 天内的事件（不含过去）"""
    today = date.today()
    save_catalyst_events([
        _make_event(event_date=(today - timedelta(days=1)).isoformat(), title=f"{_PREFIX}过去事件"),
        _make_event(event_date=(today + timedelta(days=5)).isoformat(), title=f"{_PREFIX}未来事件"),
    ])
    items = query_catalyst_events(days_ahead=7)
    titles = [i["title"] for i in items]
    assert f"{_PREFIX}未来事件" in titles
    assert f"{_PREFIX}过去事件" not in titles


def test_sorted_by_importance_desc():
    """结果按重要性降序排列"""
    save_catalyst_events([
        _make_event(title=f"{_PREFIX}低重要", importance=1),
        _make_event(title=f"{_PREFIX}高重要", importance=3),
    ])
    items = query_catalyst_events()
    lows = [i["importance"] for i in items]
    assert lows == sorted(lows, reverse=True)


def test_event_date_is_json_serializable():
    """event_date 序列化为字符串，AI 对话链路 json.dumps 可安全序列化（回归: date 类型序列化失败）"""
    import json
    save_catalyst_events([_make_event()])
    items = query_catalyst_events(days_ahead=180)
    row = next(i for i in items if i["title"] == f"{_PREFIX}中央经济工作会议")
    # 必须是 str 而非 datetime.date（MySQL DATE 原生返回 date 对象，json.dumps 无法序列化）
    assert isinstance(row["event_date"], str)
    # 模拟 AI 对话 chat_api 的工具结果序列化（标准 json.dumps，无 default 参数）
    payload = json.dumps({"data": items}, ensure_ascii=False)
    assert row["event_date"] in payload


def test_sync_replaces_rescheduled_event_without_deleting_history() -> None:
    start, end = date.today(), date.today() + timedelta(days=180)
    original = _make_event()
    revised = {**original, "event_date": (start + timedelta(days=60)).isoformat()}
    assert sync_catalyst_source(original["source"], original["source_url"], [original], start, end) == (1, 0)
    assert sync_catalyst_source(original["source"], original["source_url"], [revised], start, end) == (1, 1)
    assert sync_catalyst_source(original["source"], original["source_url"], [revised], start, end) == (1, 0)
    rows = [row for row in query_catalyst_events() if row["title"] == original["title"]]
    assert [row["event_date"] for row in rows] == [revised["event_date"]]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT retired_at FROM trade_calendar_catalyst WHERE event_date=%s AND title=%s",
                        (original["event_date"], original["title"]))
            assert cur.fetchone()[0] is not None
    finally:
        conn.close()


def test_unverified_model_rows_are_not_published() -> None:
    legacy = _make_event()
    save_catalyst_events([legacy])
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE trade_calendar_catalyst SET source=%s, source_url=NULL WHERE title=%s",
                        ("llm_catalyst", legacy["title"]))
        conn.commit()
    finally:
        conn.close()
    assert all(row["title"] != legacy["title"] for row in query_catalyst_events())
