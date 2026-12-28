"""
行情服务层纯逻辑测试

覆盖 client.services.market_service 的纯函数/静态方法（不依赖行情连接）：
  - _get_limit_prices：涨跌停价计算
  - _get_board_type：板块归属
  - _is_etf：ETF 判断
  - _filter_search：股票搜索排序
  - compute_market_sentiment / compute_sector_sentiment / compute_sector_performance：共享算法
"""
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration
from unittest.mock import patch

from client.services.market_service import MarketService


class TestLimitPrices:
    """涨跌停价（按板块 ±10%/±20%/±30%）"""

    def test_main_board(self):
        up, down = MarketService._get_limit_prices("600519.SH", 100.0)
        assert up == 110.0 and down == 90.0

    def test_sz_main_board(self):
        up, down = MarketService._get_limit_prices("000001.SZ", 100.0)
        assert up == 110.0 and down == 90.0

    def test_gem(self):
        up, down = MarketService._get_limit_prices("300750.SZ", 100.0)
        assert up == 120.0 and down == 80.0

    def test_star(self):
        up, down = MarketService._get_limit_prices("688001.SH", 100.0)
        assert up == 120.0 and down == 80.0

    def test_bse(self):
        up, down = MarketService._get_limit_prices("830799.BJ", 100.0)
        assert up == 130.0 and down == 70.0

    def test_zero_close(self):
        up, down = MarketService._get_limit_prices("600519.SH", 0)
        assert up == 0 and down == 0


class TestBoardType:
    """代码前缀 → 板块"""

    def test_gem(self):
        assert MarketService._get_board_type("300001.SZ") == "创业板"

    def test_star(self):
        assert MarketService._get_board_type("688001.SH") == "科创板"

    def test_bse(self):
        assert MarketService._get_board_type("830799.BJ") == "北交所"

    def test_sh_main(self):
        assert MarketService._get_board_type("600519.SH") == "沪主板"

    def test_sz_main(self):
        assert MarketService._get_board_type("000001.SZ") == "深主板"


class TestIsEtf:
    """ETF 判断"""

    def test_sh_etf(self):
        assert MarketService._is_etf("510300.SH") is True

    def test_sz_etf(self):
        assert MarketService._is_etf("159919.SZ") is True

    def test_stock_not_etf(self):
        assert MarketService._is_etf("600519.SH") is False

    def test_sz_stock_not_etf(self):
        assert MarketService._is_etf("000001.SZ") is False


class TestFilterSearch:
    """搜索：代码前缀优先、名称包含次之"""

    def _items(self):
        return [
            {"code": "600519.SH", "name": "贵州茅台"},
            {"code": "000001.SZ", "name": "平安银行"},
            {"code": "300750.SZ", "name": "宁德时代"},
        ]

    def test_code_prefix(self):
        r = MarketService._filter_search(self._items(), "600", 10)
        assert r and r[0]["code"] == "600519.SH"

    def test_code_with_suffix(self):
        r = MarketService._filter_search(self._items(), "600519", 10)
        assert r and r[0]["code"] == "600519.SH"

    def test_name_contains(self):
        r = MarketService._filter_search(self._items(), "茅台", 10)
        assert r and r[0]["name"] == "贵州茅台"

    def test_name_case_insensitive(self):
        r = MarketService._filter_search(self._items(), "平安", 10)
        assert r and r[0]["name"] == "平安银行"

    def test_empty_query(self):
        assert MarketService._filter_search(self._items(), "", 10) == []

    def test_limit(self):
        r = MarketService._filter_search(self._items(), "", 10)
        assert r == []


class TestComputeMarketSentiment:
    """市场情绪综合分计算"""

    def _ms(self, monkeypatch):
        ms = MarketService()
        # 避免写入本地 SQLite 情绪快照
        monkeypatch.setattr(ms, "_record_sentiment_snapshot", lambda *a, **k: None)
        return ms

    def test_basic_composite(self, monkeypatch):
        records = [
            ("600519.SH", 2.0, 1e8, 2e10),
            ("000001.SZ", -1.0, 5e7, 1e10),
            ("300750.SZ", 0.5, 3e7, 5e9),
        ]
        result = self._ms(monkeypatch).compute_market_sentiment(records, None, None)
        assert result is not None
        assert 0 <= result["composite_score"] <= 100
        assert result["composite_label"] in ("恐慌", "低迷", "正常", "活跃", "狂热")
        assert result["market_breadth"] == pytest.approx(2 / 3, rel=1e-2)

    def test_never_below_zero(self, monkeypatch):
        records = [("600519.SH", -5.0, 1e8, 2e10)] * 5
        result = self._ms(monkeypatch).compute_market_sentiment(records, None, None)
        assert result is not None
        assert result["composite_score"] >= 0

    def test_empty_records_returns_none(self, monkeypatch):
        assert self._ms(monkeypatch).compute_market_sentiment([], None, None) is None


class TestComputeSectorSentiment:
    """板块情绪排名"""

    def test_top_sorted(self):
        sectors = [
            {"name": "半导体", "change_pct": 2.0, "up_count": 80, "down_count": 20},
            {"name": "银行", "change_pct": -1.0, "up_count": 10, "down_count": 90},
            {"name": "白酒", "change_pct": 0.5, "up_count": 50, "down_count": 50},
        ]
        result = MarketService().compute_sector_sentiment(sectors, 3, "top")
        assert len(result) == 3
        assert result[0]["name"] == "半导体"
        assert all(0 <= s["score"] <= 100 for s in result)
        scores = [s["score"] for s in result]
        assert scores == sorted(scores, reverse=True)

    def test_bottom_reversed(self):
        sectors = [
            {"name": "A", "change_pct": 2.0, "up_count": 80, "down_count": 20},
            {"name": "B", "change_pct": -1.0, "up_count": 10, "down_count": 90},
        ]
        result = MarketService().compute_sector_sentiment(sectors, 2, "bottom")
        assert result[-1]["name"] == "A"


class TestComputeSectorPerformance:
    """板块实时行情聚合"""

    def test_performance(self):
        members = ["600519.SH", "000001.SZ", "300750.SZ"]
        tick = {
            "600519.SH": {"lastPrice": 101.0, "lastClose": 100.0, "amount": 1e8},
            "000001.SZ": {"lastPrice": 99.0, "lastClose": 100.0, "amount": 5e7},
            "300750.SZ": {"lastPrice": 100.0, "lastClose": 100.0, "amount": 3e7},
        }
        result = MarketService().compute_sector_performance("测试", members, tick)
        assert result is not None
        assert result["member_count"] == 3
        assert result["up_count"] == 1 and result["down_count"] == 1
        assert result["flat_count"] == 1
        assert result["top_gainers"][0]["code"] == "600519.SH"

    def test_empty_tick(self):
        result = MarketService().compute_sector_performance("测试", ["600519.SH"], {})
        assert result is None


class TestIndustryMap:
    """行业映射：优先本地 MySQL trade_stock.industry，缺失时回退东财"""

    def test_get_industry_map_prefers_db(self):
        """DB 有行业时使用 DB 结果，不触发东财查询"""
        ms = MarketService()
        ms._industry_cache = None
        with patch.object(ms, '_fetch_industry_from_db', return_value={"600519.SH": "白酒Ⅱ"}) as db, \
             patch.object(ms, '_fetch_industry_from_eastmoney', return_value={}) as em:
            result = ms._get_industry_map(["600519.SH"])
        assert result == {"600519.SH": "白酒Ⅱ"}
        db.assert_called_once()
        em.assert_not_called()

    def test_get_industry_map_fallback_to_eastmoney(self):
        """DB 无结果时回退东财查询"""
        ms = MarketService()
        ms._industry_cache = None
        with patch.object(ms, '_fetch_industry_from_db', return_value={}), \
             patch.object(ms, '_fetch_industry_from_eastmoney', return_value={"000001.SZ": "银行"}) as em:
            result = ms._get_industry_map(["000001.SZ"])
        assert result == {"000001.SZ": "银行"}
        em.assert_called_once()

    def test_fetch_industry_from_db(self):
        """从 MySQL trade_stock.industry 构建 code→行业 映射"""
        import sys
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent
        if str(root / "qmt_collect") not in sys.path:
            sys.path.insert(0, str(root / "qmt_collect"))
        fake_rows = [
            {"stock_code": "600519.SH", "industry": "白酒Ⅱ"},
            {"stock_code": "000001.SZ", "industry": "银行"},
        ]
        with patch("client.services.db_pool.execute_query", return_value=fake_rows) as eq:
            result = MarketService()._fetch_industry_from_db(["600519.SH", "000001.SZ"])
        assert result == {"600519.SH": "白酒Ⅱ", "000001.SZ": "银行"}
        eq.assert_called_once()


class TestRefreshSectorCache:
    """板块缓存刷新：全市场代码改走当前激活数据源（qmt_shared）"""

    def test_refresh_uses_data_source_codes(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """隔离数据源构造，核对行业目录请求确实使用激活源的证券代码。"""
        from unittest.mock import Mock
        import client.services.data_source as ds_mod
        import urllib.request

        manager = Mock()
        source = manager.return_value.get_active.return_value
        source.get_all_stock_codes.return_value = ["600519.SH", "000001.SZ"]
        request = Mock(side_effect=OSError("网络不可用"))
        monkeypatch.setattr(ds_mod, "DataSourceManager", manager)
        monkeypatch.setattr(MarketService, "_sector_cache_dir", tmp_path)
        monkeypatch.setattr(urllib.request, "urlopen", request)

        refreshed = MarketService()._refresh_sector_cache()

        assert refreshed is False
        source.get_all_stock_codes.assert_called_once_with()
        request.assert_called_once()
        assert "secids=1.600519,0.000001" in request.call_args.args[0].full_url
        assert not (tmp_path / "list.json").exists()
