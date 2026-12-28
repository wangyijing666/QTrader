"""RAG gold 复核工作台测试（spec 89 §2.8 人工确认门禁的两个脚本）

覆盖两侧契约：

* 构建侧 `demo/_build_gold_review.py` —— payload 组装（gold 全文 / top-N 截断 / 缺 chunk 标记 /
  不在报告内）、HTML 内嵌 JSON 的 `</script>` 转义、`data_version` 与 runner 同口径；
* 落盘侧 `demo/_apply_gold_review.py` —— 版本校验、覆盖率、方向性校验、gold 存在性、
  `reviewed` 三条件、幂等重放、写盘顺序与审计日志。

**全部离线**：语料查询以注入的 `lookup` / `chunk_docs` 代替 MySQL（生产路径另有真机演练）。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


builder = _load("_build_gold_review", "demo/_build_gold_review.py")
applier = _load("_apply_gold_review", "demo/_apply_gold_review.py")


# ══ 公共造数 ═════════════════════════════════════════════════════════

def _chunk(cid: int, text: str, doc_id: int = 1, **doc: Any) -> dict[str, Any]:
    return {
        "chunk_id": cid, "text": text, "char_len": len(text), "breadcrumb": "业绩 > 收入",
        "doc_id": doc_id,
        "doc": {"title": doc.get("title", "某研报"), "stock_code": doc.get("stock_code", "600519.SH"),
                "published_at": doc.get("published_at", "2025-04-01"),
                "url": doc.get("url", "https://example.com/a"), "source_type": "report"},
    }


def _cases_two() -> list[dict[str, Any]]:
    return [
        {"id": "rag-0001", "question": "甲公司2024年营收是多少？", "gold_chunk_ids": [11],
         "gold_doc_ids": [101], "should_abstain": False, "tag": "600519.SH/A"},
        {"id": "rag-a001", "question": "语料外公司最近季度营收增速？", "gold_chunk_ids": [],
         "gold_doc_ids": [], "should_abstain": True, "tag": "abstain/语料外股票"},
    ]


def _report_two() -> dict[str, Any]:
    return {"data_version": "deadbeefcafe", "per_case": [
        {"id": "rag-0001", "top": [11, 12, 13, 14], "top_scores": [0.99, 0.8, 0.5, 0.3],
         "best_score": 0.99, "should_abstain": False},
        {"id": "rag-a001", "top": [21, 22], "top_scores": [0.62, 0.41],
         "best_score": 0.62, "should_abstain": True},
    ]}


def _lookup_factory(store: dict[int, dict[str, Any]]):
    def lookup(ids: list[int]) -> dict[int, dict[str, Any]]:
        return {i: store[i] for i in ids if i in store}
    return lookup


def _patch(items: dict[str, Any], *, version: str = "deadbeefcafe",
           reviewer: str = "陈", schema: str = applier.SCHEMA) -> dict[str, Any]:
    return {"schema": schema, "data_version": version, "reviewer": reviewer,
            "reviewed_at": "2026-10-17T22:00:00", "items": items}


# ══ 构建侧 ═══════════════════════════════════════════════════════════

class TestBuildPayload:
    def test_gold_full_text_and_top_excerpt(self):
        store = {11: _chunk(11, "甲公司2024年营业收入为 12.34 亿元。" * 20),
                 12: _chunk(12, "乙" * 600), 13: _chunk(13, "丙"), 14: _chunk(14, "丁"),
                 21: _chunk(21, "戊"), 22: _chunk(22, "己")}
        payload = builder.build_payload(_cases_two(), _report_two(), _lookup_factory(store),
                                        cases_file="c.json", report_file="r.json",
                                        data_version="deadbeefcafe", top_n=4, excerpt=12)
        assert payload["n_cases"] == 2 and payload["n_abstain"] == 1
        answerable, abstain = payload["cases"]
        # gold 用全文（不截断），top 用 excerpt 截断
        assert answerable["gold"][0]["text"] == store[11]["text"]
        assert answerable["top"][0]["text"] == store[11]["text"][:12]
        assert len(answerable["top"][1]["text"]) == 12
        assert [t["rank"] for t in answerable["top"]] == [1, 2, 3, 4]
        assert answerable["top"][0]["is_gold"] is True
        assert answerable["top"][1]["is_gold"] is False
        assert answerable["top"][0]["score"] == 0.99
        assert abstain["gold"] == [] and abstain["should_abstain"] is True
        assert payload["n_gold_missing"] == 0

    def test_missing_gold_is_flagged_not_hidden(self):
        """gold chunk 从库里消失时必须被看见：打标记且 gold 保持空，不能静默当成无 gold 题"""
        payload = builder.build_payload(_cases_two(), _report_two(), _lookup_factory({}),
                                        cases_file="c.json", report_file="r.json",
                                        data_version="x")
        assert payload["cases"][0]["gold"] == []
        assert payload["cases"][0]["gold_missing"] == [11]
        assert payload["n_gold_missing"] == 1
        assert payload["cases"][1]["gold_missing"] == []

    def test_case_absent_from_report_is_marked(self):
        payload = builder.build_payload(_cases_two(), {"per_case": []}, _lookup_factory({}),
                                        cases_file="c.json", report_file="r.json",
                                        data_version="x")
        assert all(c["in_report"] is False for c in payload["cases"])
        assert all(c["top"] == [] for c in payload["cases"])

    def test_top_n_limit_respected(self):
        store = {i: _chunk(i, "x") for i in (11, 12, 13, 14, 21, 22)}
        payload = builder.build_payload(_cases_two(), _report_two(), _lookup_factory(store),
                                        cases_file="c.json", report_file="r.json",
                                        data_version="x", top_n=2)
        assert len(payload["cases"][0]["top"]) == 2
        assert payload["top_n"] == 2


class TestRenderHtml:
    def test_script_close_in_corpus_is_escaped(self):
        """语料正文里出现 `</script>` 不能截断页面脚本（真实研报正文有 HTML 片段）"""
        evil = "上期数据 </script><script>alert(1)</script> 完"
        store = {11: _chunk(11, evil), 12: _chunk(12, evil), 13: _chunk(13, "c"),
                 14: _chunk(14, "d"), 21: _chunk(21, "e"), 22: _chunk(22, "f")}
        payload = builder.build_payload(_cases_two(), _report_two(), _lookup_factory(store),
                                        cases_file="c.json", report_file="r.json",
                                        data_version="x")
        html = builder.render_html(payload)
        start = html.index('type="application/json">') + len('type="application/json">')
        blob = html[start:html.index("</script>", start)]
        assert "<\\/script>" in blob and "</script>" not in blob   # 语料里的收尾标签被转义
        # 内嵌 JSON 仍可被原样解析回来（转义只影响 HTML 解析层）
        assert json.loads(blob)["n_cases"] == 2

    def test_no_placeholder_left_and_offline(self):
        payload = builder.build_payload(_cases_two(), _report_two(), _lookup_factory({}),
                                        cases_file="c.json", report_file="r.json",
                                        data_version="x")
        html = builder.render_html(payload)
        assert "/*__PAYLOAD__*/null" not in html
        # 单文件、离线：无 CDN、无 fetch、无外链
        assert "cdn." not in html and "fetch(" not in html and "http://" not in html

    def test_buttons_carry_real_verdicts_not_hotkeys(self):
        """按钮必须携带闭集里的 verdict 字面量，快捷键只能放 `data-key`

        第一版把快捷键 `'1'..'5'` 直接写进 `data-verdict`，于是落盘的 verdict 全是 `"1"`、
        统计恒为 0 —— 浏览器里一按就现形，纯单测查不到。这个静态断言把它钉死。
        """
        payload = builder.build_payload(_cases_two(), _report_two(), _lookup_factory({}),
                                        cases_file="c.json", report_file="r.json",
                                        data_version="x")
        html = builder.render_html(payload)
        for verdict in applier.VERDICTS:
            assert f"'{verdict}'" in html or f'"{verdict}"' in html, verdict
        assert "data-key=" in html
        assert "data-verdict=\"${verdict}\"" in html          # 属性绑定到 verdict 变量
        # 不允许再出现 data-verdict="1" 这种把快捷键当判定的写法
        for key in ("1", "2", "3", "4", "5"):
            assert f'data-verdict="{key}"' not in html


class TestDataVersion:
    def test_matches_runner_convention(self, tmp_path: Path):
        p = tmp_path / "cases.json"
        p.write_text('[{"id": "x"}]', encoding="utf-8")
        assert builder.data_version_of(p) == hashlib.sha256(
            p.read_bytes()).hexdigest()[:12]
        assert applier.data_version_of_bytes(p.read_bytes()) == builder.data_version_of(p)

    def test_real_cases_file_format_roundtrips(self):
        """`dumps_cases` 必须能逐字节复现真实 cases.json —— 否则一次复核会重排整份文件

        （真实文件是 Windows 上生成的 **CRLF**，所以这里连换行风格一起锁。）
        """
        path = ROOT / "tests" / "eval" / "rag" / "cases.json"
        raw = path.read_bytes()
        cases = json.loads(raw.decode("utf-8"))
        newline = applier.detect_newline(raw)
        assert newline == "\r\n"                      # 现状如此；变了要显式知道
        assert applier.dumps_cases(cases, newline=newline).encode("utf-8") == raw
        assert applier.data_version_of_bytes(raw) == (
            ROOT / "tests" / "eval" / "rag" / "data_version.txt").read_text(
                encoding="utf-8").strip()

    def test_crlf_roundtrip_is_not_rewritten(self):
        raw = b'[\r\n  {\r\n    "id": "x"\r\n  }\r\n]'
        cases = json.loads(raw.decode("utf-8"))
        assert applier.dumps_cases(cases, newline=applier.detect_newline(raw)).encode(
            "utf-8") == raw


# ══ 落盘侧：校验 ═════════════════════════════════════════════════════

class TestValidatePatch:
    def _ok_items(self) -> dict[str, Any]:
        return {"rag-0001": {"verdict": "ok"},
                "rag-a001": {"verdict": "ok"}}

    def test_accepts_clean_full_patch(self):
        errs = applier.validate_patch(_patch(self._ok_items()), _cases_two(),
                                      current_version="deadbeefcafe",
                                      chunk_docs={11: 101}, allow_partial=False)
        assert errs == []

    def test_rejects_version_mismatch(self):
        errs = applier.validate_patch(_patch(self._ok_items(), version="old"),
                                      _cases_two(), current_version="deadbeefcafe",
                                      chunk_docs={}, allow_partial=False)
        assert any("data_version 不匹配" in e for e in errs)

    def test_rejects_bad_schema_and_unknown_verdict(self):
        errs = applier.validate_patch(_patch(self._ok_items(), schema="x"), _cases_two(),
                                      current_version="deadbeefcafe", chunk_docs={},
                                      allow_partial=False)
        assert any("schema" in e for e in errs)
        items = self._ok_items()
        items["rag-0001"] = {"verdict": "maybe"}
        errs = applier.validate_patch(_patch(items), _cases_two(),
                                      current_version="deadbeefcafe", chunk_docs={},
                                      allow_partial=False)
        assert any("verdict 非法" in e for e in errs)

    def test_rejects_unknown_case_id(self):
        items = self._ok_items()
        items["rag-9999"] = {"verdict": "ok"}
        errs = applier.validate_patch(_patch(items), _cases_two(),
                                      current_version="deadbeefcafe", chunk_docs={},
                                      allow_partial=False)
        assert any("未知用例 id" in e for e in errs)

    def test_rejects_partial_coverage_by_default(self):
        errs = applier.validate_patch(_patch({"rag-0001": {"verdict": "ok"}}), _cases_two(),
                                      current_version="deadbeefcafe", chunk_docs={},
                                      allow_partial=False)
        assert any("覆盖率不足" in e for e in errs)
        errs2 = applier.validate_patch(_patch({"rag-0001": {"verdict": "ok"}}), _cases_two(),
                                       current_version="deadbeefcafe", chunk_docs={},
                                       allow_partial=True)
        assert not any("覆盖率不足" in e for e in errs2)

    @pytest.mark.parametrize("verdict,case_id,needle", [
        ("fix_gold", "rag-a001", "fix_gold 用在「应拒答」题上"),
        ("flip_to_answerable", "rag-0001", "方向不符"),
        ("flip_to_abstain", "rag-a001", "方向不符"),
    ])
    def test_direction_checks(self, verdict: str, case_id: str, needle: str):
        items: dict[str, Any] = {"rag-0001": {"verdict": "ok"}, "rag-a001": {"verdict": "ok"}}
        items[case_id] = {"verdict": verdict, "gold_chunk_ids": [11]}
        errs = applier.validate_patch(_patch(items), _cases_two(),
                                      current_version="deadbeefcafe",
                                      chunk_docs={11: 101}, allow_partial=False)
        assert any(needle in e for e in errs), errs

    def test_requires_gold_for_fix_verdicts(self):
        items = {"rag-0001": {"verdict": "fix_gold"}, "rag-a001": {"verdict": "ok"}}
        errs = applier.validate_patch(_patch(items), _cases_two(),
                                      current_version="deadbeefcafe", chunk_docs={},
                                      allow_partial=False)
        assert any("必须给出 gold_chunk_ids" in e for e in errs)

    def test_rejects_gold_on_non_gold_verdict(self):
        items = {"rag-0001": {"verdict": "ok", "gold_chunk_ids": [11]},
                 "rag-a001": {"verdict": "ok"}}
        errs = applier.validate_patch(_patch(items), _cases_two(),
                                      current_version="deadbeefcafe", chunk_docs={11: 101},
                                      allow_partial=False)
        assert any("不应携带 gold_chunk_ids" in e for e in errs)

    def test_rejects_gold_chunk_absent_from_db(self):
        items = {"rag-0001": {"verdict": "fix_gold", "gold_chunk_ids": [999]},
                 "rag-a001": {"verdict": "ok"}}
        errs = applier.validate_patch(_patch(items), _cases_two(),
                                      current_version="deadbeefcafe", chunk_docs={11: 101},
                                      allow_partial=False)
        assert any("不存在" in e for e in errs)


# ══ 落盘侧：变更计划与门禁 ═══════════════════════════════════════════

class TestPlanChanges:
    def test_fix_gold_derives_doc_ids(self):
        items = {"rag-0001": {"verdict": "fix_gold", "gold_chunk_ids": [12],
                              "note": "gold 拿错段落"},
                 "rag-a001": {"verdict": "ok"}}
        new, stats = applier.plan_changes(_cases_two(), _patch(items), {12: 202})
        assert new[0]["gold_chunk_ids"] == [12]
        assert new[0]["gold_doc_ids"] == [202]
        assert new[0]["should_abstain"] is False
        assert new[1] == _cases_two()[1]
        assert stats["counts"]["fix_gold"] == 1 and len(stats["changed"]) == 1
        assert stats["changed"][0]["note"] == "gold 拿错段落"

    def test_flip_to_answerable_and_back(self):
        items = {"rag-0001": {"verdict": "flip_to_abstain", "note": "语料无依据"},
                 "rag-a001": {"verdict": "flip_to_answerable", "gold_chunk_ids": [31],
                              "note": "其实有依据"}}
        new, stats = applier.plan_changes(_cases_two(), _patch(items), {31: 303})
        assert new[0]["should_abstain"] is True and new[0]["gold_chunk_ids"] == []
        assert new[0]["gold_doc_ids"] == []
        assert new[1]["should_abstain"] is False and new[1]["gold_chunk_ids"] == [31]
        assert new[1]["gold_doc_ids"] == [303]
        assert len(stats["changed"]) == 2

    def test_ok_only_is_byte_identical_noop(self):
        raw = applier.dumps_cases(_cases_two())
        new, stats = applier.plan_changes(_cases_two(), _patch(
            {"rag-0001": {"verdict": "ok"}, "rag-a001": {"verdict": "ok"}}), {})
        assert applier.dumps_cases(new) == raw
        assert stats["changed"] == [] and stats["counts"]["ok"] == 2

    def test_drop_is_not_applied_by_plan(self):
        items = {"rag-0001": {"verdict": "drop", "note": "题目含混"}, "rag-a001": {"verdict": "ok"}}
        new, stats = applier.plan_changes(_cases_two(), _patch(items), {})
        assert len(new) == 2                        # 计划里不删
        assert stats["dropped"] == ["rag-0001"]     # 只登记
        assert stats["changed"] == []

    def test_skip_db_check_keeps_old_doc_ids(self):
        """没有库可查时不猜 doc_id：保留旧值里仍然存在的那部分"""
        items = {"rag-0001": {"verdict": "fix_gold", "gold_chunk_ids": [77]},
                 "rag-a001": {"verdict": "ok"}}
        new, _ = applier.plan_changes(_cases_two(), _patch(items), None)
        assert new[0]["gold_doc_ids"] == [101]
        items2 = {"rag-0001": {"verdict": "flip_to_abstain"}, "rag-a001": {"verdict": "ok"}}
        new2, _ = applier.plan_changes(_cases_two(), _patch(items2), None)
        assert new2[0]["gold_doc_ids"] == []        # 清空 gold 时 doc 也清空


class TestBuildMeta:
    def _stats(self, **over: Any) -> dict[str, Any]:
        base = {"counts": {k: 0 for k in applier.VERDICTS}, "changed": [], "dropped": [],
                "pending": [], "unreviewed": [], "n_cases": 2, "n_abstain": 1}
        base.update(over)
        return base

    def test_gate_open_requires_full_coverage_no_pending_and_reviewer(self):
        meta = applier.build_meta({}, _patch({"rag-0001": {"verdict": "ok"}}),
                                  self._stats(), new_version="v2", allow_partial=False)
        assert meta["reviewed"] is True and meta["reviewer"] == "陈"
        assert meta["gold_source"] == "human_confirmed"
        assert "门禁已解除" in meta["note"]

    def test_gate_closed_when_reviewer_missing(self):
        meta = applier.build_meta({}, _patch({}, reviewer=""), self._stats(),
                                  new_version="v2", allow_partial=False)
        assert meta["reviewed"] is False and "复核人 未填" in meta["note"]

    def test_gate_closed_with_pending(self):
        meta = applier.build_meta({}, _patch({}), self._stats(pending=["rag-0001"]),
                                  new_version="v2", allow_partial=False)
        assert meta["reviewed"] is False
        assert meta["gold_source"] == "derived_from_chunk"

    def test_gate_closed_when_partial(self):
        meta = applier.build_meta({}, _patch({}), self._stats(unreviewed=["rag-0001"]),
                                  new_version="v2", allow_partial=True)
        assert meta["reviewed"] is False and "未复核 1" in meta["note"]


# ══ 端到端（tmp 目录，不碰仓库文件）═══════════════════════════════════

class TestMainEndToEnd:
    def _setup(self, tmp_path: Path) -> tuple[Path, Path]:
        raw = applier.dumps_cases(_cases_two())
        cases = tmp_path / "cases.json"
        cases.write_bytes(raw.encode("utf-8"))
        version = applier.data_version_of_bytes(raw.encode("utf-8"))
        (tmp_path / "data_version.txt").write_bytes(version.encode("utf-8"))
        (tmp_path / "cases.meta.json").write_bytes(json.dumps(
            {"n_cases": 2, "n_abstain": 1, "reviewed": False,
             "gold_source": "derived_from_chunk"}, ensure_ascii=False, indent=2).encode("utf-8"))
        patch = tmp_path / "gold_review.json"
        patch.write_bytes(json.dumps(_patch(
            {"rag-0001": {"verdict": "fix_gold", "gold_chunk_ids": [12], "note": "换段"},
             "rag-a001": {"verdict": "ok"}}, version=version), ensure_ascii=False).encode("utf-8"))
        return cases, patch

    def _run(self, cases: Path, patch: Path, *extra: str) -> int:
        argv = ["_apply_gold_review.py", "--cases", str(cases), "--patch", str(patch),
                "--skip-db-check", *extra]
        old = sys.argv
        sys.argv = argv
        try:
            return applier.main()
        finally:
            sys.argv = old

    def test_dry_run_writes_nothing(self, tmp_path: Path, capsys: Any):
        cases, patch = self._setup(tmp_path)
        before = cases.read_bytes()
        assert self._run(cases, patch) == 0
        out = capsys.readouterr().out
        assert "dry-run" in out and "reviewed=True" in out
        assert cases.read_bytes() == before
        assert not (tmp_path / "gold_review_log.jsonl").exists()

    def test_write_updates_cases_version_meta_and_log(self, tmp_path: Path, capsys: Any):
        cases, patch = self._setup(tmp_path)
        assert self._run(cases, patch, "--write") == 0
        capsys.readouterr()
        new = json.loads(cases.read_text(encoding="utf-8"))
        assert new[0]["gold_chunk_ids"] == [12]
        assert new[0]["gold_doc_ids"] == [101]          # skip-db-check → 不猜 doc_id
        ver = (tmp_path / "data_version.txt").read_text(encoding="utf-8").strip()
        assert ver == applier.data_version_of_bytes(cases.read_bytes())
        meta = json.loads((tmp_path / "cases.meta.json").read_text(encoding="utf-8"))
        assert meta["reviewed"] is True and meta["n_changed"] == 1
        log = (tmp_path / "gold_review_log.jsonl").read_text(encoding="utf-8").strip().split("\n")
        assert len(log) == 1
        rec = json.loads(log[0])
        assert rec["reviewed"] is True and rec["data_version_after"] == ver
        assert rec["patch_sha256"] and rec["counts"]["fix_gold"] == 1

    def test_idempotent_replay_is_noop_not_error(self, tmp_path: Path, capsys: Any):
        cases, patch = self._setup(tmp_path)
        assert self._run(cases, patch, "--write") == 0
        capsys.readouterr()
        after_first = cases.read_bytes()
        # 同一个 patch 再跑：patch 里的 data_version 已过期，但结果字节相同 → 幂等 no-op
        assert self._run(cases, patch, "--write") == 0
        out = capsys.readouterr().out
        assert "幂等重放" in out
        assert cases.read_bytes() == after_first
        log = (tmp_path / "gold_review_log.jsonl").read_text(encoding="utf-8").strip().split("\n")
        assert len(log) == 1                            # 没有重复追加审计

    def test_partial_keeps_gate_closed_and_still_applies(self, tmp_path: Path, capsys: Any):
        cases, patch = self._setup(tmp_path)
        patch.write_text(json.dumps(_patch({"rag-0001": {"verdict": "fix_gold",
                                                         "gold_chunk_ids": [12]}},
                                           version=applier.data_version_of_bytes(
                                               cases.read_bytes())), ensure_ascii=False),
                         encoding="utf-8")
        assert self._run(cases, patch, "--write", "--allow-partial") == 0
        capsys.readouterr()
        assert json.loads(cases.read_text(encoding="utf-8"))[0]["gold_chunk_ids"] == [12]
        meta = json.loads((tmp_path / "cases.meta.json").read_text(encoding="utf-8"))
        assert meta["reviewed"] is False
        assert "未复核 1" in meta["note"]

    def test_version_mismatch_with_real_change_is_rejected(self, tmp_path: Path, capsys: Any):
        cases, patch = self._setup(tmp_path)
        bad = json.loads(patch.read_text(encoding="utf-8"))
        bad["data_version"] = "000000000000"
        patch.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        before = cases.read_bytes()
        assert self._run(cases, patch, "--write") == 2
        assert "校验未通过" in capsys.readouterr().out
        assert cases.read_bytes() == before

    def test_apply_drops_removes_case(self, tmp_path: Path, capsys: Any):
        cases, patch = self._setup(tmp_path)
        drop_patch = _patch({"rag-0001": {"verdict": "drop", "note": "题目含混"},
                             "rag-a001": {"verdict": "ok"}},
                            version=applier.data_version_of_bytes(cases.read_bytes()))
        patch.write_text(json.dumps(drop_patch, ensure_ascii=False), encoding="utf-8")
        assert self._run(cases, patch, "--write", "--apply-drops") == 0
        capsys.readouterr()
        new = json.loads(cases.read_text(encoding="utf-8"))
        assert [c["id"] for c in new] == ["rag-a001"]
        meta = json.loads((tmp_path / "cases.meta.json").read_text(encoding="utf-8"))
        assert meta["n_cases"] == 1 and meta["n_abstain"] == 1
