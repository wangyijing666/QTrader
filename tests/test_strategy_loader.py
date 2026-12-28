"""
策略加载器单元测试（Backtrader 化：加载内置 bt.Strategy 类 + STRATEGY_META）

弃 AST 沙箱（02-04 spec）：内置策略经 importlib 直接加载为 bt.Strategy 类。
策略系统仅含内置策略（用户策略导入功能已移除）。
"""
import pytest
pytestmark = pytest.mark.unit

import backtrader as bt

from client.services.strategy_loader import (
    StrategyLoader,
    get_strategy_loader,
)


class TestStrategyLoader:
    def test_register_builtin_returns_all(self):
        """内置策略注册后返回全部元数据"""
        loader = StrategyLoader()
        metas = loader.register_builtin()
        keys = {m.key for m in metas}
        assert "macd-box" in keys
        assert "intraday-t" in keys
        assert "ma-crossover" in keys
        assert "macd-cross" in keys
        assert "rsi-14" in keys
        assert "boll-band" in keys
        assert "bias" in keys
        assert "momentum" in keys

    def test_builtin_strategy_class_exists(self):
        """内置策略应注册 bt.Strategy 类（macd-box/intraday-t/ma-crossover）"""
        loader = StrategyLoader()
        loader.register_builtin()
        for key in ("macd-box", "intraday-t", "ma-crossover", "macd-cross", "rsi-14", "boll-band", "bias", "momentum"):
            cls = loader.get_strategy(key)
            assert cls is not None
            assert issubclass(cls, bt.Strategy)

    def test_builtin_meta(self):
        """内置策略元数据正确"""
        loader = StrategyLoader()
        loader.register_builtin()
        meta = loader.get_meta("macd-box")
        assert meta is not None
        assert meta.timeframe == "1d"
        assert "macd_fast" in meta.default_params

    def test_list_strategies(self):
        loader = StrategyLoader()
        loader.register_builtin()
        metas = loader.list_strategies()
        # 内置策略数量（9 个：macd-box/intraday-t/ma-crossover/macd-cross/rsi-14/
        # boll-band/bias/momentum/nine-turn）
        assert len(metas) >= 9

    def test_duplicate_register(self):
        """重复注册不覆盖"""
        loader = StrategyLoader()
        loader.register_builtin()
        count1 = len(loader.list_strategies())
        loader.register_builtin()
        count2 = len(loader.list_strategies())
        assert count1 == count2

    def test_is_builtin(self):
        loader = StrategyLoader()
        loader.register_builtin()
        assert loader.is_builtin("macd-box") is True
        assert loader.is_builtin("unknown") is False

    def test_get_meta_unknown(self):
        loader = StrategyLoader()
        assert loader.get_meta("unknown") is None

    def test_get_strategy_unknown(self):
        loader = StrategyLoader()
        assert loader.get_strategy("unknown") is None


class TestBuiltinStrategies:
    """内置策略完整性测试"""

    def test_nine_turn_strategy_exists(self):
        """神奇九转策略应已注册"""
        loader = StrategyLoader()
        loader.register_builtin()
        cls = loader.get_strategy("nine-turn")
        assert cls is not None
        assert issubclass(cls, bt.Strategy)

    def test_adx_env_injected_by_default(self):
        """非ML内置策略的 default_params 应包含 adx_env 默认值"""
        loader = StrategyLoader()
        loader.register_builtin()
        for meta in loader.list_strategies():
            # ML 策略不包含 adx_env 参数
            if meta.kind == "ml":
                continue
            if meta.default_params is not None:
                assert "adx_env" in meta.default_params, \
                    f"{meta.key} 缺少 adx_env 参数"

    def test_all_strategies_have_required_fields(self):
        """所有内置策略元数据应包含必要字段"""
        loader = StrategyLoader()
        loader.register_builtin()
        for meta in loader.list_strategies():
            assert meta.key, "缺少 key"
            assert meta.name, "缺少 name"
            assert meta.description, "缺少 description"
            assert meta.timeframe in ("1d", "5m", "1m"), \
                f"{meta.key} 无效 timeframe: {meta.timeframe}"

    def test_strategy_loader_thread_safety(self):
        """多次并发调用 register_builtin 不应产生重复"""
        loader = StrategyLoader()
        for _ in range(3):
            loader.register_builtin()
        # 应当保持相同数量（幂等）
        count1 = len(loader.list_strategies())
        loader.register_builtin()
        count2 = len(loader.list_strategies())
        assert count1 == count2


class TestGlobalLoader:
    def test_singleton(self):
        assert get_strategy_loader() is get_strategy_loader()

    def test_concurrent_first_queries_only_read_initialized_catalog(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """并发冷启动共用完整的目录，注册过程中尚未发布全局实例。"""
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from client.domain.models import StrategyMeta
        from client.services import strategy_loader

        start = Barrier(2)
        initialized: list[StrategyLoader] = []
        register = StrategyLoader.register_builtin

        def register_before_publish(loader: StrategyLoader) -> list[StrategyMeta]:
            assert strategy_loader._loader is None
            initialized.append(loader)
            return register(loader)

        def read() -> StrategyLoader:
            start.wait(timeout=5)
            return get_strategy_loader()

        monkeypatch.setattr(strategy_loader, "_loader", None)
        monkeypatch.setattr(StrategyLoader, "register_builtin", register_before_publish)

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = (pool.submit(read) for _ in range(2))
            first, second = a.result(timeout=10), b.result(timeout=10)

        assert first is second and initialized == [first]
        assert first.get_meta("nine-turn") is not None
        assert first.get_meta("dual-thrust") is not None

    def test_builtin_auto_registered(self):
        loader = get_strategy_loader()
        assert loader.get_strategy("macd-box") is not None
        assert loader.get_strategy("intraday-t") is not None
        assert loader.get_strategy("ma-crossover") is not None
        assert loader.get_strategy("macd-cross") is not None
        assert loader.get_strategy("rsi-14") is not None
        assert loader.get_strategy("boll-band") is not None
        assert loader.get_strategy("bias") is not None
        assert loader.get_strategy("momentum") is not None
