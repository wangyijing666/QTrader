"""账户切换、读缓存与计划保护。所有账户和配置仅存于本测试内。"""
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

from flask import Flask
from pymysql.cursors import Cursor
import pytest
import yaml

from client.app import account_api, heartbeat_state, plans_api, settings_api
from client.services import data_source, market_ws, plan_monitor, report_dates, trade_plan

pytestmark = pytest.mark.unit
SETTINGS = "/settings/data-source"
ALERTS = "/api/local/plans/alerts"
SWITCH = {"qmt_shared": {"account_id": "beta_test"}}


def _source(cash: int) -> SimpleNamespace:
    """准备数据归属容易区分的独立查询实例。"""
    return SimpleNamespace(
        ensure_connected=lambda: True,
        get_account_info=Mock(return_value={"cash": cash}),
        get_positions=Mock(return_value=[{"volume": cash}]),
        get_portfolio_summary=Mock(return_value={"trade_date": "2026-11-17", "cash": cash}),
        get_trade_activity=Mock(return_value={"trade_date": "2026-11-17", "source": "qmt_shared",
                                              "read_at": "2026-11-17T10:00:00+08:00", "rows": [{"volume": cash}]}),
    )


@pytest.fixture
def account_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """隔离本机设置、数据源、心跳和监控，不访问实际配置、账户或计划。"""
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump({"data_source": {"qmt_shared": {"account_id": "alpha_test"}}}),
                    encoding="utf-8")
    env = SimpleNamespace(app=Flask(__name__), path=path, current=_source(101), next=_source(202),
                          monitor=plan_monitor.PlanTriggerMonitor(), plans=Mock(return_value=[]))
    env.manager = SimpleNamespace(active="qmt_shared", get_active=lambda: env.current,
                                  switch=Mock(side_effect=lambda _: setattr(env, "current", env.next)))
    monkeypatch.setattr(data_source, "_manager_instance", env.manager)
    monkeypatch.setattr(data_source, "_load_config", lambda: {"qmt_shared": {"enabled": True}})
    monkeypatch.setattr(settings_api, "SETTINGS_PATH", path)
    monkeypatch.setattr(heartbeat_state, "heartbeat_status", {})
    monkeypatch.setattr(report_dates, "resolve_account_trade_date", lambda _: date(2026, 11, 17))
    monkeypatch.setattr(plan_monitor, "_MONITOR", env.monitor)
    monkeypatch.setattr(trade_plan, "execute_query", env.plans)
    monkeypatch.setattr(trade_plan, "_account_needs_reload", False)
    monkeypatch.setattr(account_api, "_ACCOUNT_RELOADING", False)
    env.app.register_blueprint(settings_api.settings_bp, url_prefix="/settings")
    env.app.register_blueprint(account_api.account_bp, url_prefix="/account")
    env.app.register_blueprint(plans_api.plans_bp)
    return env


@pytest.fixture
def notifications(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """仅捕获切换测试中的广播，不替代提醒链路的真实消息序列化。"""
    notify = Mock()
    monkeypatch.setattr(market_ws, "broadcast", notify)
    return notify


def test_asset_response_masks_without_mutating_source(account_app: SimpleNamespace) -> None:
    """普通读取和命中缓存都只展示脱敏账号，不原地修改数据源结果。"""
    asset = {"cash": 101, "account_id": "alpha_test"}
    account_app.current.get_account_info.return_value = asset
    client = account_app.app.test_client()

    first = client.get("/account/asset").get_json()
    second = client.get("/account/asset").get_json()

    assert first["data"] == second["data"] == {"cash": 101, "account_id": "alp*****st"}
    assert second["cached"] and asset["account_id"] == "alpha_test"


def test_late_account_health_never_exposes_prior_account(account_app: SimpleNamespace) -> None:
    """心跳检查在切换之后完成时，拒绝回送旧账户或覆盖新账号。"""
    entered, release = Event(), Event()

    def slow() -> bool:
        entered.set()
        assert release.wait(5)
        return True

    account_app.current._account_id = "alpha_test"
    account_app.current.check_connection = slow
    account_app.next._account_id = "beta_test"
    account_app.next.check_connection = lambda: True
    with ThreadPoolExecutor(max_workers=1) as pool:
        late = pool.submit(lambda: account_app.app.test_client().get("/account/health").get_json())
        try:
            assert entered.wait(3)
            client = account_app.app.test_client()
            assert client.put(SETTINGS, json=SWITCH).status_code == 200
            current = client.get("/account/health").get_json()
        finally:
            release.set()
        previous = late.result(timeout=3)

    assert previous["code"] == 503 and previous["data"] is None
    assert "account_revision" not in previous and "account_revision" not in current
    assert current["data"]["account_id"] == heartbeat_state.heartbeat_status["account_id"] == "bet****st"


def test_late_summary_does_not_replace_new_trade_day(
    account_app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """收益日切换后，上一交易日的慢查询既不可返回也不可挤掉新缓存。"""
    entered, release = Event(), Event()
    today = [date(2026, 11, 17)]
    monkeypatch.setattr(report_dates, "resolve_account_trade_date", lambda _: today[0])

    def read() -> dict[str, Any]:
        day = today[0]
        if day.day == 17:
            entered.set()
            assert release.wait(5)
        return {"trade_date": day.isoformat(), "today_profit": day.day}

    account_app.current.get_portfolio_summary.side_effect = read
    endpoint = "/account/portfolio/summary"
    with ThreadPoolExecutor(max_workers=1) as pool:
        late = pool.submit(lambda: account_app.app.test_client().get(endpoint).get_json())
        try:
            assert entered.wait(3)
            today[0] += timedelta(days=1)
            current = account_app.app.test_client().get(endpoint).get_json()
        finally:
            release.set()
        previous = late.result(timeout=3)
    cached = account_app.app.test_client().get(endpoint).get_json()

    assert previous["code"] == 503 and previous["data"] is None
    assert cached["cached"] and cached["data"] == current["data"] == {"trade_date": "2026-11-18", "today_profit": 18}
    assert account_app.current.get_portfolio_summary.call_count == 2


def test_mismatched_summary_rejected_before_cache(account_app: SimpleNamespace) -> None:
    """日期绑定于本次查询，错误返回的昨日数据不能展示。"""
    account_app.current.get_portfolio_summary.return_value = {"trade_date": "2026-11-16", "today_profit": 16}
    client = account_app.app.test_client()

    result = client.get("/account/portfolio/summary").get_json()

    assert result["code"] == 503 and result["data"] is None
    assert "交易日" in result["msg"]


@pytest.mark.parametrize("endpoint", ["asset", "portfolio/summary", "positions"])
def test_new_account_cannot_see_cached_previous_account(account_app: SimpleNamespace, endpoint: str) -> None:
    """切换账户不复用先前账户仍在有效期内的资产、摘要或仓位。"""
    client = account_app.app.test_client()
    url = "/account/" + endpoint
    first = client.get(url).get_json()
    assert client.get(url).get_json()["cached"] is True

    saved = client.put(SETTINGS, json=SWITCH)
    refreshed = client.get(url).get_json()

    assert saved.status_code == 200 and saved.get_json()["data"]["account_changed"] is True
    assert refreshed["cached"] is False and refreshed["data"] != first["data"]
    assert client.get(url).get_json()["data"] == refreshed["data"]


def test_account_response_guards_preserve_prior_denials(account_app: SimpleNamespace) -> None:
    """应用层已拒绝的请求不得被账户切换保护改写为可重试的成功状态。"""
    account_app.app.before_request(lambda: ({"code": 403, "msg": "访问被拒绝"}, 403))

    response = account_app.app.test_client().get("/account/asset")

    assert response.status_code == 403 and response.get_json()["code"] == 403
    account_app.current.get_account_info.assert_not_called()


@pytest.mark.parametrize("endpoint", ["asset", "portfolio/summary", "positions", "orders", "deals"])
def test_late_read_neither_returns_nor_refills_old_account(
    account_app: SimpleNamespace, endpoint: str,
) -> None:
    """旧请求在切换后才完成时丢弃结果，新账户可独立读取。"""
    env = account_app
    entered, release = Event(), Event()
    method = {"asset": "get_account_info", "portfolio/summary": "get_portfolio_summary",
              "positions": "get_positions"}.get(endpoint, "get_trade_activity")
    old_reader = getattr(env.current, method)

    def slow(*_: Any) -> Any:
        entered.set()
        assert release.wait(5)
        return old_reader.return_value

    old_reader.side_effect = slow
    url = "/account/" + endpoint + "?refresh=1"
    with ThreadPoolExecutor(max_workers=1) as pool:
        late = pool.submit(lambda: env.app.test_client().get(url).get_json())
        try:
            assert entered.wait(3)
            client = env.app.test_client()
            assert client.put(SETTINGS, json=SWITCH).status_code == 200
            current = client.get("/account/" + endpoint).get_json()
        finally:
            release.set()
        previous = late.result(timeout=3)

    assert previous["code"] == 503 and previous["data"] is None
    assert "account_revision" not in previous and "101" not in str(previous)
    assert current["account_revision"]
    assert current["code"] == 200 and "202" in str(current["data"])
    assert client.get("/account/" + endpoint).get_json()["data"] == current["data"]


@pytest.mark.parametrize("force", [False, True])
def test_failed_refresh_never_uses_expired_or_disproved_data(
    account_app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, force: bool,
) -> None:
    """强刷发现源不可用后，即使旧缓存还没到期也不能重新展示。"""
    clock = [0.0]
    monkeypatch.setattr(account_api, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    client = account_app.app.test_client()
    assert client.get("/account/asset").get_json()["data"]["cash"] == 101
    account_app.current.get_account_info.return_value = None
    clock[0] = 1.0 if force else 6.0

    first = client.get("/account/asset?refresh=1" if force else "/account/asset").get_json()
    second = client.get("/account/asset").get_json()

    assert first["code"] != 200 and first["data"] is None
    assert second["code"] != 200 and second["data"] is None


def test_concurrent_reads_share_one_refresh(account_app: SimpleNamespace) -> None:
    """多路同时读取同一份资产时只发出一条在途请求。"""
    entered, release = Event(), Event()

    def slow() -> dict[str, int]:
        entered.set()
        assert release.wait(5)
        return {"cash": 101}

    reader = account_app.current.get_account_info
    reader.side_effect = slow
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(lambda: account_app.app.test_client().get("/account/asset").get_json())
                   for _ in range(4)]
        try:
            assert entered.wait(3)
        finally:
            release.set()
        results = [future.result(timeout=3) for future in futures]

    assert [result["data"]["cash"] for result in results] == [101] * 4
    assert reader.call_count == 1


@pytest.mark.parametrize("reason", ["active", "pending", "unavailable"])
def test_switch_rejects_unresolved_plans_without_writing(
    account_app: SimpleNamespace, reason: str,
) -> None:
    """计划尚未结束或无法核实均不写配置，也不变更运行中的数据源。"""
    env = account_app
    before = env.path.read_bytes()

    def query(sql: str, *_: Any) -> list[dict]:
        if reason == "unavailable":
            raise RuntimeError("测试库不可用")
        return [{"busy": 1}] if reason in sql else []

    env.plans.side_effect = query
    response = env.app.test_client().put(SETTINGS, json=SWITCH)

    assert response.status_code == (503 if reason == "unavailable" else 409)
    assert response.get_json()["data"]["reason_code"] == (
        "plan_account_check_unavailable" if reason == "unavailable" else "plan_account_in_use"
    )
    assert "账户" in response.get_json()["msg"]
    assert env.path.read_bytes() == before
    env.manager.switch.assert_not_called()


@pytest.mark.parametrize("same", ["alpha_test", "alp*****st", "", None])
def test_same_account_configuration_does_not_require_plan_lookup(
    account_app: SimpleNamespace, same: str | None,
) -> None:
    """未修改、空字段和保留脱敏值均不因计划限制而影响其他设置。"""
    env = account_app
    env.plans.side_effect = AssertionError("同账户不查询计划")

    response = env.app.test_client().put(SETTINGS, json={"qmt_shared": {"account_id": same, "auto_inject": False}})

    assert response.status_code == 200 and response.get_json()["data"]["account_changed"] is False
    env.plans.assert_not_called()
    assert yaml.safe_load(env.path.read_text(encoding="utf-8"))["data_source"]["qmt_shared"]["account_id"] == "alpha_test"


def test_stale_mask_never_replaces_current_account_even_without_revision(account_app: SimpleNamespace) -> None:
    """旧页面回传前一账户掩码且只想改超时，不得把脱敏串当成新账号。"""
    env = account_app
    client = env.app.test_client()
    old = client.get(SETTINGS).get_json()["data"]["qmt_shared"]["account_id"]
    assert client.put(SETTINGS, json=SWITCH).status_code == 200
    before = env.path.read_bytes()
    env.plans.reset_mock()

    response = client.put(SETTINGS, json={"qmt_shared": {"account_id": old, "request_timeout": 25}})

    assert response.status_code == 409 and response.get_json()["code"] == 409
    assert response.get_json()["data"] == {
        "reason_code": "data_source_revision_conflict", "configuration_saved": False,
    }
    assert "重新读取" in response.get_json()["msg"]
    assert "beta_test" not in response.get_data(as_text=True)
    assert env.path.read_bytes() == before and env.manager.switch.call_count == 1
    env.plans.assert_not_called()


def test_data_source_revision_distinguishes_same_mask_and_ignores_model(account_app: SimpleNamespace) -> None:
    """仅账号真实内容变化也使版本失效，其他配置段单独保存不使版本失效。"""
    env = account_app
    client = env.app.test_client()
    first = client.get(SETTINGS).get_json()["data"]
    cfg = yaml.safe_load(env.path.read_text(encoding="utf-8"))
    cfg["model"] = {"model_name": "test"}
    env.path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    assert client.get(SETTINGS).get_json()["data"]["revision"] == first["revision"]
    cfg["data_source"]["qmt_shared"]["account_id"] = "alpotherst"
    env.path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    before = env.path.read_bytes()

    current = client.get(SETTINGS).get_json()["data"]
    stale = client.put(SETTINGS, json={"revision": first["revision"], "qmt_shared": {"enabled": False}})

    assert first["qmt_shared"]["account_id"] == current["qmt_shared"]["account_id"]
    assert first["revision"] != current["revision"]
    assert stale.status_code == 409 and stale.get_json()["data"]["reason_code"] == "data_source_revision_conflict"
    assert env.path.read_bytes() == before
    env.manager.switch.assert_not_called()
    env.plans.assert_not_called()


def test_only_one_concurrent_edit_of_same_revision_applies(
    account_app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两页都基于同一版本提交，排在首次保存后的旧请求须重新读取后再编辑。"""
    env = account_app
    client = env.app.test_client()
    revision = client.get(SETTINGS).get_json()["data"]["revision"]
    entered, release = Event(), Event()
    save = settings_api._save_config

    def delayed_save(config: dict[str, Any]) -> None:
        entered.set()
        assert release.wait(5)
        save(config)

    monkeypatch.setattr(settings_api, "_save_config", delayed_save)
    with ThreadPoolExecutor(max_workers=2) as pool:
        winner = pool.submit(lambda: env.app.test_client().put(SETTINGS, json={"revision": revision, **SWITCH}))
        assert entered.wait(3)
        loser = pool.submit(lambda: env.app.test_client().put(
            SETTINGS, json={"revision": revision, "qmt_shared": {"request_timeout": 25}},
        ))
        release.set()
        accepted, rejected = winner.result(timeout=3), loser.result(timeout=3)

    current = client.get(SETTINGS).get_json()["data"]
    assert accepted.status_code == 200 and accepted.get_json()["data"]["revision"] == current["revision"] != revision
    assert rejected.status_code == 409 and current["qmt_shared"]["request_timeout"] != 25
    assert env.manager.switch.call_count == 1
    retry = client.put(SETTINGS, json={"revision": current["revision"], "qmt_shared": {"request_timeout": 25}})
    assert retry.status_code == 200 and not retry.get_json()["data"]["account_changed"]
    after = client.get(SETTINGS).get_json()["data"]
    assert after["revision"] == retry.get_json()["data"]["revision"] != current["revision"]
    assert after["qmt_shared"]["request_timeout"] == 25
    assert yaml.safe_load(env.path.read_text(encoding="utf-8"))["data_source"]["qmt_shared"]["account_id"] == "beta_test"


def test_switch_preserves_pending_state_on_refusal_and_clears_it_after_success(
    account_app: SimpleNamespace,
) -> None:
    """切换成功后清理上一账户的首笔命中，阻止跨账户双确认。"""
    env = account_app
    env.monitor._pending["previous"] = Mock()
    env.monitor._latest["previous"] = Mock()
    env.monitor._fired.add("previous")
    client = env.app.test_client()
    with trade_plan.using_plan_account():
        blocked = client.put(SETTINGS, json=SWITCH)
    assert blocked.status_code == 409 and env.monitor._pending

    accepted = client.put(SETTINGS, json=SWITCH)

    assert accepted.status_code == 200
    assert not env.monitor._pending and not env.monitor._latest and not env.monitor._fired


@pytest.mark.parametrize("timeout", [False, 0, -1, "bad", float("inf")])
def test_invalid_timeout_cannot_break_the_runtime_account(
    account_app: SimpleNamespace, timeout: Any,
) -> None:
    """会导致连接初始化失败或无法等待的超时参数须在落盘前拒绝。"""
    env = account_app
    before = env.path.read_bytes()

    response = env.app.test_client().put(SETTINGS, json={"qmt_shared": {"request_timeout": timeout}})

    assert response.status_code == 400
    assert env.path.read_bytes() == before
    env.manager.switch.assert_not_called()


def test_account_type_change_obeys_plan_guard(account_app: SimpleNamespace) -> None:
    """账户类型改变也可能连接到不同的持仓，不允许绕过计划保护。"""
    env = account_app
    env.plans.return_value = [{"busy": 1}]
    client = env.app.test_client()

    same = client.put(SETTINGS, json={"qmt_shared": {"account_type": "stock"}})
    changed = client.put(SETTINGS, json={"qmt_shared": {"account_type": "CREDIT"}})

    assert same.status_code == 200 and same.get_json()["data"]["account_changed"] is False
    assert changed.status_code == 409 and env.manager.switch.call_count == 1


def test_no_reads_or_new_plan_while_switching(account_app: SimpleNamespace) -> None:
    """切换过程中不接纳新任务，旧请求不进入新账户。"""
    env = account_app
    started, release = Event(), Event()

    def delayed_switch(_: str) -> None:
        started.set()
        assert release.wait(5)
        env.current = env.next

    env.manager.switch.side_effect = delayed_switch
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(lambda: env.app.test_client().put(SETTINGS, json=SWITCH))
        try:
            assert started.wait(3)
            response = env.app.test_client().get("/account/asset")
            during = env.app.test_client().get(SETTINGS).get_json()["data"]
            assert during["reload_pending"] is True
            with pytest.raises(trade_plan.PlanAccountBusy, match="切换"):
                trade_plan.generate_plans()
        finally:
            release.set()
        assert task.result(timeout=3).status_code == 200

    assert response.get_json()["code"] == 503 and response.get_json()["data"] is None
    assert response.headers["Cache-Control"] == "no-store"
    assert env.app.test_client().get("/account/asset").get_json()["data"] == {"cash": 202}
    ready = env.app.test_client().get(SETTINGS).get_json()["data"]
    assert ready["reload_pending"] is False and during["revision"] == ready["revision"]


def test_reload_pending_reflects_process_state_across_tabs_and_retries(
    account_app: SimpleNamespace, notifications: Mock,
) -> None:
    """同账号重建失败也能通过迟到通知或新打开的标签页恢复，配置版本不随状态变化。"""
    env = account_app
    first = env.app.test_client()
    initial = first.get(SETTINGS)
    assert initial.cache_control.no_store
    assert initial.json["data"]["reload_pending"] is False
    revision = initial.json["data"]["revision"]
    env.manager.switch.side_effect = RuntimeError("仅供测试的重建失败")

    assert first.put(SETTINGS, json={}).json["data"]["reason_code"] == "data_source_reload_failed"
    notifications.assert_called_once_with({"topic": "account_changed", "type": "invalidate"})
    other = env.app.test_client()
    pending = other.get(SETTINGS).json["data"]
    assert pending["reload_pending"] is True and pending["revision"] == revision
    assert other.get("/account/health").json["code"] == 503
    assert "reload_pending" not in env.path.read_text(encoding="utf-8")

    env.manager.switch.side_effect = None
    env.current.ensure_connected = lambda: False
    response = other.put(SETTINGS, json={}).json
    assert response["code"] == 200 and response["data"]["connected"] is False
    ready = first.get(SETTINGS).json["data"]
    assert ready["reload_pending"] is False and ready["revision"] == revision
    assert first.put(SETTINGS, json={"revision": revision, "qmt_shared": {"enabled": False}}).json["code"] == 200
    assert other.get(SETTINGS).json["data"]["reload_pending"] is False


def test_read_failure_during_rebuild_cannot_restore_old_cache(account_app: SimpleNamespace) -> None:
    """数据源重建失败后暂停账户读取，允许用户原样重试并恢复。"""
    env = account_app
    client = env.app.test_client()
    assert client.get("/account/asset").get_json()["data"] == {"cash": 101}
    change = env.manager.switch.side_effect
    env.manager.switch.side_effect = RuntimeError("仅限测试的失败内容")

    failed = client.put(SETTINGS, json=SWITCH)
    blocked = client.get("/account/asset").get_json()
    env.manager.switch.side_effect = change
    retry = client.put(SETTINGS, json=SWITCH)

    assert failed.get_json()["code"] == 500 and "仅限测试" not in failed.get_data(as_text=True)
    assert blocked["code"] == 503 and blocked["data"] is None
    assert retry.status_code == 200
    assert client.get("/account/asset").get_json()["data"] == {"cash": 202}


def test_saved_change_requires_reload_and_blocks_plans_until_ready(
    account_app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """换户已落盘但源重建失败，不能复用旧监控或创建计划，可原样重建而不重写配置。"""
    env = account_app
    client = env.app.test_client()
    env.monitor._pending["old"] = Mock()
    change = env.manager.switch.side_effect
    env.manager.switch.side_effect = RuntimeError("内部连接错误")

    failed = client.put(SETTINGS, json=SWITCH).get_json()

    assert failed["code"] == 500 and failed["data"] == {
        "reason_code": "data_source_reload_failed", "configuration_saved": True, "account_changed": True,
    }
    assert not env.monitor._pending
    with pytest.raises(trade_plan.PlanAccountBusy, match="账户"):
        with trade_plan.using_plan_account():
            pytest.fail("重建失败后不得开始新计划")
    assert client.get("/account/health").get_json()["code"] == 503
    assert client.get(ALERTS).status_code == 409
    saved = env.path.read_bytes()
    env.manager.switch.side_effect = change
    monkeypatch.setattr(settings_api, "_save_config", Mock(side_effect=AssertionError("重试不需重写")))

    retry = client.put(SETTINGS, json={}).get_json()

    assert retry["code"] == 200 and retry["data"]["account_changed"] is True
    assert saved == env.path.read_bytes()
    with trade_plan.using_plan_account():
        assert client.get("/account/asset").get_json()["data"] == {"cash": 202}


def test_unsaved_change_keeps_original_account_available(
    account_app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, notifications: Mock,
) -> None:
    """设置写入错误不能让未切换的账户被长期锁死。"""
    env = account_app
    client = env.app.test_client()
    previous = env.path.read_bytes()
    monkeypatch.setattr(settings_api, "_save_config", Mock(side_effect=OSError("文件错误")))

    failed = client.put(SETTINGS, json=SWITCH).get_json()

    assert failed["code"] == 500 and failed["data"] == {
        "reason_code": "data_source_save_failed", "configuration_saved": False, "account_changed": False,
    }
    assert env.path.read_bytes() == previous
    env.manager.switch.assert_not_called()
    notifications.assert_not_called()
    with trade_plan.using_plan_account():
        assert client.get("/account/asset").get_json()["data"] == {"cash": 101}


@pytest.mark.parametrize("failure", ["construct", "start", "close"])
def test_failed_source_replacement_cannot_reuse_previous_instance(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """构造或启动失败后不得把已关闭的旧实例或半初始化的新实例交给业务。"""
    old, new, broken = Mock(), Mock(), Mock()
    if failure == "start":
        broken.start_auto_inject.side_effect = RuntimeError("启动数据源失败")
    if failure == "close":
        old.close.side_effect = RuntimeError("关闭数据源失败")
    steps: list[Any] = [old]
    if failure != "close":
        steps.append(broken if failure == "start" else RuntimeError("创建数据源失败"))
    monkeypatch.setattr(data_source, "_manager_instance", None)
    monkeypatch.setattr(data_source, "_load_config", lambda: {"active": "qmt_shared"})
    monkeypatch.setitem(data_source._SOURCE_MAP, "qmt_shared", Mock(side_effect=[*steps, new]))
    manager = data_source.DataSourceManager()
    assert manager.get_active() is old

    with pytest.raises(RuntimeError, match="数据源失败"):
        manager.switch("qmt_shared")

    assert manager.get_active() is new
    old.close.assert_called_once()
    if failure == "start":
        broken.close.assert_called_once()


def test_model_save_cannot_replace_an_account_saved_in_parallel(
    account_app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模型设置保存期间再切换账户，最终文件应同时保留两份变动。"""
    env = account_app
    entered, release = Event(), Event()
    save = settings_api._save_config

    def delayed_save(config: dict[str, Any]) -> None:
        if "model" in config and not entered.is_set():
            entered.set()
            assert release.wait(5)
        save(config)

    monkeypatch.setattr(settings_api, "_save_config", delayed_save)
    monkeypatch.setattr("client.services.llm_cost.load_pricing", lambda: None)
    with ThreadPoolExecutor(max_workers=2) as pool:
        model = pool.submit(lambda: env.app.test_client().put(
            "/settings/model-pricing", json={"model": {"model_name": "test_model"}},
        ))
        assert entered.wait(3)
        account = pool.submit(lambda: env.app.test_client().put(SETTINGS, json=SWITCH))
        try:
            account.result(timeout=0.2)
        except TimeoutError:
            pass
        finally:
            release.set()
        assert model.result(timeout=3).status_code == account.result(timeout=3).status_code == 200

    settings = yaml.safe_load(env.path.read_text(encoding="utf-8"))
    assert settings["model"]["model_name"] == "test_model"
    assert settings["data_source"]["qmt_shared"]["account_id"] == "beta_test"


@pytest.mark.integration
def test_plan_and_approval_expiry_use_the_actual_mysql_boundary(
    account_app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """使用隔离库专属连接上的临时表核验未结束、正好到期和已终止三种边界。"""
    import pymysql
    from client.services.db_pool import DB_CONFIG

    assert DB_CONFIG["database"] == "QTrader_test"
    now = datetime(2026, 11, 17, 15)
    monkeypatch.setattr(trade_plan, "plan_now", lambda: now)
    client = account_app.app.test_client()
    with pymysql.connect(**DB_CONFIG) as connection, connection.cursor() as cursor:
        cursor.execute("CREATE TEMPORARY TABLE trade_plan (status VARCHAR(20), expires_at DATETIME(6))")
        cursor.execute("CREATE TEMPORARY TABLE trade_plan_approval (state VARCHAR(20), expires_at DATETIME(6))")
        cursor.execute("CREATE TEMPORARY TABLE plan_alert_log (id INT PRIMARY KEY)")
        future = now + timedelta(microseconds=1)
        cursor.executemany("INSERT INTO trade_plan VALUES (%s,%s)", [("cancelled", future), ("active", future)])
        cursor.executemany("INSERT INTO trade_plan_approval VALUES (%s,%s)",
                           [("saved", future), ("pending", future)])

        def query(sql: str, params: tuple = ()) -> list[dict[str, int]]:
            assert sql.startswith("SELECT")
            cursor.execute(sql, params)
            return [{"busy": 1} for _ in cursor.fetchall()]

        monkeypatch.setattr(trade_plan, "execute_query", query)
        active = client.put(SETTINGS, json=SWITCH)
        cursor.execute("UPDATE trade_plan SET expires_at=%s WHERE status='active'", (now,))
        pending = client.put(SETTINGS, json=SWITCH)
        cursor.execute("UPDATE trade_plan_approval SET expires_at=%s WHERE state='pending'", (now,))
        expired = client.put(SETTINGS, json=SWITCH)

    assert active.status_code == pending.status_code == 409
    assert expired.status_code == 200 and account_app.manager.switch.call_count == 1


@pytest.fixture
def alert_table(
    account_app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Cursor]:
    """真实提醒 SQL 全部指向同一测试库物理连接的临时表。"""
    import pymysql
    from client.services import db_pool

    assert db_pool.DB_CONFIG["database"] == "QTrader_test"
    account_app.now = datetime(2026, 11, 17, 10, 1, 2, 125000)
    for module in (trade_plan, plan_monitor):
        monkeypatch.setattr(module, "plan_now", lambda: account_app.now)
    monkeypatch.setattr(plan_monitor, "ensure_alert_schema", lambda: None)
    with pymysql.connect(**db_pool.DB_CONFIG) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT DATABASE()")
        assert cursor.fetchone()[0].lower() == "qtrader_test"
        cursor.execute(
            "CREATE TEMPORARY TABLE plan_alert_log (id INT AUTO_INCREMENT PRIMARY KEY, alert_id VARCHAR(80) UNIQUE,"
            " plan_date DATE,"
            " stock_code VARCHAR(20), stock_name VARCHAR(30), trigger_type VARCHAR(20), trigger_text TEXT,"
            " trigger_price DECIMAL(17,8), last_price DECIMAL(17,8), plan_action VARCHAR(20), fired_at DATETIME,"
            " status VARCHAR(20) DEFAULT 'fired', plan_version_id INT, condition_id VARCHAR(80), quote_evidence JSON)"
        )

        def query(sql: str, params: tuple = ()) -> list[dict[str, Any]]:
            assert sql.startswith("SELECT")
            if "plan_alert_log" not in sql:
                return []
            cursor.execute(sql, params)
            return db_pool.rows_as_dicts(cursor)

        monkeypatch.setattr(trade_plan, "execute_query", query)
        monkeypatch.setattr(db_pool, "execute_query", query)
        isolated = SimpleNamespace(cursor=connection.cursor, commit=connection.commit, close=lambda: None,
                                   begin=connection.begin, rollback=connection.rollback)
        monkeypatch.setattr(db_pool, "get_connection", lambda: isolated)
        monkeypatch.setattr(plan_monitor, "get_connection", lambda: isolated)
        yield cursor


def test_account_revision_binds_all_read_paths_and_alerts(
    account_app: SimpleNamespace, alert_table: Cursor, notifications: Mock,
) -> None:
    """同一源的账户、活动与提醒可以拼接，缓存失效不换源，真正重建时换版。"""
    client = account_app.app.test_client()
    urls = [f"/account/{name}" for name in ("asset", "positions", "portfolio/summary", "orders", "deals")]
    urls.extend([ALERTS, f"{ALERTS}?status=fired"])
    alert_table.execute("INSERT INTO plan_alert_log (alert_id,fired_at) VALUES ('first-account',%s)", (account_app.now,))

    original = [client.get(url).get_json() for url in urls]
    token = original[0]["account_revision"]
    assert re.fullmatch("[a-f0-9]{32}", token)
    assert all(row["account_revision"] == token and row["code"] == 200 for row in original)
    assert client.get(urls[0]).get_json()["cached"]
    assert "account_revision" not in client.get("/account/health").get_json()
    assert "account_revision" not in client.get(SETTINGS).get_json()
    account_api.invalidate_cache("summary")
    assert client.post("/account/connect").get_json()["code"] == 200
    assert all(client.get(url).get_json()["account_revision"] == token for url in urls)
    notifications.assert_not_called()

    assert client.put(SETTINGS, json=SWITCH).get_json()["code"] == 200
    fresh = [client.get(url).get_json() for url in urls]
    current = fresh[0]["account_revision"]
    assert re.fullmatch("[a-f0-9]{32}", current) and current != token
    assert all(row["account_revision"] == current and row["code"] == 200 for row in fresh)
    assert fresh[0]["data"] == {"cash": 202} and not fresh[-1]["data"]["alerts"]
    notifications.assert_called_once_with({"topic": "account_changed", "type": "invalidate"})


def test_same_account_reload_cannot_relabel_late_alert_results(
    account_app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, notifications: Mock,
) -> None:
    """同账号重建允许和提醒查询交错，旧数据不能贴上新版本返回。"""
    from client.services import db_pool

    entered, release = Event(), Event()
    client = account_app.app.test_client()
    account_app.next = account_app.current
    previous = client.get("/account/asset").get_json()

    def delayed_read(*_: object) -> list[dict]:
        entered.set()
        assert release.wait(5)
        return [{"alert_id": "private-alert"}]

    monkeypatch.setattr(plan_monitor, "ensure_alert_schema", lambda: None)
    monkeypatch.setattr(db_pool, "execute_query", delayed_read)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(lambda: account_app.app.test_client().get(ALERTS))
        try:
            assert entered.wait(3)
            assert client.put(SETTINGS, json={}).get_json()["code"] == 200
        finally:
            release.set()
        stale = pending.result(timeout=3)

    assert stale.status_code == 503 and stale.get_json()["data"] is None
    assert "account_revision" not in stale.get_json() and "private-alert" not in stale.get_data(as_text=True)
    assert client.get("/account/asset").get_json()["account_revision"] != previous["account_revision"]
    notifications.assert_called_once_with({"topic": "account_changed", "type": "invalidate"})


def test_failed_reapply_notifies_without_leaking_data_and_retry_rotates_revision(
    account_app: SimpleNamespace, alert_table: Cursor, notifications: Mock,
) -> None:
    """同账号应用失败也应通知页面清空，恢复后只接受新的版本。"""
    client = account_app.app.test_client()
    alert_table.execute("INSERT INTO plan_alert_log (alert_id,fired_at) VALUES ('private-alert',%s)", (account_app.now,))
    previous = client.get("/account/asset").get_json()
    account_app.manager.switch.side_effect = RuntimeError("内部错误")

    assert client.put(SETTINGS, json={}).get_json()["data"]["configuration_saved"] is True
    notifications.assert_called_once_with({"topic": "account_changed", "type": "invalidate"})
    for url in ("/account/asset", "/account/positions", "/account/portfolio/summary", "/account/orders",
                "/account/deals", ALERTS, f"{ALERTS}?status=fired"):
        data = client.get(url).get_json()
        assert data["code"] == 503 and data["data"] is None and "account_revision" not in data
        assert "private-alert" not in str(data) and "101" not in str(data)

    account_app.manager.switch.side_effect = None
    retry = client.put(SETTINGS, json={})
    assert retry.get_json()["code"] == 200 and notifications.call_count == 2
    current = client.get("/account/asset").get_json()["account_revision"]
    assert current != previous["account_revision"] and client.get(ALERTS).get_json()["account_revision"] == current


def test_account_change_notification_is_sent_outside_locks(account_app: SimpleNamespace, notifications: Mock) -> None:
    """发送失效通知时设置、计划和读取保护已释放，推送失败不篡改配置回执。"""
    client = account_app.app.test_client()
    observed = []

    def inspect_notification(message: dict) -> None:
        assert settings_api._SETTINGS_WRITE_LOCK.acquire(blocking=False)
        try:
            with trade_plan.using_plan_account():
                observed.append((message, account_api._ACCOUNT_RELOADING))
        finally:
            settings_api._SETTINGS_WRITE_LOCK.release()
        raise ConnectionError("连接已断开")

    notifications.side_effect = inspect_notification
    response = client.put(SETTINGS, json=SWITCH)
    assert response.get_json()["code"] == 200
    assert observed == [({"topic": "account_changed", "type": "invalidate"}, False)]


@pytest.mark.integration
def test_same_second_alerts_remain_separate_and_old_ack_is_rejected(
    account_app: SimpleNamespace, alert_table: Cursor,
) -> None:
    """隔离表覆盖同秒换户、今日上下界、重新加载、当日列表和已读的同一条边界。"""
    client = account_app.app.test_client()
    now = account_app.now
    insert = "INSERT INTO plan_alert_log (alert_id, fired_at) VALUES (%s,%s)"
    alert_table.executemany(insert, [("old", now), ("old_rounded_up", now.replace(microsecond=900000))])
    initial = client.get(ALERTS).get_json()["data"]["alerts"]
    assert client.put(SETTINGS, json=SWITCH).status_code == 200
    alert_table.executemany(insert, [("new", now), ("yesterday", now - timedelta(days=1)),
                                     ("tomorrow", now + timedelta(days=1))])
    changed = client.get(ALERTS)
    assert client.put(SETTINGS, json={"qmt_shared": {"auto_inject": False}}).status_code == 200
    unread = client.get(f"{ALERTS}?status=fired").get_json()["data"]["alerts"]
    assert [row["alert_id"] for row in unread] == ["new"]
    for alert in ("old", "old_rounded_up", "yesterday", "tomorrow", "unknown"):
        denied = client.post(f"{ALERTS}/{alert}")
        assert denied.status_code == 404
        assert denied.get_json()["data"] == {"reason_code": "alert_out_of_scope", "alert_date": "2026-11-17"}
    assert client.post(f"{ALERTS}/new").status_code == 200
    assert client.post(f"{ALERTS}/new").status_code == 200
    reloaded = client.get(ALERTS).get_json()["data"]["alerts"]
    alert_table.execute("SELECT alert_id, status FROM plan_alert_log ORDER BY id")
    saved = alert_table.fetchall()

    assert {row["alert_id"] for row in initial} == {"old", "old_rounded_up"}
    assert [row["alert_id"] for row in changed.get_json()["data"]["alerts"]] == ["new"]
    assert changed.cache_control.no_store
    assert [(row["alert_id"], row["status"]) for row in reloaded] == [("new", "acked")]
    assert list(saved) == [("old", "fired"), ("old_rounded_up", "fired"), ("new", "acked"),
                           ("yesterday", "fired"), ("tomorrow", "fired")]
    assert "plan_alert_boundary" not in client.get(SETTINGS).get_data(as_text=True)


@pytest.mark.integration
def test_acknowledgement_can_be_retried_and_old_push_is_not_unread(
    account_app: SimpleNamespace, alert_table: Cursor,
) -> None:
    """第一次应答丢失时允许重试。迟到的同一条推送不再形成未读。"""
    client = account_app.app.test_client()
    alert_table.execute("INSERT INTO plan_alert_log (alert_id,fired_at) VALUES ('one',%s)", (account_app.now,))

    assert client.post(f"{ALERTS}/one").status_code == 200
    assert client.post(f"{ALERTS}/one").status_code == 200
    assert client.get(f"{ALERTS}?status=fired").get_json()["data"] == {
        "alerts": [], "alert_date": "2026-11-17", "has_more": False,
    }
    assert client.get(f"{ALERTS}?status=unknown").status_code == 400


@pytest.mark.integration
def test_unread_alerts_filter_before_limit_and_retain_real_day(
    account_app: SimpleNamespace, alert_table: Cursor,
) -> None:
    """较早的未读不能被最近五十条已读记录挤出。应答后续读，跨日移除旧提醒。"""
    now = account_app.now
    client = account_app.app.test_client()
    alert_table.executemany(
        "INSERT INTO plan_alert_log (alert_id, fired_at, status) VALUES (%s,%s,%s)",
        [(f"unread-{i}", now - timedelta(minutes=1), "fired") for i in range(51)]
        + [(f"read-{i}", now, "acked") for i in range(50)]
        + [("next-day", now + timedelta(days=1), "fired")],
    )
    path = f"{ALERTS}?status=fired&limit=50"
    recent = client.get(f"{ALERTS}?limit=50").get_json()["data"]["alerts"]
    assert all(row["status"] == "acked" for row in recent)
    first = client.get(path).get_json()["data"]

    assert [row["alert_id"] for row in first["alerts"]] == [f"unread-{i}" for i in range(50)]
    assert first["has_more"] and first["alert_date"] == "2026-11-17"
    assert client.post(f"{ALERTS}/unread-0").status_code == 200
    second = client.get(path).get_json()["data"]
    assert not second["has_more"]
    assert [row["alert_id"] for row in second["alerts"]] == [f"unread-{i}" for i in range(1, 51)]
    account_app.now = now + timedelta(days=1)
    tomorrow = client.get(path).get_json()["data"]
    assert tomorrow["alert_date"] == "2026-11-18"
    assert [row["alert_id"] for row in tomorrow["alerts"]] == ["next-day"]
    assert client.post(f"{ALERTS}/unread-1").get_json()["data"]["reason_code"] == "alert_out_of_scope"


@pytest.mark.integration
def test_alert_broadcast_matches_database_time_and_is_not_replayed_after_restart(
    account_app: SimpleNamespace, alert_table: Cursor, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模拟跨秒取锁，触发时刻须与真实落库秒一致，重启再次命中不重复推送。"""
    from client.services import alert_router, market_ws

    account_app.now = account_app.now.replace(microsecond=900000)
    now = account_app.now
    alert_table.execute("CREATE TEMPORARY TABLE trade_plan (stock_code VARCHAR(20), plan_version_id INT, status TEXT)")
    alert_table.execute("CREATE TEMPORARY TABLE trade_plan_version (id INT, confirmed_at DATETIME, effective_until DATETIME)")
    alert_table.execute("INSERT INTO trade_plan VALUES ('600519.SH',7,'active')")
    alert_table.execute("INSERT INTO trade_plan_version VALUES (7,%s,%s)", (now - timedelta(hours=1), now + timedelta(hours=1)))
    plan = {"stock_code": "600519.SH", "stock_name": "测试", "plan_date": now.date(), "plan_version_id": 7}
    rule = {"condition_id": "take_profit-1", "price": "12", "direction": "at_or_above",
            "condition": "达到12元", "action": "复核"}
    socket = Mock()
    monkeypatch.setattr(market_ws, "_connections", {socket})
    monkeypatch.setattr(alert_router, "alert", Mock())
    for _ in range(2):
        monitor = plan_monitor.PlanTriggerMonitor()
        for seconds in (4, 2):
            quote = now - timedelta(seconds=seconds)
            monitor._evaluate(plan, "take_profit", rule, (quote, Decimal("12.10")), quote, "20261117")

    socket.send.assert_called_once()
    message = json.loads(socket.send.call_args.args[0])
    assert message["topic"] == "plan_alert" and message["type"] == "alert"
    fired = message["data"]
    alert_table.execute("SELECT alert_id,fired_at FROM plan_alert_log")
    assert list(alert_table.fetchall()) == [(fired["alert_id"], now.replace(microsecond=0))]
    assert fired["fired_at"] == now.isoformat(timespec="seconds")
    rows = account_app.app.test_client().get(f"{ALERTS}?status=fired").get_json()["data"]["alerts"]
    assert len(rows) == 1 and rows[0]["fired_at"] == fired["fired_at"]


@pytest.mark.parametrize(("error_number", "expected"), [(1146, 200), (1142, 503)])
def test_only_absent_alert_table_permits_an_empty_boundary(
    account_app: SimpleNamespace, error_number: int, expected: int,
) -> None:
    """首次未建表允许切换，查询权限不足等错误不得视作无历史。"""
    from pymysql.err import ProgrammingError

    def read(sql: str, *_: Any) -> list[dict[str, Any]]:
        if "plan_alert_log" in sql:
            raise ProgrammingError(error_number, "测试提醒查询失败")
        return []

    account_app.plans.side_effect = read
    before = account_app.path.read_bytes()

    response = account_app.app.test_client().put(SETTINGS, json=SWITCH)

    assert response.status_code == expected
    if expected == 200:
        config = yaml.safe_load(account_app.path.read_text(encoding="utf-8"))
        assert config["data_source"]["plan_alert_boundary"]["last_id"] == 0
    else:
        assert account_app.path.read_bytes() == before
        account_app.manager.switch.assert_not_called()


def test_alerts_cannot_cross_an_in_progress_account_switch(
    account_app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """配置写入或数据源重建中不能读或标记上一账户的提醒。"""
    from client.services import db_pool

    no_query = Mock(side_effect=AssertionError("切换中不得访问提醒"))
    monkeypatch.setattr(plan_monitor, "ensure_alert_schema", no_query)
    monkeypatch.setattr(db_pool, "get_connection", no_query)
    client = account_app.app.test_client()

    with trade_plan.changing_plan_account():
        read = client.get(ALERTS)
        ack = client.post(f"{ALERTS}/old")

    assert read.status_code == ack.status_code == 409
    no_query.assert_not_called()


def test_invalid_alert_boundary_cannot_expose_all_history(
    account_app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """内部边界异常时必须提示，不能借无配置分支暴露上一账户记录。"""
    from client.services import db_pool

    config = yaml.safe_load(account_app.path.read_text(encoding="utf-8"))
    config["data_source"]["plan_alert_boundary"] = {"at": "invalid", "last_id": 0}
    account_app.path.write_text(yaml.safe_dump(config), encoding="utf-8")
    no_query = Mock(side_effect=AssertionError("边界异常时不得访问提醒"))
    monkeypatch.setattr(plan_monitor, "ensure_alert_schema", no_query)
    monkeypatch.setattr(db_pool, "get_connection", no_query)
    client = account_app.app.test_client()

    read = client.get(ALERTS)
    ack = client.post(f"{ALERTS}/old")

    assert read.status_code == ack.status_code == 503
    assert "提醒" in read.get_json()["msg"]
    no_query.assert_not_called()


@pytest.mark.parametrize(("verified", "rows"), [
    (False, []),
    (False, [{"stock_code": "600000.SH", "volume": 100}]),
    (True, [{"stock_code": "600000.SH", "volume": 100}, {"stock_code": "600000.SH", "volume": 200}]),
])
def test_preview_rejects_unverified_or_split_position_before_model(
    account_app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, verified: bool, rows: list[dict],
) -> None:
    """未知、分项成本无法确定的持仓不能取首行生成计划，真实空仓保留单独提示。"""
    from client.workflow.trade_plan_flow import collect_preview_data

    build = Mock(side_effect=AssertionError("不应继续采集行情或调用模型"))
    monkeypatch.setattr(trade_plan, "build_snapshot", build)
    read = account_app.current.get_portfolio_summary
    read.return_value = {"source": "qmt_shared", "positions_ok": True, "positions_verified": verified,
                         "positions": rows}

    with pytest.raises(ValueError, match="持仓"):
        collect_preview_data("600000.SH")
    with pytest.raises(ValueError, match="持仓"):
        trade_plan._load_positions()

    read.return_value = {"source": "qmt_shared", "positions_ok": True, "positions_verified": True,
                         "positions": []}
    assert collect_preview_data(None) == {"positions": []}
    build.assert_not_called()


@pytest.mark.parametrize(("verified", "rows", "expected"), [
    (False, [{"code": "600000.SH", "volume": 100}], "holding_unavailable"),
    (True, [], "holding_changed"),
    (True, [{"code": "600000.SH", "volume": 100}, {"code": "600000.SH", "volume": 200}], "holding_changed"),
    (True, [{"code": "600000.SH", "volume": 100}], None),
])
def test_approval_rechecks_only_verified_qmt_quantities(
    account_app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, verified: bool, rows: list[dict],
    expected: str | None,
) -> None:
    """确认读取核验后的完整数量，明确区分空仓、数量变化及未核实。"""
    from client.services import plan_approval
    from client.services.qmt_shared_source import QmtSharedSource

    source = QmtSharedSource.__new__(QmtSharedSource)
    record = {"count": len(rows), "positions": rows, "complete": True}
    if verified:
        record["account_verified"] = True
    source._client = SimpleNamespace(positions=lambda: record)
    monkeypatch.setattr(source, "_available", lambda: True)
    monkeypatch.setattr(source, "get_positions", lambda: [{"stock_code": row["code"], "volume": row["volume"]}
                                                          for row in rows])
    account_app.current = source

    error = plan_approval._holding_error({"stock_code": "600000.SH", "volume": 100})

    assert error == expected


@pytest.mark.parametrize(("volumes", "reason"), [
    (None, "不可核验"), (ConnectionError("连接中断"), "不可核验"),
    ({}, "当前无持仓"), ({"600000.SH": 0}, "当前无持仓"),
    ({"600000.SH": 100}, ""),
])
def test_eligibility_distinguishes_unknown_and_verified_empty(
    account_app: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    volumes: dict[str, int] | Exception | None, reason: str,
) -> None:
    """预校验和审批使用同一数量证据，保留旧接口字段且不暴露错误细节。"""
    from client.app.plan_flow_api import plan_flow_bp
    from client.services import data_inventory
    from client.services.qmt_shared_source import QmtSharedSource

    source = QmtSharedSource.__new__(QmtSharedSource)
    read = Mock(side_effect=volumes) if isinstance(volumes, Exception) else Mock(return_value=volumes)
    monkeypatch.setattr(source, "get_position_volumes", read)
    monkeypatch.setattr(source, "get_positions", lambda: [])
    monkeypatch.setattr(data_inventory, "build_inventory", lambda: {"tasks": []})
    account_app.current = source
    account_app.app.register_blueprint(plan_flow_bp)

    response = account_app.app.test_client().get("/api/agent/trade-plan/flow/eligibility")

    data = response.get_json()["data"]
    assert response.status_code == 200 and data["eligible"] is (not reason)
    assert reason in "".join(data["reasons"]) and "连接中断" not in str(data)
    assert "checked_at" in data and data["warnings"] == []
    read.assert_called_once()
