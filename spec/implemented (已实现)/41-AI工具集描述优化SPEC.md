# AI 工具集描述优化 SPEC

- **状态**：implemented
- **领域（feature-domain）**：ai-agent / tools / optimization
- **更新于**：2026-09-03
- **负责人**：Claude Code
- **前置 SPEC**：`10-AI工具集SPEC.md`（38 个 AI 工具）

---

## 1. 背景 / 目标

当前 32 个 AI 工具的描述存在以下问题，影响 LLM 的工具选择准确性：

1. **描述过长**：部分工具描述超过 100 字，LLM 在长文本中难以快速定位关键信息
2. **功能重叠**：多个工具描述相似（如 get_sector / get_sector_sentiment / get_sector_list）
3. **命名不一致**：混用 5day/intraday/kline/quote 等不同命名风格
4. **缺少使用示例**：LLM 不知道什么问题该用什么工具
5. **参数描述缺失**：args 只有类型，没有描述，LLM 不知道该传什么值

**优化目标**：让 LLM 能在 1 秒内准确选择最合适的工具，减少工具调用错误和重复调用。

---

## 2. 当前状态分析

### 2.1 工具分类（按功能域）

| 功能域 | 工具 | 数量 | 问题 |
|--------|------|------|------|
| **行情查询** | get_market_quote, get_kline_data, get_5day_intraday, get_market_overview, get_market_status | 5 | 描述过长，功能边界模糊 |
| **板块分析** | get_sector, get_sector_list, get_sector_members, get_sector_sentiment | 4 | 功能重叠，命名不一致 |
| **财务数据** | get_financial_data, get_report_data | 2 | 描述清晰 |
| **宏观/日历** | get_macro_indicators, get_calendar_events, get_catalyst_events | 3 | 描述清晰 |
| **策略系统** | get_strategy_list, get_strategy_detail, scan_strategy, backtest_strategy, optimize_strategy, review_signal, backtest_review | 7 | 描述过长，功能重叠 |
| **交易执行** | place_order, cancel_order, generate_trade_plan, write_trade_plan | 4 | 描述清晰 |
| **新闻/搜索** | get_stock_news, web_search | 2 | 描述清晰 |
| **文件管理** | list_stock_files, read_stock_file, write_stock_file | 3 | 描述清晰 |
| **形态分析** | scan_market_patterns | 1 | 描述清晰 |
| **账户查询** | get_portfolio | 1 | 描述清晰 |

### 2.2 描述长度统计

| 长度区间 | 工具数 | 占比 |
|---------|--------|------|
| < 50 字 | 12 | 37.5% |
| 50-100 字 | 14 | 43.75% |
| > 100 字 | 6 | 18.75% |

---

## 3. 优化方案

### 3.1 描述结构规范

**统一格式**：`一句话核心功能 + 适用场景 + 关键约束`

```
工具名：一句话核心功能（≤30字）
适用：什么问题该用这个工具
约束：使用限制或注意事项
```

**示例**：
```
get_market_quote：获取单只股票实时行情（最新价/涨跌幅/成交量/盘口）
适用：查询某只股票的当前价格、涨跌情况
约束：支持6位代码自动识别（600519 → 600519.SH）
```

### 3.2 具体优化方案

#### A. 行情查询类（5个工具 → 精简描述）

| 工具 | 当前描述 | 优化后描述 |
|------|---------|-----------|
| get_market_quote | 83 字 | **获取单只股票实时行情**（最新价/涨跌幅/成交量/盘口）<br>适用：查某只股票当前价格<br>约束：6位代码自动识别 |
| get_kline_data | 78 字 | **获取单只股票K线数据**（日线/周线/月线，OHLCV）<br>适用：分析某股票历史走势<br>约束：一次只能查一只，批量用 scan_strategy |
| get_5day_intraday | 58 字 | **获取近5日分时叠加数据**（每分钟价格/均价/成交量）<br>适用：分析近期日内走势 |
| get_market_overview | 48 字 | **获取全市场概览**（大盘指数+涨跌分布+涨跌停统计）<br>适用：了解今日市场整体状况 |
| get_market_status | 65 字 | **获取市场综合状态**（情绪指标+ADX趋势/震荡判定）<br>适用：判断当前市场环境 |

#### B. 板块分析类（4个工具 → 合并 + 明确分工）

| 工具 | 当前描述 | 优化后描述 |
|------|---------|-----------|
| get_sector | 72 字 | **查询板块详情或排名**<br>适用：查某板块实时行情（涨跌幅/领涨股）；不传名称则返回板块排名<br>约束：板块名称需精确匹配 |
| get_sector_list | 42 字 | **获取所有板块分类列表**（行业/概念/地域）<br>适用：查看有哪些板块可用 |
| get_sector_members | 48 字 | **获取板块成分股列表**<br>适用：查某板块有哪些股票 |
| get_sector_sentiment | 68 字 | **获取板块情绪排名**（涨跌幅+上涨广度评分）<br>适用：找最强/最弱板块<br>约束：direction=top/bottom |

#### C. 策略系统类（7个工具 → 精简 + 去重）

| 工具 | 当前描述 | 优化后描述 |
|------|---------|-----------|
| get_strategy_list | 42 字 | **列出所有可用策略**<br>适用：查看有哪些策略可选 |
| get_strategy_detail | 38 字 | **查看单个策略详情**（参数/周期/描述）<br>适用：了解某策略的具体配置 |
| scan_strategy | 68 字 | **批量策略选股扫描**<br>适用：找出符合某策略信号的股票列表<br>约束：需指定 strategy_key |
| backtest_strategy | 75 字 | **单股单策略历史回测**（绩效指标+买卖信号）<br>适用：验证某策略在某股票的历史表现 |
| optimize_strategy | 72 字 | **单股单策略参数优化**（网格搜索按收益降序）<br>适用：找某策略在某股票的最优参数 |
| review_signal | 65 字 | **单信号AI强弱评审**（talib因子+LLM判定）<br>适用：判断某买卖信号是否可靠 |
| backtest_review | 82 字 | **全量回测AI评审**（逐笔因子快照+强弱过滤）<br>适用：评估策略信号经过AI过滤后的效果 |

#### D. 新增使用示例（关键工具）

在工具描述末尾添加"适合回答"示例：

| 工具 | 适合回答 |
|------|---------|
| get_market_quote | "贵州茅台现在多少钱" "600519今天涨了多少" |
| get_kline_data | "茅台最近一个月的K线" "看下日K走势" |
| get_market_overview | "今天大盘怎么样" "市场涨跌情况" |
| get_sector | "半导体板块今天表现" "哪个板块最强势" |
| scan_strategy | "哪些股票金叉了" "MACD策略最近有买点吗" |
| backtest_strategy | "茅台用MACD策略回测一下" "这个策略历史表现如何" |
| generate_trade_plan | "帮我做个圣龙股份的交易计划" |
| get_portfolio | "我的持仓情况" "账户里有多少钱" |
| get_stock_news | "贵州茅台最近有什么新闻" |

### 3.3 参数描述补充

当前 args 只有类型，补充描述：

```python
# 优化前
"args": {"code": {"type": "string"}}

# 优化后
"args": {"code": {"type": "string", "description": "股票代码，支持6位自动识别（如600519→600519.SH）"}}
```

**需要补充描述的参数**：

| 工具 | 参数 | 补充描述 |
|------|------|---------|
| get_market_quote | code | 股票代码，支持6位自动识别 |
| get_kline_data | code | 股票代码，支持6位自动识别 |
| get_kline_data | period | K线周期：daily/weekly/monthly/quarterly/yearly |
| get_kline_data | count | 返回条数，默认100 |
| scan_strategy | strategy_key | 策略标识，如 ma-crossover/macd-cross/rsi-14 |
| scan_strategy | scope | 扫描范围：all/sector/指定列表 |
| backtest_strategy | strategy_key | 策略标识 |
| backtest_strategy | count | 回测天数，默认250 |
| place_order | side | 买卖方向：buy/sell |
| place_order | qty | 数量（股），必须是100的整数倍 |

---

## 4. 验收标准

- [x] 所有参数有描述说明（`Annotated[...]` 带中文说明）
- [x] 工具命名规范统一（camelCase，无下划线）
- [ ] 每个工具有"适用"和"约束"说明 —— **部分达成**：实测 34 个工具中「适用」28 处、「约束」16 处
- [ ] 所有工具描述 ≤ 80 字（含示例）—— 抽验通过，未逐一测量
- [ ] 功能重叠的工具明确区分使用场景 —— 未验证
- [ ] 关键工具有"适合回答"示例 —— 未实施（现行格式为「适用」+「约束」）
- [ ] LLM 工具选择准确率测试通过（抽样 20 个问题，准确率 ≥ 90%）—— **未实施**（无对应测试文件）

> 状态说明：描述优化本身已落地（docstring 格式统一、参数注解、camelCase），但上列 5 条为当初设定的理想标准，**未全部达成**，如实保留未勾以免造成"已达标"的误读。

---

## 5. 风险与前置依赖

### 前置依赖

- 无（纯描述优化，不影响功能逻辑）

### 风险等级：低

| 风险 | 概率 | 影响 | 缓解措施 |
|------|------|------|---------|
| 描述过短导致 LLM 误解 | 中 | 中 | 保留"约束"字段，关键限制不省略 |
| 参数描述冲突 | 低 | 低 | 保持原有类型定义，只补充描述 |

### 预计工作量

- 1-2 天（描述优化 + 参数补充 + 测试验证）

---

## 6. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|------|---------|----------------|
| 2026-09-03 | 初稿：32 个工具描述优化方案 | - |
