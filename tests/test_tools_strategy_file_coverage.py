"""策略/交易/文件/检索类 AI 工具覆盖补测（45-全量审查修复SPEC P2-6）

覆盖此前无测试的工具：
  - 策略类（strategy_tools）：query_strategy 的目录和详情查询
  - 交易类（trade_tools）：cancel_order（仅生成撤单告警）
  - 文件类（stock_file_tools）：list_stock_files / read_stock_file / write_stock_file
    （写类，含文件名白名单与路径穿越防护）
  - 检索类（search_tool）：web_search

全部用例纯 mock，不依赖 QMT 桥接 / MySQL / 文件系统真实目录 / 网络 / LLM：
  - 数据源：patch `client.services.data_source.DataSourceManager`
  - 落库：patch `client.services.trade_plan.save_plan`
  - 市场环境：patch `client.services.market_env.get_market_env`
  - 个股文件目录：monkeypatch `stock_file_tools.PROJECTS_DIR` → pytest tmp_path
  - 联网搜索：patch `search_tool.__SEARCH_INSTANCE`（异步 fake）

〔发现〕注释标注写测试时观察到的源码问题（本文件不修改 client/ 源码）。
"""
import json
from datetime import date

import pytest

pytestmark = pytest.mark.unit

from unittest.mock import MagicMock, patch

import client.tools.search_tool as search_mod
import client.tools.stock_file_tools as sft
import client.tools.strategy_tools as strategy_mod
import client.tools.trade_tools as trade_mod
from client.tools.search_tool import web_search
from client.tools.stock_file_tools import (
    ALLOWED_FILES,
    list_stock_files,
    read_stock_file,
    write_stock_file,
)
from client.tools.strategy_tools import query_strategy
from client.tools.trade_tools import cancel_order


# ══ 1. 策略目录与详情查询 ══════════════════════════════════════════════

class TestGetStrategyList:
    def test_structure(self) -> None:
        """列表完整展示注册的策略，返回总数与不重复的键数一致。"""
        from client.services.strategy_loader import get_strategy_loader

        result = query_strategy()
        assert "error" not in result
        keys = {d["key"] for d in result["data"]}
        assert result["total"] == len(result["data"]) == len(keys)
        assert keys == {meta.key for meta in get_strategy_loader().list_strategies()}
        assert {"macd-box", "macd-box-v2", "ma-crossover", "macd-cross", "macd-divergence", "rsi-14",
                "boll-band", "bias", "momentum", "nine-turn",
                "intraday-t"} <= keys

    def test_item_fields(self):
        """每个策略项含 key/name/description/timeframe/kind/is_builtin/default_params"""
        for item in query_strategy()["data"]:
            assert set(item) == {"key", "name", "description", "timeframe",
                                 "kind", "is_builtin", "default_params"}
            assert item["name"] and item["description"]
            assert item["kind"] in ("indicator", "pattern", "composite",
                                    "calendar", "trend")

    def test_builtin_flag_and_adx_gate_default(self):
        """内置策略标记为 True，且默认参数已注入 adx_env（26-spec 统一门控）"""
        item = next(d for d in query_strategy()["data"] if d["key"] == "macd-cross")
        assert item["is_builtin"] is True
        assert item["default_params"]["adx_env"] == "none"
        assert item["default_params"]["macd_fast"] == 12

    def test_matches_loader_metas(self):
        """工具输出是 loader.list_strategies() 的忠实投影（不增不减）"""
        from client.services.strategy_loader import get_strategy_loader
        loader = get_strategy_loader()
        assert {d["key"] for d in query_strategy()["data"]} == \
               {m.key for m in loader.list_strategies()}

    def test_empty_loader(self):
        """空数据路径：无任何已注册策略 → data=[] / total=0（不报错）"""
        loader = MagicMock()
        loader.list_strategies.return_value = []
        with patch.object(strategy_mod, "get_strategy_loader", return_value=loader):
            result = query_strategy()
        assert result == {"data": [], "total": 0}


class TestGetStrategyDetail:
    def test_empty_key_reads_list(self) -> None:
        """省略键和传空白键均查询目录。"""
        assert query_strategy(strategy_key="   ") == query_strategy()

    def test_unknown_key(self):
        """未知策略 → error（不抛异常）"""
        assert query_strategy(strategy_key="not-exist") == {"error": "未找到策略: not-exist"}

    def test_exact_display_name_resolves_registered_strategy(self) -> None:
        """中文显示名称和正式内部键返回同一策略详情。"""
        assert query_strategy(strategy_key=" 神奇九转 ") == query_strategy(strategy_key="nine-turn")

    def test_duplicate_display_names_return_options(self) -> None:
        """重名时给出目录中的键，保留正式键优先匹配。"""
        from dataclasses import replace

        meta = strategy_mod.get_strategy_loader().get_meta("nine-turn")
        assert meta is not None
        loader = MagicMock()
        loader.get_meta.side_effect = {"nine-turn": meta}.get
        loader.list_strategies.return_value = [meta, replace(meta, key="other-nine-turn")]
        with patch.object(strategy_mod, "get_strategy_loader", return_value=loader):
            ambiguous = query_strategy(strategy_key="神奇九转")
            detail = query_strategy(strategy_key="nine-turn")

        assert "error" in ambiguous
        assert {item["key"] for item in ambiguous["candidates"]} == {"nine-turn", "other-nine-turn"}
        assert detail["data"]["key"] == "nine-turn"

    def test_raw_key_stripped(self):
        """key 前后空白被去掉后仍可命中"""
        result = query_strategy(strategy_key="  rsi-14 ")
        assert "error" not in result
        assert result["data"]["key"] == "rsi-14"

    def test_structure(self):
        """正常路径：详情比列表多 version，其余字段一致"""
        result = query_strategy(strategy_key="macd-cross")
        data = result["data"]
        assert data["version"] == "v1"
        assert data["key"] == "macd-cross"
        assert data["timeframe"] == "1d"
        assert data["is_builtin"] is True
        assert data["default_params"]["min_bars"] == 35
        assert "详情" not in data  # 详情窗口期数据不进 data

    def test_list_and_detail_agree(self):
        """列表项与详情页同一策略的元数据一致"""
        detail = query_strategy(strategy_key="nine-turn")["data"]
        listed = next(d for d in query_strategy()["data"] if d["key"] == "nine-turn")
        for field in ("name", "description", "timeframe", "kind",
                      "is_builtin", "default_params"):
            assert detail[field] == listed[field]


# ══ 2. 交易类 cancel_order ═══════════════════════════════════════════

class TestCancelOrder:
    def test_missing_order_id_still_returns_alert(self):
        """没有订单号也可以生成撤单告警，且不触碰交易数据源"""
        with patch.object(trade_mod, "_get_source") as gs:
            result = cancel_order(order_id="")
        gs.assert_not_called()
        assert result["data"] == {
            "alert_type": "cancel", "status": "alert_only", "order_id": "",
        }
        assert "不会提交撤单" in result["note"]

    def test_order_id_is_normalized_in_alert(self):
        """订单号仅用于告警展示，不调用真实撤单"""
        with patch.object(trade_mod, "_get_source") as gs:
            result = cancel_order(order_id=" 12345 ")
        gs.assert_not_called()
        assert result["data"]["order_id"] == "12345"
        assert result["data"]["status"] == "alert_only"


# ══ 4. 文件类 list/read/write_stock_file ═════════════════════════════

@pytest.fixture
def projects_dir(tmp_path, monkeypatch):
    """把个股项目根目录指向 tmp_path/stocks（避免写用户真实 home 目录）"""
    d = tmp_path / "stocks"
    monkeypatch.setattr(sft, "PROJECTS_DIR", d)
    return d


def _stock_dir(projects_dir, name="600519.SH-贵州茅台"):
    d = projects_dir / name
    d.mkdir(parents=True)
    return d


class TestListStockFiles:
    def test_root_missing(self, projects_dir):
        """根目录不存在 → data=[] + note（不是 error）"""
        assert list_stock_files() == {"data": [], "note": "个股目录尚不存在"}

    def test_list_all_stocks(self, projects_dir):
        """不传 code → 列出全部个股目录（key=目录名，path=绝对路径）"""
        _stock_dir(projects_dir, "600519.SH-贵州茅台")
        _stock_dir(projects_dir, "000001.SZ-平安银行")
        result = list_stock_files()
        assert [s["key"] for s in result["data"]] == \
               ["000001.SZ-平安银行", "600519.SH-贵州茅台"]
        assert all(s["path"].endswith(s["key"]) for s in result["data"])

    def test_unknown_code(self, projects_dir):
        """code 无匹配目录 → 正常空结果（不是工具失败）"""
        _stock_dir(projects_dir)
        result = list_stock_files(code="000001.SZ")
        assert result["data"] == []
        assert result["exists"] is False
        assert "尚无个股目录" in result["note"]

    def test_whitelist_filter(self, projects_dir):
        """只列白名单文件：非白名单文件（笔记.txt）被过滤掉"""
        d = _stock_dir(projects_dir)
        (d / "交易计划.md").write_text("# 计划", encoding="utf-8")
        (d / "笔记.txt").write_text("secret", encoding="utf-8")
        (d / "subdir").mkdir()
        result = list_stock_files(code="600519.SH")
        assert result["dir"] == "600519.SH-贵州茅台"
        assert [f["name"] for f in result["data"]] == ["交易计划.md"]
        # size 来自 Path.stat().st_size → 字节数（UTF-8 下 "# 计划" = 8 字节）
        assert result["data"][0]["size"] == len("# 计划".encode("utf-8")) == 8
        assert isinstance(result["data"][0]["modified"], float)

    def test_prefix_match(self, projects_dir):
        """6 位代码按目录名前缀匹配到带后缀目录"""
        _stock_dir(projects_dir)
        result = list_stock_files(code="600519")
        assert result["dir"] == "600519.SH-贵州茅台"

    def test_size_unit_inconsistent_with_read(self, projects_dir):
        """〔发现 F-11〕同一文件的 size 单位不一致：列表=字节数，读/写=字符数

        list_stock_files 用 Path.stat().st_size（字节），read_stock_file /
        write_stock_file 用 len(content)（字符）。中文内容下两个数字不相等，
        前端若用 size 做展示/校验会与读回结果对不上。
        """
        d = _stock_dir(projects_dir)
        text = "# 计划"                      # 4 字符 / 8 字节
        (d / "交易计划.md").write_text(text, encoding="utf-8")
        listed = list_stock_files(code="600519.SH")["data"][0]["size"]
        read = read_stock_file(code="600519.SH", filename="交易计划.md")["data"]["size"]
        assert listed == 8 and read == 4 and listed != read


class TestReadStockFile:
    def test_missing_params(self, projects_dir):
        """缺 code / filename → error"""
        assert read_stock_file(code="", filename="交易计划.md") == \
               {"error": "缺少参数: code"}
        assert read_stock_file(code="600519.SH", filename="") == \
               {"error": "缺少参数: filename"}

    def test_disallowed_filename(self, projects_dir):
        """非白名单文件被拒（含路径穿越式文件名）"""
        _stock_dir(projects_dir)
        for bad in ("笔记.txt", "../交易计划.md", "交易计划.md/../../x", ".env"):
            result = read_stock_file(code="600519.SH", filename=bad)
            assert "不允许读取的文件" in result["error"], bad

    def test_unknown_stock_dir(self, projects_dir):
        """个股目录不存在 → 正常空结果（不是工具失败）"""
        result = read_stock_file(code="000001.SZ", filename="交易计划.md")
        assert result["data"]["exists"] is False
        assert result["data"]["content"] == ""
        assert "尚无个股目录" in result["note"]

    def test_file_not_exists(self, projects_dir):
        """白名单文件但尚未创建 → 正常空结果（不是工具失败）"""
        _stock_dir(projects_dir)
        result = read_stock_file(code="600519.SH", filename="基本面分析.md")
        assert result["data"]["exists"] is False
        assert result["data"]["filename"] == "基本面分析.md"
        assert "尚未创建" in result["note"]

    def test_read_success(self, projects_dir):
        """正常路径：content 原样返回，size 为字符数（非字节数）"""
        d = _stock_dir(projects_dir)
        text = "# 交易计划\n买入 100 股\n"
        (d / "交易计划.md").write_text(text, encoding="utf-8")
        result = read_stock_file(code="600519.SH", filename="交易计划.md")
        assert result["data"]["content"] == text
        assert result["data"]["filename"] == "交易计划.md"
        assert result["data"]["size"] == len(text) != len(text.encode("utf-8"))


class TestWriteStockFile:
    def test_missing_params(self, projects_dir):
        """缺 code / filename / content → error"""
        assert write_stock_file(code="", filename="交易笔记.md", content="x") == \
               {"error": "缺少参数: code"}
        assert write_stock_file(code="600519.SH", filename="", content="x") == \
               {"error": "缺少参数: filename"}
        assert write_stock_file(code="600519.SH", filename="交易笔记.md",
                                content="") == {"error": "内容不能为空"}

    def test_existing_trade_plan_file_is_read_only(self, projects_dir):
        """通用文件工具不能绕过确认门覆写历史计划。"""
        d = _stock_dir(projects_dir)
        (d / "交易计划.md").write_text("原计划", encoding="utf-8")
        result = write_stock_file(code="600519.SH", filename="交易计划.md", content="伪造计划")
        assert "不允许写入" in result["error"]
        assert read_stock_file(code="600519.SH", filename="交易计划.md")["data"]["content"] == "原计划"

    def test_whitelist_rejects_other_files(self, projects_dir):
        """白名单外文件名被拒（不创建任何文件）"""
        for bad in ("config.py", "笔记.md", "../../evil.md", "交易计划.md.bak"):
            result = write_stock_file(code="600519.SH", filename=bad, content="x")
            assert "不允许写入的文件" in result["error"], bad
        assert not projects_dir.exists() or not list(projects_dir.iterdir())

    def test_path_traversal_rejected(self, projects_dir, tmp_path):
        """〔写类安全〕code 含 ../ → 「非法路径」，且不在基准目录外创建任何东西"""
        for bad in ("../evil", "..\\evil", "a/../../evil", "../../../tmp/evil"):
            result = write_stock_file(code=bad, filename="交易笔记.md", content="x")
            assert result == {"error": "非法路径"}, bad
        escaped = [p.name for p in tmp_path.iterdir() if p.name != "stocks"]
        assert escaped == [], f"基准目录外出现意外条目: {escaped}"

    def test_allowed_file_set_matches_contract(self):
        """白名单即为契约文档中列出的 5 个骨架文件"""
        assert ALLOWED_FILES == {"交易计划.md", "基本面分析.md", "技术面分析.md",
                                 "交易笔记.md", "产业逻辑.md"}

    def test_create_dir_when_missing(self, projects_dir):
        """目录不存在 → 走数据源取名后创建 <code>-<name>/ 再写文件"""
        with patch("client.services.data_source.DataSourceManager") as M:
            M.return_value.get_active.return_value.get_stock_name.return_value = "贵州茅台"
            result = write_stock_file(code="600519.SH", filename="交易笔记.md",
                                      content="# 计划")
        assert result["data"]["filename"] == "交易笔记.md"
        assert result["data"]["size"] == len("# 计划")
        assert "写入成功" in result["note"]
        path = projects_dir / "600519.SH-贵州茅台" / "交易笔记.md"
        assert path.read_text(encoding="utf-8") == "# 计划"
        assert result["data"]["path"] == str(path)

    def test_dir_name_falls_back_to_code(self, projects_dir):
        """数据源取不到名称 → 目录名回落为 <code>-<code>"""
        with patch("client.services.data_source.DataSourceManager") as M:
            M.return_value.get_active.return_value.get_stock_name.return_value = None
            write_stock_file(code="600519.SH", filename="交易笔记.md", content="note")
        assert (projects_dir / "600519.SH-600519.SH" / "交易笔记.md").exists()

    def test_write_into_existing_dir_skips_naming(self, projects_dir):
        """目录已存在 → 不再走数据源取名（省一次网络调用）"""
        _stock_dir(projects_dir)
        with patch("client.services.data_source.DataSourceManager") as M:
            write_stock_file(code="600519.SH", filename="技术面分析.md", content="x")
        M.assert_not_called()
        assert (projects_dir / "600519.SH-贵州茅台" / "技术面分析.md").exists()

    def test_overwrite(self, projects_dir):
        """同名文件重复写入为覆盖（不做追加）"""
        _stock_dir(projects_dir)
        write_stock_file(code="600519.SH", filename="交易笔记.md", content="v1")
        write_stock_file(code="600519.SH", filename="交易笔记.md", content="v2-更长")
        result = read_stock_file(code="600519.SH", filename="交易笔记.md")
        assert result["data"]["content"] == "v2-更长"

    def test_write_then_read_roundtrip(self, projects_dir):
        """写入内容可被 read_stock_file 原样读回（含中文/换行）"""
        content = "# 交易计划\n\n- 止盈：1550 元\n- 止损：1450 元\n"
        with patch("client.services.data_source.DataSourceManager") as M:
            M.return_value.get_active.return_value.get_stock_name.return_value = "贵州茅台"
            write_stock_file(code="600519.SH", filename="交易笔记.md", content=content)
        result = read_stock_file(code="600519.SH", filename="交易笔记.md")
        assert result["data"]["content"] == content


# ══ 5. 检索类 web_search ═════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _lock_search_chain_closed(monkeypatch):
    """本类的 9 条用例锁定的是**默认关闭态**的 web_search 契约（spec 88 §2.6）

    链路开关会读开发机的 `settings.yaml`：若本机把 `mcp.enabled` 打开，
    返回体会多一个 `provider` 字段、「有结果」分支也会换驱动方式，
    这些用例就会因**环境**而非代码变红。显式钉死关闭态，让它们只测一級行为。
    这是本文件唯一允许的改动（spec 88 §3：**零断言改动**）。
    """
    monkeypatch.setattr(search_mod, "mcp_chain_enabled", lambda: False)
    search_mod.clear_dedup_cache()  # 去重缓存是模块级状态，用例间需隔离


def _fake_search(results):
    """构造 async search 替身（web_search 内部用 asyncio.run 驱动）"""
    async def _search(query, max_results=5):
        return results
    return _search


class TestWebSearch:
    def test_missing_query(self):
        """缺 query → error，且不发起搜索"""
        inst = MagicMock()
        inst.search = _fake_search([{"title": "t"}])
        with patch.object(search_mod, "__SEARCH_INSTANCE", inst):
            assert web_search(query="   ") == {"error": "缺少参数: query"}

    def test_structure_and_key_filter(self):
        """正常路径：只保留 title/url/snippet 三个字段，total 与条目数一致"""
        raw = [
            {"title": "茅台公告", "url": "https://a", "snippet": "摘要",
             "score": 0.9, "engine": "bing"},
            {"title": "行业动态", "url": "https://b", "snippet": "摘要2"},
        ]
        inst = MagicMock()
        inst.search = _fake_search(raw)
        with patch.object(search_mod, "__SEARCH_INSTANCE", inst):
            result = web_search(query="贵州茅台 公告", max_results=5)
        assert result["total"] == 2
        assert result["data"][0] == {"title": "茅台公告", "url": "https://a",
                                     "snippet": "摘要"}
        assert all(set(i) == {"title", "url", "snippet"} for i in result["data"])

    def test_missing_fields_default_empty(self):
        """结果缺字段 → 补空串而非 KeyError"""
        inst = MagicMock()
        inst.search = _fake_search([{"url": "https://a"}])
        with patch.object(search_mod, "__SEARCH_INSTANCE", inst):
            result = web_search(query="x")
        assert result["data"][0] == {"title": "", "url": "https://a", "snippet": ""}

    def test_max_results_clamped(self):
        """max_results 收敛到 1~10 后传给搜索后端"""
        for given, expected in ((0, 1), (-3, 1), (99, 10)):
            seen = {}

            async def _search(query, max_results=5, _seen=seen):
                _seen["max_results"] = max_results
                return [{"title": "t", "url": "u", "snippet": "s"}]

            inst = MagicMock()
            inst.search = _search
            with patch.object(search_mod, "__SEARCH_INSTANCE", inst):
                # query 随 given 变化：同质搜索去重（2026-10-19）会让
                # 相同 (query, max_results) 的第二次调用直接复用缓存
                web_search(query=f"clamp-{given}", max_results=given)
            assert seen["max_results"] == expected, given

    def test_no_results_returns_error(self):
        """搜索无结果 → error（不是 data=[]）"""
        inst = MagicMock()
        inst.search = _fake_search([])
        with patch.object(search_mod, "__SEARCH_INSTANCE", inst):
            result = web_search(query="不存在的关键词")
        assert result == {"error": "公网搜索没有返回候选。", "search_statuses": {"agently": "empty"}}

    def test_search_exception_wrapped(self):
        """搜索后端异常只返回原因类别，不暴露原始异常。"""
        async def _boom(query, max_results=5):
            raise RuntimeError("所有搜索后端均失败")
        inst = MagicMock()
        inst.search = _boom
        with patch.object(search_mod, "__SEARCH_INSTANCE", inst):
            result = web_search(query="x")
        assert result == {"error": "公网搜索失败。", "search_statuses": {"agently": "error"}}

    def test_string_max_results_coerced(self):
        """〔原发现 F-10，2026-09-23 已修复〕max_results 传字符串应被 int 兜底

        原实现 `max(1, min(10, max_results))` 在 query 校验之前执行，模型传
        `"5"` 时抛 TypeError。现统一走 `client.tools.deps.as_int`（clamp 到
        1~10），并且 query 校验前不再做数值处理。
        """
        captured: dict = {}

        async def _fake_search(query, max_results=5):
            captured["max_results"] = max_results
            return [{"title": "t", "url": "u", "snippet": "s"}]

        inst = MagicMock()
        inst.search = _fake_search
        with patch.object(search_mod, "__SEARCH_INSTANCE", inst):
            result = web_search(query="x", max_results="5")

        assert "error" not in result, f"字符串 max_results 不应报错: {result!r}"
        assert captured["max_results"] == 5, "字符串应被转成 int"

    def test_empty_query_checked_before_numeric_coercion(self):
        """空 query 优先返回缺少参数错误（不因数值处理顺序而误报）"""
        result = web_search(query="", max_results="not-a-number")
        assert result.get("error") == "缺少参数: query"

    def test_invalid_max_results_falls_back_to_default(self):
        async def _fake_search(query, max_results=5):
            return []

        inst = MagicMock()
        inst.search = _fake_search
        with patch.object(search_mod, "__SEARCH_INSTANCE", inst):
            result = web_search(query="x", max_results="abc")
        assert result == {"error": "公网搜索没有返回候选。", "search_statuses": {"agently": "empty"}}
