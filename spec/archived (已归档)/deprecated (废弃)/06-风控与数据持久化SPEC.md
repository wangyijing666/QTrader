# 风控与数据持久化 SPEC

- **状态**：**deprecated**（已被 `06-01-风控系统SPEC.md` + `06-02-数据持久化SPEC.md` 拆分替代）
- **领域**：risk
- **更新于**：2026-07-12
- **废弃原因**：本文档混合了风控逻辑和数据持久化两大领域，且部分设计（AST 沙箱 Layer 1、SQLite WAL 模式）已过时。拆分为独立 spec 便于维护。

> ⚠️ **本 spec 已废弃**。保留仅供历史参考。风控逻辑见 `06-01-风控系统SPEC.md`，数据存储见 `06-02-数据持久化SPEC.md`。

---

## 1. 背景 / 目标

风控与数据持久化系统为量化交易软件提供安全保障和稳定存储。风控体系覆盖从策略代码到组合级资金管理的五层防护，数据持久化统一 **MySQL（QTrader 库）**（SQLite 已退役，见 §4.4），认证系统通过 JWT 实现本地-云端协同。

---

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 五层风控体系

```
┌─────────────────────────────────────────────────┐
│  Layer 1: 策略沙箱                              │
│  - AST 白名单扫描                                │
│  - 禁止网络/文件/进程操作                         │
│  - evaluate 超时保护 (10s)                       │
├─────────────────────────────────────────────────┤
│  Layer 2: 单股风控 (Route 参数)                  │
│  - max_position_pct (单股仓位上限)                │
│  - stop_loss_pct (止损比例)                      │
│  - daily_loss_circuit_pct (日亏损熔断)            │
├─────────────────────────────────────────────────┤
│  Layer 3: 组合风控 (portfolio_rules)             │
│  - market_stoploss (大盘止损)                    │
│  - total_position_cap (总仓上限)                 │
│  - priority 订单优先级排序                        │
├─────────────────────────────────────────────────┤
│  Layer 4: 熔断机制                               │
│  - 当日累计亏损超阈值 → 全部降级 advise           │
│  - 收盘后自动重置                                 │
├─────────────────────────────────────────────────┤
│  Layer 5: Kris 风控参考                         │
│  - 云端同步的风控配置 (max_position/max_single)   │
│  - AI 出方案时的约束条件                          │
└─────────────────────────────────────────────────┘
```

### 2.2 熔断机制

| 触发条件 | 效果 | 重置时机 |
|---------|------|---------|
| 单日亏损超 daily_loss_circuit_pct | routes 全部降级 advise | 收盘后自动重置 |
| 大盘指数跌幅超阈值 | 拦截所有买入 | 次日自动解除 |
| 飞书 LLM 判官连续失败 N 次 | 暂停判官 M 秒 | 自动冷却后恢复 |

### 2.3 Kris 风控配置

```json
{
  "max_position": 0.8,       // 总仓位上限
  "max_single": 0.15,        // 单股仓位上限
  "stop_loss": 0.08          // 默认止损
}
```

### 2.4 大盘止损逻辑

```
1. 拉 HS300 近 N 日 K 线 (默认 5 日)
2. 计算累计涨跌幅
3. 累计跌幅 >= threshold_pct (默认 -8%) → 触发
4. 触发后: 拦截所有买入信号，仅允许卖出
```

### 2.5 总仓位上限逻辑

```
1. 计算当前持仓市值 / 总资产
2. 加上本批买入后是否 > total_position_cap (默认 90%)
3. 超出 → 按优先级 (priority × attached_at) 排序
4. 砍掉低优先级的买入订单
```

### 2.6 组合级规则配置

```json
// ~/.qtrader/portfolio_rules.json
{
  "market_stoploss": {
    "enabled": true,
    "index_code": "000300.SH",
    "lookback_days": 5,
    "threshold_pct": -8.0
  },
  "total_position_cap": 0.9,
  "allow_intraday_auto_order": true
}
```

---

## 3. 认证与权限

### 3.1 JWT 架构

```
5011 (api_server) ← 签发 + 验证 JWT
5858 (本地服务)    ← 不透验签，只解析 payload
```

### 3.2 Token 获取优先级

```
HTTP 请求上下文:
  1. Authorization: Bearer <jwt> (请求头)
  2. → 没有则 401

Daemon 线程上下文:
  1. 环境变量 QTRADER_AUTH_TOKEN
  2. ~/.qtrader/auth_token 文件
```

### 3.3 JWT 校验规则

- 三段 base64url 用 `.` 分隔
- 第一段以 `ey` 开头 (base64 编码的 `{`)
- 不验签 (trust localhost)

### 3.4 IM 渠道能力位

| 能力位 | 说明 | 默认值 |
|--------|------|--------|
| `qmt_trade` | IM 渠道下单权限 | false |
| `plan_write` | IM 渠道修改交易计划 | false |
| `web_search` | 联网搜索 | true |

---

## 4. 本地数据库

> **存储现状提示（2026-08-05）**：下述表清单为原 QTrader 本地库设计参考。项目存储已**统一 MySQL QTrader 库**（见 §4.4），本节原表设计仅作历史参考。

### 4.1 数据库文件

```
~/.qtrader/users/<user_id>/<mode>/data/local.db
```

### 4.2 数据表清单

| 表名 | 说明 | 模式 |
|------|------|------|
| `plan_reviews` | AI 盘后复盘记录 | live/sim |
| `live_trades` | 实盘成交历史 | live |
| `live_tasks` | 实盘策略汇总 | live |
| `live_daily_pnl` | 实盘每日 P&L | live |
| `sim_trades` | 模拟盘成交历史 | sim |
| `sim_daily_nav` | 模拟盘每日净值 | sim |
| `pending_orders` | 待执行订单 | live+sim |
| `archivist_actions` | 归档判官操作记录 | live+sim |
| `qmt_trades_archive` | QMT 全量成交流水 | account 级 |
| `position_cost_overrides` | 持仓成本覆盖 | account 级 |

### 4.3 关键 Schema

```sql
-- 实盘成交
CREATE TABLE live_trades (
    id INT AUTO_INCREMENT PRIMARY KEY,
    strategy_key VARCHAR(50) NOT NULL, stock_code VARCHAR(20) NOT NULL, stock_name VARCHAR(50),
    side VARCHAR(10) NOT NULL, qty INT NOT NULL,
    signal_price DECIMAL(14,4), fill_price DECIMAL(14,4),
    signal_at DATETIME, placed_at DATETIME, filled_at DATETIME,
    qmt_order_id VARCHAR(50), status VARCHAR(20) DEFAULT 'submitted',
    commission DECIMAL(14,4), realized_pnl DECIMAL(14,4)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 实盘策略汇总
CREATE TABLE live_tasks (
    strategy_key VARCHAR(50) PRIMARY KEY,
    started_at DATETIME, total_trades INT DEFAULT 0,
    win_trades INT DEFAULT 0, realized_pnl DECIMAL(14,4) DEFAULT 0
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- AI 计划复盘
CREATE TABLE plan_reviews (
    id INT AUTO_INCREMENT PRIMARY KEY,
    review_date DATE, stock_code VARCHAR(20), stock_name VARCHAR(50),
    verdict VARCHAR(50), summary TEXT, reasons_json TEXT,
    suggested_action VARCHAR(100), created_at DATETIME
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 模拟盘净值
CREATE TABLE sim_daily_nav (
    id INT AUTO_INCREMENT PRIMARY KEY,
    trade_date DATE, total_asset DECIMAL(14,2), cash DECIMAL(14,2), market_value DECIMAL(14,2)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 账户级成交归档 (跨日累计)
CREATE TABLE qmt_trades_archive (
    traded_id VARCHAR(50) PRIMARY KEY,
    order_id VARCHAR(50), stock_code VARCHAR(20), side VARCHAR(10),
    traded_price DECIMAL(14,4), traded_volume INT,
    traded_amount DECIMAL(20,2), traded_time DATETIME
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 持仓成本覆盖
CREATE TABLE position_cost_overrides (
    stock_code VARCHAR(20) PRIMARY KEY,
    cost_price DECIMAL(14,4), note TEXT, updated_at DATETIME
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

### 4.4 MySQL 数据持久化（已统一）

**背景**：项目引入本机 MySQL 8.0.46（`<MySQL安装目录>`）作为高容量行情/财务数据的存储，建表脚本在 `Mysql/QTrader.sql`。

**已实现（2026-08-01）**：

- MySQL 库 `QTrader` 已建，5 张表：`trade_stock_daily` / `trade_stock_news` / `trade_stock_financial` / `trade_report_consensus` / `trade_calendar_event`。（`trade_macro_indicator` / `trade_rate_daily` 为参考代码 CASE-3 预建的宽表/日频表，**从未使用**，2026-08-06 已 DROP，宏观数据统一走长表 `macro_indicators`，见 15-宏观数据采集SPEC）
- QMT 采集脚本 `qmt_collect/`（大QMT内置策略版，GBK 编码 `#coding:gbk`，在 QMT 策略编辑器运行）：
  - `qmt_daily_kline_collect.py`：行情日K线 → `trade_stock_daily`（每天 15:30 增量；首轮已全量入库约 18.8 万行，2023-2026）。
  - `qmt_financial_collect.py`：财务数据 → `trade_stock_financial`（每天 15:40 增量，按报告期判断）。
- 采集连接配置：`qmt_collect/db_config.py` + `.env`（前缀 `QTRADER_SQL_*`，仅依赖 pymysql；QMT 内置 Python 3.6 已补装 pymysql）。
- 行情策略采用延迟加载 `db_config`（顶层 import 失败会导致 init 永不执行），并写日志文件 `qmt_log.txt`。
- 新闻链路（2026-08-03）：`trade_stock_news` 补 LLM 副产物字段（`sentiment_reason`/`related_stocks`/`related_sectors`/`analyzed_at`）+ 去重唯一键 `source_url` 后重建；SQLite `news` 577 行已迁移至 MySQL。采集与精析均走 MySQL：个股详情页 `/news` 查库、`/news/fetch` 按需增量（先查库展示 + 并行东财 API，关键词打标）；`news_collector.py` 改为**每日 15:30 全市场 ~5200 只 8 线程并行采集**（限速防反爬）；`news_analyzer.py` 分层精析——关键词打标全量免费，LLM 只精析持仓股/重要(is_important=1)新闻写回 MySQL。股票名称获取独立于数据源（东财 suggest 接口，代码↔名称双向），读写封装于 `client/services/news_storage.py`。
- 财务链路（2026-08-03）：`trade_stock_financial` 合并字段（补 SQLite 独有列 `report_type`/`bps`/`ocfps`/`fetched_at`，唯一键仍 `(stock_code, report_date)`）；`DataSource` 接口加 `collect_financial`，双源采集统一写 MySQL——`FinancialDataCollector`（miniQMT xtdata 直连）/ `QmtHttpSource.collect_financial`（HTTP 桥接 `/api/xtdata/financial_data`），共享 `client/services/financial_storage.py` 解析/入库；`get_financial_data` 改读 MySQL；SQLite `stock_financial` 存量经 `demo/migrate_financial_to_mysql.py` 迁移（ALTER 补列 + 幂等写入，`data_source='sqlite'`）。

**已迁移（2026-08-05）**：`local_db` 全部业务表 SQLite → MySQL 完成，项目存储统一 MySQL QTrader 库。

- `client/services/local_db.py` 重写为 MySQL（pymysql）后端，保持 `get_db` / `execute` / `execute_update` 接口，新增 `execute_many` 批量写入；连接复用 `qmt_collect/db_config.get_connection()`。
- 7 张业务表（`pending_orders` / `plan_reviews` / `archivist_actions` / `market_sentiment_history` / `macro_indicators` / `strategy_signals_cache` / `order_proposals`）在 QTrader 库建表（DDL 见 `Mysql/QTrader.sql`），存量 1534 行经 `demo/archived_migrations/migrate_localdb_to_mysql.py` 迁移。
- 全部调用方 SQL MySQL 化：占位符 `?`→`%s`、`ON CONFLICT`→`ON DUPLICATE KEY`、`INSERT OR REPLACE`→`REPLACE INTO`、`datetime('now','localtime')`→`NOW()`、`date('now')`→`CURDATE()`；`strategy_signals_cache.signal` 为 MySQL 保留字使用反引号。
- 既有迁移历史工具归档至 `demo/archived_migrations/`（news / financial / localdb 迁移脚本）。

---

## 5. JSON 配置文件

### 5.1 QMT 状态 (qmt_status.json)

```json
{
  "connected": true,
  "account": { "total_asset": 1000000.00, "cash": 500000.00, "market_value": 500000.00, "frozen_cash": 0 },
  "positions": [
    { "stock_code": "600519.SH", "stock_name": "贵州茅台",
      "volume": 100, "can_use_volume": 100, "avg_cost": 1400.00,
      "last_price": 1417.49, "market_value": 141749.00,
      "profit": 1749.00, "profit_ratio": 0.0125 }
  ],
  "snapshot_time": "2026-07-01T15:30:00",
  "snapshot_date": "2026-07-01"
}
```

### 5.2 路由配置 (routes.json)

```json
{
  "schema_version": 1,
  "updated_at": "2026-07-01T15:30:00",
  "routes": {
    "600519.SH": {
      "stock_code": "600519.SH", "stock_name": "贵州茅台",
      "strategy_key": "macd-12-26-9", "mode": "auto",
      "max_position_pct": 0.15, "stop_loss_pct": 0.08,
      "daily_loss_circuit_pct": 0.05,
      "custom_params": {}, "priority": 5,
      "order_price": "limit_signal", "limit_offset_pct": 0.01,
      "locked_version": "v1", "attached_at": "2026-07-01T10:00:00"
    }
  }
}
```

### 5.3 全局设置 (settings.json)

```json
{
  "dataSource": "local",
  "miniQmtDir": "D:/QMT/program",
  "qmtAccountId": "123456",
  "trade": { "aiOrderMode": "direct" },
  "archivistReviewMode": "auto",
  "tagDictionary": { "dimensions": [...] }
}
```

### 5.4 交易费率配置 (settings.yaml trade 节)

```yaml
trade:
  ai_order_mode: confirm
  default_mode: sim
  commission_rate: 0.00028     # 佣金费率 万2.8（双向）
  min_commission: 5.0           # 最低佣金 5元
  stamp_tax_rate: 0.0005        # 印花税 千0.5（仅卖出，2023.8.28 起减半）
  transfer_fee_rate: 0.00001    # 过户费 万0.1（双向）
```

#### 费率作用范围

- `TradeService._calc_fee_estimate()`: 返回 buy_fee / sell_fee / total_fee / profit_after_fee
- `get_positions()`: 每只持仓增加 fee 字段（不修改原有 profit 字段）
- `get_portfolio_summary()`: 汇总 total_fees / total_profit_after_fee / fee_rates
- 今日新买入股票的 `today_profit` 自动扣除买入佣金（QMT 均价不含费用）
- 前端通过 `profit_after_fee` / `total_fees` 等字段展示（现有 profit 字段完全兼容）

---

## 6. QMT 同步模块

### 6.1 同步内容

| 内容 | 频率 | 说明 |
|------|------|------|
| 账户资产 | 周期性 | 总资产/现金/持仓市值 |
| 持仓明细 | 周期性 | 持仓数量/成本/市价 |
| 成交归档 | 每日 | miniQMT 全量成交流水 |
| 港股汇率 | 24h 缓存 | akshare 中行外汇牌价 |

### 6.2 港股特殊处理

- 后缀归一：`.HGT`/`.SGT` → `.HK`
- 成本计算：移动加权均价 (从成交归档推算)
- 汇率换算：akshare → HKDCNY 汇率缓存

### 6.3 进程存活检测

通过 Windows `tasklist` 检测 `XtMiniQmt.exe` 进程是否存在。

---

## 7. 版本管理

- 版本号唯一定义在 `client/version.py`
- 升级流程：检测 → 下载 (SSE 流式) → 校验 sha256 → 解压替换 → 重启
- 5858 转发 5011 时自动添加 `X-Client-Version` header

---

## 8. 验收标准

- [ ] 五层风控体系逐层生效
- [ ] 熔断触发后 routes 降级为 advise
- [ ] 大盘止损正确拦截买入信号
- [ ] 数据库 WAL 模式启用，支持并发读
- [ ] JSON 原子写入 (tmp 文件 + replace)
- [ ] JWT 解析不验签，支持 daemon 线程认证
- [ ] QMT 同步进程存活检测正确

---

## 9. 实现锚点

- 组合风控：`client/live_trading/portfolio_rules.py`
- 状态存储：`client/live_trading/state_store.py`
- 本地数据库：`client/local_api/local_db.py`
- 路由存储：`client/live_trading/routes_store.py`
- QMT 同步：`client/local_api/qmt_sync.py`
- 认证本地：`client/local_api/auth_local.py`
- 版本管理：`client/version.py`

---

## 10. 变更记录

| 日期 | 改了什么 |
|------|---------|
| 2026-08-06 | 清理废弃宏观表：`trade_macro_indicator` / `trade_rate_daily`（CASE-3 参考设计，从未使用，0 行）已 DROP；QTrader.sql 移除建表语句；§4.4 表清单同步为 5 张，宏观数据统一走长表 `macro_indicators` |
| 2026-05-03 | mode 隔离 / trailing stop V3 |
| 2026-05-09 | routes_store 合并 |
| 2026-05-17 | JWT 安全加固 / 市场快照改进 |
| 2026-05-21 | multi-account 重构 |
| 2026-08-01 | 新增 MySQL QTrader 库 + QMT 采集（`qmt_collect/` 行情/财务入 `trade_stock_daily` / `trade_stock_financial`）；SQLite→MySQL 迁移计划（观望中，见 §4.4） |
| 2026-08-03 | 财务链路迁 MySQL：`trade_stock_financial` 合并字段（补 `report_type/bps/ocfps/fetched_at`）；`DataSource.collect_financial` 双源采集（miniQMT 直连 + QMT HTTP 桥接）统一写 MySQL，读写封装 `client/services/financial_storage.py`；`get_financial_data` 改读 MySQL；SQLite `stock_financial` 存量经 `demo/migrate_financial_to_mysql.py` 迁移 |
| 2026-08-03 | 财务去重幂等：清理 2781 行逐日重复垃圾（`demo/clean_financial_dups.py` 只保留标准季度末 03-31/06-30/09-30/12-31）；`qmt_financial_collect.py` 修复为仅写标准报告期防增量；修复迁移脚本参数顺序 bug 并恢复 585 条 sqlite 行字段错位 |
| 2026-08-03 | 财务全市场定时采集（双源）：`DataSource.collect_all_financial` 按激活源分发（miniqmt xtdata 批量 / qmt_http HTTP 分批），`financial_collector.py` 守护线程每日 15:40 自动采集全市场财务入 MySQL；新增 `/api/local/market/financial/collect-all` 手动触发接口供首轮全量（后台线程 + 防重入） |
| 2026-08-03 | qmt_http 财务改走大QMT ContextInfo（两版兼容）：大QMT内置 xtdata 无数据服务（需 miniQMT），`QmtHttpSource` 改调 `/api/data/financial_data`；新版 `get_raw_financial_data` 报告期结构直接入库，旧版逐日快照由 `parse_contextinfo_financial` 值突变归集 |
| 2026-05-28 | 港股成本修正 |
