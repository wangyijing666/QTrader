# 底部操作状态栏 SPEC

- **状态**：implemented
- **领域**：frontend / ux
- **更新于**：2026-08-28
- **负责人**：Claude Code

---

## 1. 背景 / 问题

当前系统中存在大量后台操作（AI 工具调用、定时采集任务、前端数据刷新），但用户无法直观感知这些操作的执行状态。操作对用户来说是一个"黑盒子"——不知道是否在执行、执行到哪一步、是否成功。

具体痛点：

| 场景 | 用户看到的 | 用户想知道的 |
|------|-----------|-------------|
| AI 对话调用工具 | 工具图标在转圈，没有文字说明 | 正在执行哪个工具、预计多久 |
| 定时任务采集日K | 无任何提示 | 采集是否在运行、进度如何 |
| 行情页刷新涨跌停 | 页面无变化 | 是否在请求数据、是否成功 |
| 生成交易计划 | 长时间无响应 | LLM 是否在分析、是否卡住 |

---

## 2. 目标

1. **全局可见**：固定在页面最底部，类似 Windows 任务栏，优先级高于所有页面内容
2. **实时状态**：显示当前正在执行的操作，带状态指示器（执行中/完成/失败）
3. **历史记录**：保留最近操作记录，可展开查看历史
4. **全场景覆盖**：AI 工具、定时任务、前端页面操作全部接入

---

## 3. 设计

### 3.1 视觉设计

```
┌─────────────────────────────────────────────────────────────┐
│ ▪ 执行中  正在生成 600519 的交易计划... (1)           ▾   │  ← 主栏（始终可见）
├─────────────────────────────────────────────────────────────┤
│ 操作历史                                      [清除已完成]  │  ← 展开区（点击 ▾ 展开）
│ ● AI  实时行情查询 600519.SH  12:30:15                     │
│ ● 定时 日K采集第一页完成  12:29:48                          │
│ ● 操作 刷新涨跌停数据  12:28:30                             │
│ ● AI  生成交易计划 — 工具执行超时  12:25:00                 │  ← 失败项红色
└─────────────────────────────────────────────────────────────┘
```

### 3.2 状态指示器

| 状态 | 图标 | 颜色 | 动画 |
|------|------|------|------|
| 执行中 | ●（脉冲） | 橙色 #f39c12 | 呼吸动画 1.2s |
| 完成 | ● | 绿色 #27ae60 | 无 |
| 失败 | ● | 红色 #e74c3c | 无 |
| 空闲 | ● | 灰色 #555 | 无 |

### 3.3 主栏显示逻辑

```
if (有正在执行的操作) {
    显示: ● 执行中  操作1 | 操作2 | 操作3  (数量)
} else if (有最近操作) {
    显示: ● 完成/失败  最近一条操作消息  时间
} else {
    显示: ● 空闲  暂无操作
}
```

### 3.4 操作来源标签

| 来源 | 标签 | 说明 |
|------|------|------|
| `ai` | AI | AI 对话中工具调用 |
| `task` | 定时 | 后台定时采集任务 |
| `ui` | 操作 | 前端用户操作（刷新、切换等） |

### 3.5 操作生命周期

AI 工具状态按服务端调用 ID 对应的实际开始、重试和终态事件更新。可重试性、次数及派发由服务端工具预算决定。失败终态保留在历史，后续工具进度只更新实际开始的操作。

```
start("正在获取实时行情", "ai")
  → 状态栏显示: ● 执行中  正在获取实时行情
  → 2秒后
complete(id)
  → 状态栏显示: ● 完成  正在获取实时行情  12:30:02
  → 操作保留在历史中

start("生成交易计划", "ai")
  → 状态栏显示: ● 执行中  生成交易计划
  → 180秒后超时
fail(id, "生成交易计划超时")
  → 状态栏显示: ● 失败  生成交易计划超时  12:33:00
  → 历史中红色显示
```

---

## 4. 数据模型

### 4.1 Operation 接口

```typescript
interface Operation {
  id: string              // 唯一 ID
  message: string         // 操作描述（中文）
  status: 'running' | 'completed' | 'failed'
  timestamp: number       // 操作时间戳
  source: 'ai' | 'task' | 'ui'  // 来源
}
```

### 4.2 Operation Store

```typescript
// stores/operation.ts
{
  operations: Operation[]     // 最近 50 条操作记录
  expanded: boolean           // 历史面板是否展开

  // 计算属性
  current: Operation | null   // 最近一条操作
  runningCount: number        // 正在执行的操作数
  recentHistory: Operation[]  // 最近 20 条历史

  // 方法
  start(message, source) → id    // 开始操作
  complete(id, message?)         // 标记完成
  fail(id, message?)             // 标记失败
  run(message, fn, source)       // 快捷：执行函数并自动标记状态
  toggleExpand()                 // 展开/折叠历史
  clearHistory()                 // 清除已完成的历史
}
```

---

## 5. 接入点

### 5.1 AI 对话工具调用（chat.ts）

| 时机 | 操作 | 状态 |
|------|------|------|
| `evt === 'tool'` | `start("正在执行 {label}", "ai")` | running |
| `evt === 'tool_result'` 且 `ok === true` | `complete(id)` | completed |
| `evt === 'tool_result'` 且 `ok === false` | `fail(id, summary)` | failed |
| `evt === 'error'` | `fail(currentId, message)` | failed |

**工具中文标签映射**（复用 `TOOL_LABELS`）：

| 工具名 | 显示文案 |
|--------|---------|
| `get_market_quote` | 正在查询实时行情 |
| `get_kline_data` | 正在获取K线数据 |
| `generate_trade_plan` | 正在生成交易计划 |
| `backtest_strategy` | 正在执行策略回测 |
| `scan_strategy` | 正在批量扫描策略信号 |
| `optimize_strategy` | 正在执行参数优化 |
| `review_signal` | 正在进行信号评审 |
| ... | （其余工具按 TOOL_LABELS 映射） |

### 5.2 定时任务状态（task 相关页面）

| 时机 | 操作 | 状态 |
|------|------|------|
| 手动触发定时任务 | `start("正在执行{任务名}", "task")` | running |
| 任务完成 | `complete(id)` | completed |
| 任务失败 | `fail(id, error)` | failed |

### 5.3 前端页面操作

| 时机 | 操作 | 状态 |
|------|------|------|
| 行情页刷新涨跌停 | `start("正在刷新涨跌停数据", "ui")` | running → completed |
| 形态雷达扫描 | `start("正在扫描全市场K线形态", "ui")` | running → completed |
| 策略页回测 | `start("正在执行回测", "ui")` | running → completed |

---

## 6. 文件改动

### 6.1 新建文件

| 文件 | 内容 |
|------|------|
| `client/ui/src/stores/operation.ts` | Operation Store |
| `client/ui/src/components/layout/StatusBar.vue` | 底部状态栏组件 |
| `spec/implemented (已实现)/36-底部操作状态栏SPEC.md` | 本文档 |

### 6.2 修改文件

| 文件 | 改动 |
|------|------|
| `client/ui/src/components/layout/AppLayout.vue` | 引入 StatusBar 组件 |
| `client/ui/src/stores/chat.ts` | AI 工具调用接入 operation store |
| `client/ui/src/pages/market/MarketPage.vue` | 行情刷新接入 operation store |
| `client/ui/src/pages/strategy/StrategyPage.vue` | 回测/优化接入 operation store |
| `client/ui/src/pages/PatternRadarPage.vue` | 形态扫描接入 operation store |
| `client/ui/src/components/data-center/DatasetDetailPanel.vue` | 任务手动触发接入 operation store |

### 6.3 不改的文件

| 文件 | 原因 |
|------|------|
| `client/app/*.py` | 后端不改，状态由前端管理 |
| `client/ui/src/types/index.ts` | Operation 类型定义在 store 内 |

---

## 7. 验收标准

- [x] 状态栏固定在页面最底部，z-index 高于所有页面元素
- [x] 有操作执行时显示橙色脉冲动画 + 操作描述
- [x] 操作完成后显示绿色完成标识 + 时间
- [x] 操作失败时显示红色失败标识 + 错误信息
- [x] 点击主栏可展开/折叠操作历史面板
- [x] 历史面板显示最近 20 条操作，含来源标签（AI/定时/操作）
- [x] AI 对话中工具调用自动出现在状态栏
- [x] 定时任务触发自动出现在状态栏
- [x] 前端页面操作（刷新、扫描、回测）出现在状态栏
- [x] 可清除已完成的历史记录

> 验证依据：`StatusBar.vue`（`z-index: 9999` / `@keyframes pulse` / `store.expanded` 展开逻辑 / `clearHistory`）+ `stores/operation.ts`（`slice(-20)` 保留最近 20 条 / `source` 标签含 ai 与定时与操作）。静态可验证项经 vue-tsc + vitest 覆盖；浏览器交互未逐条实测。

---

## 8. 变更记录

| 日期 | 改了什么 |
|------|---------|
| 2026-08-28 | 创建本 spec，设计底部操作状态栏 |
