"""get_trade_plan 工具测试

交易计划的权威存储是 MySQL `trade_plan` 表。风控角色审阅计划必须读这张表，
而不是 `~/.qtrader/projects/stocks/*.md`（那是已废弃的降级路径）。

覆盖：全部/按代码查询、plan_json 解析、非命中、数据库异常、代码归一化。
"""
import pytest

pytestmark = pytest.mark.unit

from client.tools.trade_tools import _plan_row_to_dict, get_trade_plan


def _row(**overrides):
    base = {
        "stock_code": "002409.SZ",
        "stock_name": "雅克科技",
        "status": "active",
        "plan_date": "2026-10-10",
        "expires_at": "2026-10-19 15:00:00",
        "action": "reduce",
        "confidence": 78,
        "reason": "持仓浮亏、仓位偏高",
        "risk": "超卖区可能反弹",
        "position_ratio": "30.3000",
        "profit_ratio": "-19.6800",
        "market_env_label": "震荡市",
        "plan_json": (
            '{"target_weight": "15%",'
            ' "take_profit": [{"condition": "反弹至 119", "action": "减仓 1/3"}],'
            ' "stop_loss": [{"condition": "跌破 105", "action": "清仓"}]}'
        ),
        "updated_at": "2026-10-10 14:16:49",
    }
    base.update(overrides)
    return base


@pytest.fixture
def _mock_query(monkeypatch):
    def _install(rows):
        import client.services.trade_plan as tp

        monkeypatch.setattr(tp, "query_plans", lambda **_kw: rows)

    return _install


class TestGetTradePlan:
    def test_returns_all_active_plans_without_code(self, _mock_query):
        _mock_query([_row(), _row(stock_code="002580.SZ", stock_name="圣阳股份")])

        result = get_trade_plan()

        assert "error" not in result
        assert len(result["data"]) == 2
        assert result["data"][0]["stock_code"] == "002409.SZ"

    def test_filters_by_code(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from client.services import trade_plan

        def query(*, status: str, limit: int, stock_code: str) -> list[dict]:
            assert (status, limit, stock_code) == ("all", 1, "002409.SZ")
            return [_row()]

        monkeypatch.setattr(trade_plan, "query_plans", query)

        result = get_trade_plan(code="002409.SZ")

        assert result["data"]["stock_code"] == "002409.SZ"

    def test_normalizes_six_digit_code(self, _mock_query):
        _mock_query([_row()])

        result = get_trade_plan(code="002409")

        assert result["data"]["stock_code"] == "002409.SZ"

    def test_missing_plan_is_a_successful_empty_query(self, _mock_query) -> None:
        _mock_query([])

        result = get_trade_plan(code="600519.SH")

        assert "error" not in result
        assert result["data"] is None
        assert result["plan_status"] == "not_found"
        assert "未找到已保存" in result["note"]

    def test_db_failure_returns_error_not_raise(self, monkeypatch):
        import client.services.trade_plan as tp

        def _boom(**_kw):
            raise RuntimeError("db down")

        monkeypatch.setattr(tp, "query_plans", _boom)

        result = get_trade_plan()

        assert "error" in result
        assert "读取交易计划失败" in result["error"]
        assert result["error_code"] == "plan_db_read_failed"
        assert "db down" not in result["error"]


class TestPlanRowMapping:
    def test_parses_plan_json_into_structured_fields(self):
        plan = _plan_row_to_dict(_row())

        assert plan["target_weight"] == "15%"
        assert plan["take_profit"][0]["condition"] == "反弹至 119"
        assert plan["stop_loss"][0]["action"] == "清仓"
        assert plan["position_ratio"] == 30.3
        assert plan["profit_ratio"] == -19.68

    def test_invalid_plan_json_keeps_basic_fields(self):
        plan = _plan_row_to_dict(_row(plan_json="{broken"))

        assert plan["stock_code"] == "002409.SZ"
        assert plan["take_profit"] == []
        assert plan["target_weight"] is None

    def test_empty_plan_json(self):
        plan = _plan_row_to_dict(_row(plan_json=""))

        assert plan["take_profit"] == []
        assert plan["confidence"] == 78
