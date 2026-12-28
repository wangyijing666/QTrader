"""验证聊天与业务工具共用的十进制计算及允许的表达式。"""
from decimal import Decimal, ROUND_UP, localcontext

import pytest

from client.tools import manager


@pytest.mark.parametrize(("formula", "values", "unit", "expected"), [
    ("loss / (1 - loss) * 100", {"loss": "0.20"}, "%", "25"),
    ("0.1 + 0.2", {}, "元", "0.3"),
    ("principal * (1 + rate) ** years", {"principal": "100", "rate": "0.05", "years": "2"}, "元", "110.25"),
    ("round(sqrt(2), 4)", {}, "倍", "1.4142"),
    ("abs(-4) + min(1, 2) - max(2, 3)", {}, "", "2"),
])
def test_public_calculator(formula: str, values: dict[str, str], unit: str, expected: str) -> None:
    """普通用户输入和固定业务公式产生可重放的十进制回执。"""
    result = manager.call("calculate_expression", expression=formula, variables=values, unit=unit)
    assert result["status"] == "ok" and Decimal(result["result"]) == Decimal(expected)
    assert result["formula"] == formula and result["unit"] == unit and result["inputs"] == values


@pytest.mark.parametrize("formula", ["1 / 0", "price / shares", "x.y", "x[0]", "sum(range(5))", "True + 1",
                                     "2 ** 1000000", "1e999999", "round(1, 10000)", "2 // 3", "sqrt(-1)"])
def test_invalid_calculation_returns_no_value(formula: str) -> None:
    """缺参数、除零和超出允许范围的表达式均须明确报错。"""
    result = manager.call("calculate_expression", expression=formula)
    assert result["status"] == "invalid_request" and result["error"] and result["result"] is None


def test_precision_and_ties_are_independent_of_caller_rounding() -> None:
    """业务调用方设置自己的小数环境时，公开工具仍按约定的精度和舍入模式出数。"""
    with localcontext() as outer:
        outer.rounding = ROUND_UP
        assert manager.call("calculate_expression", expression="round(2.5)")["result"] == "2"
        assert manager.call("calculate_expression", expression="x", variables={"x": "1.245"}, precision=3)["result"] == "1.24"
