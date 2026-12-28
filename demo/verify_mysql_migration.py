"""SQLite→MySQL 迁移后核心功能验证（不触发外部数据源/QMT）

逐项验证存储层、迁移数据、宏观查询、情绪历史、信号缓存、下单提案，
每步失败会打印异常并置为 FAIL，全部通过显示 OK。

用法: .venv/Scripts/python.exe demo/verify_mysql_migration.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    """执行验证，返回失败步骤数（0=全部通过）"""
    failed = 0

    def check(title: str):
        print(f"[{title}]")

    def step(title: str, fn):
        nonlocal failed
        check(title)
        try:
            fn()
            print("    ✅ OK")
        except Exception as e:
            failed += 1
            print(f"    ❌ FAIL: {e}")

    # ① 存储层：业务表齐备
    def s1():
        from client.services.local_db import get_db
        db = get_db("live")
        rows = db.execute("SHOW TABLES")
        tables = sorted(list(r.values())[0] for r in rows)
        need = ["pending_orders", "plan_reviews", "archivist_actions",
                "market_sentiment_history", "macro_indicators",
                "strategy_signals_cache", "order_proposals"]
        for t in need:
            assert t in tables, f"缺失表 {t}"
    step("① 存储层：连接 QTrader 库，7 张业务表齐备", s1)

    # ② 迁移数据完整性
    def s2():
        from client.services.local_db import get_db
        db = get_db("live")
        for t in ["market_sentiment_history", "macro_indicators", "strategy_signals_cache"]:
            r = db.execute(f"SELECT COUNT(*) AS c FROM `{t}`")
            n = r[0]["c"]
            assert n > 0, f"{t} 无迁移数据"
        r = db.execute(
            "SELECT period FROM macro_indicators WHERE indicator=%s ORDER BY period DESC LIMIT 1",
            ("cpi",))
        assert r, "cpi 无数据"
    step("② 迁移数据完整性（情绪/宏观/信号缓存均有存量）", s2)

    # ③ 宏观查询工具
    def s3():
        from client.tools.market_tools import get_macro_indicators
        res = get_macro_indicators(indicator="cpi", limit=2)
        assert res["total"] >= 1 and res["data"][0]["period"], "宏观查询无结果"
    step("③ 宏观查询 get_macro_indicators", s3)

    # ④ 市场情绪历史
    def s4():
        from client.services.market_service import MarketService
        hist = MarketService().get_sentiment_history(days=7)
        assert len(hist) >= 1, "情绪历史为空"
    step("④ 市场情绪历史 get_sentiment_history", s4)

    # ⑤ 策略信号缓存读写（写入后清理）
    def s5():
        from client.services.local_db import get_db
        from client.services.strategy_scanner import _load_signal_cache, _save_signal_cache
        db = get_db("live")
        _save_signal_cache([("verify-test", "__VERIFY__.SH", "buy", "验证", 1.0, 10.0, "2026-08-05")])
        try:
            cached = _load_signal_cache("verify-test", "2026-08-05")
            assert cached.get("__VERIFY__.SH", {}).get("signal") == "buy", "缓存读回失败"
        finally:
            db.execute_update("DELETE FROM strategy_signals_cache WHERE stock_code=%s", ("__VERIFY__.SH",))
    step("⑤ 策略信号缓存读写", s5)

    # ⑥ AI 下单提案 CRUD（写入后清理）
    def s6():
        from client.services.local_db import get_db
        from client.services.order_proposal import cancel_proposal, create_proposal, get_proposal, list_proposals
        db = get_db("live")
        pid = create_proposal("__VERIFY__.SH", "buy", 100, price=10.0, stock_name="验证", reason="迁移验证")
        try:
            p = get_proposal(pid)
            assert p and p["status"] == "pending", "提案创建/查询失败"
            assert len(list_proposals("pending")) >= 1, "提案列表为空"
            assert cancel_proposal(pid), "撤销失败"
            assert get_proposal(pid)["status"] == "canceled", "撤销状态未生效"
        finally:
            db.execute_update("DELETE FROM order_proposals WHERE stock_code=%s", ("__VERIFY__.SH",))
    step("⑥ AI 下单提案 CRUD", s6)

    print()
    if failed:
        print(f"验证完成：{failed} 步失败，请检查上方 FAIL 项")
    else:
        print("✅ 全部功能验证通过——迁移后核心链路运行正常")
    return failed


if __name__ == "__main__":
    sys.exit(1 if main() else 0)
