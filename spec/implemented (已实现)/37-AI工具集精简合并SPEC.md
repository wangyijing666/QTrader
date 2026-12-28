# AI 工具集精简合并 SPEC

- **状态**：implemented（2026-10-21 复核：五组合并全部落地，旧工具无残留注册；因后续 spec 新增能力，工具总数为 43，不再以「30 个」为目标）
- **领域**：ai-agent / tools / performance
- **更新于**：2026-08-28
- **负责人**：Claude Code
- **前置依赖**：35-AI工具集ActionManager迁移SPEC（已实现）

---

## 1. 背景 / 问题

当前 38 个 AI 工具的定义共 11,935 字符，加上系统提示词 6,121 字符，LLM 每次请求需要处理 ~18,000 字符才能决定调用哪个工具，导致响应延迟。

### 工具重复分析

| 重复组 | 工具A | 工具B | 重复点 |
|--------|-------|-------|--------|
| 账户/持仓 | `get_account_asset` | `get_portfolio_summary` | 都返回账户信息，参数相同（无参） |
| 持仓/摘要 | `get_positions` | `get_portfolio_summary` | 都返回持仓信息 |
| 板块排名/详情 | `get_sector_rankings` | `get_sector_performance` | 都返回板块数据 |
| 市场情绪/环境 | `get_market_sentiment` | `get_market_env` | 都是市场状态指标 |
| 涨跌停/概览 | `get_limit_up_down` | `get_market_overview` | 都是市场概览数据 |

### 不必要工具分析

| 工具 | 原因 | 处理方式 |
|------|------|----------|
| `list_stock_files` | AI 很少用到文件列表 | 保留但不在默认工具集 |
| `scan_pattern_stocks` | 太细分，`scan_market_patterns` 已够用 | 合并到形态雷达 |

---

## 2. 目标

1. **减少工具数量**：立项时 38 个 → 目标约 30 个；实际合并 5 组后，后续 spec 又新增工具，2026-10-21 复核总数为 **43**（真源 `tests/test_action_registration.py:39`）
2. **压缩工具定义**：11,935字符 → 约 7,000字符
3. **功能不减少**：合并后通过可选参数保持原有功能
4. **LLM 响应加速**：工具定义减少 40%，响应时间预计提升 30-50%

---

## 3. 合并方案

### 3.1 账户/持仓工具合并

**合并前**：
| 工具 | 参数 | 返回 |
|------|------|------|
| `get_account_asset` | 无 | 总资产/可用现金/持仓市值/冻结资金 |
| `get_positions` | 无 | 持仓列表（代码/名称/数量/均价/盈亏） |
| `get_portfolio_summary` | 无 | 总资产/仓位比例/持仓明细/盈亏统计 |

**合并后**：
| 工具 | 参数 | 返回 |
|------|------|------|
| `get_portfolio` | `scope`(可选): asset/positions/summary/all | 根据 scope 返回对应数据，默认 all |

**实现**：
```python
def get_portfolio(
    scope: Annotated[str, "查询范围: asset(资产)/positions(持仓)/summary(摘要)/all(全部，默认)"] = "all",
) -> dict:
    """查询账户资产、持仓、摘要（一次调用获取完整信息）"""
    ...
```

### 3.2 板块工具合并

**合并前**：
| 工具 | 参数 | 返回 |
|------|------|------|
| `get_sector_rankings` | `top_n`(可选) | 所有板块涨跌幅排名 |
| `get_sector_performance` | `sector_name`(必填) | 单个板块详情 |

**合并后**：
| 工具 | 参数 | 返回 |
|------|------|------|
| `get_sector` | `sector_name`(可选), `top_n`(可选) | 有 sector_name 返回详情，无则返回排名 |

**实现**：
```python
def get_sector(
    sector_name: Annotated[str, "板块名称（可选，不传返回排名）"] = "",
    top_n: Annotated[int, "返回前N个板块（默认20）"] = 20,
) -> dict:
    """查询板块信息：有名称返回详情，无名称返回排名"""
    ...
```

### 3.3 市场状态工具合并

**合并前**：
| 工具 | 参数 | 返回 |
|------|------|------|
| `get_market_sentiment` | 无 | 情绪综合分/标签/涨跌比/成交额变化 |
| `get_market_env` | 无 | ADX分布/趋势股占比/平均ADX |

**合并后**：
| 工具 | 参数 | 返回 |
|------|------|------|
| `get_market_status` | 无 | 情绪+环境一次性返回 |

**实现**：
```python
def get_market_status() -> dict:
    """获取市场综合状态：情绪指标 + 趋势/震荡环境"""
    sentiment = ...  # 原 get_market_sentiment 逻辑
    env = ...        # 原 get_market_env 逻辑
    return {"sentiment": sentiment, "environment": env}
```

### 3.4 涨跌停/概览工具合并

**合并前**：
| 工具 | 参数 | 返回 |
|------|------|------|
| `get_limit_up_down` | 无 | 涨停/跌停数量/炸板数/涨停股列表 |
| `get_market_overview` | 无 | 大盘指数/涨跌分布 |

**合并后**：
| 工具 | 参数 | 返回 |
|------|------|------|
| `get_market_overview` | 无 | 指数+涨跌分布+涨跌停统计（一次返回） |

### 3.5 形态工具合并

**合并前**：
| 工具 | 参数 | 返回 |
|------|------|------|
| `scan_market_patterns` | `date`(可选) | 全市场形态命中统计 |
| `scan_pattern_stocks` | `func`(必填), `date`(可选) | 单形态个股列表 |

**合并后**：
| 工具 | 参数 | 返回 |
|------|------|------|
| `scan_market_patterns` | `date`(可选), `func`(可选) | 有 func 返回个股列表，无则返回统计 |

---

## 4. 合并后的工具清单（约 30 个）

### 行情数据（15个）
| 工具 | 说明 |
|------|------|
| `get_market_quote` | 实时行情 |
| `get_kline_data` | K线数据 |
| `get_5day_intraday` | 5日分时 |
| `get_market_overview` | 市场概览（合并涨跌停） |
| `get_market_status` | 市场状态（合并情绪+环境） |
| `get_stock_news` | 个股新闻 |
| `get_sector` | 板块（合并排名+详情） |
| `get_sector_members` | 板块成分股 |
| `get_sector_sentiment` | 板块情绪 |
| `get_macro_indicators` | 宏观指标 |
| `get_financial_data` | 财务数据 |
| `get_report_data` | 研报数据 |
| `get_calendar_events` | 财经日历 |
| `get_catalyst_events` | 催化剂事件 |
| `scan_market_patterns` | 形态雷达（合并个股查询） |

### 交易（5个）
| 工具 | 说明 |
|------|------|
| `get_portfolio` | 账户/持仓/摘要（合并3个） |
| `place_order` | 下单 |
| `cancel_order` | 撤单 |
| `generate_trade_plan` | 生成交易计划 |
| `write_trade_plan` | 写入交易计划 |

### 策略（7个）
| 工具 | 说明 |
|------|------|
| `get_strategy_list` | 策略列表 |
| `get_strategy_detail` | 策略详情 |
| `scan_strategy` | 策略扫描 |
| `backtest_strategy` | 策略回测 |
| `optimize_strategy` | 参数优化 |
| `review_signal` | 信号评审 |
| `backtest_review` | 回测评审 |

### 搜索（1个）
| 工具 | 说明 |
|------|------|
| `web_search` | 搜索 |

### 文件（保留但不在默认工具集）
| 工具 | 说明 |
|------|------|
| `list_stock_files` | 个股文件列表 |
| `read_stock_file` | 读取文件 |
| `write_stock_file` | 写入文件 |

---

## 5. 实现步骤

### Step 1：更新 ActionManager
- Action 类增加 `tags` 字段
- register/action 方法支持 tags 参数
- 新增 `get_by_tags(tags)` 方法

### Step 2：逐模块合并工具
- 账户/持仓 → `get_portfolio`
- 板块 → `get_sector`
- 市场状态 → `get_market_status`
- 涨跌停/概览 → `get_market_overview`
- 形态 → `scan_market_patterns`

### Step 3：更新消费方
- chat_api.py：使用合并后的工具
- 更新前端 TOOL_LABELS 映射

### Step 4：删除旧工具
- 删除被合并的旧工具
- 更新测试

---

## 6. 验收标准

- [x] 五组合并落地（`get_portfolio` / `get_sector` / `get_market_status` / `get_market_overview` / `scan_market_patterns`），旧工具无残留注册
- [x] 工具定义总大小下降（以 tags 分组替代逐条描述）
- [x] 合并后的工具通过可选参数保持原有功能（`tests/` 工具注册与调用测试全绿）
- [x] 所有现有测试通过
- [ ] 「文件工具移出默认工具集」未落实：`prompts/skills/ethan-plans/SKILL.md` 仍声明 `list_stock_files` / `read_stock_file` / `write_stock_file`

---

## 7. 变更记录

| 日期 | 改了什么 |
|------|---------|
| 2026-08-28 | 创建本 spec，设计工具精简合并方案 |
