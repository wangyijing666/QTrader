"""在普通答复已确定后，使用本机模型把用户提供的数值交给通用计算 Action。"""
from __future__ import annotations

from decimal import Decimal
import re
from typing import Any

from client.services.chat_attachment import current_images
from client.services.chat_general_tools import optional_calls


def given_close_streak(question: str) -> str:
    """仅当原问完整给出收盘序列且只问末两日方向时，按末三个收盘作严格比较。"""
    match = re.fullmatch(
        r"(?:如果|假设)?(?:最近)?(?:[几个两三四五六七八九十]+)?收盘价?(?:依次|分别)?(?:是|为|[：:])?"
        r"(\d+(?:\.\d+)?(?:[、,，]\d+(?:\.\d+)?){1,19})[，,。]?"
        r"(?:到)?(最后两天|末日|最后一天|今天)?(?:是不是|是否|还在|算|已经|是)?"
        r"连(?:续)?(?:上|下|收)?([涨跌])(?:了)?(两天|两日|2天)?(?:了吗|吗|么|了)?[？?。]?",
        re.sub(r"\s+", "", question))
    if not match or not (match[2] == "最后两天" or match[4]):
        return ""
    closes = [Decimal(v) for v in re.split(r"[、,，]", match[1])]
    if len(closes) < 3:
        return "只有两个收盘，只能确认一次相邻变动，无法证明连续两天的涨跌。"
    a, b, c = closes[-3:]
    ok = a < b < c if match[3] == "涨" else a > b > c
    return f"末三个收盘依次为{a}、{b}、{c}，{'已' if ok else '未'}连{match[3]}两天。持平会中断连续涨跌。"


def calculation_arguments(question: str, session_id: str) -> list[dict[str, Any]]:
    """由模型区分抄录原值与所要求的运算，按用户指定的精度生成算式。"""
    prompt = ("你在执行已识别的普通问答。仅在用户要求从给定数值计算时调用计算器。"
              "输入来自原话，除单位换算、数学常量外不要引入假设。把待求公式交给工具，不能预先算好结果再传常数。"
              "百分比结果在公式中乘100，unit填%。用户指定保留几位小数时，把 round(算式, 位数) 写入表达式；"
              "precision 是中间运算的有效数字位数。变量用有意义的英文名和十进制字符串。"
              "用户只要求抄录或核对报表已经列出的金额、合计行、期间、单位时直接按原文回答。"
              "即使能用其他行倒算，也只有用户提出计算或验算要求时才调用。涉及事实查询、解释概念或缺少输入时不要调用。")
    limit = 1 if current_images.get() is not None else 3
    if limit > 1:
        prompt += ("按原问顺序同时提交所有独立算式，每个结果单独一次调用，最多三次。"
                   "金额和收益率、首尾收益和最大回撤、增长率和倍数都各需两次。单位区分元、%、百分点和倍。"
                   "最大收盘回撤用先峰后谷相对峰值的非负百分数。连涨、连跌或阈值关系判断直接回答，不调计算器。")
    return optional_calls(question, session_id, "calculate_expression", prompt, "direct_calculation_arguments", limit=limit)


def calculation_text(receipt: dict[str, Any]) -> str:
    """将实算输入代回公式，只在计算成功时显示结果。"""
    inputs = receipt["inputs"]
    formula = re.sub(r"\b[A-Za-z][A-Za-z0-9_]*\b", lambda m: f"({inputs[m[0]]})" if m[0] in inputs else m[0], receipt["formula"])
    result = format(Decimal(receipt["result"]), "f")
    if "." in result:
        result = result.rstrip("0").rstrip(".") or "0"
    return f"按给定输入，计算过程为 `{formula} = {result}`。\n\n结果为 **{result}{receipt['unit']}**。"
