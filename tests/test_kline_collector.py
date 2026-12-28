"""全市场日K增量采集器测试（kline_collector）

覆盖纯逻辑（filter_new_rows / calc_turnover / _chunks）与
KlineCollector.collect_all 采集流程（mock 数据源与写库）。
"""
from datetime import date
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

pytestmark = pytest.mark.unit
import threading

from client.services.kline_collector import (
    KlineCollector,
    _chunks,
    calc_turnover,
    filter_new_rows,
)


@pytest.fixture(autouse=True)
def isolate_collector(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """所有采集用例使用独立断点，且不查真实日K表。"""
    monkeypatch.setattr("client.services.kline_collector._CHECKPOINT_PATH", tmp_path / "checkpoint.json")
    monkeypatch.setattr(KlineCollector, "_committed_codes", lambda self, target: set())
    monkeypatch.setattr("client.services.task_registry._target_trade_date", lambda: date(2026, 8, 4))


def _kline(dates, closes):
    """构造最小 K 线 dict（单字段足够触发逻辑）"""
    return {
        "dates": dates,
        "open": [10.0] * len(dates),
        "high": [11.0] * len(dates),
        "low": [9.0] * len(dates),
        "close": closes,
        "volume": [100] * len(dates),
        "amount": [10000.0] * len(dates),
    }


# ── filter_new_rows 纯函数 ─────────────────────────

class TestFilterNewRows:
    def test_filters_out_rows_up_to_max_date(self):
        """只保留 > max_date 的新增交易日，且按原顺序"""
        kline = _kline(["20260730", "20260731", "20260803", "20260804"], [1, 2, 3, 4])
        rows = filter_new_rows(kline, date(2026, 7, 31))
        assert len(rows) == 2
        assert rows[0][0] == date(2026, 8, 3)
        assert rows[1][0] == date(2026, 8, 4)

    def test_max_date_none_returns_all(self):
        """无历史（新股）时全部日期视为新增"""
        kline = _kline(["20260803", "20260804"], [3, 4])
        rows = filter_new_rows(kline, None)
        assert len(rows) == 2
        assert rows[0][0] == date(2026, 8, 3)
        assert rows[1][0] == date(2026, 8, 4)

    def test_empty_kline_returns_empty(self):
        """空 K 线（无 dates / 无 close）返回空列表"""
        assert filter_new_rows({"dates": [], "close": []}, None) == []
        assert filter_new_rows({}, None) == []

    def test_all_already_collected_returns_empty(self):
        """全部日期都 ≤ max_date（无新增）返回空"""
        kline = _kline(["20260730", "20260731"], [1, 2])
        assert filter_new_rows(kline, date(2026, 7, 31)) == []

    def test_field_rounding_and_int(self):
        """价格 round 2 位、成交量转 int、成交额 round 2 位"""
        kline = {
            "dates": ["20260803"],
            "open": [10.123], "high": [11.456], "low": [9.789],
            "close": [10.999], "volume": [123.6], "amount": [12345.678],
        }
        rows = filter_new_rows(kline, None)
        assert rows[0][1:] == (10.12, 11.46, 9.79, 11.0, 123, 12345.68)


# ── calc_turnover 纯函数 ───────────────────────────

class TestCalcTurnover:
    def test_normal(self):
        """换手率 = 成交量(手)×100 / 流通股本(股) × 100"""
        # 1000手=100000股，流通10万股 → 换手率100%
        assert calc_turnover(1000, 100_000) == 100.0
        # 500手=50000股，流通100万股 → 5%
        assert calc_turnover(500, 1_000_000) == 5.0
        assert calc_turnover(123, 456789) == pytest.approx(2.6927, rel=1e-3)

    def test_invalid_inputs_return_none(self):
        """成交量或流通股本无效时返回 None"""
        assert calc_turnover(0, 100_000) is None
        assert calc_turnover(100, 0) is None
        assert calc_turnover(100, -1) is None
        assert calc_turnover(100, None) is None


# ── _chunks 分块 ───────────────────────────────────

class TestChunks:
    def test_chunks_by_size(self):
        assert _chunks([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]

    def test_chunks_empty(self):
        assert _chunks([], 50) == []


# ── KlineCollector.collect_all 采集流程 ─────────────

class TestCollectAll:
    def _make_src(self, codes, kline_map, float_vols):
        """构造 mock 数据源"""
        src = MagicMock()
        src.get_kline_stock_codes.return_value = codes
        src.get_batch_kline_strict.return_value = kline_map
        src.get_float_volumes.return_value = float_vols
        return src

    def test_incremental_and_full(self):
        """增量（有历史）+ 全量（新股）混合采集，写库行数正确"""
        src = self._make_src(
            codes=["600519.SH", "688001.SH"],
            kline_map={
                # 600519 已有历史到 7-31，增量补 8-03/8-04 两根
                "600519.SH": _kline(["20260731", "20260803", "20260804"], [1, 2, 3]),
                # 688001 无历史，全量拉 3 根
                "688001.SH": _kline(["20260801", "20260803", "20260804"], [5, 6, 7]),
            },
            float_vols={"600519.SH": 100_000, "688001.SH": 200_000},
        )
        latest = {"600519.SH": date(2026, 7, 31), "688001.SH": None}

        collector = KlineCollector(src=src)
        with patch.object(collector, "_get_latest_dates", return_value=latest), \
                patch.object(collector, "_save_rows", wraps=collector._save_rows) as save, \
                patch("client.services.db_pool.get_connection") as get_conn:
            result = collector.collect_all()

        # 600519 补 2 根，688001 全量 3 根 → 共 5 条（增量/全量两批各写库一次）
        assert result["collected"] == 5
        assert result["failed"] == 0
        assert result["skipped"] == 0
        # 换手率按流通股本计算
        assert save.call_count == 2
        total_saved = sum(len(call.args[0]) for call in save.call_args_list)
        assert total_saved == 5
        assert save.call_args_list[0].args[1] == {"600519.SH": 100_000, "688001.SH": 200_000}

    def test_skipped_when_target_already_committed(self):
        """库内目标日已有合格记录，不再请求行情。"""
        src = self._make_src(
            codes=["600519.SH"],
            kline_map={"600519.SH": _kline(["20260731"], [1])},
            float_vols={},
        )
        collector = KlineCollector(src=src)
        with patch.object(collector, "_committed_codes", return_value={"600519.SH"}), \
                patch.object(collector, "_save_rows", return_value=0) as save:
            result = collector.collect_all(target_date=date(2026, 7, 31))

        src.get_batch_kline_strict.assert_not_called()
        assert result["skipped"] == 1
        assert result["collected"] == 0
        save.assert_not_called()

    def test_failed_when_no_kline(self):
        """拉不到 K 线的股票计入失败"""
        src = self._make_src(codes=["600519.SH"], kline_map={}, float_vols={})
        collector = KlineCollector(src=src)
        with patch.object(collector, "_get_latest_dates",
                          return_value={"600519.SH": date(2026, 7, 31)}), \
                patch.object(collector, "_save_rows", return_value=0):
            result = collector.collect_all()

        assert result["failed"] == 1
        assert result["collected"] == 0

    def test_no_codes_returns_zero(self):
        """无股票列表时不执行，返回全 0"""
        collector = KlineCollector(src=self._make_src([], {}, {}))
        result = collector.collect_all()
        assert result["collected"] == 0
        assert result["incomplete"] is True

    def test_concurrent_write_does_not_start_second_collector(self) -> None:
        from client.services.kline_collector import _WRITE_RUN_LOCK

        source = self._make_src(["600519.SH"], {}, {})
        with _WRITE_RUN_LOCK:
            result = KlineCollector(src=source).collect_all()
        assert result["incomplete"] is True
        assert result["reason"] == "已有日K采集在运行"
        source.get_kline_stock_codes.assert_not_called()

    def test_three_trade_days_then_once_daily_until_recovered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from client.services.kline_availability import Availability

        friday, monday, tuesday, wednesday, thursday = (
            date(2026, 11, d) for d in (6, 9, 10, 11, 12))
        days = {monday: friday, tuesday: monday, wednesday: tuesday, thursday: wednesday}
        monkeypatch.setattr("client.services.trading_calendar.previous_trading_day", days.get)
        code, stored = "600519.SH", "000001.SZ"
        source = self._make_src([code, stored], {}, {})
        collector = KlineCollector(src=source)
        states: dict[str, Availability] = {}

        def save(updates: dict[str, Availability], recovered: set[str], target: date) -> None:
            states.update(updates)
            for recovered_code in recovered:
                states.pop(recovered_code)

        monkeypatch.setattr("client.services.kline_collector.save_availability", save)
        monkeypatch.setattr(collector, "_committed_codes", lambda target: {stored})
        monkeypatch.setattr(collector, "_get_latest_dates", lambda codes: dict.fromkeys(codes, friday))
        monkeypatch.setattr(collector, "_save_rows", lambda rows, shares: len(rows))

        def run(target: date) -> dict:
            return collector.collect_all(target_date=target, availability=states, resume=True)

        run(friday)
        run(friday)
        assert states[code].miss_streak == 1
        run(monday)
        third = run(tuesday)
        assert states[code].marked and third["unavailable_stocks"] == 1
        assert third["pending_stocks"] == 1 and third["failed"] == 0
        calls = source.get_batch_kline_strict.call_count
        assert run(tuesday)["availability_probed"] == 0
        assert source.get_batch_kline_strict.call_count == calls

        source.get_batch_kline_strict.side_effect = TimeoutError
        assert run(wednesday)["availability_probed"] == 1
        assert run(wednesday)["availability_probed"] == 0
        assert states[code].last_miss_date == tuesday

        source.get_batch_kline_strict.side_effect = None
        source.get_batch_kline_strict.return_value = {code: _kline(["20261112"], [10])}
        recovered = run(thursday)
        assert recovered["collected"] == 1 and recovered["availability_recovered"] == 1
        assert recovered["pending_stocks"] == 0 and code not in states

    def test_channel_outage_does_not_start_miss_streak(self, monkeypatch: pytest.MonkeyPatch) -> None:
        code = "600519.SH"
        source = self._make_src([code], {}, {})
        source.get_batch_kline_strict.side_effect = ConnectionError
        collector = KlineCollector(src=source)
        monkeypatch.setattr(collector, "_get_latest_dates", lambda codes: {})
        with patch("client.services.kline_collector.save_availability") as save:
            result = collector.collect_all(availability={})
        assert result["failure_counts"] == {"upstream_error": 1}
        assert save.call_args.args[:2] == ({}, set())

    def test_cancel_event_interrupts_batches(self):
        """cancel_event 置位后批次不执行，返回 cancelled:true"""
        src = self._make_src(
            codes=["600519.SH", "688001.SH"],
            kline_map={"600519.SH": _kline(["20260803"], [2])},
            float_vols={},
        )
        latest = {"600519.SH": date(2026, 7, 31), "688001.SH": None}
        cancel = threading.Event()
        cancel.set()
        collector = KlineCollector(src=src)
        with patch.object(collector, "_get_latest_dates", return_value=latest), \
                patch.object(collector, "_collect_batch",
                             return_value=(0, 0, 0, {}, [])) as cb:
            result = collector.collect_all(cancel_event=cancel)
        assert result["cancelled"] is True
        assert result["collected"] == 0
        cb.assert_not_called()

    def test_resume_skips_completed_batches_and_clears_checkpoint(self, tmp_path):
        """中断后续采：已完成股票写入断点，下一次只处理剩余股票。"""
        codes = [f"6000{i:02d}.SH" for i in range(60)]
        src = MagicMock()
        src.get_kline_stock_codes.return_value = codes
        src.get_float_volumes.return_value = {}

        def _batch(batch_codes, *args, **kwargs):
            return {c: _kline(["20260803"], [10.0]) for c in batch_codes}

        src.get_batch_kline_strict.side_effect = _batch
        latest = {c: date(2026, 7, 31) for c in codes}
        checkpoint = tmp_path / "kline_checkpoint.json"
        collector = KlineCollector(src=src, checkpoint_path=checkpoint)
        cancel = threading.Event()

        def progress(msg):
            if "日K增量批次 1/" in msg and "完成" in msg:
                cancel.set()

        with patch.object(collector, "_get_latest_dates", return_value=latest), \
                patch.object(collector, "_save_rows", side_effect=lambda rows, _: len(rows)):
            first = collector.collect_all(resume=True, cancel_event=cancel,
                                          progress_cb=progress, target_date=date(2026, 8, 3))

        assert first["cancelled"] is True
        assert first["checkpoint_pending"] is True
        assert checkpoint.exists()

        src.get_batch_kline_strict.reset_mock()
        with patch.object(collector, "_get_latest_dates", return_value=latest), \
                patch.object(collector, "_committed_codes", return_value=set(codes[:50])), \
                patch.object(collector, "_save_rows", side_effect=lambda rows, _: len(rows)):
            second = collector.collect_all(resume=True, target_date=date(2026, 8, 3))

        assert second["resumed_skipped"] == 50
        assert len(src.get_batch_kline_strict.call_args.args[0]) == 10
        assert checkpoint.exists() is False

    def test_progress_cb_receives_batch_updates(self):
        """progress_cb 收到每批完成的上报"""
        src = self._make_src(
            codes=["600519.SH"],
            kline_map={"600519.SH": _kline(["20260803"], [2])},
            float_vols={"600519.SH": 100_000},
        )
        latest = {"600519.SH": date(2026, 7, 31)}
        progress: list[str] = []
        collector = KlineCollector(src=src)
        with patch.object(collector, "_get_latest_dates", return_value=latest), \
                patch.object(collector, "_save_rows", return_value=1):
            collector.collect_all(progress_cb=progress.append)
        assert any("日K" in m for m in progress)
        assert any("完成" in m for m in progress)

    def test_backfill_start_recovers_missing_dates(self):
        """backfill_start 设置后，早于库中最新日期的缺失日期也被回补"""
        src = self._make_src(
            codes=["600519.SH"],
            # 拉取含 7/31（被删）与 8/10（被删），库中最新为 8/07
            kline_map={"600519.SH": _kline(
                ["20260731", "20260803", "20260807", "20260810"], [1, 2, 3, 4])},
            float_vols={"600519.SH": 100_000},
        )
        latest = {"600519.SH": date(2026, 8, 7)}
        collector = KlineCollector(src=src)
        with patch.object(collector, "_get_latest_dates", return_value=latest), \
                patch.object(collector, "_save_rows",
                             wraps=collector._save_rows) as save, \
                patch("client.services.db_pool.get_connection"):
            result = collector.collect_all(backfill_start=date(2026, 7, 31), target_date=date(2026, 8, 10))
        saved_dates = sorted(r[1] for r in save.call_args_list[0].args[0])
        # 7/31 与 8/10 都被回补（8/03、8/07 已有也幂等覆盖）
        assert date(2026, 7, 31) in saved_dates
        assert date(2026, 8, 10) in saved_dates
        assert result["collected"] == 4


# ── 占位数据护栏（2026-09-24 实测：QMT 无缓存历史返回量额全 0 的假行） ──

def _placeholder_kline(dates, close=9.13):
    """构造占位形态 K 线：四价相等、量额全 0"""
    n = len(dates)
    return {"dates": dates, "open": [close] * n, "high": [close] * n,
            "low": [close] * n, "close": [close] * n,
            "volume": [0] * n, "amount": [0] * n}


class TestPlaceholderGuard:
    def _collector(self, kline_map):
        src = MagicMock()
        src.get_kline_stock_codes.return_value = sorted(kline_map)
        src.get_batch_kline_strict.return_value = kline_map
        src.get_float_volumes.return_value = {c: 100_000 for c in kline_map}
        return KlineCollector(src=src)

    def test_timeout_never_uses_page_history(self) -> None:
        code = "600519.SH"
        collector = self._collector({code: _kline(["20260803"], [2])})
        collector._src.get_batch_kline_strict.side_effect = TimeoutError
        collector._src.get_batch_kline.return_value = {code: _kline(["20260803"], [2])}
        with patch.object(collector, "_get_latest_dates", return_value={code: date(2026, 8, 3)}), \
                patch.object(collector, "_save_rows") as save:
            result = collector.collect_all(resume=True)
        assert result["failure_counts"] == {"timeout": 1}
        assert result["pending_stocks"] == 1
        assert not collector._checkpoint_path.exists()
        collector._src.get_batch_kline.assert_not_called()
        save.assert_not_called()

    @pytest.mark.parametrize("scope", ["increment", "increment:2026-08-03", "increment:2026-08-04"])
    def test_unverified_checkpoint_does_not_skip(self, scope: str) -> None:
        code = "600519.SH"
        collector = self._collector({code: _kline(["20260803", "20260805"], [2, 3])})
        from client.services.kline_collector import _write_checkpoint
        _write_checkpoint(collector._checkpoint_path, scope, {code})
        with patch.object(collector, "_get_latest_dates", return_value={code: date(2026, 8, 5)}), \
                patch.object(collector, "_save_rows") as save:
            result = collector.collect_all(resume=True)
        assert result["failure_counts"] == {"target_missing": 1}
        assert result["resumed_skipped"] == 0
        save.assert_not_called()

    def test_partial_response_and_dry_run(self) -> None:
        present, missing = "600519.SH", "000001.SZ"
        collector = self._collector({present: _kline(["20260804"], [2])})
        with patch.object(collector, "_get_latest_dates", return_value={}), \
                patch.object(collector, "_save_rows") as save:
            result = collector.collect_all(codes=[present, missing], resume=True, dry_run=True)
        assert result["collected"] == 1
        assert result["failure_counts"] == {"missing_code": 1}
        assert not collector._checkpoint_path.exists()
        collector._src.get_float_volumes.assert_not_called()
        save.assert_not_called()

    def test_failed_commit_does_not_record_completion(self) -> None:
        code = "600519.SH"
        collector = self._collector({code: _kline(["20260804"], [2])})
        with patch.object(collector, "_get_latest_dates", return_value={}), \
                patch.object(collector, "_save_rows", side_effect=RuntimeError("写库失败")):
            with pytest.raises(RuntimeError, match="写库失败"):
                collector.collect_all(resume=True)
        assert not collector._checkpoint_path.exists()

    def test_backfill_checkpoint_requires_exact_date_set(self) -> None:
        code = "600519.SH"
        start, target = date(2026, 8, 3), date(2026, 8, 4)
        collector = self._collector({code: _kline(["20260803", "20260804"], [2, 3])})
        from client.services.kline_collector import _dates_fingerprint, _write_checkpoint

        _write_checkpoint(collector._checkpoint_path, "backfill:2026-08-03:2026-08-04",
                          {code: _dates_fingerprint({start.isoformat(), target.isoformat()})})
        with patch.object(collector, "_committed_codes", return_value={code}), \
                patch("client.services.db_pool.execute_query",
                      return_value=[{"stock_code": code, "trade_date": target}]), \
                patch.object(collector, "_get_latest_dates", return_value={code: target}), \
                patch.object(collector, "_save_rows", return_value=2) as save:
            result = collector.collect_all(backfill_start=start, target_date=target, resume=True)

        assert result["resumed_skipped"] == 0
        assert {row[1] for row in save.call_args.args[0]} == {start, target}

    def test_placeholder_heavy_day_refused_not_written(self):
        """整日占位（源端未就绪）→ 一行都不写库，并在结果里报告被拒"""
        codes = [f"60000{i}.SH" for i in range(20)]
        # 每只都只有一根 09-23 的占位行 → 当日占位率 100% > 20%
        kline_map = {c: _placeholder_kline(["20260923"]) for c in codes}
        collector = self._collector(kline_map)
        latest = {c: date(2026, 9, 22) for c in codes}
        with patch.object(collector, "_get_latest_dates", return_value=latest), \
                patch.object(collector, "_save_rows", return_value=0) as save:
            result = collector.collect_all(target_date=date(2026, 9, 23))

        save.assert_not_called()
        assert result["collected"] == 0
        assert result["refused_rows"] == 20
        assert result["placeholder_days"] == ["2026-09-23"]

    def test_small_historical_batch_does_not_write_filled_price(self) -> None:
        code = "600519.SH"
        first = _placeholder_kline(["20260803"])
        last = _kline(["20260804"], [10.0])
        collector = self._collector({code: {k: first[k] + last[k] for k in first}})
        with patch.object(collector, "_get_latest_dates", return_value={}), \
                patch.object(collector, "_save_rows", return_value=1) as save:
            result = collector.collect_all(target_date=date(2026, 8, 4))

        assert [row[1] for row in save.call_args.args[0]] == [date(2026, 8, 4)]
        assert result["refused_rows"] == 1
        assert result["failed"] == 0

    def test_target_day_placeholders_remain_pending(self):
        """少量目标日占位也不能计为已完成"""
        codes = [f"60000{i}.SH" for i in range(100)]
        kline_map = {}
        for i, c in enumerate(codes):
            if i < 2:
                kline_map[c] = _placeholder_kline(["20260923"])
            else:
                kline_map[c] = _kline(["20260923"], [10.0 + i])
        collector = self._collector(kline_map)
        latest = {c: date(2026, 9, 22) for c in codes}
        with patch.object(collector, "_get_latest_dates", return_value=latest), \
                patch.object(collector, "_save_rows", wraps=collector._save_rows), \
                patch("client.services.db_pool.get_connection"):
            result = collector.collect_all(target_date=date(2026, 9, 23))

        assert result["refused_rows"] == 2
        assert result["failure_counts"] == {"target_rejected": 2}
        assert result["collected"] == 98


# ── _save_rows 死锁重试（2026-09-29）────────────────────
# 全市场一次性大事务持锁过久，会与同期财务/新闻/复盘的写入相互等待而**死锁**
# （实测 19/67 次采集失败全是 MySQL 1213）；死锁是明确定义为可重试的瞬时错误，
# 改为分批提交 + 指数退避重试。

class TestSaveRowsDeadlockRetry:
    def _collector(self):
        """跳过 __init__（不连 QMT），直接测写库逻辑"""
        return KlineCollector.__new__(KlineCollector)

    def _conn_factory(self, state, exc_code):
        import pymysql

        class _Cur:
            def executemany(self, sql, rows):
                state["n"] += 1
                if exc_code is not None:
                    raise pymysql.err.OperationalError(exc_code, "boom")
            def close(self): pass

        class _Conn:
            def cursor(self): return _Cur()
            def commit(self): pass
            def close(self): pass

        return _Conn()

    def test_死锁重试后成功(self, monkeypatch):
        import client.services.db_pool as dbp
        state = {"n": 0}
        # 首次 1213 死锁，其后成功
        import pymysql

        class _Cur:
            def executemany(self, sql, rows):
                state["n"] += 1
                if state["n"] == 1:
                    raise pymysql.err.OperationalError(1213, "Deadlock found")
            def close(self): pass

        class _Conn:
            def cursor(self): return _Cur()
            def commit(self): pass
            def close(self): pass

        monkeypatch.setattr(dbp, "get_connection", lambda: _Conn())
        monkeypatch.setattr("client.services.kline_collector.time.sleep", lambda s: None)

        written = self._collector()._save_rows(
            [("600519.SH", "20260928", 1.0, 2.0, 0.5, 1.5, 100, 1000.0)], {})
        assert written == 1
        assert state["n"] == 2          # 首次死锁 → 重试成功

    def test_非瞬时错误不重试(self, monkeypatch):
        import pymysql
        import client.services.db_pool as dbp
        state = {"n": 0}
        monkeypatch.setattr(dbp, "get_connection",
                            lambda: self._conn_factory(state, 1146))  # 表不存在
        monkeypatch.setattr("client.services.kline_collector.time.sleep", lambda s: None)

        with pytest.raises(pymysql.err.OperationalError):
            self._collector()._save_rows(
                [("600519.SH", "20260928", 1.0, 2.0, 0.5, 1.5, 100, 1000.0)], {})
        assert state["n"] == 1          # 非死锁不重试，直接上抛
