"""财经日历存储测试 — trade_calendar_event 幂等写入 + 查询过滤

覆盖: save_calendar_events 批量幂等 / query_calendar_events 窗口与过滤 / 同事件去重。
测试走 QTrader_test 隔离库（conftest 设置 QTRADER_SQL_DB），用例结束清理测试数据。
"""
import pytest

pytestmark = pytest.mark.integration
from datetime import date, timedelta

from client.services.calendar_storage import save_calendar_events, query_calendar_events
from db_config import get_connection

# 测试专用标题前缀，避免与生产数据冲突
_PREFIX = "__TEST_CAL__"


def _make_event(**overrides) -> dict:
    base = {
        # 动态日期：落在"今天起未来 30 天"查询窗口内（固定日期会随日期推移过期失效）
        "event_date": (date.today() + timedelta(days=1)).isoformat(),
        "event_time": "20:00",
        "title": f"{_PREFIX}FOMC利率决议",
        "country": "美国",
        "category": "interest_rate",
        "importance": 3,
        "forecast_value": "5.00%",
        "actual_value": None,
        "previous_value": "4.75%",
    }
    base.update(overrides)
    return base


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    conn = get_connection()
    with conn.cursor() as cur:
        cur.execute(f"DELETE FROM trade_calendar_event WHERE title LIKE '{_PREFIX}%'")
    conn.commit()
    conn.close()


def test_save_and_query():
    """写入后可按未来窗口查询到"""
    save_calendar_events([_make_event()])
    items = query_calendar_events(days_ahead=30)
    assert any(i["title"] == f"{_PREFIX}FOMC利率决议" for i in items)


def test_upsert_no_duplicate() -> None:
    """同日同标题只保存一行，并写入来源更正后的时间及公布值。"""
    save_calendar_events([_make_event()])
    save_calendar_events([_make_event(actual_value="5.25%", event_time="21:30")])
    items = query_calendar_events(days_ahead=30)
    rows = [i for i in items if i["title"] == f"{_PREFIX}FOMC利率决议"]
    assert len(rows) == 1
    assert rows[0]["actual_value"] == "5.25%"
    assert rows[0]["event_time"] == "21:30"


def test_rechecking_unchanged_event_refreshes_verified_time() -> None:
    """隔离库重新采到同一事件后，时效恢复且仍只有一行。"""
    from client.tools.query_freshness import qualify

    event = _make_event()
    save_calendar_events([event])
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE trade_calendar_event SET updated_at=NOW()-INTERVAL 2 DAY WHERE title=%s",
                        (event["title"],))
        conn.commit()
    finally:
        conn.close()

    def read() -> tuple[int, str]:
        rows = [row for row in query_calendar_events() if row["title"] == event["title"]]
        return len(rows), qualify("get_calendar_events", {}, {"data": rows})["freshness"]["status"]

    assert read() == (1, "stale")
    save_calendar_events([event])
    assert read() == (1, "fresh")


def test_actual_not_overwritten_by_none():
    """已有 actual 时再写 None 不覆盖旧值（COALESCE 语义）"""
    save_calendar_events([_make_event(actual_value="5.25%")])
    save_calendar_events([_make_event(actual_value=None)])
    rows = query_calendar_events(days_ahead=30)
    row = next(i for i in rows if i["title"] == f"{_PREFIX}FOMC利率决议")
    assert row["actual_value"] == "5.25%"


def test_filter_by_importance():
    """按重要性过滤"""
    save_calendar_events([
        _make_event(title=f"{_PREFIX}CPI公布", category="inflation", importance=2, country="中国"),
        _make_event(title=f"{_PREFIX}非农就业", category="employment", importance=3),
    ])
    items = query_calendar_events(importance=3)
    assert items and all(i["importance"] == 3 for i in items)


def test_filter_by_country_category():
    """按国家 / 分类过滤"""
    save_calendar_events([
        _make_event(title=f"{_PREFIX}CPI公布", category="inflation", importance=2, country="中国"),
        _make_event(title=f"{_PREFIX}非农就业", category="employment", importance=3),
    ])
    cn = query_calendar_events(country="中国")
    assert cn and all(i["country"] == "中国" for i in cn)
    inf = query_calendar_events(category="inflation")
    assert inf and all(i["category"] == "inflation" for i in inf)


def test_days_ahead_window() -> None:
    """只返回今天起未来 N 天内的事件（不含过去）"""
    today = date.today()
    save_calendar_events([
        _make_event(event_date=(today - timedelta(days=1)).isoformat(), title=f"{_PREFIX}过去事件"),
        _make_event(event_date=today.isoformat(), title=f"{_PREFIX}当天事件"),
        _make_event(event_date=(today + timedelta(days=5)).isoformat(), title=f"{_PREFIX}未来事件"),
    ])
    items = query_calendar_events(days_ahead=7)
    titles = [i["title"] for i in items]
    assert f"{_PREFIX}未来事件" in titles
    assert f"{_PREFIX}过去事件" not in titles
    today_titles = [i["title"] for i in query_calendar_events(days_ahead=0)]
    assert f"{_PREFIX}当天事件" in today_titles
    assert f"{_PREFIX}未来事件" not in today_titles


def test_sorted_by_importance_desc():
    """结果按重要性降序排列"""
    save_calendar_events([
        _make_event(title=f"{_PREFIX}低重要", importance=1),
        _make_event(title=f"{_PREFIX}高重要", importance=3),
    ])
    items = query_calendar_events()
    lows = [i["importance"] for i in items]
    assert lows == sorted(lows, reverse=True)


def test_event_date_is_json_serializable():
    """event_date 序列化为字符串，AI 对话链路 json.dumps 可安全序列化（回归: date 类型序列化失败）"""
    import json
    save_calendar_events([_make_event()])
    items = query_calendar_events(days_ahead=30)
    row = next(i for i in items if i["title"] == f"{_PREFIX}FOMC利率决议")
    # 必须是 str 而非 datetime.date（MySQL DATE 原生返回 date 对象，json.dumps 无法序列化）
    assert isinstance(row["event_date"], str)
    # 模拟 AI 对话 chat_api 的工具结果序列化（标准 json.dumps，无 default 参数）
    payload = json.dumps({"data": items}, ensure_ascii=False)
    assert row["event_date"] in payload
