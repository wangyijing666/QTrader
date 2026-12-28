"""工具层契约测试（`client/tools/knowledge_tools.py::search_research_kb`；spec 90 §2.5）

三条硬要求，都在这里钉死：

1. **如实回传**：`verdict` / `note` / `reason` / `best_score` / `relaxed` 原样交给模型，
   工具层**不得改写** `note`（不许把"没找到依据"润色成更委婉或更肯定的措辞）；
2. **没有硬编答案分支**：不存在"查不到就返回默认文案/默认股票列表"的路径 ——
   用**静态断言**扫源码，而不是靠人眼看；
3. **故障 ≠ 拒答**：检索链路抛错时返回 `{ok: False, error: ...}`；
   若报成 `verdict=abstain`，模型会以为"语料里真的没有依据"，而不是"工具坏了"。
"""
from __future__ import annotations

import inspect
from typing import Any

import pytest

from client.tools import knowledge_tools as kt

ABSTAIN = {"ok": True, "verdict": "abstain", "items": [],
           "note": kt.__dict__.get("NOTE") or "未找到足够依据，拒绝作答",
           "reason": "empty_results", "best_score": None, "relaxed": True,
           "trace": {"reranked_n": 0}}


@pytest.fixture()
def stub_search(monkeypatch: pytest.MonkeyPatch):
    """把 retriever 的入口换成桩，避免真检索（本文件只测工具层）"""

    def _install(result: Any = None, error: Exception | None = None) -> dict:
        seen: dict = {}

        def fake(query: str, top_k: int = 5, stock_code: str = "", date_from: str = ""):
            seen.update(query=query, top_k=top_k, stock_code=stock_code, date_from=date_from)
            if error is not None:
                raise error
            return result

        import client.services.rag.retriever as rt

        monkeypatch.setattr(rt, "search_research_kb", fake)
        return seen

    return _install


class TestPassThrough:
    def test_abstain_fields_pass_through_verbatim(self, stub_search):
        stub_search(ABSTAIN)
        got = kt.search_research_kb("语料里没有的问题")
        assert got == ABSTAIN, "工具层不得增删/改写任何字段"
        assert got["note"] == "未找到足够依据，拒绝作答"
        assert got["items"] == [] and got["verdict"] == "abstain"

    def test_answer_fields_pass_through(self, stub_search):
        payload = {"ok": True, "verdict": "answer", "note": "",
                   "best_score": 0.97, "relaxed": False,
                   "items": [{"chunk_id": 1, "rerank_score": 0.97}], "trace": {}}
        stub_search(payload)
        assert kt.search_research_kb("有依据的问题") == payload

    def test_large_answer_preserves_first_ranked_excerpts(self, stub_search) -> None:
        """过大的检索结果仍应把带来源的完整证据交给模型。"""
        import json

        items = [
            {"chunk_id": idx, "text": "研报原文。" * 180,
             "source": {"title": f"研报 {idx}", "url": "https://example.com/report"}}
            for idx in range(5)
        ]
        payload = {"ok": True, "verdict": "answer", "items": items, "trace": {}}
        stub_search(payload)

        result = kt.search_research_kb("有依据的问题")

        assert result["verdict"] == "answer"
        assert 0 < len(result["items"]) < len(items)
        assert result["items"] == items[:len(result["items"])]
        assert result["omitted_items"] == len(items) - len(result["items"])
        assert len(json.dumps(result, ensure_ascii=False).encode("utf-8")) <= 8000

    def test_args_normalized_and_passed(self, stub_search):
        seen = stub_search({"ok": True, "verdict": "answer", "items": [], "trace": {}})
        kt.search_research_kb("  茅台营收  ", top_k="3", stock_code=" 600519.SH ",
                              date_from=" 2026-01-01 ")
        assert seen == {"query": "茅台营收", "top_k": 3, "stock_code": "600519.SH",
                        "date_from": "2026-01-01"}

    @pytest.mark.parametrize("top_k,expected", [("abc", 1), (0, 1), (-5, 1), (999, 20), (None, 1)])
    def test_top_k_clamped(self, stub_search, top_k: Any, expected: int):
        seen = stub_search({"ok": True, "verdict": "answer", "items": [], "trace": {}})
        kt.search_research_kb("q", top_k=top_k)
        assert seen["top_k"] == expected


class TestFailureIsNotAbstain:
    def test_empty_query_is_failure(self):
        got = kt.search_research_kb("   ")
        assert got["ok"] is False and got["error"] == "query 不能为空"
        assert "verdict" not in got, "参数校验失败不是拒答"

    def test_exception_is_failure_not_abstain(self, stub_search):
        """★ 检索抛错 → `{ok: False, error}`；报成 abstain 会让模型以为"语料里没有\""""
        stub_search(error=RuntimeError("embedding 端点 500"))
        got = kt.search_research_kb("茅台营收")
        assert got["ok"] is False and "embedding 端点 500" in got["error"]
        assert got["items"] == []
        assert "verdict" not in got, "链路故障不得冒充拒答（spec 90 §2.5）"
        assert "note" not in got or "未找到足够依据" not in str(got.get("note"))


class TestNoHardcodedAnswerBranch:
    """静态检查用 **AST**：字符串匹配会把注解里的"默认 5"也算进去（第一版就这么误报了）"""

    def _returns(self) -> list[Any]:
        """只扫 `search_research_kb` 函数体（`register` 里那个 `return 1` 不算）"""
        import ast

        tree = ast.parse(inspect.getsource(kt))
        fn = next(n for n in tree.body
                  if isinstance(n, ast.FunctionDef) and n.name == "search_research_kb")
        return [n for n in ast.walk(fn) if isinstance(n, ast.Return)]

    def test_exactly_three_return_paths(self):
        """只有三种返回：空 query 失败 / 原样透传 / 异常失败"""
        assert len(self._returns()) == 3

    def test_failure_bodies_have_no_verdict_key(self):
        """失败体是 `{ok: False, error: ...}` —— 带上 `verdict` 就是冒充拒答"""
        import ast

        dicts = [r.value for r in self._returns() if isinstance(r.value, ast.Dict)]
        assert len(dicts) == 2, "两个失败体"
        for d in dicts:
            keys = [k.value for k in d.keys if isinstance(k, ast.Constant)]
            assert "ok" in keys and "error" in keys
            assert "verdict" not in keys, "失败体里不该有 verdict（spec 90 §2.5）"

    def test_success_returns_only_retrieved_evidence(self) -> None:
        """成功路径只允许从检索器取证，并应用工具输出预算。"""
        import ast

        calls = [r.value for r in self._returns() if isinstance(r.value, ast.Call)]
        assert len(calls) == 1
        fn = calls[0].func
        assert isinstance(fn, ast.Name) and fn.id == "_bound_action_evidence"
        inner = calls[0].args[0]
        assert isinstance(inner, ast.Call)
        assert isinstance(inner.func, ast.Name) and inner.func.id == "_search"
