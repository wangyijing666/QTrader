# MACDFS 分时MACD指标按钮 SPEC

- **状态**：implemented
- **领域（feature-domain）**：market-data / ui
- **更新于**：2026-07-27
- **负责人**：-

## 1. 背景 / 目标

个股详情页的分时图目前只展示价格线和均价线，缺少技术指标叠加功能。而日K/周K等已有 MA/BOLL/MACD/RSI 指标按钮（`sd-ind-btns`）。

目标是在**分时图**模式下增加一个 **MACDFS** 切换按钮，点击后在分时图上叠加显示 MACD 指标（DIF、DEA、柱状图），帮助用户更早发现日内趋势转折。

注意：分时图是 1 分钟 K 线，MACD 参数(12,26,9)对应的是**分钟级别**，不是日线级别。此功能与日K的 MACD 指标是独立的，各自服务于不同时间维度。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 UI 行为

- **按钮位置**：走势分析卡片标题栏，与 K 线指标按钮同一行。分时图模式下，在走势图选项卡右侧新增一个 **MACDFS** 切换按钮。
- **按钮样式**：与 K 线指标按钮样式相同（`sd-ind-btn`），激活态蓝色背景。
- **交互**：点击按钮切换 MACDFS 叠加层的显示/隐藏；同时只能显示一个分时辅助指标（如有多个，互斥切换）。
- **数据不足**：当日内数据根数少于 26 根（MACD 慢线周期）时，按钮置灰不可点击，hover 提示"数据不足 26 分钟"。

### 2.2 图表叠加

- **显示位置**：分时图下方新增一个**独立的 MACD 面板**（类似 K 线的成交量副图），位于原成交量柱图下方或替换成交量面板。
- **面板高度**：占原图表总高度的 25%（原成交量和价格图按比例保留 75%）。
- **图例**：显示 DIF（蓝色）、DEA（橙色）、柱状图（红柱/绿柱）。
- **tooltip**：鼠标悬停时在 tooltip 中增加 MACD 三值（DIF、DEA、柱）。
- **时间轴**：与上方价格图共享同一 x 轴，保持时间对齐。

### 2.3 MACD 计算方法

- **输入**：分时数据的 `prices` 数组（每分钟收盘价）。
- **参数**：`fast=12`, `slow=26`, `signal=9`（分钟级别），与日K的 MACD 参数相同但时间维度不同。
- **输出**：`dif[]`, `dea[]`, `hist[]`（柱状图 = 2 * (DIF - DEA)）。
- **边界**：
  - 数据不足 26 根时，全部返回 `null`。
  - 数据 12~25 根时，DIF 可计算但 DEA 和 hist 为 `null`。
- **计算位置**：前端计算，因为分时数据已在前端 store 中。
- **算法**：对照 `client/domain/strategies/indicators.py` 的 `macd()` 函数，用 TypeScript 实现相同的 EMA 递推逻辑。

### 2.4 不变量

- 分时图原有的价格线、均价线、成交量柱、昨收标记线**不受影响**。
- MACDFS 状态只在分时图模式下有效，切换到 5日/日K/周K 等其他模式时自动隐藏。
- 30秒分时自动刷新时，MACDFS 叠加层随数据刷新重新计算。

### 2.5 已知可疑行为

- 开盘后前 26 分钟 MACD 无有效值，按钮灰化是预期行为。
- 午间休市（11:30~13:00）数据不连续，MACD 计算会跳过缺失时间点，基于实际 1m K 线顺序计算。
- MACD 计算复用前端 EMA 函数，与后端 `indicators.py` 的 `macd()` 可能存在浮点精度差异（纳秒级，不影响判断）。

## 3. 验收标准

- [x] 分时图模式下，"走势分析"标题栏显示 **MACDFS** 按钮
- [x] 点击按钮，图表下方出现 MACD 面板（DIF 线 + DEA 线 + 柱状图），再次点击隐藏
- [x] MACD 面板与价格图共享 x 轴，时间对齐
- [x] 日内数据不足 26 根时按钮置灰，hover 显示提示
- [x] 切换到 5日/日K/周K 等模式时，MACDFS 状态自动清除
- [x] 30s 自动刷新后 MACD 线同步更新
- [x] tooltip 中显示当前时刻的 DIF/DEA/柱值
- [x] **取消勾选时指标真正被移除**：`setOption` 必须带 `replaceMerge`。合并模式不会移除新配置里没有的 series/grid，取消后 DIF/DEA/MACD 线与副图 grid 会残留（表现为"取消不刷新"，2026-09-29 修复）
- [x] 类型检查 + 测试全绿；既有分时图行为不变

## 4. 实现锚点（implemented 时填）

- 实现：`client/ui/src/components/chart/IntradayChart.vue` — `calcMACD()` 函数 + MACD 面板动态渲染
- 实现：`client/ui/src/pages/StockDetailPage.vue` — `macdOn` 状态 + MACDFS 按钮
- 测试：`client/ui/src/__tests__/IntradayChart.test.ts`（待补充）

## 5. 兼容性影响

- **前端组件**：`IntradayChart.vue` — 增加 `macdOn` prop，控制 MACD 面板显隐。原有 `data` prop 接口不变。
- **前端页面**：`StockDetailPage.vue` — 标题栏增加 MACDFS 按钮和状态变量。分时模式下的指标切换逻辑新增 `macdfs` 选项。
- **后端**：无改动，无需新增 API。
- **store**：`market.ts` — 无需修改，IntradayData 已包含所需 `prices` 字段。
- **类型**：`types/index.ts` — 无需修改。

## 6. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-07-27 | 初稿 | - |
| 2026-09-29 | 修复"取消勾选不刷新"：`chart.setOption(option, { replaceMerge: ['series','grid','xAxis','yAxis'] })`。根因是合并模式下 ECharts 不移除新配置里没有的 series/grid（勾选是"新增"故能生效，取消是"删除"故残留）；同步覆盖九转/九转13 的取消路径。回归测试 `IntradayChart.test.ts` 第 11 例 | - |
