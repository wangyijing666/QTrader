# AI 训练营 SPEC

- **状态**：implemented
- **领域**：education, market-data
- **更新于**：2026-08-04

---

## 1. 背景与目标

训练用户对买卖点的判断能力：通过**历史数据回放**模拟交易，用户判断何时买入/卖出，实时计算收益率，每局结束后保存成绩便于复盘。入口在左侧菜单栏「AI 训练营」。

### 1.1 两大回放模式

| 模式 | 玩法 | 成交价 | T+1 |
|------|------|--------|-----|
| 日K回放 | 随机抽一只股票，回放一年日K（约 250 根）：初始揭示 20 根，之后逐日揭示，用户判断 买入/持有/卖出 | 当日收盘价 | **严格 T+1**（当日买入次日才能卖） |
| 分时回放 | 随机股票 + 随机历史交易日，播放当日分时（速度 1/2/4/8 可调），播放到哪一刻就按那一刻价格交易 | 播放位置现价 | **放宽 T+1**（当日可买可卖） |

> 分时放宽 T+1 的原因：分时是**单日回放**，若严格 T+1 则当天买入无法卖出，分时训练将只剩「买入」练习，失去卖出点判断的意义。

### 1.2 买卖模拟规则

- 初始虚拟资金 **10 万元**，**全仓买 / 全仓卖**（买入按 100 股整手）
- A 股手续费（读 `settings.yaml::trade`，缺省用默认值）：
  - 佣金：万 2.8，最低 5 元
  - 过户费：万 0.1（买卖均收）
  - 印花税：千 0.5（仅卖出）
- 收益率 = (总资产 − 初始资金) / 初始资金 × 100%，实时更新

---

## 2. 架构

```
浏览器
  └── TrainingPage.vue（Tab：日K回放 / 分时回放 / 成绩记录）
        ├── DailyReplay.vue      ← 日K逐日回放（ECharts K线 + 买卖操作 + 收益率）
        ├── IntradayReplay.vue   ← 分时播放回放（ECharts 分时 + 播放控制 + 买卖）
        └── HistoryList.vue      ← 历史成绩列表（MySQL training_records）
        └── utils/trainingSimulator.ts  ← 前端买卖模拟（与后端等价）

  └── Flask /api/local/training/*
        ├── training_api.py      ← 路由（随机股票 / 日K / 分时 / 成绩）
        ├── training_service.py  ← 模拟核心纯逻辑（收益率/T+1/手续费/全仓）
        └── training_storage.py  ← MySQL training_records 读写
```

买卖模拟在**前后端各实现一份**（逻辑等价）：前端实时算收益率（低延迟、无需网络往返），后端为成绩存储提供统一口径，两端各有单测锁住行为。

---

## 3. 后端接口（/api/local/training/*）

| 端点 | 方法 | 说明 |
|------|------|------|
| `/random-stock` | GET | 随机抽取训练标的：从全市场代码池抽，排除 ETF/基金/北交所，名称含 ST/退 时重抽（最多 5 次），返回 `{code, name}` |
| `/daily-kline` | GET | 一年日K `?code=&days=250`，返回 `{dates, open, high, low, close, volume, amount}` |
| `/intraday` | GET | 指定交易日历史分时 `?code=&date=YYYYMMDD`，昨收用该股日K前一交易日收盘修正，返回 `{times, prices, avg_prices, volumes, amounts, opens, pre_close}` |
| `/records` | GET/POST | POST 保存一局成绩；GET 查询历史（`?mode=daily|intraday&limit=`，按时间倒序） |

历史分时通过数据源新方法 `DataSource.get_intraday_by_date(code, date)` 获取（qmt_http 用 `_get_minute_kline` 按日期范围获取；~~miniqmt 用 xtdata 按日期过滤~~ 已随 miniQMT 下线删除）。

---

## 4. 数据存储（MySQL `training_records`）

成绩存 MySQL（用户明确要求统一 MySQL，2026-08-05 起 SQLite 已全部退役），首次调用自动建表：

```sql
CREATE TABLE IF NOT EXISTS training_records (
    id INT AUTO_INCREMENT PRIMARY KEY,
    mode VARCHAR(20) NOT NULL,              -- daily / intraday
    stock_code VARCHAR(20) NOT NULL,
    stock_name VARCHAR(50) NOT NULL DEFAULT '',
    start_date VARCHAR(10) NOT NULL DEFAULT '',
    end_date VARCHAR(10) NOT NULL DEFAULT '',
    initial_capital DECIMAL(14,2) NOT NULL DEFAULT 100000,
    final_assets DECIMAL(14,2) NOT NULL DEFAULT 0,
    return_pct DECIMAL(8,2) NOT NULL DEFAULT 0,
    trade_count INT NOT NULL DEFAULT 0,
    buy_points TEXT,                        -- 买卖点 JSON [{side, price, qty, day}]
    created_at DATETIME NOT NULL,
    KEY idx_mode_created (mode, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
```

查询时 `buy_points` 反序列化为列表、DECIMAL 转 float、`created_at` 转 `YYYY-MM-DD HH:MM:SS`（保证前端 `.toFixed` 等可用）。

---

## 5. 验收标准

- [x] 左侧菜单栏出现「AI 训练营」入口，进入后三个 Tab：日K回放 / 分时回放 / 成绩记录
- [x] 日K回放：随机股票 + 一年日K，逐日揭示，买入/卖出/下一日，严格 T+1，实时收益率，结束保存成绩
- [x] 分时回放：随机股票 + 随机交易日分时播放，速度可调，播放位置成交，实时收益率，结束保存成绩
- [x] 成绩保存到 MySQL `training_records`，成绩记录页可查看收益率/成交/买卖点
- [x] 后端全量 333 passed / 前端单测 34 passed 无回归

---

## 6. 实现锚点

| 文件 | 说明 |
|------|------|
| `client/app/training_api.py` | 训练营后端路由（随机股票 / 日K / 分时 / 成绩） |
| `client/services/training_service.py` | 模拟核心纯逻辑（TradeSimulator：全仓/T+1/手续费/收益率） |
| `client/services/training_storage.py` | MySQL training_records 读写封装 |
| `client/services/data_source.py` | 新增 `get_intraday_by_date` 接口契约 |
| `client/services/qmt_http_source.py` | qmt_http 源历史分时实现（唯一数据源） |
| `client/ui/src/pages/TrainingPage.vue` | 训练营主页面（Tab 切换） |
| `client/ui/src/components/training/DailyReplay.vue` | 日K回放 |
| `client/ui/src/components/training/IntradayReplay.vue` | 分时回放 |
| `client/ui/src/components/training/HistoryList.vue` | 历史成绩 |
| `client/ui/src/api/training.ts` | 前端训练 API 封装 |
| `client/ui/src/utils/trainingSimulator.ts` | 前端买卖模拟器（与后端等价） |
| `client/ui/src/components/layout/Sidebar.vue` | 菜单入口 |
| `client/ui/src/router/index.ts` | `/training` 路由 |
| `tests/test_training_service.py` | 模拟核心 18 项 |
| `tests/test_training_storage.py` | 成绩存储 6 项 |
| `tests/test_training_api.py` | 训练 API 16 项 |
| `tests/test_qmt_http_source_methods.py` | 历史分时新增 3 项 |
| `client/ui/src/utils/trainingSimulator.test.ts` | 前端模拟器 8 项 |

---

## 7. 变更记录

| 日期 | 改了什么 |
|------|---------|
| 2026-08-04 | 初稿：AI 训练营两大回放模式（日K逐日 / 分时播放）+ 全仓买卖模拟（手续费/T+1）+ MySQL 成绩存储 + 前后端等价模拟器 |
| 2026-08-04 | 历史分时数据源修复：QMT 桥新增 `/api/data/download_history` 端点（按日期范围用 `download_history_data` 下载），`get_intraday_by_date` 查询前先触发下载，否则 `get_market_data_ex` 对无缓存历史返回占位数据（价格重复、量额全 0） |
| 2026-08-04 | 图表增强（参考回测策略2/IntradayChart 布局）：①日K图改三面板（K线 / MACD / 成交量，MACD 柱与成交量柱按红绿着色、DIF/DEA 线）；②分时图改三面板（价格 / MACDFS / 成交量，分钟级 MACD 12/26/9，历史分时无 seed_prices 用昨收近似种子，因果计算不偷看未来）；③分时播放速度语义：**单步间隔 = 3000ms/speed** 逐根推进（1x=3秒/根、8x=375ms/根），播放中切换速度即重启定时器 |
