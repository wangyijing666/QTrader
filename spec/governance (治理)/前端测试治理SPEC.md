# 前端测试治理 SPEC

- **状态**：implemented
- **领域**：governance（持续生效的治理规则）
- **更新于**：2026-12-03
- **负责人**：AI + 用户

## 1. 背景 / 目标

项目后端有 pytest 系统性验证（600+ 用例），但前端 63 个 Vue 组件长期零组件测试、零 E2E 测试。AI 编写的代码后端测试全过但前端频繁出错（空数据崩溃、类型不匹配、状态异常），缺乏自动化拦截手段。

**目标**：建立业界标准的前端质量保障体系（Testing Trophy 模型），让每次代码变更都能被自动验证，从根本上消除"后端过了前端挂"的问题。

**参考标准**：
- [Kent C. Dodds Testing Trophy](https://kentcdodds.com/calls/05/02/does-the-testing-trophy-need-updating-for-2025)（2024-2025 更新版）
- [Vue.js 官方测试指南](https://de.vuejs.org/guide/scaling-up/testing)
- [antfu/vue-testing-best-practices](https://github.com/antfu/skills/blob/main/skills/vue-testing-best-practices//SKILL.md)

## 2. 四层防线架构

```
┌─────────────────────────────────────────────────────────┐
│  Layer 4: Playwright E2E 冒烟测试（关键用户路径）          │
│  最少、最慢、覆盖端到端关键路径                              │
├─────────────────────────────────────────────────────────┤
│  Layer 3: vitest 组件测试（@vue/test-utils mount）        │
│  核心组件渲染 + 交互 + 边界，模拟用户行为                    │
├─────────────────────────────────────────────────────────┤
│  Layer 2: vitest 单元测试（stores/utils/api/composables）  │
│  纯逻辑验证，已部分覆盖                                     │
├─────────────────────────────────────────────────────────┤
│  Layer 1: TypeScript 静态分析（vue-tsc --noEmit）          │
│  编译期拦截类型/null/属性错误，最快最便宜                     │
└─────────────────────────────────────────────────────────┘
```

### 工具链选型（已验证）

| 工具 | 用途 | 选型理由 |
|------|------|---------|
| **vitest** | 单元 + 组件测试 | Vue 官方推荐，与 Vite 共享配置，ESM 原生 |
| **happy-dom** | DOM 环境模拟 | 比 jsdom 快 5-10x，Vitest 官方推荐替代 jsdom |
| **@vue/test-utils** | 组件挂载/交互 | Vue 官方测试工具，mount/shallowMount + findAll |
| **@testing-library/vue** | 组件测试（可选） | 鼓励测试用户行为而非实现细节 |
| **@testing-library/jest-dom** | 自定义匹配器 | `toBeInTheDocument()` / `toHaveClass()` 等 |
| **Playwright** | E2E 冒烟测试 | 多浏览器支持，自动等待，截图对比 |
| **vue-tsc** | 类型检查 | TypeScript + Vue SFC 类型推断 |

## 3. 契约（对外行为，必须稳定的部分）

### 3.1 测试文件组织规范

```
client/ui/src/
├── stores/
│   ├── chat.ts
│   └── chat.test.ts              ← 同目录 *.test.ts（当前约定）
├── utils/
│   ├── financial.ts
│   └── financial.test.ts
├── api/
│   ├── api.ts
│   └── api.test.ts
├── composables/
│   ├── useWatchlist.ts
│   └── useWatchlist.test.ts      ← 新增
├── components/
│   ├── chart/
│   │   ├── KlineChart.vue
│   │   └── __tests__/
│   │       └── KlineChart.test.ts  ← 组件测试放 __tests__/ 子目录
│   └── layout/
│       ├── AiChatPanel.vue
│       └── __tests__/
│           └── AiChatPanel.test.ts
├── pages/
│   ├── StockDetailPage.vue
│   └── __tests__/
│       └── StockDetailPage.test.ts
└── __tests__/                    ← 跨层集成测试（可选）
    └── market-flow.test.ts
```

**规则**：
- 纯逻辑（stores/utils/api/composables）：同目录 `*.test.ts`
- Vue 组件：同级 `__tests__/` 子目录（不混在组件目录里，保持整洁）
- vitest include 模式：`src/**/*.test.ts` + `src/**/*.test.tsx`

### 3.2 组件测试最低标准（每新增/修改一个 Vue 组件必须包含）

| 测试类别 | 必须覆盖 | 示例 |
|---------|---------|------|
| **渲染测试** | 组件能正常 mount（不抛异常） | `mount(Comp, { props })` 不 throw |
| **空数据边界** | `null` / `[]` / `undefined` 不崩溃 | API 返回空时页面仍渲染骨架 |
| **核心交互** | 关键按钮点击、Tab 切换、输入 | `wrapper.find('button').trigger('click')` |
| **条件渲染** | `v-if` / `v-for` 分支 | 有数据 vs 无数据时 DOM 差异 |
| **异步加载** | loading → loaded → error 状态机 | `await nextTick()` 后断言 DOM 变化 |

### 3.3 单元测试最低标准（stores/utils/api/composables）

| 测试类别 | 必须覆盖 |
|---------|---------|
| **初始状态** | store/composable 初始化后字段正确 |
| **核心方法** | 每个 public 方法至少 1 个 happy path + 1 个边界 |
| **副作用** | API 调用 mock 验证（`vi.mock`） |
| **纯函数** | 等价类 + 边界值 + null 处理 |

### 3.4 覆盖率门禁

| 指标 | 最低要求 | 目标 |
|------|---------|------|
| 语句覆盖率（Statements） | ≥ 70% | 85% |
| 分支覆盖率（Branches） | ≥ 50% | 70% |
| 函数覆盖率（Functions） | ≥ 70% | 85% |
| 行覆盖率（Lines） | ≥ 70% | 85% |

**豁免**：ECharts 渲染逻辑、第三方库 wrapper、纯样式组件（如 `Spinner.vue`、`Card.vue`、`Modal.vue`）

### 3.5 E2E 冒烟测试标准

| # | 场景 | 验证点 |
|---|------|--------|
| 1 | 行情页加载 | 不白屏，5 个 Section 子组件存在 |
| 2 | 搜索 → 详情页 | 输入代码 → 路由跳转 → canvas（ECharts）出现 |
| 3 | 策略页回测 | 选策略 → 点回测 → 指标卡片有内容 |
| 4 | AI 对话面板 | 打开面板 → 输入框可用 → 消息渲染区存在 |
| 5 | 持仓页加载 | 表格渲染，无 unhandled error |

Windows Chromium 的持仓页和策略页截图随 `client/ui/e2e/visual.spec.ts` 保存在同级的 `visual.spec.ts-snapshots/`。两页使用固定的只读测试数据，按页面内容和底栏空闲状态确认渲染就绪，再对比 1280 × 720 的整页截图。测试同时核对深蓝侧栏、浅灰工作区、白色卡片，以及站内导航切换后的当前页标记和高亮。维护基准时须检查两张实际图片，随后关闭快照更新重跑。

## 4. 验收标准（CI 和人都能据此判定"做完了"）

### 基础设施（Step 1）
- [ ] `package.json` 依赖更新：happy-dom、@testing-library/vue、@testing-library/jest-dom、@playwright/test
- [ ] `vitest.config.ts` 切换到 happy-dom 环境
- [ ] `tsconfig.json` types 加入 `vitest/globals`
- [ ] `playwright.config.ts` 创建（指向 Flask :5858）
- [ ] `npm run test:unit` 全部通过（现有 14 个测试文件不回归）

### 治理规范（Step 2）
- [ ] `spec/governance/前端测试治理SPEC.md` 创建（本文档）
- [ ] `spec/README.md` 索引更新
- [ ] `CLAUDE.md` 开发流程更新（加入前端测试要求）

### P0 组件测试（Step 3）
- [ ] `StockDetailPage.test.ts` — 渲染 + Tab 切换 + 空数据
- [ ] `AiChatPanel.test.ts` — 渲染 + 消息列表 + 批量模式
- [ ] `MarketPage.test.ts` — 渲染 + 子组件加载编排
- [ ] `KlineChart.test.ts` — mount + 空数据容错
- [ ] `HoldingsPage.test.ts` — 渲染 + 表格数据

### E2E 冒烟（Step 4）
- [ ] Playwright 5 条冒烟测试全部通过（需 Flask 后端运行）

### CLAUDE.md 更新（Step 5）
- [ ] "实作流程"章节加入前端测试要求

## 5. 风险与前置依赖

- **前置依赖**：无（vitest + @vue/test-utils 已安装，只需补充 happy-dom 和 Playwright）
- **风险等级**：低
- **主要风险**：
  - ECharts 组件（KlineChart/IntradayChart 等）在 jsdom/happy-dom 中 canvas 渲染受限，需 mock ECharts 或使用 `shallowMount`
  - SSE 流式渲染（AiChatPanel）需要 mock EventSource
  - Playwright E2E 需要 Flask 后端运行（CI 中需启动后端服务）
- **缓解措施**：
  - ECharts 组件测试使用 `shallowMount` + mock echarts（只验证 props 传递，不验证渲染）
  - SSE mock 用 `vi.mock` + 手动触发事件
  - Playwright 测试加 `webServer` 配置自动启动 Flask
- **预计工作量**：2-3 天

## 6. 实现锚点

### 基础设施变更
- 配置：`client/ui/vitest.config.ts`（jsdom → happy-dom）
- 配置：`client/ui/package.json`（新增依赖）
- 配置：`client/ui/tsconfig.json`（types 补充）
- 新建：`client/ui/playwright.config.ts`

### P0 组件测试文件
- `client/ui/src/pages/__tests__/StockDetailPage.test.ts`
- `client/ui/src/components/layout/__tests__/AiChatPanel.test.ts`
- `client/ui/src/pages/__tests__/MarketPage.test.ts`
- `client/ui/src/components/chart/__tests__/KlineChart.test.ts`
- `client/ui/src/pages/__tests__/HoldingsPage.test.ts`

### E2E 冒烟测试
- `client/ui/e2e/smoke.spec.ts`

### 规范文档
- `spec/governance/前端测试治理SPEC.md`（本文档）
- `spec/README.md`（索引更新）
- `CLAUDE.md`（开发流程更新）

## 7. 兼容性影响

- **公共 import / API 路径**：无变化（纯新增测试文件和配置）
- **弃用**：vitest.config.ts 中 `environment: 'jsdom'` 改为 `'happy-dom'`（行为兼容，仅速度提升）
- **破坏性**：无（现有 14 个测试文件在 happy-dom 下应保持通过）

## 8. 变更记录

| 日期 | 改了什么 | 关联 |
|------|---------|------|
| 2026-08-26 | 初稿：四层防线架构 + 治理规范 + P0 组件测试清单 + E2E 冒烟标准 | 前端稳定性治理 |
