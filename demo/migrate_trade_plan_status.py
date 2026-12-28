"""
一次性迁移：trade_plan 从「当日快照」→「每股一份持续生效计划」（28-交易计划持续生效整改SPEC）

变更：
1. 备份表 trade_plan_backup_20260823（LIKE + 全量复制）
2. 删除同股多余行：每股保留 (plan_date DESC, id DESC) 第一行（即最新生成的那份）
3. ALTER：删旧唯一键 (plan_date, stock_code) → 加唯一键 (stock_code)
   + 加 status（默认 'active'，存量行自动成为生效计划）+ updated_at

用法（服务停止窗口内执行）：
    .venv\\Scripts\\python.exe demo/migrate_trade_plan_status.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# GBK 控制台安全输出（脚本含中文/特殊字符）
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

BACKUP = "trade_plan_backup_20260823"


def main() -> int:
    from client.services.db_pool import get_connection

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            # 0. 前置检查：跳过已迁移（有 status 列）或备份表冲突
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='trade_plan' "
                "AND COLUMN_NAME='status'")
            if cur.fetchone()[0]:
                print("[skip] trade_plan 已有 status 列，迁移已完成")
                return 0
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (BACKUP,))
            if cur.fetchone()[0]:
                print(f"[warn] 备份表 {BACKUP} 已存在，重建覆盖（主表未迁移可安全重跑）")
                cur.execute(f"DROP TABLE {BACKUP}")

            # 1. 备份
            print("[1/5] 备份表 ...")
            cur.execute(f"CREATE TABLE {BACKUP} LIKE trade_plan")
            cur.execute(f"INSERT INTO {BACKUP} SELECT * FROM trade_plan")

            cur.execute(f"SELECT COUNT(*) FROM {BACKUP}")
            backed = cur.fetchone()[0]
            print(f"      备份 {backed} 行 → {BACKUP}")
            if backed == 0:
                print("[abort] trade_plan 为空表，无需迁移")
                return 3

            # 2. 去重：每股保留 id 最大行（= 最新生成日的那份；旧唯一键保证同股同日最多一行）
            #    派生表包装规避 MySQL 1093（DELETE 目标表不能直读子查询）
            print("[2/5] 清理同股旧行（每股保留最新生成日） ...")
            cur.execute(
                "DELETE FROM trade_plan WHERE id NOT IN ("
                "  SELECT keep_id FROM ("
                "    SELECT MAX(id) AS keep_id FROM trade_plan GROUP BY stock_code"
                "  ) t)"
            )
            deleted = cur.rowcount

            cur.execute("SELECT COUNT(*) FROM trade_plan")
            remaining = cur.fetchone()[0]
            print(f"      删除 {deleted} 行，剩余 {remaining} 行")

            # 3. 改键 + 加字段
            print("[3/5] 改唯一键 (stock_code) + 加 status/updated_at ...")
            cur.execute(
                "ALTER TABLE trade_plan "
                "  DROP INDEX idx_plan_date_code,"
                "  ADD UNIQUE KEY idx_plan_code (stock_code),"
                "  ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'active'"
                "    COMMENT '计划状态: active生效中/executed已执行/cancelled已作废'"
                "    AFTER plan_date,"
                "  ADD COLUMN updated_at DATETIME DEFAULT CURRENT_TIMESTAMP"
                "    ON UPDATE CURRENT_TIMESTAMP COMMENT '最近生成/状态变更时间'"
            )

            # 4. 校验
            print("[4/5] 校验 ...")
            cur.execute(
                "SELECT stock_code, COUNT(*) AS n FROM trade_plan GROUP BY stock_code")
            dup = [r for r in cur.fetchall() if r[1] != 1]
            if dup:
                print(f"[abort] 仍有重复行: {dup}")
                return 4
            cur.execute(
                "SELECT stock_code, plan_date, status FROM trade_plan ORDER BY stock_code")
            rows = cur.fetchall()
            print(f"      每股一行 ✓（{len(rows)} 股）:")
            for r in rows:
                print(f"        {r[0]}  plan_date={r[1]}  status={r[2]}")

            conn.commit()
            print("[5/5] 完成 ✓（备份表可随时回滚）")
            return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())