"""
数据源抽象层单元测试

测试 DataSource 抽象基类和 DataSourceManager 单例管理器的行为。
不需要 QMT 环境，纯逻辑测试（miniQMT 直连已废弃下线，唯一数据源 qmt_shared）。
"""
import pytest

pytestmark = pytest.mark.e2e
from typing import Optional

import unittest.mock as mock


@pytest.fixture(autouse=True)
def isolated_data_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """每例使用独立的停用配置和管理器，结束时恢复两个模块的读取入口。"""
    from client.services import data_source, qmt_shared_source

    def load_disabled_config() -> dict:
        return {"active": "qmt_shared", "qmt_shared": {"enabled": False, "auto_inject": False}}

    monkeypatch.setattr(data_source, "_load_config", load_disabled_config)
    monkeypatch.setattr(qmt_shared_source, "_load_config", load_disabled_config)
    monkeypatch.setattr(data_source, "_manager_instance", None)


# 测试 DataSource 抽象类
class TestDataSourceABC:
    """DataSource 抽象基类应强制子类实现核心接口"""

    def test_cannot_instantiate_abc(self):
        """抽象类本身不可实例化"""
        from client.services.data_source import DataSource
        with pytest.raises(TypeError):
            DataSource()

    def test_subclass_must_implement_abstract_methods(self):
        """子类必须实现所有抽象方法"""
        from client.services.data_source import DataSource

        class Incomplete(DataSource):
            pass

        with pytest.raises(TypeError):
            Incomplete()

    def test_concrete_subclass_works(self):
        """完整实现的子类可以实例化"""
        from client.services.data_source import DataSource

        class Full(DataSource):
            def check_connection(self): return True
            def get_realtime_quote(self, code): return None
            def get_account_info(self): return None
            def get_positions(self): return []
            def place_order(self, stock_code, side, qty, price=0, stock_name=""): return None
            def cancel_order(self, order_id): return False

        obj = Full()
        assert obj.check_connection() is True
        assert obj.get_realtime_quote("600519.SH") is None

    def test_non_abstract_methods_have_defaults(self):
        """非抽象方法应有默认实现（不抛异常）"""
        from client.services.data_source import DataSource

        class Minimal(DataSource):
            def check_connection(self): return False
            def get_realtime_quote(self, code): return None
            def get_account_info(self): return None
            def get_positions(self): return []
            def place_order(self, stock_code, side, qty, price=0, stock_name=""): return None
            def cancel_order(self, order_id): return False

        obj = Minimal()
        assert obj.get_realtime_quotes(["600519.SH"]) == {}
        assert obj.get_kline("600519.SH") is None
        assert obj.get_intraday("600519.SH") is None
        assert obj.get_stock_name("600519.SH") is None
        assert obj.get_portfolio_summary() is None
        assert obj.get_orders() == []
        assert obj.get_deals() == []
        obj.close()  # 不应抛异常

    def test_batch_kline_default_fallback(self):
        """默认 get_batch_kline 应逐只调用 get_kline，合并结果"""
        from client.services.data_source import DataSource

        class MockSource(DataSource):
            def check_connection(self): return True
            def get_realtime_quote(self, code): return None
            def get_account_info(self): return None
            def get_positions(self): return []
            def place_order(self, stock_code, side, qty, price=0, stock_name=""): return None
            def cancel_order(self, order_id): return False

            def get_kline(self, code, period="1d", count=100, dividend_type="front"):
                if code == "600519.SH":
                    return {"code": "600519.SH", "period": period, "close": [100, 101]}
                return None

        obj = MockSource()
        result = obj.get_batch_kline(["600519.SH", "000001.SZ"])
        assert "600519.SH" in result
        assert "000001.SZ" not in result  # 返回 None 的不应出现在结果中
        assert result["600519.SH"]["close"] == [100, 101]

    def test_batch_kline_with_empty_list(self):
        """空列表应返回空字典"""
        from client.services.data_source import DataSource

        class EmptySource(DataSource):
            def check_connection(self): return True
            def get_realtime_quote(self, code): return None
            def get_account_info(self): return None
            def get_positions(self): return []
            def place_order(self, stock_code, side, qty, price=0, stock_name=""): return None
            def cancel_order(self, order_id): return False

        obj = EmptySource()
        assert obj.get_batch_kline([]) == {}


class TestDataSourceManager:
    """DataSourceManager 单例行为测试"""

    def test_singleton(self):
        """同一进程内只应有一个实例"""
        from client.services.data_source import DataSourceManager
        m1 = DataSourceManager()
        m2 = DataSourceManager()
        assert m1 is m2

    def test_default_active(self):
        """默认 active 应为 'qmt_shared'"""
        from client.services.data_source import DataSourceManager
        mgr = DataSourceManager()
        assert mgr.active == "qmt_shared"

    def test_get_active_returns_source(self):
        """get_active() 返回数据源实例"""
        from client.services.data_source import DataSourceManager
        mgr = DataSourceManager()
        src = mgr.get_active()
        # 共享内存源应返回非 None 实例并满足数据源契约
        assert src is not None
        assert hasattr(src, 'check_connection')

    def test_switch_qmt_shared(self):
        """switch('qmt_shared') 应返回 QmtSharedSource 实例"""
        from client.services.data_source import DataSourceManager
        from client.services.qmt_shared_source import QmtSharedSource
        mgr = DataSourceManager()
        assert isinstance(mgr.get_active(), QmtSharedSource)
        mgr.switch("qmt_shared")
        assert mgr.active == "qmt_shared"
        assert isinstance(mgr.get_active(), QmtSharedSource)

    def test_switch_same_source_returns_new_instance(self):
        """切换到相同源也应重建实例"""
        from client.services.data_source import DataSourceManager
        mgr = DataSourceManager()
        src1 = mgr.get_active()
        mgr.switch("qmt_shared")
        src2 = mgr.get_active()
        assert src2 is not src1  # 重建

    def test_invalid_source_raises(self):
        """无效的 source 名应抛 ValueError"""
        from client.services.data_source import DataSourceManager
        mgr = DataSourceManager()
        with pytest.raises(ValueError):
            mgr.switch("invalid_source")

    def test_switch_calls_close_on_old(self):
        """切换时应调用旧源的 close() 或 stop()（如果存在）"""
        from client.services.data_source import DataSourceManager
        mgr = DataSourceManager()
        old = mgr.get_active()

        # 检查是否有 close 或 stop 方法
        if hasattr(old, 'close'):
            with mock.patch.object(old, 'close') as mock_close:
                mgr.switch("qmt_shared")
                mock_close.assert_called_once()
        elif hasattr(old, 'stop'):
            with mock.patch.object(old, 'stop') as mock_stop:
                mgr.switch("qmt_shared")
                mock_stop.assert_called_once()
        else:
            # 没有 close/stop 方法，只验证切换成功
            mgr.switch("qmt_shared")
            # 验证切换后返回新实例
            new = mgr.get_active()
            assert new is not None


class TestQmtSharedSource:
    """QmtSharedSource 基础行为测试"""

    def test_source_type(self):
        """instanceof QmtSharedSource"""
        from client.services.qmt_shared_source import QmtSharedSource
        src = QmtSharedSource()
        assert isinstance(src, QmtSharedSource)

    def test_check_connection_returns_bool(self):
        """check_connection() 返回 bool（无 QMT 时为 False）"""
        from client.services.qmt_shared_source import QmtSharedSource
        src = QmtSharedSource()
        result = src.check_connection()
        assert isinstance(result, bool)

    def test_close_does_not_crash(self):
        """close() 或 stop() 不应抛异常"""
        from client.services.qmt_shared_source import QmtSharedSource
        src = QmtSharedSource()
        # QmtSharedSource 可能没有 close 方法，但不应抛异常
        if hasattr(src, 'close'):
            src.close()
        elif hasattr(src, 'stop'):
            src.stop()
        # 至少验证对象存在
        assert src is not None


class TestDataSourceIntegration:
    """唯一数据源（qmt_shared）通过 DataSourceManager 统一访问"""

    def test_manager_returns_qmt_shared(self):
        """默认应返回 QmtSharedSource"""
        from client.services.data_source import DataSourceManager
        from client.services.qmt_shared_source import QmtSharedSource
        mgr = DataSourceManager()
        assert isinstance(mgr.get_active(), QmtSharedSource)


class TestFinancialMethods:
    """财务采集方法契约：默认实现不应抛异常，返回语义固定"""

    def _make_source(self):
        from client.services.data_source import DataSource

        class Minimal(DataSource):
            def check_connection(self):
                return False

            def get_realtime_quote(self, code):
                return None

            def get_account_info(self):
                return None

            def get_positions(self):
                return []

            def place_order(self, stock_code, side, qty, price=0, stock_name=""):
                return None

            def cancel_order(self, order_id):
                return False

        return Minimal()

    def test_collect_financial_default_zero(self):
        """未实现的源默认返回 0（表示不支持/无数据）"""
        assert self._make_source().collect_financial("600519.SH") == 0

    def test_collect_all_financial_default_empty(self):
        """未实现的源默认返回全零统计"""
        result = self._make_source().collect_all_financial()
        assert result == {"collected": 0, "skipped": 0, "failed": 0}

    def test_collect_all_financial_with_codes(self):
        """传入 codes 不影响默认返回"""
        result = self._make_source().collect_all_financial(["600519.SH", "000001.SZ"])
        assert result == {"collected": 0, "skipped": 0, "failed": 0}

    def test_qmt_shared_has_financial_methods(self):
        """qmt_shared 源应具备单只/全市场财务采集方法"""
        import client.services.qmt_shared_source  # noqa: F401
        from client.services.data_source import DataSourceManager
        mgr = DataSourceManager()
        src = mgr.get_active()
        assert callable(getattr(src, "collect_financial"))
        assert callable(getattr(src, "collect_all_financial"))


class TestNormalizeStockCode:
    """H5：股票代码规范化——92 开头北交所不被 "9" 误判沪市"""

    def test_bj_92_prefix_not_matched_as_sh(self):
        """92 开头（北交所新代码段）应归 .BJ，而不是被 "9" 误判为 .SH"""
        from client.services.data_source import normalize_stock_code
        assert normalize_stock_code("920001") == "920001.BJ"

    def test_bj_8_and_4_prefix(self):
        """8/4 开头（北交所）归 .BJ"""
        from client.services.data_source import normalize_stock_code
        assert normalize_stock_code("830001") == "830001.BJ"
        assert normalize_stock_code("430001") == "430001.BJ"

    def test_sh_9_prefix_still_sh(self):
        """90/91 开头（沪市 B 股等）仍归 .SH"""
        from client.services.data_source import normalize_stock_code
        assert normalize_stock_code("900901") == "900901.SH"

    def test_sz_and_sh_unchanged(self):
        """0/3 开头深市、6 开头沪市不受影响"""
        from client.services.data_source import normalize_stock_code
        assert normalize_stock_code("000001") == "000001.SZ"
        assert normalize_stock_code("300750") == "300750.SZ"
        assert normalize_stock_code("600519") == "600519.SH"
        assert normalize_stock_code("688001") == "688001.SH"

    def test_etf_codes(self):
        """ETF代码规范化（5/15/16/17/18/31 开头为深市）"""
        from client.services.data_source import normalize_stock_code
        assert normalize_stock_code("510050") == "510050.SH"
        assert normalize_stock_code("159915") == "159915.SZ"
        assert normalize_stock_code("160000") == "160000.SZ"

    def test_empty_and_none_input(self):
        """空输入或None返回空字符串"""
        from client.services.data_source import normalize_stock_code
        assert normalize_stock_code("") == ""
        assert normalize_stock_code(None) == ""

    def test_invalid_input_returns_empty(self):
        """非股票代码输入返回空字符串"""
        from client.services.data_source import normalize_stock_code
        assert normalize_stock_code("abc") == ""
        assert normalize_stock_code("60051") == ""
        assert normalize_stock_code("6005190") == ""

    def test_full_code_with_suffix(self):
        """带后缀的完整代码直接返回"""
        from client.services.data_source import normalize_stock_code
        assert normalize_stock_code("600519.SH") == "600519.SH"
        assert normalize_stock_code("000001.SZ") == "000001.SZ"

    def test_lowercase_suffix_normalized(self):
        """小写后缀转为大写"""
        from client.services.data_source import normalize_stock_code
        assert normalize_stock_code("600519.sh") == "600519.SH"
        assert normalize_stock_code("000001.sz") == "000001.SZ"

    def test_sh_68_prefix(self):
        """68 开头科创板归 .SH"""
        from client.services.data_source import normalize_stock_code
        assert normalize_stock_code("688001") == "688001.SH"
        assert normalize_stock_code("688008") == "688008.SH"
