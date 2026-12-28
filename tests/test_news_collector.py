"""新闻采集守护线程测试（news_collector）

覆盖 client.services.news_collector 核心逻辑：
  - _collect_round：轮次采集（防重入、中断、限流保护）
  - _collection_date：手动补采断点日期
"""
import threading
from datetime import date, datetime

import pytest

pytestmark = pytest.mark.unit

from unittest.mock import patch
from requests.exceptions import ReadTimeout

from client.services import news_collector


class TestCollectRound:
    """轮次采集"""

    def test_reentry_prevention(self):
        """上一轮采集中时再次触发应跳过"""
        news_collector._collecting = True
        try:
            result = news_collector._collect_round()
            assert result["total"] == 0
            assert result["done"] == 0
        finally:
            news_collector._collecting = False

    def test_empty_codes_returns_zero(self):
        """无股票列表时返回全 0"""
        news_collector._collecting = False
        with patch("client.services.news_collector.news_storage") as mock_storage:
            mock_storage.get_all_stock_codes.return_value = []
            result = news_collector._collect_round()
            assert result["total"] == 0
            assert result["done"] == 0

    def test_cancel_event_interrupts(self):
        """cancel_event 置位后中断采集"""
        news_collector._collecting = False
        cancel = threading.Event()
        cancel.set()

        with patch("client.services.news_collector.news_storage") as mock_storage:
            mock_storage.get_all_stock_codes.return_value = ["600519.SH", "002409.SZ"]
            mock_storage.get_stock_names_batch.return_value = {}
            result = news_collector._collect_round(cancel_event=cancel)

        assert result["cancelled"] is True

    def test_progress_cb_receives_updates(self):
        """progress_cb 收到进度上报"""
        news_collector._collecting = False
        with patch("client.services.news_collector.news_storage") as mock_storage, \
             patch("client.services.news_collector.PROGRESS_EVERY", 1):
            mock_storage.get_all_stock_codes.return_value = ["600519.SH"]
            mock_storage.get_stock_names_batch.return_value = {}
            mock_storage.fetch_and_store_stock_news.return_value = 1
            progress_msgs = []
            news_collector._collect_round(progress_cb=progress_msgs.append)

        assert len(progress_msgs) > 0
        assert any("新闻采集" in m for m in progress_msgs)

    def test_rate_limiting_stops_collection(self):
        """连续失败过多时自动暂停（限流保护）"""
        news_collector._collecting = False
        with patch("client.services.news_collector.news_storage") as mock_storage, \
             patch("client.services.news_collector.PROGRESS_EVERY", 10):
            # 返回 100 只股票
            codes = [f"600{i}.SH" for i in range(100)]
            mock_storage.get_all_stock_codes.return_value = codes
            mock_storage.get_stock_names_batch.return_value = {}
            # 全部失败
            mock_storage.fetch_and_store_stock_news.side_effect = RuntimeError("限流")

            result = news_collector._collect_round()

        # 限流保护触发，不会处理全部 100 只
        assert result["failed"] > 0
        assert result["done"] < 100

    def test_resume_skips_completed_and_stops_on_timeouts(self) -> None:
        """只请求未完成股票，连续超时后未尝试的股票仍留待续跑。"""
        codes = ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ"]
        with patch.object(news_collector, "news_storage") as storage, \
             patch.object(news_collector, "_TIMEOUT_RETRY_DELAY", 0):
            storage.get_all_stock_codes.return_value = codes
            storage.load_completed_news_codes.return_value = {codes[0]}
            storage.fetch_and_store_stock_news.side_effect = ReadTimeout()
            result = news_collector._collect_round()

        assert [call.args[0] for call in storage.fetch_and_store_stock_news.call_args_list] == [
            code for code in codes[1:4] for _ in range(2)
        ]
        assert (result["done"], result["attempted"], result["remaining"]) == (1, 3, 4)
        assert result["timeouts"] == 3 and not result["rate_limited"]

    def test_retry_recovers_stock_without_counting_it_failed(self) -> None:
        """单股首次超时、重试成功时，只计一只完成。"""
        with patch.object(news_collector, "news_storage") as storage, \
             patch.object(news_collector, "_TIMEOUT_RETRY_DELAY", 0):
            storage.get_all_stock_codes.return_value = ["600519.SH"]
            storage.load_completed_news_codes.return_value = set()
            storage.fetch_and_store_stock_news.side_effect = [ReadTimeout(), 2]

            result = news_collector._collect_round()

        assert storage.fetch_and_store_stock_news.call_count == 2
        assert (result["attempted"], result["done"], result["saved"], result["failed"]) == (1, 1, 2, 0)

    def test_live_progress_starts_at_checkpoint_and_counts_committed_stocks(self) -> None:
        """从断点开始显示逐股进度，失败标的仍留在待核对数量中。"""
        codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
        progress: list[dict] = []
        with patch.object(news_collector, "news_storage") as storage:
            storage.get_all_stock_codes.return_value = codes
            storage.load_completed_news_codes.return_value = {codes[0]}
            storage.get_stock_names_batch.return_value = {codes[1]: "万科A"}
            storage.fetch_and_store_stock_news.side_effect = [2, RuntimeError("来源异常")]

            result = news_collector._collect_round(progress_update=progress.append)

        assert progress[0]["total"] is None
        assert (progress[1]["done"], progress[1]["total"]) == (1, 3)
        assert progress[1]["metrics"]["断点已核对"] == (1, "只")
        assert [(item["current"], item["done"]) for item in progress if item["current"]] == [
            ("000002.SZ 万科A", 1), ("000003.SZ", 2),
        ]
        assert progress[-1]["done"] == result["done"] == 2
        assert progress[-1]["metrics"]["本轮新增"] == (2, "篇")
        assert progress[-1]["metrics"]["本轮失败"] == (1, "只")

    def test_collect_round_resets_flag(self):
        """一轮采集完成后 _collecting 复位"""
        news_collector._collecting = False
        with patch("client.services.news_collector.news_storage") as mock_storage:
            mock_storage.get_all_stock_codes.return_value = []
            news_collector._collect_round()
        assert news_collector._collecting is False


@pytest.mark.parametrize(("now", "expected"), [
    (datetime(2026, 11, 12, 15, 9), date(2026, 11, 11)),
    (datetime(2026, 11, 12, 15, 10), date(2026, 11, 12)),
    (datetime(2026, 11, 14, 20, 0), date(2026, 11, 13)),
])
def test_manual_backfill_uses_existing_checkpoint_boundary(now: datetime, expected: date) -> None:
    """手动补采继续使用已有断点的日期分界。"""
    assert news_collector._collection_date(now) == expected


def test_news_universe_excludes_funds_and_indices() -> None:
    """新闻批量入口只遍历对应市场的 A 股，不查 ETF 或北证指数。"""
    from client.services.news_storage import get_all_stock_codes

    stocks = ["600519.SH", "300750.SZ", "920002.BJ"]
    with patch("client.services.db_pool.get_all_stock_codes_cached",
               return_value=[*stocks, "510910.SH", "159001.SZ", "899050.BJ", "810011.BJ"]):
        assert get_all_stock_codes() == stocks
