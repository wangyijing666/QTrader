"""
分时资金特征分析（30-SPEC）— 特征函数单测

5 日分钟量价（prices/volumes，240 网格）→ 分钟大单估算（价×量×100 ≈ 成交额）
→ 疑似主力行为特征。全部为"估算口径"，无逐笔数据。
"""
import pytest
pytestmark = pytest.mark.unit

from unittest.mock import patch


def _day(prices, volumes, date="0823"):
    return {"date": date, "weekday": "周五", "prices": prices, "volumes": volumes}


def _days(spec):
    """spec: (prices, volumes) 模板 → 5 个交易日数据"""
    return [_day(spec[0], spec[1], f"082{i}") for i in range(5)]


def _call(days, **kw):
    from client.services.intraday_fund_features import compute_fund_features
    return compute_fund_features(days, **kw)


class TestBigMinuteDirection:
    def test_big_buy_flow_positive(self):
        """大额阳分钟 → 疑似买入；5 日同为流入 → inflow"""
        prices = [10.0, 10.1, 10.2, 10.1, 10.3, 10.2, 10.4, 10.3, 10.5, 10.4]
        vols = [100, 20000, 100, 100, 100, 100, 100, 100, 100, 100]  # i=1: 10.1*20000*100≈2020万
        f = _call(_days((prices, vols)))
        assert f is not None
        assert f["flow_5d"] > 0
        assert f["flow_direction"] == "inflow"
        assert f["big_buy_days"] == 5
        assert f["big_sell_days"] == 0

    def test_big_sell_flow_negative(self):
        """大额阴分钟 → 疑似卖出；5 日流出 → outflow"""
        prices = [10.5, 10.4, 10.3, 10.2, 10.1, 10.0, 9.9, 9.8, 9.7, 9.6]
        vols = [100, 20000, 100, 100, 100, 100, 100, 100, 100, 100]
        f = _call(_days((prices, vols)))
        assert f["flow_5d"] < 0
        assert f["flow_direction"] == "outflow"
        assert f["big_sell_days"] == 5

    def test_mixed_direction(self):
        """2 流入 2 流出 1 无大额 → mixed（<3 日同向不判持续）"""
        in_day = ([10.0, 10.2, 10.1, 10.3, 10.2], [100, 20000, 100, 100, 100])
        out_day = ([10.3, 10.1, 10.2, 10.0, 10.1], [100, 20000, 100, 100, 100])
        zero_day = ([10.0, 10.1, 10.2, 10.1, 10.0], [100, 150, 120, 130, 110])
        plan = [in_day, out_day, in_day, out_day, zero_day]
        days = [_day(*p, f"082{i}") for i, p in enumerate(plan)]
        f = _call(days)
        assert f["flow_direction"] == "mixed"

    def test_below_threshold_ignored(self):
        """低于大额阈值的分钟不计数 → 无大额活动特殊摘要"""
        prices = [10.0, 10.1, 10.2, 10.1, 10.0]
        vols = [100, 150, 120, 130, 110]  # 最大 10.2*150*100=15.3万 < 100万
        f = _call(_days((prices, vols)))
        assert f is not None
        assert f["flow_5d"] == 0.0
        assert "未检测到大额" in f["summary"]


class TestTailActions:
    def test_tail_big_buy_counted(self):
        """尾盘窗口（末 30 分钟）大额买入 → tail 抢筹计数；非尾部大额不计 tail"""
        n = 50
        prices = [10.0 + i * 0.01 for i in range(n)]
        base_vols = [100] * n
        tail_vols = list(base_vols)
        tail_vols[5] = 20000      # 非尾部大额（索引 5 < n-30=20）
        tail_vols[45] = 20000     # 尾部大额（索引 45 >= 20）
        days = [_day([10.0, 10.1, 10.2, 10.1, 10.0], [100, 150, 120, 130, 110], f"082{i}")
                for i in range(4)] + [_day(prices, tail_vols, "0829")]
        f = _call(days)
        assert f["tail_buy_cnt"] == 1
        assert f["tail_sell_cnt"] == 0
        assert f["big_buy_days"] == 1


class TestVolumeAndMarks:
    def test_volume_trend(self):
        """最后一日均量 / 前 4 日均量 ≈ 2 → 放大"""
        base = ([10.0, 10.1, 10.2, 10.1, 10.0], [1000] * 5)
        last = ([10.0, 10.1, 10.2, 10.1, 10.0], [2000] * 5)
        days = [_day(*base, f"082{i}") for i in range(4)] + [_day(*last, "0829")]
        f = _call(days)
        assert f["volume_trend"] >= 1.9
        assert "放量" in f["summary"]

    def test_distribution_mark(self):
        """单日 ≥3 个大额阴分钟且日内跌幅 ≤-2% → 放量阴跌痕迹（5 日中 1 个标记日）"""
        n = 40
        prices = [12.0 - i * 0.05 for i in range(n)]   # 收跌 12→10.05 ≈ -16%
        vols = [100] * n
        for i in (10, 15, 20, 25):
            vols[i] = 30000                            # 大额阴（价下行）
        base = ([10.0, 10.1, 10.2, 10.1, 10.0], [100, 150, 120, 130, 110])
        days = [_day(*base, f"082{i}") for i in range(4)] + [_day(prices, vols, "0829")]
        f = _call(days)
        assert f["distribution_marks"] >= 1

    def test_accumulation_mark(self):
        """收跌 + 当日量 ≤0.7×前4日均量 → 缩量回调痕迹"""
        base = ([10.0, 9.9, 10.0, 9.8, 9.9], [5000] * 5)
        last = ([10.0, 9.9, 9.8, 9.7, 9.6], [1000] * 5)   # 量 0.2x
        days = [_day(*base, f"082{i}") for i in range(4)] + [_day(*last, "0829")]
        f = _call(days)
        assert f["accumulation_marks"] >= 1


class TestDataQuality:
    def test_few_days_returns_none(self):
        assert _call([_day([10.0, 10.1], [100, 200]), _day([10.0, 9.9], [100, 200])]) is None
        assert _call([]) is None

    def test_none_prices_skipped(self):
        """价格缺失（None）分钟跳过，不崩溃；有效前值处的大额仍计数"""
        prices = [10.0, 10.1, None, 10.3, 10.2]
        vols = [100, 20000, 100, 100, 100]
        f = _call(_days((prices, vols)))
        assert f is not None and f["flow_5d"] > 0

    def test_zero_volumes_skipped(self):
        vols = [0, 20000, 0, 100, 100]
        f = _call(_days(([10.0, 10.1, 10.2, 10.3, 10.2], vols)))
        assert f is not None

    def test_summary_format(self):
        f = _call(_days(([10.0, 10.1, 10.2, 10.1, 10.0], [100, 20000, 100, 100, 100])))
        assert "疑似净流入" in f["summary"]
        assert "大额阳" in f["summary"]


class TestGetFundFeatures:
    def test_ok(self):
        from client.services.intraday_fund_features import get_fund_features
        data = {"code": "600000.SH", "pre_close": 10.0,
                "days": [_day([10.0, 10.1, 10.2, 10.1, 10.0], [100, 20000, 100, 100, 100])] * 5}
        src = type("S", (), {})()
        src.get_5day_intraday = lambda code: data
        with patch("client.services.data_source.DataSourceManager.get_active", return_value=src):
            f = get_fund_features("600000.SH")
        assert f is not None and f["flow_5d"] > 0

    def test_no_data_returns_none(self):
        from client.services.intraday_fund_features import get_fund_features
        src = type("S", (), {})()
        src.get_5day_intraday = lambda code: None
        with patch("client.services.data_source.DataSourceManager.get_active", return_value=src):
            assert get_fund_features("600000.SH") is None

    def test_exception_returns_none(self):
        from client.services.intraday_fund_features import get_fund_features
        src = type("S", (), {})()
        src.get_5day_intraday = lambda code: (_ for _ in ()).throw(RuntimeError("bridge down"))
        with patch("client.services.data_source.DataSourceManager.get_active", return_value=src):
            assert get_fund_features("600000.SH") is None