# 宏观数据采集 SPEC

- **状态**：implemented
- **领域（feature-domain）**：market-data
- **更新于**：2026-11-14
- **负责人**：QTrader

> 参考实现：`本地参考资料（路径略）`（AkShare 宏观指标 → MySQL）
>
> 本 spec 是 [05-行情数据与交易计划SPEC.md](<../archived (已归档)/deprecated (废弃)/05-行情数据与交易计划SPEC.md>) §17「宏观经济数据采集」的落地细化并**独立成文**：采集 CPI/PPI/PMI/M2/社融/LPR/中美10年国债 9 项指标，幂等入 MySQL `macro_indicators` 长表，作为 AI 盘后分析与行情回答的宏观上下文。

---

## 1. 背景 / 目标

AI 助手无法获取宏观经济数据（CPI/PMI/M2/LPR），回答"当前市场环境怎么样"时缺少宏观背景。需要把宏观经济关键指标采集入库，供 AI 市场判断与行情分析使用。

参考代码已验证可行链路：

```
央行社融月表 + AkShare 6 类接口
  → 月度指标按月、国债收益率按实际观测日
  → 幂等写入 MySQL（ON DUPLICATE KEY UPDATE，同指标同期间更新）
```

本 spec 将参考代码的采集逻辑**项目化**：数据模型由参考代码的"宽表 + 日频表"改为单一**长表** `macro_indicators`（长表便于新增指标、指标-期间唯一键天然幂等），接入统一采集调度（A 股交易日 18:30）、注册 AI 工具 `get_macro_indicators`，并提供查询 / 手动采集 API。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 数据来源

| 指标 | indicator | 数据源 | 更新频率 | 单位 |
|------|-----------|--------|---------|------|
| CPI（居民消费价格指数）同比 | `cpi` | AkShare `macro_china_cpi()` | 月频，每月 9 日左右 | % |
| PPI（工业生产者出厂价格指数）同比 | `ppi` | AkShare `macro_china_ppi()` | 月频，每月 9 日左右 | % |
| PMI（制造业采购经理指数） | `pmi` | AkShare `macro_china_pmi()` | 月频，每月 1 日左右 | 指数点（`unit=""`） |
| M2 同比增速 | `m2` | AkShare `macro_china_supply_of_money()` | 月频，每月 10-15 日 | % |
| 社会融资规模增量 | `social_financing` | 中国人民银行年度统计索引中的社会融资规模增量月表 | 月频 | 亿元 |
| LPR（1 年期） | `lpr_1y` | AkShare `macro_china_lpr()` | 月频，每月 20 日 | % |
| LPR（5 年期） | `lpr_5y` | AkShare `macro_china_lpr()` | 月频，每月 20 日 | % |
| 中国 10 年期国债收益率 | `bond_cn_10y` | AkShare `bond_zh_us_rate()` | 日频 | % |
| 美国 10 年期国债收益率 | `bond_us_10y` | AkShare `bond_zh_us_rate()` | 日频 | % |

### 2.2 数据模型（MySQL `macro_indicators`）

建表语句见 `Mysql/QTrader.sql`（已存在，字段齐全）。

| 字段 | 语义 | 说明 |
|------|------|------|
| `indicator` | 指标名 | cpi / ppi / pmi / m2 / social_financing / lpr_1y / lpr_5y / bond_cn_10y / bond_us_10y |
| `value` | 指标值 | DECIMAL(14,4) |
| `unit` | 单位 | `%` / `亿元` / `""`（PMI 指数点），默认 `%` |
| `period` | 数据所属期间 | VARCHAR(10)：月度指标 `YYYY-MM`，国债新采集记录 `YYYY-MM-DD` |
| `published_at` | 实际发布日期 | 预留，当前采集未填充 |
| `fetched_at` | 采集时间 | 自动，用于"当日已采集"判定 |

**唯一键**：`UNIQUE KEY idx_macro_indicator_period (indicator, period)` —— 同一指标同一期间只保留一条记录，重复采集 `ON DUPLICATE KEY UPDATE` 更新（幂等，不产生冗余行）。

> **与参考代码的数据模型差异**：参考代码拆两张表——月度宽表 `trade_macro_indicator`（一行 = 一个月所有指标）+ 日频表 `trade_rate_daily`（国债逐日）。本项目统一为单一**长表** `macro_indicators`：每行一个指标-期间，新增指标无需 ALTER，唯一键天然防重复。

### 2.3 采集与解析（`MacroDataCollector`）

每项指标一个 `collect_*` 方法，均使用两套内部工具解析：

- `_find_col(cols, *keys)`：按子串组合匹配列名（AkShare 接口列名随版本漂移，不硬编码列名）。
  - CPI：含 `全国` + `同比`；PPI：含 `同比`；PMI：含 `制造业` + `指数`；M2：含 `M2` + `同比`；国债：列名以 `10年` 结尾且含 `中国` / `美国`。
- `_normalize_period(text)`：期间统一为 `YYYY-MM`，支持 `2026年06月份` / `2026.6` / `201501` / `2026-06` 等格式。
- `_num(value)`：安全转 float，NaN/None/非数字返回 None（`published_at` 逻辑为空，不因缺值丢行）。

各指标解析要点：

| 指标 | 解析 |
|------|------|
| CPI/PPI | 月份列 → period，同比列 → value，缺失丢弃 |
| PMI | 月份列 → period，制造业指数列 → value（指数点，`unit=""`） |
| M2 | 统计时间列 → period，M2 同比列 → value |
| 社融 | 从年度索引定位最新版增量 HTML 表；按月读取当月增量（亿元），跳过未发布空行。一月读取上一年度以补齐十二月，二月起读取当年。无有效数据报错，不切回旧源。 |
| LPR | `TRADE_DATE` 前 7 位 → period，`LPR1Y` / `LPR5Y` 分别入库；**倒序遍历**（`df.iloc[::-1]`）从最新往旧找，1Y/5Y 均有值即停止——只入库最新一期 LPR |
| 国债 | `bond_zh_us_rate()` 中美分别取各自最新有效值和数据日期；历史月记录保留，新采记录按日累积，不自动回填既有逐日历史。 |

### 2.4 写入（幂等）

```sql
INSERT INTO macro_indicators (indicator, value, unit, period) VALUES (%s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
value=VALUES(value), unit=VALUES(unit), fetched_at=NOW()
```

- 同指标同期间重复采集更新 value/unit/fetched_at，不产生重复行。
- 连接复用 `local_db.get_db("live")`（pymysql，与项目统一）。

### 2.5 采集调度

调度由 `collection_schedule.py` 和 APScheduler 管理：A 股交易日北京时间 18:30 尝试采集，避开已观察到的当日发布日期晚于 09:00 的问题。进程关闭期间错过触发时，可在数据中心手动运行；手动运行不限制交易日。
手动、定时与兼容地址共用 `macro` 任务、停止请求及采集历史。每类没有可入库数据或抛错，结果记为 `-1` 并继续其余分类；整轮记录失败项和原因。

### 2.6 查询 API 与 AI 工具

```
GET  /api/local/market/macro?indicator=cpi&limit=3   # 查询（indicator 可选，limit 默认1/上限30）
POST /api/local/tasks/macro/trigger                 # 手动触发，由统一任务在后台执行
POST /api/local/market/macro/collect                # 旧入口兼容，走同一任务
```

- **查询**：`GET /macro` → `get_macro_indicators`。指定指标时按期间逆序返回；未指定时返回每个指标各自最新一期。
- **数据中心**：`/data-center?dataset=macro` 可启动或停止采集，展示九个指标各自最新日期和值、采集计划、结果和失败原因；结束后刷新库存。缺口提醒链接到该分类。总览的任务运行状态不能代表每个指标都已更新。
- **AI 工具** `get_macro_indicators`（注册于 `market_tools.py` TOOLS 列表）：
  - `indicator`：指标名（可选），不传返回全部指标最新值
  - `limit`：每个指标返回的最新记录数，默认 1
  - 适合回答"现在通胀环境怎么样""市场流动性宽松吗""当前利率环境如何"。

### 2.7 已知边界 / 现状锁住点

- **LPR**：只追踪最新报价，不自动回填全部历史。
- **`published_at` 未填充**：表预留字段，当前采集流程不写入，不影响查询与 AI 使用。

## 3. 验收标准

- [x] 采集：9 项指标（CPI/PPI/PMI/M2/社融/LPR 1Y/5Y/中美 10 年国债）从央行月表和 AkShare 采集，月度指标存月份，国债存观测日，单位正确（PMI 指数点、社融亿元、其余 %）。
- [x] 幂等：同 `(indicator, period)` 重复采集不产生重复行，value/unit/fetched_at 更新为最新。
- [x] 定时：统一任务于 A 股交易日 18:30 触发，和手动采集防重入。
- [x] 查询 API：`GET /macro` 支持指标过滤 + limit；不传指标返回全部指标最新一期（按 `MAX(period)`，非最早行）。
- [x] 手动采集：数据中心复用任务启动、停止和历史；单类异常或返回零条均可在采集记录中查看。
- [x] AI 工具：`get_macro_indicators` 注册，可回答通胀环境 / 流动性 / 利率环境类问题。
- [x] 测试：`tests/test_macro_collector.py` mock akshare 接口的采集解析 / 幂等写入 / collect_all 容错用例。
- [x] 文档：本 spec、spec/README.md 索引同步。

## 4. 实现锚点

- **参考代码**：`本地参考资料（路径略）` — `fetch_cpi/ppi/pmi/m2/shrzgm/lpr/bond_yield` + `merge_and_save`（宽表）
- **采集器**：`client/services/macro_collector.py` — `MacroDataCollector`（`collect_cpi` / `collect_ppi` / `collect_pmi` / `collect_m2` / `collect_social_financing` / `collect_lpr` / `collect_bond_yield` / `collect_all` / `_insert` / `_normalize_period` / `_find_col` / `_num`）
- **定时调度**：`client/services/collection_schedule.py` / `task_scheduler.py` / `task_registry.py`
- **API**：`client/app/market_api.py` — `macro_indicators`（GET /macro）/ `macro_collect`（POST /macro/collect）
- **AI 工具**：`client/tools/market_tools.py` — `get_macro_indicators`（TOOLS 注册）
- **建表**：`Mysql/QTrader.sql` → `macro_indicators`
- **测试**：`tests/test_macro_collector.py`；`tests/test_local_db.py`（表名清单含 `macro_indicators`）

## 5. 兼容性影响

- **表结构**：`macro_indicators` 为独立新表，字段齐全，无 DDL 变更。
- **兼容**：保留已有查询与手动地址；旧手动地址改为返回统一任务触发结果。国债原月度记录不删除，按期间取最新值兼容新日度记录。
- **数据模型**：与参考代码的宽表方案不共存——本项目自 2026-07-31 起以长表 `macro_indicators` 为唯一存储；参考代码预建的 `trade_macro_indicator` / `trade_rate_daily` 表从未使用，2026-08-06 已从数据库与 QTrader.sql 删除。
- **AI 行为**：`get_macro_indicators` 新增工具，AI 回答宏观问题时多一个可调用数据源，不改变既有工具行为。

## 6. 变更记录

| 日期 | 改了什么 | 关联 |
|------|---------|------|
| 2026-07-31 | 实现 §17：`MacroDataCollector`（AkShare）采集 9 项指标幂等入 MySQL `macro_indicators` 长表；注册 AI 工具 `get_macro_indicators`；`/macro` 查询 + `/macro/collect` 采集路由 | 05 spec §17 |
| 2026-07-31 | 修复"全部最新一期"误取最早行：按 `(indicator, period) IN (SELECT indicator, MAX(period) GROUP BY indicator)` 取每组最新 | 05 spec §17 |
| 2026-07-31 | §17.3 采集调度：`server.py` 新增 `_macro_collect_loop()` 守护线程，工作日 09:00~09:10 触发 `collect_all()`（当日已采跳过、加锁防并发） | 05 spec §17 |
| 2026-08-06 | 从 05 spec §17 独立成文：新增本 spec（15-宏观数据采集SPEC），记录数据模型与参考代码差异、现状锁住点（测试待补 / 无前端卡片 / 社融无 TLS 兜底 / LPR 与国债仅存最新） | 05 spec §17 |
| 2026-08-06 | 清理废弃预建表：`trade_macro_indicator` / `trade_rate_daily`（CASE-3 参考设计，从未使用，0 行）已 DROP，QTrader.sql 移除建表，06 spec §4.4 表清单同步为 5 张 | 06 spec §4.4 |
| 2026-11-14 | 生产库补 5–10 月社融与 10 月 M2；社融改央行月表，国债保留各自观测日；18:30 自动采集并迁入数据中心 | Spec 47 |
