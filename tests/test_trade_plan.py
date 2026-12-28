"""
交易计划单元测试（28-交易计划持续生效整改SPEC）

测试 trade_plan：逐股 AI 分析 + MySQL 幂等落库 + 查询。
mock 持仓/行情/LLM/数据源，不依赖真实 MySQL 与 QMT。
"""
import json
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from threading import Barrier, Event
from typing import Any
from unittest.mock import patch, MagicMock
from uuid import uuid4

import pytest
from pymysql.err import IntegrityError

pytestmark = pytest.mark.integration


@pytest.fixture
def plan_versions(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """在测试库中只写本例独占的标的，不碰存量计划。"""
    from client.services import trade_plan as tp

    ddl = (Path(__file__).resolve().parents[1] / "Mysql" / "QTrader.sql").read_text(encoding="utf-8")
    create_current = ddl.split("CREATE TABLE IF NOT EXISTS trade_plan (", 1)[1].split(";", 1)[0]
    conn = tp.get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS trade_plan (" + create_current)
    finally:
        conn.close()
    monkeypatch.setattr(tp, "_schema_ready", False)
    monkeypatch.setattr(tp, "plan_expiry", lambda _: datetime(2026, 8, 25, 15))
    tp.ensure_plan_schema()
    code = "T" + uuid4().hex[:19]
    try:
        yield code
    finally:
        tp.execute_query("DELETE FROM trade_plan WHERE stock_code=%s", (code,))
        if tp.execute_query("SHOW TABLES LIKE 'trade_plan_version'"):
            tp.execute_query("DELETE FROM trade_plan_version WHERE stock_code=%s", (code,))


def _version_row(code: str, reason: str) -> dict[str, str | int]:
    return {"stock_code": code, "action": "hold", "confidence": 70, "reason": reason,
            "snapshot_json": '{"plan_evidence":{"kline_date":"2026-08-17"}}', "plan_json": "{}",
            "trace_id": "7a" * 16}


# ── 辅助 ──


def _position(code="600519.SH", name="贵州茅台", volume=100, avg=1800.0,
              last=1850.0, weight=0.15):
    """构造持仓 dict（与 get_portfolio_summary positions 字段对齐）"""
    mv = volume * last
    profit_ratio = round((last / avg - 1) * 100, 2) if avg else 0.0
    return {
        "stock_code": code, "stock_name": name, "volume": volume,
        "can_use_volume": volume, "avg_price": avg, "last_price": last,
        "market_value": mv, "profit": round((last - avg) * volume, 2),
        "profit_ratio": profit_ratio, "weight_pct": weight,
    }


def _snapshot(code="600519.SH"):
    """固定因子快照"""
    return {
        "stock_code": code, "date": "2026-08-17",
        "close": 1850.0, "change_pct": 0.8, "trend": "up",
        "factors": {"rsi": 61.88, "macd_hist": 0.235, "mfi": 62.49},
        "percentiles": {"rsi": 88, "macd_hist": 52, "mfi": 80},
        "patterns": {"吞没形态": 100},
    }


def _fake_llm(action="hold", confidence=70, reason="持有观望",
              risk="回调风险"):
    """构造固定返回的 fake llm_call"""
    def _call(system, user):
        return {"action": action, "confidence": confidence,
                "reason": reason, "risk": risk}
    return _call


def _fake_env(label="趋势市", ratio=0.7, avg_adx=28.5):
    return {"date": "2026-08-17", "stock_count": 100,
            "trending_ratio": ratio, "label": label,
            "avg_adx": avg_adx, "breakdown": {}}


def _fake_strategy_meta(key):
    """模拟 StrategyMeta"""
    m = MagicMock()
    m.key = key
    m.default_params = {"adx_env": "none"}
    m.timeframe = "1d"
    return m


class _FakeConn:
    """最小化连接 mock"""
    def __init__(self, rowcount=1):
        self.committed = False
        self.last_sql = ""
        self.last_params = ()
        self.rowcount = rowcount
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def cursor(self):
        return self
    def execute(self, sql, params=None):
        self.last_sql = sql
        self.last_params = params or ()
    def commit(self):
        self.committed = True
    def close(self):
        pass


# ── 1. _validate_result 校验 ──


class TestValidateResult:
    def test_valid_result(self):
        """合法输入返回归一化 dict"""
        from client.services.trade_plan import _validate_result
        raw = {"action": "add", "confidence": 85, "reason": "趋势向上", "risk": "高位风险"}
        pos = _position()
        result = _validate_result(raw, pos)
        assert result["action"] == "add"
        assert result["confidence"] == 85
        assert result["reason"] == "趋势向上"
        assert result["stock_code"] == "600519.SH"

    def test_invalid_action_raises(self):
        """非法 action 抛 ValueError"""
        from client.services.trade_plan import _validate_result
        with pytest.raises(ValueError, match="action"):
            _validate_result({"action": "sell", "confidence": 50,
                              "reason": "x", "risk": "y"}, _position())

    def test_confidence_out_of_range_raises(self):
        """confidence 越界抛 ValueError"""
        from client.services.trade_plan import _validate_result
        for bad in (-1, 101, "abc"):
            with pytest.raises(ValueError, match="confidence"):
                _validate_result({"action": "hold", "confidence": bad,
                                  "reason": "x", "risk": "y"}, _position())

    def test_missing_reason_raises(self):
        """reason 缺失抛 ValueError"""
        from client.services.trade_plan import _validate_result
        with pytest.raises(ValueError, match="reason"):
            _validate_result({"action": "hold", "confidence": 50,
                              "reason": "", "risk": "y"}, _position())


# ── 2. _build_plan_prompt 内容 ──


class TestBuildPrompt:
    def test_contains_all_sections(self):
        """prompt 含持仓/大盘环境/策略信号/因子快照（特征缺失时无该段）"""
        from client.services.trade_plan import _build_plan_prompt
        signals = [{"strategy_key": "macd-cross", "side": "buy", "reason": "金叉", "status": "triggered",
                    "family": "趋势", "revision": "a" * 64, "observed_at": "2026-10-13"}]
        env = _fake_env()
        with patch("client.services.intraday_fund_features.get_fund_features",
                   return_value=None):
            prompt = _build_plan_prompt(_position(), _snapshot(), signals, env)
        assert "600519.SH" in prompt and "贵州茅台" in prompt
        assert "趋势市" in prompt
        assert "macd-cross" in prompt
        assert "rsi" in prompt and "88%" in prompt
        assert "【分时资金特征" not in prompt

    def test_no_signals_section(self):
        """无策略信号时 prompt 不含【策略信号】段"""
        from client.services.trade_plan import _build_plan_prompt
        with patch("client.services.intraday_fund_features.get_fund_features",
                   return_value=None):
            prompt = _build_plan_prompt(_position(), _snapshot(), [], _fake_env())
        assert "【策略信号】" not in prompt or "无" in prompt

    def test_fund_feature_section(self):
        """特征可用时 prompt 含【分时资金特征·估算】段"""
        from client.services.trade_plan import _build_plan_prompt
        fake = {"summary": "5日疑似净流入 +1200 万（持续流入），尾盘抢筹2次"}
        with patch("client.services.intraday_fund_features.get_fund_features",
                   return_value=fake):
            prompt = _build_plan_prompt(_position(), _snapshot(), [], _fake_env())
        assert "【分时资金特征·估算】" in prompt
        assert "疑似净流入" in prompt

    def test_fund_feature_exception_silent(self):
        """特征获取抛异常 → prompt 正常生成（静默降级）"""
        from client.services.trade_plan import _build_plan_prompt
        with patch("client.services.intraday_fund_features.get_fund_features",
                   side_effect=RuntimeError("bridge down")):
            prompt = _build_plan_prompt(_position(), _snapshot(), [], _fake_env())
        assert "600519.SH" in prompt
        assert "【分时资金特征" not in prompt


# ── 3. generate_plans 逐股分析 ──


class TestGeneratePlans:
    def test_single_stock_plan(self):
        """单只持仓 → 生成一条 plan，落库调用一次"""
        from client.services import trade_plan
        fake_plan = {"action": "hold", "confidence": 70, "reason": "观望",
                     "risk": "回调"}
        with patch.object(trade_plan, "_load_positions",
                          return_value=[_position()]), \
             patch("client.services.trade_plan.get_market_env",
                   return_value=_fake_env()), \
             patch("client.services.trade_plan.build_snapshot",
                   return_value=_snapshot()), \
             patch("client.services.trade_plan._collect_strategy_signals",
                   return_value=[]), \
             patch("client.services.trade_plan.analyze_position",
                   return_value=fake_plan), \
             patch("client.services.trade_plan.save_plan") as mock_save:
            result = trade_plan.generate_plans(llm_call=_fake_llm())
        assert result["total"] == 1
        assert len(result["plans"]) == 1
        assert result["plans"][0]["action"] == "hold"
        mock_save.assert_called_once()

    def test_generate_single_stock(self):
        """指定 stock_code 只生成该只持仓的计划"""
        from client.services import trade_plan
        fake_plan = {"action": "hold", "confidence": 70, "reason": "观望",
                     "risk": "回调"}
        pos = _position()
        with patch.object(trade_plan, "_load_positions",
                          return_value=[pos]), \
             patch("client.services.trade_plan.get_market_env",
                   return_value=_fake_env()), \
             patch("client.services.trade_plan.build_snapshot",
                   return_value=_snapshot()), \
             patch("client.services.trade_plan._collect_strategy_signals",
                   return_value=[]), \
             patch("client.services.trade_plan.analyze_position",
                   return_value=fake_plan), \
             patch("client.services.trade_plan.save_plan") as mock_save:
            result = trade_plan.generate_plans(llm_call=_fake_llm(),
                                               stock_code="600519.SH")
        assert result["total"] == 1
        assert len(result["plans"]) == 1
        mock_save.assert_called_once()

    def test_generate_single_stock_not_found(self):
        """指定不在持仓中的 stock_code → 抛 ValueError"""
        from client.services import trade_plan
        with patch.object(trade_plan, "_load_positions",
                          return_value=[_position(code="000001.SZ")]):
            with pytest.raises(ValueError, match="未找到"):
                trade_plan.generate_plans(llm_call=_fake_llm(),
                                          stock_code="600519.SH")

    def test_empty_positions_raises(self):
        """无持仓 → 抛 ValueError"""
        from client.services import trade_plan
        with patch.object(trade_plan, "_load_positions", return_value=[]):
            with pytest.raises(ValueError, match="暂无持仓"):
                trade_plan.generate_plans(llm_call=_fake_llm())

    def test_snapshot_failure_skips(self):
        """快照数据不足 → 记入 skipped，不中断其他股"""
        from client.services import trade_plan
        pos1 = _position(code="600519.SH", name="贵州茅台")
        pos2 = _position(code="000001.SZ", name="平安银行")
        call_count = {"n": 0}

        def bs(code, *a, **k):
            if code == "600519.SH":
                raise ValueError("数据不足")
            return _snapshot(code)

        with patch.object(trade_plan, "_load_positions",
                          return_value=[pos1, pos2]), \
             patch("client.services.trade_plan.get_market_env",
                   return_value=_fake_env()), \
             patch("client.services.trade_plan.build_snapshot",
                   side_effect=bs), \
             patch("client.services.trade_plan._collect_strategy_signals",
                   return_value=[]), \
             patch("client.services.trade_plan.analyze_position",
                   return_value={"action": "hold", "confidence": 60,
                                 "reason": "", "risk": ""}), \
             patch("client.services.trade_plan.save_plan") as mock_save:
            result = trade_plan.generate_plans(llm_call=_fake_llm())
        assert result["total"] == 2
        assert len(result["skipped"]) == 1
        assert result["skipped"][0]["stock_code"] == "600519.SH"
        assert mock_save.call_count == 1  # 只保存成功分析的那只

    def test_llm_failure_records_failed(self):
        """单股 LLM 失败 → 记入 failed，不中断"""
        from client.services import trade_plan

        def boom(*a, **k):
            raise RuntimeError("LLM 连接超时")

        with patch.object(trade_plan, "_load_positions",
                          return_value=[_position()]), \
             patch("client.services.trade_plan.get_market_env",
                   return_value=_fake_env()), \
             patch("client.services.trade_plan.build_snapshot",
                   return_value=_snapshot()), \
             patch("client.services.trade_plan._collect_strategy_signals",
                   return_value=[]), \
             patch("client.services.trade_plan.analyze_position",
                   side_effect=boom), \
             patch("client.services.trade_plan.save_plan") as mock_save:
            result = trade_plan.generate_plans(llm_call=_fake_llm())
        assert len(result["failed"]) == 1
        assert result["failed"][0]["error"] == "LLM 连接超时"
        mock_save.assert_not_called()


# ── 4. _collect_strategy_signals 信号联动 ──


class TestCollectSignals:
    def test_only_runs_approved_revision(self) -> None:
        """只运行审核版本；代码变更或无准入的策略不参与计划。"""
        from client.services import trade_plan
        from client.domain.models import Signal, SignalSide
        from client.services.signal_runner import SignalEvaluation

        fake_signal = Signal(side=SignalSide.BUY, stock_code="600519.SH",
                             price=1850.0, reason="金叉", strategy_key="macd-cross")
        with patch("client.services.trade_plan.get_strategy_loader") as mock_loader, \
             patch("client.services.trade_plan.SignalRunner") as mock_runner_cls, \
             patch("client.services.trade_plan.plan_strategy_revision", return_value="a" * 64), \
             patch("client.services.trade_plan.trade_config", return_value={"plan_strategy_approvals": {
                 "macd-cross": {"revision": "a" * 64, "review_ref": "review-1", "family": "趋势"},
                 "ma-crossover": {"revision": "b" * 64, "review_ref": "review-2", "family": "趋势"},
             }}):
            mock_loader.return_value.get_meta.side_effect = _fake_strategy_meta
            mock_runner_cls.return_value.evaluate.return_value = SignalEvaluation(
                "triggered", fake_signal, "2026-10-13"
            )
            signals = trade_plan._collect_strategy_signals("600519.SH", {})
        mock_runner_cls.return_value.evaluate.assert_called_once()
        assert [row["status"] for row in signals] == ["triggered", "revision_mismatch"]
        assert signals[0]["strategy_key"] == "macd-cross"
        assert signals[0]["side"] == "buy"
        assert signals[0]["review_ref"] == "review-1"
        assert signals[0]["observed_at"] == "2026-10-13"
        assert "side" not in signals[1]

    def test_no_approval_does_not_load_strategies(self) -> None:
        """审核名单为空时不运行任何策略。"""
        from client.services import trade_plan

        with patch("client.services.trade_plan.get_strategy_loader") as loader, \
             patch("client.services.trade_plan.trade_config", return_value={}):
            assert trade_plan._collect_strategy_signals("600519.SH", {}) == []
        loader.assert_not_called()


# ── 5. 落库与查询 ──


class TestPersistence:
    def test_concurrent_save_keeps_history_and_current_pointer(
        self, plan_versions: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """同股首次并发保存时，旧版保留正文，生效区间按写入顺序衔接。"""
        from client.services import trade_plan as tp

        start = Barrier(2)
        times = iter((datetime(2026, 8, 18, 10), datetime(2026, 8, 18, 10, 1)))
        monkeypatch.setattr(tp, "plan_now", lambda: next(times))

        def save(reason: str) -> int:
            start.wait(timeout=5)
            return tp.save_plan({**_version_row(plan_versions, reason), "plan_date": "2026-08-18"})

        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(save, ["先后并发一", "先后并发二"]))

        versions = tp.execute_query(
            "SELECT id, body, trace_id, confirmed_at, effective_until, end_reason "
            "FROM trade_plan_version WHERE stock_code=%s ORDER BY confirmed_at", (plan_versions,),
        )
        current = tp.execute_query("SELECT * FROM trade_plan WHERE stock_code=%s", (plan_versions,))[0]
        first, latest = versions
        assert {row["id"] for row in versions} == set(ids)
        assert first["confirmed_at"] < first["effective_until"] == latest["confirmed_at"]
        assert first["end_reason"] == "replaced"
        assert latest["effective_until"] == current["expires_at"] == datetime(2026, 8, 25, 15)
        assert first["trace_id"] == latest["trace_id"] == "7a" * 16
        assert current["plan_version_id"] == latest["id"]
        assert {json.loads(row["body"])["reason"] for row in versions} == {"先后并发一", "先后并发二"}
        assert current["reason"] == json.loads(latest["body"])["reason"]

    def test_duplicate_execution_rolls_back_current_and_version(
        self, plan_versions: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """重复执行标识被数据库拒绝，旧版正文与生效区间都不受影响。"""
        from client.services import trade_plan as tp

        monkeypatch.setattr(tp, "plan_now", lambda: datetime(2026, 8, 18, 10))
        execution = uuid4().hex
        saved = tp.save_plan(_version_row(plan_versions, "原确认"), execution_id=execution)
        monkeypatch.setattr(tp, "plan_now", lambda: datetime(2026, 8, 18, 11))

        with pytest.raises(IntegrityError):
            tp.save_plan(_version_row(plan_versions, "不同内容"), execution_id=execution)

        current = tp.execute_query("SELECT * FROM trade_plan WHERE stock_code=%s", (plan_versions,))[0]
        versions = tp.execute_query("SELECT * FROM trade_plan_version WHERE stock_code=%s", (plan_versions,))
        assert [row["id"] for row in versions] == [current["plan_version_id"]] == [saved]
        assert current["reason"] == "原确认"
        assert versions[0]["effective_until"] == datetime(2026, 8, 25, 15)

    def test_process_exit_before_commit_preserves_last_version(
        self, plan_versions: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """写入版本和指针后立即结束独立进程，MySQL 应回滚两处变更。"""
        from client.services import trade_plan as tp

        monkeypatch.setattr(tp, "plan_now", lambda: datetime(2026, 8, 18, 10))
        saved = tp.save_plan(_version_row(plan_versions, "已提交"))
        execution = uuid4().hex
        program = """
import os
import sys
from datetime import datetime
from client.services import trade_plan as tp
from db_config import DB_CONFIG

if DB_CONFIG['database'] != 'QTrader_test':
    raise RuntimeError('中断演练只允许连接 QTrader_test')
tp.plan_now = lambda: datetime(2026, 8, 18, 11)
tp.plan_expiry = lambda _: datetime(2026, 8, 25, 15)
conn = tp.get_connection()
conn.begin()
with conn.cursor() as cur:
    tp.write_plan_version(cur, {'stock_code': sys.argv[1], 'action': 'reduce',
                               'confidence': 80}, execution_id=sys.argv[2])
os._exit(42)
"""
        interrupted = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", program, plan_versions, execution],
            capture_output=True, encoding="utf-8", timeout=15, check=False,
        )

        assert interrupted.returncode == 42, interrupted.stderr
        current = tp.execute_query("SELECT * FROM trade_plan WHERE stock_code=%s", (plan_versions,))[0]
        versions = tp.execute_query("SELECT * FROM trade_plan_version WHERE stock_code=%s", (plan_versions,))
        assert current["plan_version_id"] == saved
        assert current["reason"] == "已提交"
        assert [row["id"] for row in versions] == [saved]
        assert versions[0]["end_reason"] is None
        assert versions[0]["effective_until"] == datetime(2026, 8, 25, 15)

    @pytest.mark.parametrize("status", ["executed", "cancelled"])
    def test_end_current_plan_closes_version(
        self, plan_versions: str, monkeypatch: pytest.MonkeyPatch, status: str,
    ) -> None:
        """主动结束只关闭版本的有效区间，不改保存时的正文。"""
        from client.services import trade_plan as tp

        monkeypatch.setattr(tp, "plan_now", lambda: datetime(2026, 8, 18, 10))
        saved = tp.save_plan(_version_row(plan_versions, "待结束"))
        closed_at = datetime(2026, 8, 18, 13)
        monkeypatch.setattr(tp, "plan_now", lambda: closed_at)

        assert tp.set_plan_status(plan_versions, status, plan_version_id=saved)
        assert not tp.set_plan_status(plan_versions, status, plan_version_id=saved)
        current = tp.query_plans(status="all", stock_code=plan_versions)[0]
        version = tp.execute_query("SELECT * FROM trade_plan_version WHERE id=%s", (saved,))[0]
        assert current["plan_version_id"] == saved
        assert current["status"] == version["end_reason"] == status
        assert current["status_reason"] == {"executed": "用户手动标记已执行", "cancelled": "用户手动作废"}[status]
        assert version["effective_until"] == closed_at
        assert json.loads(version["body"])["reason"] == "待结束"

        monkeypatch.setattr(tp, "plan_now", lambda: datetime(2026, 8, 18, 14))
        renewed = tp.save_plan(_version_row(plan_versions, "新计划"))
        current = tp.query_plans(status="active", stock_code=plan_versions)[0]
        assert current["plan_version_id"] == renewed != saved
        assert current["status_reason"] is None
        assert tp.execute_query("SELECT * FROM trade_plan_version WHERE id=%s", (saved,))[0] == version

    @pytest.mark.parametrize("status", ["executed", "cancelled"])
    def test_old_tab_cannot_end_a_concurrently_replaced_plan(
        self, plan_versions: str, monkeypatch: pytest.MonkeyPatch, status: str,
    ) -> None:
        """提交新版本持锁期间，旧页面请求须在取到锁后重新比对，不能结束新版本。"""
        from flask import Flask
        from pymysql.cursors import Cursor
        from client.app.plans_api import plans_bp
        from client.services import trade_plan as tp

        app = Flask(__name__)
        app.register_blueprint(plans_bp)
        path = f"/api/local/plans/{plan_versions}/status"
        monkeypatch.setattr(tp, "plan_now", lambda: datetime(2026, 8, 18, 10))
        first = tp.save_plan(_version_row(plan_versions, "旧页面"))
        monkeypatch.setattr(tp, "plan_now", lambda: datetime(2026, 8, 18, 11))
        locking = Event()
        execute = Cursor.execute

        def notify_lock(cur: Cursor, sql: str, args: Any = None) -> int:
            if "FROM trade_plan " in sql and "FOR UPDATE" in sql:
                locking.set()
            return execute(cur, sql, args)

        conn = tp.get_connection()
        try:
            conn.begin()
            with conn.cursor() as cur:
                latest = tp.write_plan_version(cur, _version_row(plan_versions, "刚确认"))
            monkeypatch.setattr(Cursor, "execute", notify_lock)
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(app.test_client().post, path,
                                     json={"status": status, "plan_version_id": first})
                try:
                    assert locking.wait(timeout=5)
                finally:
                    conn.commit()
                response = future.result(timeout=5)
        finally:
            conn.close()

        assert response.status_code == 409
        assert response.get_json()["data"]["reason_code"] == "plan_version_conflict"
        assert tp.query_plans(stock_code=plan_versions)[0]["plan_version_id"] == latest
        versions = tp.execute_query(
            "SELECT id, end_reason FROM trade_plan_version WHERE stock_code=%s ORDER BY id", (plan_versions,),
        )
        assert versions == [{"id": first, "end_reason": "replaced"}, {"id": latest, "end_reason": None}]

    def test_legacy_plan_requires_explicit_null_and_original_id(
        self, plan_versions: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """旧计划可按行号结束，但旧页面的空版本不能授权同一行后续确认的版本。"""
        from flask import Flask
        from client.app.plans_api import plans_bp
        from client.services import trade_plan as tp

        app = Flask(__name__)
        app.register_blueprint(plans_bp)
        client = app.test_client()
        path = f"/api/local/plans/{plan_versions}/status"
        monkeypatch.setattr(tp, "plan_now", lambda: datetime(2026, 8, 18, 10))
        tp.execute_query(
            "INSERT INTO trade_plan (stock_code, plan_date, action, confidence, expires_at) "
            "VALUES (%s, '2026-08-18', 'hold', 70, '2026-08-25 15:00:00')", (plan_versions,),
        )
        row_id = tp.query_plans(stock_code=plan_versions)[0]["id"]
        legacy = {"status": "cancelled", "plan_version_id": None, "plan_id": row_id}

        for payload in ({"status": "cancelled", "plan_id": row_id},
                        {"status": "cancelled", "plan_version_id": None},
                        {**legacy, "plan_id": row_id + 1}):
            rejected = client.post(path, json=payload)
            assert rejected.status_code == 409
            assert rejected.get_json()["data"]["reason_code"] == "plan_version_conflict"
        assert client.post(path, json=legacy).status_code == 200
        latest = tp.save_plan(_version_row(plan_versions, "新版本"))
        assert client.post(path, json=legacy).status_code == 409
        current = tp.query_plans(stock_code=plan_versions)[0]
        assert current["id"] == row_id and current["plan_version_id"] == latest
        latest_request = {"status": "executed", "plan_version_id": latest, "plan_id": row_id}
        assert client.post(path, json={**latest_request, "plan_id": row_id + 1}).status_code == 409
        assert client.post(path, json=latest_request).status_code == 200
        assert client.post(path, json=latest_request).status_code == 404

    def test_reconcile_does_not_cancel_a_plan_replaced_after_read(
        self, plan_versions: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """旧计划的持仓偏离结果不能作废刚为当前持仓确认的新版本。"""
        from client.services import trade_plan as tp

        monkeypatch.setattr(tp, "plan_now", lambda: datetime(2026, 8, 18, 10))
        tp.save_plan({**_version_row(plan_versions, "旧持仓"), "volume": 100})
        stale = tp.query_plans(stock_code=plan_versions)
        monkeypatch.setattr(tp, "plan_now", lambda: datetime(2026, 8, 18, 11))
        latest = tp.save_plan({**_version_row(plan_versions, "当前持仓"), "volume": 200})

        result = tp.reconcile_plan_status(
            summary={"positions": [{"stock_code": plan_versions, "volume": 200}]},
            query_fn=lambda *_: stale,
        )

        assert tp.query_plans(stock_code=plan_versions)[0]["plan_version_id"] == latest
        assert result["cancelled_count"] == 0 and result["not_applied"] == 1

    def test_expiry_skips_market_closures(self) -> None:
        """节假日不计入，且日历覆盖不足时不猜测。"""
        from client.services import trade_plan
        from client.services.trading_calendar import TradingCalendar

        calendar = TradingCalendar()
        calendar._open_days = {"2026-09-30", "2026-10-08", "2026-10-09",
                               "2026-10-12", "2026-10-13", "2026-10-14"}
        with patch.object(trade_plan, "get_calendar", return_value=calendar):
            assert trade_plan.plan_expiry(date(2026, 9, 30)) == datetime(2026, 10, 14, 15)
            with pytest.raises(ValueError, match="交易日历未覆盖"):
                trade_plan.plan_expiry(date(2026, 10, 8))

    def test_query_shows_expired_at_close_before_cron(self) -> None:
        """收盘当刻就显示过期，即使数据库状态尚未流转。"""
        from client.services import trade_plan

        close = datetime(2026, 10, 14, 15)
        with patch.object(trade_plan, "plan_now", return_value=close), patch.object(
            trade_plan, "execute_query", return_value=[{"status": "active", "expires_at": close}]
        ):
            assert trade_plan.query_plans(status="all")[0]["status"] == "expired"

    def test_query_plans_default_active(self):
        """query_plans 缺省返回当前生效计划（status='active'，跨日持续可见）"""
        from client.services.trade_plan import query_plans
        rows = [{"id": 1, "action": "hold"}]
        with patch("client.services.trade_plan.execute_query",
                   return_value=rows) as mock_q:
            result = query_plans()
        assert mock_q.call_count == 1
        sql, params = mock_q.call_args[0]
        assert "status='active'" in sql
        assert result == rows

    def test_query_plans_explicit_date(self):
        """显式 plan_date 按生成日期过滤（兼容旧调用，不额外查状态）"""
        from client.services.trade_plan import query_plans
        rows = [{"id": 2, "action": "reduce"}]
        with patch("client.services.trade_plan.execute_query",
                   return_value=rows) as mock_q:
            result = query_plans("2026-08-20")
        assert mock_q.call_count == 1
        sql, params = mock_q.call_args[0]
        assert "plan_date=%s" in sql
        assert params[0] == "2026-08-20"
        assert result == rows

    def test_query_plans_by_status(self):
        """显式 status 按状态过滤"""
        from client.services.trade_plan import query_plans
        rows = [{"id": 3, "action": "stop_loss"}]
        with patch("client.services.trade_plan.execute_query",
                   return_value=rows) as mock_q:
            result = query_plans(status="executed")
        sql, params = mock_q.call_args[0]
        assert "status=%s" in sql
        assert params[0] == "executed"
        assert result == rows

    def test_query_plans_invalid_status(self):
        """非法 status 抛 ValueError"""
        from client.services.trade_plan import query_plans
        with patch("client.services.trade_plan.execute_query") as mock_q:
            try:
                query_plans(status="bogus")
                assert False, "应抛 ValueError"
            except ValueError:
                pass
        mock_q.assert_not_called()

    def test_query_plans_default_empty(self):
        """无生效计划时返回空列表（缺省路径二次不查询）"""
        from client.services.trade_plan import query_plans
        with patch("client.services.trade_plan.execute_query",
                   return_value=[]) as mock_q:
            result = query_plans()
        assert result == []
        assert mock_q.call_count == 1

    def test_set_plan_status_invalid(self):
        """非法 status 抛 ValueError"""
        from client.services.trade_plan import set_plan_status
        with patch("client.services.trade_plan.get_connection") as mock_conn:
            try:
                set_plan_status("600519.SH", "active", plan_version_id=1)
                assert False, "应抛 ValueError"
            except ValueError:
                pass
        mock_conn.assert_not_called()


# ── 6. API 端点 ──


class TestPlansApi:
    def test_get_plans(self):
        """GET /api/local/plans 返回计划列表"""
        from flask import Flask
        from client.app.plans_api import plans_bp
        app = Flask(__name__)
        app.register_blueprint(plans_bp)
        fake_plans = [{"id": 1, "stock_code": "600519.SH", "action": "hold", "plan_version_id": 3}]
        with app.test_client() as client:
            with patch("client.services.trade_plan.query_plans",
                       return_value=fake_plans), \
                 patch("client.services.market_env.get_market_env",
                       return_value=_fake_env()):
                resp = client.get("/api/local/plans")
        data = resp.get_json()
        assert data["code"] == 200
        from client.app.account_api import account_source_revision
        assert data["account_revision"] == account_source_revision()
        assert resp.cache_control.no_store
        assert data["data"]["plans"] == fake_plans
        assert data["data"]["market_env"]["label"] == "趋势市"

    @pytest.mark.parametrize("revisions", [(None,), ("旧来源", "新来源")])
    def test_plan_list_does_not_relabel_prior_source(self, revisions: tuple[str | None, ...]) -> None:
        """切换中或查询中途换源时不向前端交付持仓快照和计划。"""
        from flask import Flask
        from client.app.plans_api import plans_bp

        app = Flask(__name__)
        app.register_blueprint(plans_bp)
        with patch("client.app.account_api.account_source_revision", side_effect=revisions), \
             patch("client.services.trade_plan.query_plans", return_value=[{"volume": 100}]), \
             patch("client.services.market_env.get_market_env", return_value=_fake_env()):
            response = app.test_client().get("/api/local/plans?status=all")

        assert response.status_code == 503
        assert response.get_json()["data"] is None and "account_revision" not in response.get_json()
        assert response.cache_control.no_store

    def test_generate_plans_empty_positions(self):
        """POST /plans/generate 已退役 → 410（不得无确认落库）"""
        from flask import Flask
        from client.app.plans_api import plans_bp
        app = Flask(__name__)
        app.register_blueprint(plans_bp)
        with app.test_client() as client:
            with patch("client.services.trade_plan.generate_plans",
                       side_effect=ValueError("暂无持仓，无法生成计划")):
                resp = client.post("/api/local/plans/generate")
        data = resp.get_json()
        assert data["code"] == 410
        assert "TriggerFlow" in data["msg"]

    def test_generate_plans_success(self):
        """POST /plans/generate 已退役 → 410，并指向 TriggerFlow 入口"""
        from flask import Flask
        from client.app.plans_api import plans_bp
        app = Flask(__name__)
        app.register_blueprint(plans_bp)
        fake_result = {"plan_date": "2026-08-17", "total": 1,
                       "plans": [{"action": "hold"}], "skipped": [],
                       "failed": [], "market_env": _fake_env()}
        with app.test_client() as client:
            with patch("client.services.trade_plan.generate_plans",
                       return_value=fake_result):
                resp = client.post("/api/local/plans/generate")
        data = resp.get_json()
        assert data["code"] == 410
        assert data["data"]["flow_endpoint"] == "/api/agent/trade-plan/flow"

    def test_get_plans_status_filter(self):
        """GET /api/local/plans?status=executed 透传 status 参数"""
        from flask import Flask
        from client.app.plans_api import plans_bp
        app = Flask(__name__)
        app.register_blueprint(plans_bp)
        with app.test_client() as client:
            with patch("client.services.trade_plan.query_plans",
                       return_value=[]) as mock_q, \
                 patch("client.services.market_env.get_market_env",
                       return_value=_fake_env()):
                resp = client.get("/api/local/plans?status=executed")
        assert resp.get_json()["code"] == 200
        assert mock_q.call_args.kwargs.get("status") == "executed"

    def test_get_plans_invalid_status(self):
        """GET /api/local/plans?status=bogus → 400，不调 query_plans"""
        from flask import Flask
        from client.app.plans_api import plans_bp
        app = Flask(__name__)
        app.register_blueprint(plans_bp)
        with app.test_client() as client:
            with patch("client.services.trade_plan.query_plans") as mock_q, \
                 patch("client.services.market_env.get_market_env",
                       return_value=_fake_env()):
                resp = client.get("/api/local/plans?status=bogus")
        assert resp.status_code == 400
        mock_q.assert_not_called()

    def test_set_plan_status_api_success(self):
        """POST /plans/<code>/status 流转成功 → 200"""
        from flask import Flask
        from client.app.plans_api import plans_bp
        app = Flask(__name__)
        app.register_blueprint(plans_bp)
        with app.test_client() as client:
            with patch("client.services.trade_plan.set_plan_status",
                       return_value=True) as set_status:
                resp = client.post("/api/local/plans/600519.SH/status",
                                   json={"status": "executed", "plan_version_id": 7})
        data = resp.get_json()
        assert resp.status_code == 200
        assert set_status.call_args.kwargs["plan_version_id"] == 7
        assert data["data"] == {"stock_code": "600519.SH", "status": "executed"}

    def test_set_plan_status_api_404(self):
        """无生效计划 → 404"""
        from flask import Flask
        from client.app.plans_api import plans_bp
        app = Flask(__name__)
        app.register_blueprint(plans_bp)
        with app.test_client() as client:
            with patch("client.services.trade_plan.set_plan_status",
                       return_value=False):
                resp = client.post("/api/local/plans/600519.SH/status",
                                   json={"status": "cancelled", "plan_version_id": 7})
        assert resp.status_code == 404

    @pytest.mark.parametrize("body,expected", [
        ({"status": "executed"}, 409),
        *[({"status": "cancelled", "plan_version_id": value}, 400)
          for value in (True, False, 0, -1, 1.0, "1", [], {})],
        ({"status": "cancelled", "plan_version_id": None, "plan_id": True}, 400),
        ({"status": True, "plan_version_id": 1}, 400),
        (["executed"], 400),
    ])
    def test_status_requires_precise_plan_identity(self, body: Any, expected: int) -> None:
        """旧客户端和类型混淆均在进入数据库之前拒绝。"""
        from flask import Flask
        from client.app.plans_api import plans_bp

        app = Flask(__name__)
        app.register_blueprint(plans_bp)
        with patch("client.services.trade_plan.get_connection") as conn:
            response = app.test_client().post("/api/local/plans/600519.SH/status", json=body)

        assert response.status_code == expected and response.get_json()["code"] == expected
        if expected == 409:
            assert response.get_json()["data"]["reason_code"] == "plan_version_conflict"
        conn.assert_not_called()

    def test_set_plan_status_api_400(self):
        """非法 status → 400"""
        from flask import Flask
        from client.app.plans_api import plans_bp
        app = Flask(__name__)
        app.register_blueprint(plans_bp)
        with app.test_client() as client:
            with patch("client.services.trade_plan.set_plan_status",
                       side_effect=ValueError("status 非法")):
                resp = client.post("/api/local/plans/600519.SH/status",
                                   json={"status": "active"})
        assert resp.status_code == 400

    def test_ack_plan_alert_api_200(self):
        """POST /plans/alerts/<alert_id> 标记已读 → 200"""
        from flask import Flask
        from client.app.plans_api import plans_bp
        app = Flask(__name__)
        app.register_blueprint(plans_bp)
        with app.test_client() as client:
            with patch("client.services.db_pool.get_connection",
                       return_value=_FakeConn(rowcount=1)):
                resp = client.post("/api/local/plans/alerts/20260824:600756.SH:stop_loss:14.0")
        assert resp.status_code == 200
        assert resp.get_json()["message"] == "已标记已读"

    def test_ack_plan_alert_api_404(self):
        """未知 alert_id → 404"""
        from flask import Flask
        from client.app.plans_api import plans_bp
        app = Flask(__name__)
        app.register_blueprint(plans_bp)
        with app.test_client() as client:
            with patch("client.services.db_pool.get_connection",
                       return_value=_FakeConn(rowcount=0)):
                resp = client.post("/api/local/plans/alerts/nope")
        assert resp.status_code == 404
