# 交易执行引擎 SPEC

- **状态**：archived（已废弃，被其他 spec 拆分替代）
- **领域**：execution
- **更新于**：2026-08-22
- **废弃原因**：架构大幅重构，被以下 spec 替代

---

## 废弃说明

本 spec 的功能已被拆分到以下独立 spec 中：

| 本 spec 原内容 | 替代 spec | 说明 |
|---------------|-----------|------|
| 定时调度 | [17-定时任务中心SPEC.md](../../implemented%20(已实现)/17-定时任务中心SPEC.md) | APScheduler 统一调度（task_scheduler.py） |
| 模拟盘撮合 | [03-01-模拟盘执行引擎SPEC.md](03-01-模拟盘执行引擎SPEC.md) | SimBroker 虚拟撮合（sim_broker.py + sim_engine.py） |
| 交易计划 | [22-持仓操作计划SPEC.md](22-持仓操作计划SPEC.md) | AI 操作建议 + MySQL trade_plan |
| 交易计划重构 | [23-交易计划Workflow重构SPEC.md](23-交易计划Workflow重构SPEC.md) | TriggerFlow 信号驱动 + 人工确认门 |
| 持仓管理 | - | 持仓页（HoldingsPage.vue）+ trade_service.py |
| 待执行订单 | - | live_trading/pending_orders.py（实盘/模拟盘共用） |
| 实盘下单 | - | live_trading/miniqmt_trader.py（miniQMT 封装） |

## 现有架构（2026-08-22）

### 实盘执行
```
task_scheduler.py (APScheduler)
  └── 每日 09:30 触发实盘订单提交
        └── pending_orders.py
              └── miniqmt_trader.py (place_order)
```

### 模拟盘执行
```
task_scheduler.py (APScheduler)
  └── 每日 09:30 触发模拟盘 tick（60s 循环）
        └── sim_engine.py
              └── sim_broker.py (virtual_fill)
```

### 交易计划
```
POST /api/local/plans/generate
  └── trade_plan.py
        └── LLM 分析持仓 → 生成操作建议 → MySQL trade_plan 表
```

## 验收标准

- [ ] 每日 09:30 自动提交实盘/模拟盘订单
- [ ] 模拟盘虚拟撮合正确修改 cash/positions
- [ ] 交易计划可通过 API 触发生成
- [ ] 盘后 AI 复盘（待实现）

---

**本 spec 保留作历史参考，不再维护。**
