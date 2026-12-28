"""金融问答和业务指标共用的十进制算术。公式只接受数值、变量和列明的运算。"""
from __future__ import annotations

import ast
import operator
import re
from decimal import Decimal, DecimalException, ROUND_HALF_EVEN, localcontext
from typing import Any


_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,4})?")
_BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
DEFAULT_PRECISION = 48


def _decimal(value: Any) -> Decimal:
    """拒绝非十进制、非有限和超出输入精度范围的值。"""
    raw = str(value)
    if type(value) not in (str, int, float, Decimal) or len(raw) > 100 or not _NUMBER.fullmatch(raw):
        raise ValueError("参数必须是有限的十进制数")
    result = Decimal(raw)
    if abs(result.adjusted()) > 1000 or abs(result.as_tuple().exponent) > 1000:
        raise ValueError("数值超出计算范围")
    return result


def receipt_matches_inputs(arguments: dict[str, Any], receipt: dict[str, Any]) -> bool:
    """用计算器相同的十进制口径核对实参与成功回执，无需重算公式。"""
    expression = arguments.get("expression")
    variables = arguments.get("variables")
    if variables is None:
        variables = {}
    if (receipt.get("status") != "ok" or receipt.get("tool") != "calculate_expression" or receipt.get("result") is None
            or not isinstance(expression, str) or not isinstance(variables, dict)):
        return False
    try:
        inputs = {key: str(_decimal(value)) for key, value in variables.items()}
    except (ValueError, DecimalException):
        return False
    return (receipt.get("formula") == expression.strip() and receipt.get("inputs") == inputs
            and receipt.get("unit") == arguments.get("unit", "") and receipt.get("precision") == arguments.get("precision", DEFAULT_PRECISION))


def calculate_expression(expression: str, variables: dict[str, Any] | None = None, unit: str = "", precision: int = DEFAULT_PRECISION) -> dict[str, Any]:
    """高精度计算给定公式。百分数按小数输入，输出百分比须在公式中乘 100。返回公式、输入、结果和单位。"""
    try:
        if not isinstance(expression, str) or not 0 < len(expression) <= 512 or not isinstance(unit, str) or len(unit) > 32:
            raise ValueError("公式或单位格式无效")
        if type(precision) != int or not 1 <= precision <= 100:
            raise ValueError("有效数字须在 1 到 100 之间")
        if variables is None:
            variables = {}
        if not isinstance(variables, dict) or len(variables) > 40 or any(
                not isinstance(k, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", k) for k in variables):
            raise ValueError("变量须使用字母开头的名称")
        numbers = {k: _decimal(v) for k, v in variables.items()}
        expr = expression.strip()
        tree = ast.parse(expr, mode="eval")
        if len(list(ast.walk(tree))) > 128:
            raise ValueError("公式过长")

        def visit(node: ast.expr) -> Decimal:
            if isinstance(node, ast.Constant):
                return _decimal(ast.get_source_segment(expr, node))
            if isinstance(node, ast.Name) and node.id in numbers:
                return numbers[node.id]
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
                number = visit(node.operand)
                return number if isinstance(node.op, ast.UAdd) else -number
            if isinstance(node, ast.BinOp):
                left, right = visit(node.left), visit(node.right)
                if type(node.op) in _BINARY:
                    if isinstance(node.op, ast.Div) and not right:
                        raise ValueError("分母为零")
                    return _BINARY[type(node.op)](left, right)
                if isinstance(node.op, ast.Pow) and right == right.to_integral_value() and abs(right) <= 1000:
                    return left ** int(right)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
                args = [visit(arg) for arg in node.args]
                name = node.func.id
                if name in ("min", "max") and args:
                    return (min if name == "min" else max)(args)
                if name in ("sqrt", "abs") and len(args) == 1:
                    return args[0].sqrt() if name == "sqrt" else abs(args[0])
                if name == "round" and 1 <= len(args) <= 2:
                    digits = args[1] if len(args) == 2 else Decimal(0)
                    if digits == digits.to_integral_value() and abs(digits) <= precision:
                        return args[0].quantize(Decimal(1).scaleb(-int(digits)))
            raise ValueError("公式含未提供的变量或不支持的运算")

        with localcontext() as context:
            context.prec, context.Emax, context.Emin = precision, 1000, -1000
            context.rounding = ROUND_HALF_EVEN
            result = +visit(tree.body)
            if not result.is_finite() or abs(result.adjusted()) > 1000:
                raise ValueError("结果超出计算范围")
            exact = format(result, "f")
        return {"status": "ok", "tool": "calculate_expression", "formula": expr,
                "inputs": {k: str(v) for k, v in numbers.items()}, "result": exact, "unit": unit, "precision": precision}
    except (ValueError, SyntaxError, DecimalException, RecursionError) as exc:
        return {"status": "invalid_request", "error": str(exc) if isinstance(exc, ValueError) else "公式或数值超出可计算范围",
                "result": None, "unit": unit if isinstance(unit, str) else ""}
