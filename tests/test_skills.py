"""技能库测试（spec 48：Agent 技能规范与渐进式加载）

覆盖：
- 5 个 SKILL.md 的 frontmatter 规范（name 与目录一致 / description 含 WHAT+WHEN / keywords·tools 非空）
- 正文信息完整性（原有 职责/能力/约束 保留 + 新增 适用场景 与多步工具序列）
- `parse_frontmatter` / `list_skills` / `load_skill` / `select_skills` / `skills_catalog` 契约与边界
- `_build_system_prompt_with_skills` 三种注入模式 + 体积收益
- 工具面不变（不新增 Action）
"""
from __future__ import annotations

import pytest

from client.prompts import loader as L

pytestmark = pytest.mark.unit

EXPECTED_SKILLS = ["charles-data", "ethan-plans", "kris-risk", "trade-plan", "zoe-analysis"]
# 每个技能正文里必须保留的原有信息锚点（防重写时丢内容）
KEPT_ANCHORS = {
    "charles-data": ["数据官", "fin_base_stock_indicator_query", "fin_base_stock_indicator_query", "不做交易决策"],
    "zoe-analysis": ["策略师", "query_strategy", "backtest_strategy", "真实交易由用户在券商客户端处理"],
    "ethan-plans": ["交易策略师", "place_order", "cancel_order", "不执行真实下单或撤单"],
    "kris-risk": ["风控官", "单股仓位不超过总资产的 15%", "总仓位（持仓市值/总资产）不超过 60%", "必须否决"],
    "trade-plan": ["get_trade_plan", "确认写入", "正式卡片"],
}


# ── frontmatter 规范 ─────────────────────────────────


class TestSkillFiles:
    def test_五个技能齐备(self):
        assert [s["name"] for s in L.list_skills()] == EXPECTED_SKILLS

    def test_frontmatter字段合法(self):
        for s in L.list_skills():
            assert s["name"], s
            assert len(s["description"]) >= 20, f"{s['name']} description 过短"
            assert "当" in s["description"] and "时使用" in s["description"], \
                f"{s['name']} description 必须同时说明 WHAT 与 WHEN（当…时使用）"
            assert s["keywords"], f"{s['name']} 缺少 keywords（路由契约）"
            assert s["tools"], f"{s['name']} 缺少 tools（目录里要展示关键工具）"

    def test_name与目录名一致(self):
        from pathlib import Path
        for s in L.list_skills():
            assert Path(s["path"]).parent.name == s["name"], s

    def test_关键词为中文短词且不多余(self):
        for s in L.list_skills():
            for kw in s["keywords"]:
                assert kw == kw.strip() and kw, s["name"]
                assert len(kw) <= 8, f"{s['name']} 关键词过长: {kw}"

    def test_正文保留原有信息(self):
        for name, anchors in KEPT_ANCHORS.items():
            # 去掉 markdown 加粗标记后比对，避免格式调整导致误报
            body = L.load_skill(name).replace("**", "")
            for a in anchors:
                assert a in body, f"{name} 丢失原有信息: {a}"

    def test_正文包含适用场景与多步序列(self):
        for name in EXPECTED_SKILLS:
            body = L.load_skill(name)
            assert "适用场景" in body, name
            # 多步工具序列：技能正文里必须有"→"串联的步骤（trade-plan 用编号流程）
            assert ("→" in body) or ("第一步" in body and "第二步" in body), name

    def test_负向约束存在(self):
        for name in EXPECTED_SKILLS:
            body = L.load_skill(name)
            assert "禁止" in body, f"{name} 缺少禁止事项（负向约束）"


# ── parse_frontmatter ────────────────────────────────


class TestParseFrontmatter:
    def test_正常解析(self):
        meta, body = L.parse_frontmatter('---\nname: demo\ndescription: "x"\n---\n# 标题\n正文')
        assert meta == {"name": "demo", "description": "x"}
        assert body.startswith("# 标题")

    def test_无frontmatter原样返回(self):
        meta, body = L.parse_frontmatter("# 只有正文")
        assert meta == {} and body == "# 只有正文"

    def test_非法YAML不抛(self):
        meta, body = L.parse_frontmatter("---\nname: [未闭合\n---\n正文")
        assert meta == {}

    def test_无闭合分隔符不抛(self):
        meta, _ = L.parse_frontmatter("---\nname: demo\n正文")
        assert meta == {}

    def test_空文本(self):
        assert L.parse_frontmatter("") == ({}, "")


# ── list_skills / load_skill 边界 ────────────────────


class TestListAndLoad:
    def test_目录不存在返回空(self, tmp_path):
        assert L.list_skills(tmp_path / "not-exist") == []

    def test_目录为空返回空(self, tmp_path):
        assert L.list_skills(tmp_path) == []

    def test_无frontmatter技能降级可见但不可路由(self, tmp_path):
        d = tmp_path / "legacy"
        d.mkdir()
        (d / "SKILL.md").write_text("# 老技能\n## 职责\n做点什么\n", encoding="utf-8")
        skills = L.list_skills(tmp_path)
        assert len(skills) == 1
        assert skills[0]["name"] == "legacy"
        assert skills[0]["description"] == "老技能"      # 降级取正文首行
        assert skills[0]["keywords"] == [] and skills[0]["tools"] == []
        assert L.select_skills("老技能", dir_path=tmp_path) == []

    def test_读取失败不中断(self, tmp_path):
        (tmp_path / "empty").mkdir()                      # 无 SKILL.md
        good = tmp_path / "ok"
        good.mkdir()
        (good / "SKILL.md").write_text("---\nname: ok\ndescription: d\n---\n正文", encoding="utf-8")
        assert [s["name"] for s in L.list_skills(tmp_path)] == ["ok"]

    def test_load_skill返回正文而非全文(self):
        body = L.load_skill("kris-risk")
        assert body.startswith("# Kris")
        assert "---" not in body[:5]
        assert "name: kris-risk" not in body

    def test_load_skill未知与非法名(self):
        assert L.load_skill("not-a-skill") == ""
        assert L.load_skill("") == ""
        assert L.load_skill(None) == ""           # type: ignore[arg-type]
        assert L.load_skill("../secrets") == ""
        assert L.load_skill(".hidden") == ""

    def test_catalog含全部技能与工具(self):
        catalog = L.skills_catalog()
        for s in L.list_skills():
            assert s["name"] in catalog
            assert s["description"] in catalog
        assert "关键工具" in catalog
        assert len(catalog) < 3000, f"目录过长: {len(catalog)} 字符"

    def test_catalog空目录(self, tmp_path):
        assert L.skills_catalog(tmp_path) == ""


# ── select_skills 路由 ───────────────────────────────


class TestSelectSkills:
    @pytest.mark.parametrize("message,expected_first", [
        ("茅台现在的股价是多少", "charles-data"),
        ("今天大盘情绪怎么样", "charles-data"),
        ("帮我看下 MACD 金叉策略怎么用", "zoe-analysis"),
        ("这个策略回测参数怎么调", "zoe-analysis"),
        ("帮我下单买入 100 股", "ethan-plans"),
        ("我现在持仓和可用资金多少", "ethan-plans"),
        ("这笔交易风险大吗，会不会超仓位", "kris-risk"),
        ("帮我看看回撤和止损要不要设", "kris-risk"),
    ])
    def test_角色路由命中(self, message, expected_first):
        result = L.select_skills(message)
        assert result and result[0] == expected_first, (message, result)

    def test_空消息无命中(self):
        assert L.select_skills("") == []
        assert L.select_skills(None) == []          # type: ignore[arg-type]
        assert L.select_skills("嗯") == []

    def test_trade_plan流程消息必命中(self):
        """交易计划是强流程约束，漏注入会让模型走偏 → 专门锁定"""
        for msg in ("帮我生成600519的交易计划", "生成浪潮软件的交易计划",
                    "确认写入 600519.SH", "取消生成"):
            assert "trade-plan" in L.select_skills(msg), msg

    def test_多意图结果不超过limit且稳定(self):
        msg = "看下持仓和风险，顺便给个交易计划"
        a = L.select_skills(msg, limit=2)
        b = L.select_skills(msg, limit=2)
        assert a == b                                  # 确定性
        assert 1 <= len(a) <= 2
        assert L.select_skills(msg, limit=0) == []
        assert len(L.select_skills(msg, limit=5)) <= 5

    def test_按分数排序(self):
        # 同时命中"风险"与"仓位"→ kris 分数最高
        result = L.select_skills("风险大不大，仓位会不会超", limit=5)
        assert result[0] == "kris-risk"

    def test_英文技能名可命中(self):
        assert "zoe-analysis" in L.select_skills("zoe-analysis 是什么")


# ── 注入策略 ─────────────────────────────────────────


class TestInjection:
    def _base(self):
        return "BASE_PROMPT"

    def test_auto模式命中技能全文且不含未命中技能正文(self):
        from client.app.chat_api import _build_system_prompt_with_skills
        prompt = _build_system_prompt_with_skills(self._base(), "茅台现在股价多少", mode="auto")
        assert "[技能目录]" in prompt
        assert "zs" not in prompt
        assert "# Charles: 数据官" in prompt            # 命中技能全文
        assert "# Kris: 风控官" not in prompt           # 未命中技能正文不注入
        assert "kris-risk" in prompt                    # 但目录里仍可见

    def test_auto模式交易计划消息注入流程全文(self):
        from client.app.chat_api import _build_system_prompt_with_skills
        prompt = _build_system_prompt_with_skills(self._base(), "帮我生成600519的交易计划", mode="auto")
        assert "# 交易计划" in prompt
        assert "严格禁止" in prompt

    def test_auto模式无命中也带目录(self):
        from client.app.chat_api import _build_system_prompt_with_skills
        prompt = _build_system_prompt_with_skills(self._base(), "嗯", mode="auto")
        assert "[技能目录]" in prompt
        assert "# Charles: 数据官" not in prompt
        assert "trade-plan" in prompt                   # 目录仍列出全部技能

    def test_catalog模式不含任何正文(self):
        from client.app.chat_api import _build_system_prompt_with_skills
        prompt = _build_system_prompt_with_skills(self._base(), "茅台现在股价多少", mode="catalog")
        assert "[技能目录]" in prompt
        assert "# Charles: 数据官" not in prompt
        assert "# 交易计划生成 Skill" not in prompt

    def test_full模式包含全部技能正文(self):
        from client.app.chat_api import _build_system_prompt_with_skills
        prompt = _build_system_prompt_with_skills(self._base(), "茅台现在股价多少", mode="full")
        for name in EXPECTED_SKILLS:
            body = L.load_skill(name)
            assert body.splitlines()[0] in prompt, name

    def test_auto模式体积显著小于full(self):
        """渐进式加载的收益必须可测（spec 48 验收）"""
        from client.app.chat_api import _build_system_prompt_with_skills
        auto = _build_system_prompt_with_skills(self._base(), "茅台现在股价多少", mode="auto")
        full = _build_system_prompt_with_skills(self._base(), "茅台现在股价多少", mode="full")
        assert len(auto) <= len(full) * 0.6, f"auto={len(auto)} full={len(full)}"

    def test_基础提示为空时不崩(self):
        from client.app.chat_api import _build_system_prompt_with_skills
        assert _build_system_prompt_with_skills("", "茅台现在股价多少", mode="auto").startswith("[技能目录]")

    def test_环境变量控制模式(self, monkeypatch):
        from client.app import chat_api
        monkeypatch.setenv("SKILL_INJECTION", "catalog")
        assert chat_api._skill_injection_mode() == "catalog"
        monkeypatch.setenv("SKILL_INJECTION", "FULL")
        assert chat_api._skill_injection_mode() == "full"
        monkeypatch.setenv("SKILL_INJECTION", "bogus")
        assert chat_api._skill_injection_mode() == "auto"
        monkeypatch.delenv("SKILL_INJECTION", raising=False)
        assert chat_api._skill_injection_mode() == "auto"

    def test_默认模式为auto(self, monkeypatch):
        from client.app import chat_api
        monkeypatch.delenv("SKILL_INJECTION", raising=False)
        prompt = chat_api._build_system_prompt_with_skills("BASE", "茅台现在股价多少")
        assert "# Charles: 数据官" in prompt
        assert "# Kris: 风控官" not in prompt


# ── 工具面 ───────────────────────────────────────────


class TestToolSurfaceUnchanged:
    """spec 48 当时以"不新增工具"为不变量；该权衡已被 **spec 62** 有意推翻
    （新增 5 个纯读诊断工具），并同批完成计数契约 / 前端映射 / 技能挂载的全部配套。
    2026-09-24：参数优化（optimize_strategy）与验证/体检（check_strategy_health）
    下线，工具数 36 → 34（策略模块将从 0 重构）。
    2026-09-28：scan_strategy 恢复注册，工具数 34 → 35。
    2026-09-29：analyze_intraday 新增（分时走势分析），工具数 35 → 36。
    此处保留类名与"不引入 read_file 类技能读取工具"这条真正的意图：
    渐进式加载靠确定性关键词路由，不靠模型读文件。
    """

    def test_未新增技能读取类工具(self) -> None:
        """技能由宿主按需注入；静态工具总数另由注册清单测试校验。"""
        from client.tools import manager
        assert not any(manager.has(name) for name in ("load_skill", "read_skill", "read_file"))
