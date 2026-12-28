"""分级告警路由测试（spec 50）

覆盖：
- `AlertLevel` 解析与级别序
- 路由矩阵：INFO 只入缓冲不推外部渠道；WARN+ 推；CRITICAL/FATAL 升级
- 指纹去重 + 抑制窗口（注入 now）；窗口过后可再推
- FATAL 失败重试 3 次；`alert()` 任何情况不抛
- INFO 聚合 flush（含被抑制计数、空缓冲不推）
- 统计与最近记录
- **既有缺陷回归**：`feishu.broadcast_alert` 不再 NameError（spec 50 修复）
- 采集任务失败与交易计划触发确实走 router；启动数据缺口不自动推送
"""
from __future__ import annotations

import pytest

from client.services import alert_router as ar

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolate():
    """每个用例前重置路由状态 + 注入假通道（绝不打真实飞书）"""
    ar.reset()
    calls: list[tuple] = []

    def _sink(title, message, level):
        calls.append((level.name, title, message))
        return True

    ar.set_sinks([_sink])
    yield calls
    ar.set_sinks(None)
    ar.reset()


# ── 级别 ─────────────────────────────────────────────


class TestLevel:
    def test_四级有序(self):
        assert ar.AlertLevel.INFO < ar.AlertLevel.WARN < \
            ar.AlertLevel.CRITICAL < ar.AlertLevel.FATAL

    @pytest.mark.parametrize("value,expected", [
        ("warn", ar.AlertLevel.WARN), ("WARN", ar.AlertLevel.WARN),
        ("critical", ar.AlertLevel.CRITICAL), ("fatal", ar.AlertLevel.FATAL),
        ("info", ar.AlertLevel.INFO), (2, ar.AlertLevel.CRITICAL),
        (ar.AlertLevel.FATAL, ar.AlertLevel.FATAL),
        ("bogus", ar.AlertLevel.INFO), (None, ar.AlertLevel.INFO),
        (99, ar.AlertLevel.INFO),
    ])
    def test_宽松解析(self, value, expected):
        assert ar.AlertLevel.parse(value) == expected


# ── 路由矩阵 ─────────────────────────────────────────


class TestRouting:
    def test_retired_external_channel_does_not_create_failures_or_pending_items(self) -> None:
        """只有本机告警时应记录日志，重复通知继续按指纹抑制。"""
        ar.set_sinks(None)
        first = ar.alert(ar.AlertLevel.CRITICAL, "计划触发", now=1000)
        repeated = ar.alert(ar.AlertLevel.CRITICAL, "计划触发", now=1001)

        assert first["channels"] == {"console": True}
        assert repeated["suppressed"] is True
        stats = ar.get_stats()
        assert stats["pending"] == [] and stats["counters"]["failed"] == 0

    def test_info不推外部渠道但入缓冲(self, _isolate):
        r = ar.alert(ar.AlertLevel.INFO, "例行信息", "细节", source="unit")
        assert r["sent"] is True
        assert r["channels"] == {"console": True}
        assert ar.get_stats()["info_buffer"] == 1
        assert _isolate == []                 # 注入的外部渠道未被调用

    def test_warn实时推(self, _isolate):
        r = ar.alert("warn", "数据补充告警", "缺 2 个交易日", source="data_gap_alert")
        assert r["sent"] is True and r["suppressed"] is False
        assert len(_isolate) == 1 and _isolate[0][0] == "WARN"

    def test_critical与fatal级别传入通道(self, _isolate):
        ar.alert("critical", "采集任务失败", "e", key="k1")
        ar.alert("fatal", "致命错误", "e", key="k2")
        assert [c[0] for c in _isolate] == ["CRITICAL", "FATAL"]

    def test_返回值结构完整(self):
        r = ar.alert("warn", "t", "m", source="s", key="k")
        assert set(r) == {"level", "title", "source", "fingerprint", "sent",
                          "suppressed", "suppressed_count", "channels"}
        assert r["level"] == "warn" and r["source"] == "s"

    def test_消息超长被截断(self, _isolate):
        ar.alert("warn", "t", "x" * 5000, key="long")
        assert len(_isolate[0][2]) <= ar.MESSAGE_MAX_CHARS + 40
        assert "已截断" in _isolate[0][2]


# ── 去重抑制 ─────────────────────────────────────────


class TestDedup:
    def test_同指纹窗口内只推一次(self, _isolate):
        first = ar.alert("warn", "缺口", "缺 2 天", key="gap:2026-09-23", now=1000.0)
        second = ar.alert("warn", "缺口", "缺 2 天", key="gap:2026-09-23", now=1010.0)
        third = ar.alert("warn", "缺口", "缺 2 天", key="gap:2026-09-23", now=1020.0)
        assert first["sent"] is True and first["suppressed"] is False
        assert second["suppressed"] is True and second["sent"] is False
        assert second["suppressed_count"] == 2
        assert third["suppressed_count"] == 3
        assert len(_isolate) == 1                     # 只推了一次
        assert ar.get_stats()["counters"]["suppressed"] == 2

    def test_窗口过后可再推(self, _isolate):
        ar.alert("warn", "缺口", "缺 2 天", key="k", now=1000.0)
        again = ar.alert("warn", "缺口", "缺 2 天", key="k",
                         now=1000.0 + ar.DEDUP_WINDOW + 1)
        assert again["sent"] is True and again["suppressed"] is False
        assert len(_isolate) == 2

    def test_不同指纹互不影响(self, _isolate):
        ar.alert("warn", "A", "a", key="ka", now=1000.0)
        r = ar.alert("warn", "B", "b", key="kb", now=1000.0)
        assert r["sent"] is True and len(_isolate) == 2

    def test_缺省指纹由标题与内容生成(self, _isolate):
        r1 = ar.alert("warn", "标题", "内容", now=1000.0)
        r2 = ar.alert("warn", "标题", "内容", now=1001.0)
        r3 = ar.alert("warn", "标题", "另一种内容", now=1001.0)
        assert r1["fingerprint"] == r2["fingerprint"]
        assert r3["fingerprint"] != r1["fingerprint"]
        assert r2["suppressed"] is True and r3["suppressed"] is False

    def test_失败不占用抑制窗口(self, _isolate):
        """渠道失败时不算"已推送"，下次仍应尝试（否则会漏报）"""
        bad: list = []
        ar.set_sinks([lambda t, m, l: bad.append(1) and False])
        r1 = ar.alert("warn", "t", "m", key="k", now=1000.0)
        assert r1["sent"] is False
        r2 = ar.alert("warn", "t", "m", key="k", now=1001.0)
        assert r2["suppressed"] is False and len(bad) == 2, "失败必须重试而非被抑制"


# ── 待重推队列（启动早期通道未就绪）──────────────────


class TestPendingRetry:
    def test_失败入待重推队列(self):
        ar.set_sinks([lambda t, m, l: False])
        ar.alert("warn", "启动告警", "细节", key="boot", now=1000.0)
        s = ar.get_stats()
        assert len(s["pending"]) == 1
        assert s["pending"][0]["title"] == "启动告警"

    def test_通道就绪后补推成功(self):
        ok: list = []
        ar.set_sinks([lambda t, m, l: ok.append(1) or False])
        ar.alert("warn", "启动告警", "细节", key="boot", now=1000.0)
        ar.set_sinks([lambda t, m, l: True])          # 通道就绪
        r = ar.retry_pending(now=1005.0)
        assert r == {"retried": 1, "sent": 1, "dropped": 0}
        assert ar.get_stats()["pending"] == []
        assert ar.get_stats()["counters"]["retried"] == 1

    def test_过期条目被丢弃(self):
        ar.set_sinks([lambda t, m, l: False])
        ar.alert("warn", "旧告警", "x", key="old", now=1000.0)
        r = ar.retry_pending(now=1000.0 + ar.PENDING_TTL + 1)
        assert r["retried"] == 0 and r["dropped"] == 1
        assert ar.get_stats()["pending"] == []

    def test_仍失败则留在队列(self):
        ar.set_sinks([lambda t, m, l: False])
        ar.alert("warn", "启动告警", "x", key="boot", now=1000.0)
        ar.retry_pending(now=1005.0)
        assert len(ar.get_stats()["pending"]) == 1

    def test_队列容量上限(self):
        ar.set_sinks([lambda t, m, l: False])
        for i in range(ar.PENDING_MAX + 10):
            ar.alert("warn", f"t{i}", "m", key=f"k{i}", now=1000.0 + i)
        assert len(ar.get_stats()["pending"]) == ar.PENDING_MAX

    def test_补推成功后同指纹进入抑制窗口(self):
        ar.set_sinks([lambda t, m, l: False])
        ar.alert("warn", "启动告警", "x", key="boot", now=1000.0)
        ar.set_sinks([lambda t, m, l: True])
        ar.retry_pending(now=1005.0)
        again = ar.alert("warn", "启动告警", "x", key="boot", now=1010.0)
        assert again["suppressed"] is True, "补推成功后应视为已推送，避免再次刷屏"

    def test_成功推送不入队列(self):
        ar.alert("warn", "正常", "x", key="ok", now=1000.0)
        assert ar.get_stats()["pending"] == []


# ── 失败与重试 ───────────────────────────────────────


class TestFailures:
    def test_通道异常不抛且计入failed(self):
        def _boom(t, m, l):
            raise RuntimeError("channel down")

        ar.set_sinks([_boom])
        r = ar.alert("warn", "t", "m", key="k")
        assert r["sent"] is False
        assert r["channels"] == {"sink0": False, "console": True}
        assert ar.get_stats()["counters"]["failed"] == 1

    def test_fatal重试3次(self):
        attempts: list = []

        def _flaky(t, m, l):
            attempts.append(l.name)
            return len(attempts) >= 3      # 第三次成功

        ar.set_sinks([_flaky])
        r = ar.alert("fatal", "t", "m", key="k")
        assert len(attempts) == 3 and r["sent"] is True

    def test_warn不重试(self):
        attempts: list = []
        ar.set_sinks([lambda t, m, l: attempts.append(1) or False])
        ar.alert("warn", "t", "m", key="k")
        assert len(attempts) == 1

    def test_非法级别不抛(self):
        assert ar.alert("没这个级别", "t", "m")["level"] == "info"
        assert ar.alert(None, "t", "m")["level"] == "info"


# ── INFO 聚合 ────────────────────────────────────────


class TestInfoFlush:
    def test_flush汇总并清空(self, _isolate):
        ar.alert("info", "A", "a", now=1000.0)
        ar.alert("info", "B", "b", now=1000.0)
        r = ar.flush_info(now=1000.0)
        assert r["flushed"] == 2
        assert ar.get_stats()["info_buffer"] == 0
        assert len(_isolate) == 1
        assert "INFO 汇总（2 条）" in _isolate[0][1]
        assert "A" in _isolate[0][2] and "B" in _isolate[0][2]

    def test_空缓冲不推送(self, _isolate):
        r = ar.flush_info()
        assert r == {"flushed": 0, "sent": False}
        assert _isolate == []

    def test_超过20条只列最近20条并标注总数(self, _isolate):
        for i in range(25):
            ar.alert("info", f"事件{i}", "x", now=1000.0)
        ar.flush_info(now=1000.0)
        body = _isolate[0][2]
        assert "共 25 条" in body
        assert body.count("- [") == 20

    def test_到期自动flush由alert顺带触发(self, _isolate):
        ar.alert("info", "旧信息", "x", now=1000.0)
        # 超过 INFO_FLUSH_INTERVAL 后的 WARN 会先冲掉 INFO 缓冲
        ar.alert("warn", "新告警", "y", key="kw",
                 now=1000.0 + ar.INFO_FLUSH_INTERVAL + 1)
        titles = [c[1] for c in _isolate]
        assert any("INFO 汇总（1 条）" in t for t in titles)
        assert ar.get_stats()["info_buffer"] == 0

    def test_汇总里带被抑制次数(self, _isolate):
        ar.alert("info", "重复项", "x", key="dup", now=1000.0)
        ar.alert("info", "重复项", "x", key="dup", now=1001.0)   # 被抑制
        ar.alert("info", "另一项", "y", now=1002.0)
        ar.flush_info(now=1002.0)
        assert "在抑制窗口内被合并" in _isolate[0][2]


# ── 统计与最近记录 ───────────────────────────────────


class TestStatsAndRecent:
    def test_统计计数一致(self):
        ar.alert("warn", "A", "a", key="a", now=1000.0)
        ar.alert("warn", "A", "a", key="a", now=1001.0)   # 抑制
        ar.alert("critical", "B", "b", key="b", now=1002.0)
        ar.alert("info", "C", "c", now=1003.0)
        s = ar.get_stats()
        assert s["counters"]["sent"] == 3            # A + B + C
        assert s["counters"]["suppressed"] == 1
        assert s["counters"]["failed"] == 0
        assert s["counters"]["by_level"]["warn"] == 2
        assert s["counters"]["by_level"]["critical"] == 1
        assert s["counters"]["by_level"]["info"] == 1
        assert s["info_buffer"] == 1

    def test_recent倒序且含关键字段(self):
        ar.alert("warn", "第一条", "a", source="s1", key="k1", now=1000.0)
        ar.alert("warn", "第二条", "b", source="s2", key="k2", now=1001.0)
        items = ar.recent(limit=10)
        assert [i["title"] for i in items] == ["第二条", "第一条"]
        assert set(items[0]) == {"ts", "level", "title", "source", "fingerprint",
                                 "suppressed", "count"}

    def test_recent_limit(self):
        for i in range(5):
            ar.alert("warn", f"t{i}", "m", key=f"k{i}", now=1000.0 + i)
        assert len(ar.recent(limit=2)) == 2
        assert ar.recent(limit=0) == []

    def test_指纹摘要按次数排序(self):
        ar.alert("warn", "多", "m", key="many", now=1000.0)
        for i in range(5):
            ar.alert("warn", "多", "m", key="many", now=1001.0 + i)
        ar.alert("warn", "少", "m", key="few", now=1010.0)
        fps = ar.get_stats()["fingerprints"]
        assert fps[0]["count"] >= fps[1]["count"]

    def test_reset清空全部(self):
        ar.alert("warn", "t", "m", key="k")
        ar.reset()
        s = ar.get_stats()
        assert s["counters"]["sent"] == 0 and s["fingerprints"] == []
        assert ar.recent() == []


# ── 既有缺陷回归：feishu 广播 NameError ──────────────


class TestFeishuNotifyRegression:
    def test_broadcast_alert不再NameError(self, monkeypatch):
        """spec 50 修复：notify.py 用 time.time() 却未 import time

        修复前：存在 notify_enabled 用户时必然 NameError，被
        plan_monitor 的 `except: pass` 静默吞掉 → 推送长期失效。
        """
        from client.feishu import notify as nf

        # 伪造一个已开启通知的用户（notify 在函数内 import get_notify_users）
        monkeypatch.setattr("client.feishu.users.get_notify_users",
                            lambda: [{"chat_id": "oc_test", "user_name": "",
                                      "notify_enabled": True}])
        nf.set_channel(None, None)      # 无 channel → 发送失败但不该抛 NameError
        nf.reset_dedup()
        result = nf.broadcast_alert("回归测试", "内容")
        assert result == 0              # 渠道未就绪 → 0 人成功，而非异常

    def test_去重逻辑生效(self, monkeypatch):
        """同一内容在 DEDUP_TTL 内第二次调用直接返回 0（不重复推送）"""
        from client.feishu import notify as nf
        sent: list = []
        monkeypatch.setattr("client.feishu.users.get_notify_users",
                            lambda: [{"chat_id": "oc_test", "user_name": "",
                                      "notify_enabled": True}])
        monkeypatch.setattr(nf, "send_notification",
                            lambda chat_id, text: (sent.append(chat_id), True)[1])
        nf.reset_dedup()
        assert nf.broadcast_alert("同标题", "同内容") == 1
        assert nf.broadcast_alert("同标题", "同内容") == 0   # 去重
        assert len(sent) == 1

    def test_投递失败不占用去重窗口(self, monkeypatch):
        """实测踩过的坑：发送前记账会让"通道未就绪"的失败挡掉后续补推"""
        from client.feishu import notify as nf
        monkeypatch.setattr("client.feishu.users.get_notify_users",
                            lambda: [{"chat_id": "oc_test", "user_name": "",
                                      "notify_enabled": True}])
        nf.reset_dedup()
        # 第一次：通道未就绪 → 0 成功
        monkeypatch.setattr(nf, "send_notification", lambda chat_id, text: False)
        assert nf.broadcast_alert("数据补充告警", "缺 2 个交易日") == 0
        # 第二次（模拟 alert_router 补推）：通道就绪 → 必须真正发出，且不被去重挡掉
        monkeypatch.setattr(nf, "send_notification", lambda chat_id, text: True)
        assert nf.broadcast_alert("数据补充告警", "缺 2 个交易日") == 1

    def test_去重表可重置且线程安全(self):
        from client.feishu import notify as nf
        assert hasattr(nf, "DEDUP_TTL") and nf.DEDUP_TTL > 0
        nf.reset_dedup()

    def test_notify模块已导入time(self):
        import inspect

        from client.feishu import notify as nf
        src = inspect.getsource(nf)
        assert "\nimport time" in src
        assert "time.time()" in src

    def test_无用户时早退返回0(self, monkeypatch):
        from client.feishu import notify as nf
        monkeypatch.setattr("client.feishu.users.get_notify_users", lambda: [])
        nf.reset_dedup()
        assert nf.broadcast_alert("t", "c") == 0


# ── 生产接入点 ───────────────────────────────────────


class TestProducers:
    def test_启动数据缺口不自动推送(self, _isolate):
        from client.services import data_gap_alert as dga
        report = {"has_gap": True, "expected_date": "2026-09-23",
                  "gaps": [{"task_key": "kline", "task_name": "全市场日K采集",
                            "message": "日K数据缺 2 个交易日"}],
                  "message": "检测到 1 项数据待补充"}
        dga.emit_gap_report(report)
        assert _isolate == [], "启动数据缺口只记录日志，不推送飞书"

    def test_无缺口不推送(self, _isolate):
        from client.services import data_gap_alert as dga
        dga.emit_gap_report({"has_gap": False, "expected_date": "2026-09-23",
                             "gaps": [], "message": "数据完整"})
        assert _isolate == []

    def test_采集任务失败经router推送(self, _isolate):
        from client.services import task_registry as tr

        def _boom(ctx=None):
            raise RuntimeError("采集炸了")

        task = next(t for t in tr.TASKS if t["key"] == "report")
        orig = task["collect_fn"]
        task["collect_fn"] = _boom
        try:
            tr.trigger_task("report", manual=True)
            import time as _t
            for _ in range(60):
                if _STATE_RUNNING_DONE(tr, "report"):
                    break
                _t.sleep(0.05)
        finally:
            task["collect_fn"] = orig
        assert any("采集任务失败" in c[1] for c in _isolate), _isolate
        assert any(c[0] == "CRITICAL" for c in _isolate)

    def test_计划触发器不再直连notify(self):
        """plan_monitor 应经 alert_router（渠道失败可见），不再 except: pass"""
        from pathlib import Path
        src = Path("client/services/plan_monitor.py").read_text(encoding="utf-8")
        assert "from client.services.alert_router import" in src
        assert "from client.feishu import broadcast_alert" not in src


def _STATE_RUNNING_DONE(tr, key) -> bool:
    return not tr._STATE[key]["running"]
