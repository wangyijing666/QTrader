# QMT HTTP API 数据源接入 SPEC

- **状态**：archived（deprecated，2026-11-02 归档）
- **领域**：market-data, execution
- **更新于**：2026-11-02

> **归档说明（2026-11-02）**：用户决策删除 QMT HTTP 通道，行情/账户能力全量迁移到
> 共享内存数据源，相关代码与配置已移除；本 spec 仅作历史记录。当前实现见
> `implemented (已实现)/105-QMT共享内存数据源SPEC.md`。
>
> **历史说明**：miniQMT 直连已被券商下线，客户端 xtquant 代码全部删除；
> **qmt_http 现为唯一数据源**。本 spec 正文保留双源时代的对比表作为历史记录，
> 仅 qmt_http 一侧实现仍然有效。

---

## 1. 背景与目标

### 1.1 动机

项目已有一套基于 **miniQMT（xtquant 直连）** 的数据源，通过 xtdata 获取行情、XtQuantTrader 进行交易。该方案强依赖 xtquant SDK 的本地进程通信。

通过 `CY_QMT_API.py` 在 QMT 内置 Python 中启动 HTTP 服务，将 QMT 内部 API 暴露为 REST 接口，实现**第二套数据源**：

| 维度 | miniQMT 直连 | QMT HTTP API |
|------|-------------|--------------|
| 通信方式 | 本地 IPC（端口 58610） | HTTP REST（端口 15588） |
| 依赖 | xtquant SDK | 无（仅 urllib） |
| 数据来源 | XtItClient.exe 数据服务 | QMT 内置 Python ContextInfo |
| 部署 | .venv 必须安装 xtquant | 任何语言/环境均可调用 |
| 场景 | 本地策略运算、高频行情 | 远程访问、跨语言调用 |

### 1.2 设计约束

- **唯一激活**：每次只能选择一个数据源激活，不能同时连接两个
- **功能对齐**：两数据源功能完全对齐，选择哪个源就用哪个源的全部能力
- **无降级**：不存在隐式回退或静默切换

---

## 2. 架构设计

### 2.1 整体架构

```
业务层（api / tools）
  │
  │  DataSourceManager.get_active().get_xxx(...)
  │  只调这一个入口，不关心当前激活什么源
  ▼
┌──────────────────────────────────────┐
│            DataSourceManager         │
│                                      │
│   active: "miniqmt" | "qmt_http"    │
│                                      │
│   get_active() → DataSource 实例     │
│   switch(name)  → 切换激活源         │
└──────────────┬───────────────────────┘
               │
    ┌──────────┴──────────┐
    ▼                     ▼
┌────────────┐   ┌──────────────┐
│MiniQmtSrc │   │QmtHttpSrc   │
│(xtdata+   │   │(HTTP POST   │
│XtQuantTrader)│ │CY_QMT_API) │
└────────────┘   └──────────────┘
    功能对齐，独立完成全部能力
```

### 2.2 核心契约：DataSource 接口

```python
class DataSource(ABC):
    """数据源抽象基类 — 纯接口契约"""

    # ── 连接管理 ──
    @abstractmethod
    def check_connection(self) -> bool: ...
    def ensure_connected(self) -> bool: ...
    def close(self): ...

    # ── 行情 ──
    @abstractmethod
    def get_realtime_quote(self, code: str) -> Optional[dict]: ...
    def get_realtime_quotes(self, codes: list[str]) -> dict[str, dict]: ...
    def get_kline(self, code: str, period="1d", count=100) -> Optional[dict]: ...
    def get_intraday(self, code: str) -> Optional[dict]: ...
    def get_stock_name(self, code: str) -> Optional[str]: ...
    def get_5day_intraday(self, code: str) -> Optional[dict]: ...
    def get_market_overview(self) -> Optional[dict]: ...
    def get_limit_up_down_stats(self) -> Optional[dict]: ...

    # ── 账户 ──
    @abstractmethod
    def get_account_info(self) -> Optional[dict]: ...
    @abstractmethod
    def get_positions(self) -> list[dict]: ...
    def get_portfolio_summary(self) -> Optional[dict]: ...
    # 今日盈亏口径（qmt_http 源）：按当日成交明细分段——
    #   昨日持仓（卖出 + 剩余持有）按昨收波动：(卖均价/现价 - 昨收)×数量
    #   今日买入（加仓）按买入成本：(现价 - 买入均价)×数量
    # 已清仓判断：不在当前持仓的当日成交视为卖出（A股 T+1），补充为 positions 中 is_closed=True 的行

    # ── 交易 ──
    @abstractmethod
    def place_order(self, code, side, qty, price=0, name="") -> Optional[dict]: ...
    @abstractmethod
    def cancel_order(self, order_id: str) -> bool: ...
    def get_orders(self) -> list[dict]: ...
    def get_deals(self) -> list[dict]: ...
```

两层方法设计：
- `@abstractmethod` — 两源实现差异大，必须各自独立实现（行情实时报价、账户、交易）
- 非 abstract — 两源可通过相同方式实现，基类提供默认返回即可（分时/5日分时/概览等默认返回 None，**但当前两源全部覆盖，不存在 None 场景**）

### 2.3 激活态管理：DataSourceManager

```python
DataSourceManager（单例）
  ├── active: str                  ← "miniqmt" | "qmt_http"
  ├── _current: DataSource         ← 当前激活的源实例
  ├── switch(name)                 ← close 旧源 → create 新源
  └── get_active() → DataSource    ← 返回裸源实例，无包装无降级
```

切换流程：
1. 关闭旧激活源（释放连接资源）
2. 根据 `name` 创建新激活源实例
3. 返回该实例

### 2.4 配置模型

```yaml
data_source:
  active: miniqmt              # miniqmt | qmt_http，二选一
  miniqmt:
    dir: F:/miniQMT/userdata_mini/<券商>QMT交易端
    account_id: <your_account_id>
  qmt_http:
    base_url: http://127.0.0.1:15588
    token: <your_bridge_token>
    account_id: <your_account_id>
```

> 六轮 P0-6（2026-09-23）：本文档原示例写入了**真实资金账号与桥接 token**，
> 已替换为占位符。凭据请放在 `client/settings.yaml`（已 gitignore）或
> `qmt_collect/.env`，**不要**写进任何受 git 跟踪的文件。

---

## 3. 数据源实现

### 3.1 MiniQmtSource（xtdata 直连）

| 能力 | 实现方式 |
|------|---------|
| 行情 | xtdata.get_full_tick / get_market_data |
| 交易 | XtQuantTrader (query_stock_asset / order_stock / ...) |
| 连接 | XtQuantTrader.connect() + 心跳重连 |
| 代码结构 | 委托现有 `market_service.py` + `trade_service.py` |

### 3.2 QmtHttpSource（HTTP 桥接）

| 能力 | HTTP 端点 | 说明 |
|------|----------|------|
| 实时行情 | `POST /api/data/full_tick` | 支持单只和批量 |
| K 线 | `POST /api/data/history_data` | 日/周/月等周期 |
| 今日分时 | `POST /api/data/market_data_ex`（period=1m） | 分钟 K 线拼接分时；非交易日（周末/节假日）回退最近交易日；返回 `seed_prices`（MACD 种子）；**批量聚合 `get_intraday_batch`**：1 次 `market_data_ex`（股票列表）+ 1 次 `full_tick`（股票列表）返回 N 只完整分时，替代逐只 2N 次调用（QMT 桥接单线程泵串行，列表调用是批量场景唯一正确加速方式） |
| 5 日分时 | `POST /api/data/history_data?period=1m&count=1500` | 多日分钟 K 线分组叠加 |
| 股票名称 | `POST /api/data/stock_name` | ContextInfo 原生 |
| 板块成分股 | `POST /api/data/stock_list_in_sector` | 全市场代码列表 |
| 市场概览 | `POST /api/data/full_tick`（分批全市场） | 指数+涨跌分布 |
| 涨跌停统计 | `POST /api/data/full_tick`（分批全市场） | 全市场扫描+涨停计算；名称/连板/行业用批量并发拉取（行业本地 MySQL `trade_stock.industry` 优先、东财兜底、板块类型次兜底），避免逐只 HTTP 超时 |
| 账户资产 | `POST /api/money/total` + `/available` | 总资产+可用资金 |
| 持仓列表 | `POST /api/holding` | QMT 交易接口 |
| 委托查询 | `POST /api/order/status` | 今日委托（QMT 端返回 export_attrs 全属性含代码/名称；旧版精简字段时客户端用成交明细按委托号回填） |
| 成交查询 | `POST /api/order/deal` | 今日成交 |
| 买入 | `POST /api/order/buy` | 限价/市价 |
| 卖出 | `POST /api/order/sell` | 限价/市价 |
| 撤单 | `POST /api/order/cancel_all` | 全部撤单（可扩展按 ID） |
| 板块列表/成分股 | 东财行业缓存（复用 MarketService） | 行业板块名 + 成分股 |
| 板块行情聚合 | `POST /api/data/full_tick`（成分股） | 板块涨跌幅/涨跌家数/领涨领跌 |
| 板块排名 | `POST /api/data/full_tick`（全市场分批） | 板块涨跌幅排名 |
| 市场情绪 | `POST /api/data/full_tick`（全市场分批） | 综合情绪分 + 指标 |
| 板块情绪 | 板块聚合 → 情绪分 | 热点/冰点板块 |
| 情绪历史 | 本地 MySQL `market_sentiment_history` | 走势曲线数据 |
| 批量名称 | `POST /api/data/stock_name`（并发） | 板块成分股等批量取名 |

### 3.3 能力对比

| 方法 | MiniQmtSource | QmtHttpSource |
|------|--------------|---------------|
| `get_realtime_quote` | xtdata full_tick | HTTP full_tick |
| `get_kline` | xtdata market_data | HTTP history_data |
| `get_intraday` | xtdata 1m K 线 → 分时 | HTTP market_data_ex 1m → 分时 |
| `get_intraday_batch` | 无（miniQMT 已下线） | HTTP 聚合：1 次 market_data_ex（列表）+ 1 次 full_tick（列表）→ 组装 N 只分时，结构同 get_intraday（2026-08-25） |
| `get_5day_intraday` | xtdata 1m K 线 → 叠加 | HTTP history_data 1m → 叠加 |
| `get_market_overview` | xtdata 全市场快照 | HTTP full_tick 分批扫描 |
| `get_limit_up_down_stats` | xtdata 全市场快照 | HTTP full_tick 分批扫描 |
| `get_account_info` | XtQuantTrader | HTTP total/available |
| `get_positions` | XtQuantTrader | HTTP holding |
| `place_order` | XtQuantTrader | HTTP buy/sell |
| `cancel_order` | XtQuantTrader | HTTP cancel_all |
| `get_sector_list` / `get_sector_members` | xtdata 东财缓存 | 东财缓存（共享 JSON） |
| `get_sector_realtime_performance` | xtdata full_tick 聚合 | HTTP full_tick 聚合 |
| `get_all_sectors_performance` | xtdata full_tick 聚合 | HTTP full_tick 聚合 |
| `get_market_sentiment` | xtdata 全市场快照 | HTTP full_tick 分批 |
| `get_sector_sentiment` | 板块聚合 + 情绪分 | HTTP full_tick 聚合 |
| `get_sentiment_history` | MySQL | MySQL（共享） |
| `get_stock_names` | xtdata 批量 | HTTP 并发 |
| `search_stocks` | xtdata 全市场索引 | HTTP 代码直查 + 全市场索引(后台构建+本地持久化) |
| `get_today_orders` | XtQuantTrader | HTTP order/status |
| `get_batch_kline` | xtdata 批量 | HTTP 并发逐只 |
| 数据流向 | 本地 IPC → Python | Python → HTTP → QMT 内置 Python |

**两源功能完全对齐**，行为差异仅在于底层通信方式，对外返回的数据结构一致。

---

## 4. 业务层适配

业务层统一通过 `DataSourceManager.get_active()` 获取当前激活的数据源实例并调用，**不感知具体实现**。

| 层 | 修改方式 | 文件 |
|----|---------|------|
| 行情 API | 调 `_get_source().get_xxx()` | `market_api.py` |
| 账户 API | 调 `DataSourceManager().get_active()` | `account_api.py` |
| AI 工具(交易) | 同 DataSourceManager | `trade_tools.py` |
| AI 工具(行情) | 同 DataSourceManager | `market_tools.py` |
| 心跳线程 | 同 DataSourceManager | `server.py` |
| 设置页 | 提供数据源切换 UI | `SettingsPage.vue` |

---

## 5. 集成状态

### 已完成

| 阶段 | 内容 |
|------|------|
| 实验验证 | demo 46 个 HTTP 端点全部通过，连通 QMT 内置 Python |
| 抽象层 | DataSource 接口 + DataSourceManager 单例 |
| 源实现 | ~~MiniQmtSource（委托现有 services）~~（2026 已删除）+ QmtHttpSource（HTTP 桥接，唯一数据源，全方法已实现） |
| 配置切换 | settings.yaml + settings_api.py 数据源切换 API |
| 业务层 | 所有 API / AI 工具改为 DataSourceManager 入口 |
| 前端 | 设置页数据源切换 UI、搜索提示下拉 |
| 测试 | 单元测试 48 项全部通过 |
| 功能补齐 | get_intraday / get_5day_intraday / get_market_overview / get_limit_up_down_stats 全部通过 HTTP 实现 |
| 板块/情绪补齐 | get_sector_list / get_sector_members / get_sector_realtime_performance / get_all_sectors_performance / get_market_sentiment / get_sector_sentiment / get_sentiment_history 通过 HTTP 实现；market_api 板块端点统一走数据源抽象层 |
| 算法共享 | 情绪/板块聚合计算统一在 MarketService（compute_market_sentiment / compute_sector_performance / compute_sector_rankings / compute_sector_sentiment），两源只提供原始数据（tick/股本/涨跌停），算法唯一，结果一致 |
| Fallback | ~~5日分时 / K线 / 市场概览在 HTTP 数据不足时自动降级到 xtdata~~（2026 miniQMT 下线，降级逻辑随 miniqmt_source.py 删除） |
| ETF 支持 | 全市场扫描含 ETF 板块（涨跌分布、涨跌停统计） |
| 搜索 | 股票搜索抽象到 `DataSource.search_stocks`：qmt_http 走 HTTP 代码直查 + 全市场索引（后台线程构建 + 本地 JSON 持久化，共享 `_filter_search` 过滤逻辑）。~~miniqmt 走 xtdata 全市场索引~~（2026 已删除） |

---

## 6. 验收标准

- [x] 配置 `settings.yaml::data_source` 可读取和修改
- [x] 切换 `active` 后自动断开旧连接、建立新连接
- [x] `active = "qmt_http"` 时，全部功能通过 HTTP 返回正确数据
- [x] ~~`active = "miniqmt"` 时，行为与现有代码完全一致~~（2026 miniQMT 直连下线，验收项随源码删除作废）
- [x] 心跳线程根据当前数据源检测连接状态
- [x] QmtHttpSource 实现分时 / 5 日分时 / 市场概览 / 涨跌停
- [x] 全部 48 项测试通过

---

## 7. 实现锚点

| 文件 | 说明 |
|------|------|
| `client/services/data_source.py` | DataSource 接口 + DataSourceManager |
| ~~`client/services/miniqmt_source.py`~~ | ~~MiniQMT 源实现~~（2026 已删除） |
| `client/services/qmt_http_source.py` | QMT HTTP 源实现（唯一数据源，全方法已补齐） |
| `client/services/market_service.py` | 行情共享算法（板块/情绪/涨跌停计算；行情 I/O 已随 miniQMT 移除） |
| ~~`client/services/trade_service.py`~~ | ~~XtQuantTrader 交易（MiniQmtSource 委托）~~（2026 已删除） |
| `client/app/market_api.py` | 行情 API（无感切换 + 搜索 + fallback） |
| `client/app/account_api.py` | 账户 API（无感切换） |
| `client/app/settings_api.py` | 数据源切换 API |
| `client/app/server.py` | 心跳（无感切换） |
| `client/tools/trade_tools.py` | AI 交易工具 |
| `client/tools/market_tools.py` | AI 行情工具 |
| `client/ui/src/pages/SettingsPage.vue` | 设置页 UI |
| `client/ui/src/components/layout/MainHeader.vue` | 全局搜索框（代码+名称提示） |
| `client/ui/src/components/chart/KlineChart.vue` | K 线图（增强游标数据） |
| `demo/qmt_test/test_http_api.py` | HTTP API 全覆盖测试 demo |
| `tests/test_data_source.py` | 数据源抽象层单元测试 19 项 |
| `tests/test_qmt_http_source.py` | QMT HTTP 集成测试 7 项 |
| `tests/test_qmt_http_source_methods.py` | QMT HTTP 源方法单元测试 28 项（K线/分时/5日/搜索/炸板/订单富化+成交明细回填（方向 m_nDirection/委托价回填）/按号撤单/今日盈亏分段（加仓+部分卖出）/连板批量计算/行业列） |
| `tests/test_regression.py` | 回归测试 19 项 |

---

## 8. 变更记录

| 日期 | 改了什么 |
|------|---------|
| 2026-07-22 | 初稿 |
| 2026-07-22 | 修订架构：取消降级，两源功能完全对齐 |
| 2026-07-22 | 重构文档结构：背景 → 架构 → 实现 → 集成 → 验收 |
| 2026-08-04 | 委托/持仓/涨跌停增强：①QMT 端 `OrderStatusHandler` 改返回完整 export_attrs（代码/名称/方向/价格），客户端旧版精简委托按委托号用成交明细回填；②`get_portfolio_summary` 今日已清仓股票按 (卖出均价-昨收)×数量 计今日收益（is_closed 行）；③`get_limit_up_down_stats` 性能修复（全市场逐只取名→批量并发、连板逐只K线→批量K线本地算，20s→6s）+ 补行业列（MySQL `trade_stock.industry` 优先，东财/板块类型兜底） |
| 2026-08-10 | 委托方向/委托价 + 今日盈亏修复：①委托方向改取 `m_nDirection`（48买/49卖，原 `m_nOrderType` 桥接为 null 误判所有委托为卖出）；②新版委托价 `m_dPrice` 为 null 时用成交明细回填成交价（前端委托卡片显示 0）；③`get_portfolio_summary` 今日盈亏分段计算——昨日持仓按昨收波动、今日买入（加仓）按买入成本、部分卖出补计卖出部分盈亏（原统一 (现价-昨收)×数量 对加仓部分高估/漏计卖出部分） |
| 2026-08-25 | 批量分时聚合接口：`QmtHttpSource.get_intraday_batch(codes)` —— 1 次 `market_data_ex`（股票列表）+ 1 次 `full_tick`（股票列表）组装 N 只完整分时（结构与 `get_intraday` 一致含 seed_prices），三层缓存（内存→DB→API）逐只校验、聚合拉取只补缺失；`/api/local/market/intraday/batch` 改走该路径（默认返回 {code: ≤60 点价格数组} 保持 sparkline 兼容，`full=1` 返回完整分时），核心聚合逻辑抽公共 `_consolidate_intraday`/`_parse_market_data_ex_stock`；QMT 原生调用从 2N 次降为 2 次；前端 Phase 1/2 均走批量（弃旧逐只串行）；`get_intraday_batch` 支持 `date` 参数查历史分时（`start_time`/`end_time` 指定日期，`batch_download_history` 触发下载），冷启动 ~3-7s 后 DB 缓存命中毫秒级；涨停榜日期切换：`/limit-up-down?date=YYYY-MM-DD` 查历史快照 + `/limit-up-down/dates` 列出可用日期，前端日期选择器 |
