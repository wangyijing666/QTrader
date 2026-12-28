# 96-通达信第二数据源接入 SPEC

- **状态**：partially（代码与测试已落地；日K 端到端待用户完成「盘后数据下载」后验证）
- **领域（feature-domain）**：market-data
- **更新于**：2026-10-18
- **负责人**：QTrader
- **参考材料**：`本地参考资料（路径略）`（课程参考实现）、`通达信数据采集.pdf`
- **前置调研**：`demo/_probe_tdx_local.py`、`demo/_probe_gbbq.py`、`demo/_probe_tdxpy.py`（本机实测）

## 1. 背景 / 目标

### 1.1 触发原因（用户诉求）

QMT 桥接**经常维护、且后续有不可使用的风险**——这不是假设：同目录下
`deprecated (废弃)/miniQMT数据源接入测试SPEC.md` 记录的 miniQMT 直连就是被券商停供后下线的。
当前 QMT 是**唯一数据源**，一旦不可用，整条数据链没有第二来源。

### 1.2 现有兜底链的洞（本 spec 要补的那个洞）

spec 95 + 09-03 已实现「QMT 不可用 → 读 MySQL 真实历史兜底」。但**MySQL 里的日K只能由 QMT 写进去**
（`kline_collector.py` 唯一写入方，走 `QmtHttpSource`）。因此：

```
QMT 停机 1 天  → 兜底链有效（库里还有昨天的数据）
QMT 停机 1 周  → 兜底链给出 1 周前的 stale 数据，前端标「历史」徽标
QMT 停机 1 月  → trade_stock_daily 停止增长，兜底链在语义上已经失效
```

**通达信接入要解决的是最后一格**：让 `trade_stock_daily` 与 `trade_stock_financial`
拥有一个**不依赖 QMT 的写入源**，QMT 长期不可用时数据仍在增长。

### 1.3 目标

1. 新增通达信取数实现，覆盖 **日K / 季报财务 / 股票代码与名称** 三类数据。
2. QMT 采集成功时**行为与改动前逐字节一致**；QMT 不可用（熔断打开或取数为空）时**自动改走通达信**，
   写入同一张 MySQL 表，对上层与前端透明。
3. 采集结果如实标注来源，前端可区分。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 定位：**取数备源**，不是「激活数据源」

09-SPEC §1.2 三条硬约束之一是「每次只能选择一个数据源激活」「**无降级：不存在隐式回退或静默切换**」。
本 spec **不违反**该约束，做法与既有 `qmt_fallback.py`（09-03 spec 已落地）完全同构：

| 层 | 是否本 spec 改动 | 说明 |
|---|---|---|
| `DataSourceManager.active` | **不改** | 仍恒为 `qmt_http`；不做 `switch("tdx")` |
| `QmtHttpSource` 门面 | **不改** | 兜底仍走 MySQL（spec 95 契约不变） |
| **采集层**（`kline_collector` / 财务采集） | **改** | 新增「QMT 取不到 → 改问通达信」的取数分支 |

即：**通达信是「谁去写 MySQL」这件事的第二个回答，不是「谁是激活源」的第二个答案。**
用户切不到 tdx 源，也不存在「tdx 激活时实时行情/账户/下单全废」的风险——
因为通达信**根本没有**这些能力（见 §2.2），它只被采集层调用。

### 2.2 能力边界（诚实边界，逐条写死）

**通达信能给的**：

| 能力 | 来源 | 口径 |
|---|---|---|
| 日K（不复权） | 本地 `vipdoc/{sh,sz,bj}/lday/{pre}{code}.day` | 32 字节/条定长记录 |
| 日K（前复权） | 上一行 + **在线** `xdxr` 除权信息 | 与 QMT `dividend_type=front` 同一套数 |
| 季报财务 | `gpcwYYYYMMDD.zip`（**在线**向财务服务器下载） | 按报告期，不是「最新快照」 |
| 股票代码/名称 | 本地 `infoharbor_ex.code`（`代码\|名称\|别名`） | GBK 文本；**在线** `get_security_list` 亦可 |
| 流通股本 | 本地 `T0002/hq_cache/base.dbf` 的 `LTAG` | 万股；**在线** `get_finance_info` 亦可 |

**通达信给不了的（不得伪造、不得用近似值冒充）**：

| 能力 | 原因 | 契约 |
|---|---|---|
| K 线（日/分钟/周/月，**所有周期**） | 在线主站实测返回 **0 根**（遍历 4 个可连通主站 × 10 个周期类别，全为空）；只能靠本地 vipdoc | **不提供**，走本地文件（§2.7 前置）。**应急替代见下方「分时聚合」** |
| 实时行情 / 五档 | 在线 `get_security_quotes` 实测返回**空列表** | **不提供**，仍由 QMT 独占 |
| 逐笔成交 | 在线实测 0 条 | **不提供** |
| 逐笔成交 | 在线实测 0 条 | **不提供** |
| 实时行情 / 五档 | 在线 `get_security_quotes` 实测返回**空列表** | **不提供** |
| 账户 / 持仓 / 委托 / 成交 | 券商侧状态，通达信免费用户无此接口 | **不提供** |
| 下单 / 撤单 | 同上 | **不提供** |

> **分时是能拿到的（2026-10-18 实测追加）**：`get_history_minute_time_data(market, code, date)`
> 按**日期**取分时，240 点/日，实测与库内同期日K**逐日对齐**——
> 8 个交易日收盘价 **8/8** 一致、成交量 **8/8** 一致（600519，见 `demo/_research_minute_to_daily.py`）。
>
> ⚠️ 但**两个分时接口语义不同**：`get_minute_time_data`（今日）的 `price` 字段在 parser 里是
> **逐点累加值**（`last_price += price_raw`），非交易时段取出来是 5790.83 这种明显不是价格的值；
> **按日期取的历史分时接口才是正确的价格序列**（末点 = 当日收盘价）。接入时必须用后者。

> **在线能力实测盘点（2026-10-18，非交易时段，主站 `180.153.18.170:7709`）**——
> 「K 线拿不到」**不是时段问题**，而是服务本身不提供：同一连接下
> `get_security_count` 返回 深 24444 / 沪 27627 / 北 388、
> `get_security_list` 返回 1000 条（含名称与前收）、`get_xdxr_info` 返回 45 条、
> `get_finance_info` 返回流通股本与行业，**只有 K 线、五档、逐笔为空**。
>
> ⚠️ **`need_setup = False` 是个大坑**：设了它之后，行情主站上上述**全部**命令
> （含本可用的 `get_xdxr_info`）都会静默返回空/0，极易被误判为「主站不提供该数据」。
> 财务服务器（另一台）两种设置都可用。实现锚点处已加注释警示。

> **应急路径：分时聚合日K（局限明确，不得当正品用）**
>
> 既然历史分时可按日取，理论上能逐日聚合出日K。实测对照库内真实日K
> （`demo/_research_minute_to_daily.py`，600519 连续 8 个交易日）：
>
> | 字段 | 一致性 | 原因 |
> |---|---|---|
> | **收盘价** | **8/8 完全一致** | 分时末点即当日最后成交价 |
> | **成交量** | **8/8 完全一致** | 分时逐点求和 = 当日总量 |
> | 最高 / 最低 | **偏小**（如 1329.78 vs 库内 1329.88） | 分时是**每分钟一个采样点**，抓不到分钟之间的瞬时极值 |
> | 开盘价 | **不一致**（如 1303.18 vs 库内 1311.57） | 分时序列自 9:30 连续竞价起，**不含 9:25 集合竞价成交价**（该价格在整个分时序列里根本不出现） |
>
> **契约**：该路径**仅作应急参考**，不得当正常日K入库；若启用，必须带独立来源标识
> （如 `data_source='tdx_minute_agg'`）并在前端如实提示。**正常情况下一切以本地 vipdoc 为准。**
> 另注：逐日取分时是**每天一次请求**，取 200 天日K 即 200 次往返，性能上也不适合做常规通道。

> **这是本 spec 最重要的边界**：接入通达信后，**交易链路仍然完全依赖 QMT**。
> 用户「QMT 不可用」时的降级深度是「行情与财务数据仍可用、**交易与实时行情不可用**」。

### 2.3 取数接口契约（与 `QmtHttpSource` 对齐）

新增 `client/services/tdx_source.py::TdxSource`，实现采集层实际调用的三个方法。
**签名必须与 `KlineCollector` 的调用点一致**（含 `get_batch_kline` 的额外 kwargs，
否则采集器一调就 `TypeError`）：

```python
class TdxSource:
    def check_connection(self) -> bool:
        """本地 vipdoc 存在且有日线文件。不发网络 IO。"""

    def get_all_stock_codes(self) -> list[str]:
        """扫 vipdoc/{sh,sz}/lday/*.day，按沪深A股代码规则过滤，返回 600519.SH 形式。"""

    def get_batch_kline(
        self, codes: list[str], period: str = "1d", count: int = 100,
        dividend_type: str = DIVIDEND_TYPE, repair_placeholder: bool = False,
        progress_cb=None, repair_limit: int = 300, repair_budget=None,
    ) -> dict[str, dict]:
        """返回与 QmtHttpSource.get_batch_kline 同构的列式 dict：
        {code: {"dates", "open", "high", "low", "close", "volume", "amount"}}
        repair_placeholder / repair_budget 参数**接受但忽略**（通达信无「源端缺缓存」概念：
        本地没有的日期就是没下载，由 §2.7 的就绪探测告知用户，不在这里补）。
        """

    def get_float_volumes(self, codes: list[str]) -> dict[str, int]:
        """{code: 流通股本(股)}；来自 base.dbf 的 LTAG(万股) × 10000。"""

    def get_stock_names(self, codes: list[str]) -> dict[str, str]:
        """{code: 名称}；来自 base.dbf。"""
```

**口径对齐（逐条，与 `trade_stock_daily` 现有约定一致）**：

1. **价格 = 前复权**（spec 49 单一真源 `DIVIDEND_TYPE="front"`）。
   本地 `.day` 存的是**不复权**价，必须用 `xdxr` 调到前复权；否则与库内既有 QMT 前复权价
   在除权日断档（参考材料 §14 明确警告：均线、回测收益会失真）。
   算法（与参考实现一致）：除权日之前的价格 `(价×10 − 分红 + 配股×配股价) / (10 + 配股 + 送转股)`。
2. **volume 单位 = 手**：`tdxpy` 的 `TdxDailyBarReader` 已把 `.day` 里的股数 ×0.01 转为手，
   **实测验证**（合成数据 1234500 股 → 12345 手），与 `kline_collector.calc_turnover` 的入参口径一致。
3. **amount 单位 = 元**，不参与复权。
4. **换手率**：复用 `kline_collector.calc_turnover(volume_hand, float_shares)`，不另起口径。
5. **dates 格式**：8 位 `YYYYMMDD`，与 QMT 路径一致。

### 2.4 选源策略（QMT 主 + 自动降级）

**判定点**：复用 spec 95 的单一真源 `qmt_http_client.is_qmt_up()`（**无 IO**，查熔断状态）。

```
采集批次开始
  ├─ is_qmt_up() == True  → 走 QmtHttpSource（既有行为，逐字节不变）
  │                           └─ 整批取数为空 → 该批改走 TdxSource（见下）
  └─ is_qmt_up() == False → 直接走 TdxSource，不发任何 QMT HTTP
```

**粒度：按批次（batch）而非按股票**——避免同一批里一半 QMT 一半通达信导致同一天的口径混源。
一个批次内只用一个源，来源以批次为单位记录。

**降级结果必须可观测**（不得静默）：

1. 采集结果 dict 新增 `"source": "qmt_http" | "tdx"` 与 `"fallback": bool`；
2. 日志打一条 WARNING：`[日K采集] QMT 不可用，本批改走通达信本地数据（N 只）`；
3. 复用 spec 95 已落地的全局提示条 `DataSourceBanner.vue`（其文案当前写死为「请启动 QMT 终端」，
   本 spec 需扩展为区分「无备源可用 / 已切通达信备源」两态）。

### 2.5 数据来源标注

`trade_stock_daily` **当前没有 `data_source` 列**（`market_snapshot_cache` / `intraday_cache` /
`trade_stock_financial` 三张表都有，日K表没有）。本 spec：

- **新增列** `data_source VARCHAR(20) DEFAULT 'qmt_http'`（`ALTER TABLE`，见 §6 兼容性）；
- 既有行默认保持 `qmt_http`；通达信写入的行标 `tdx`；
- **不改唯一键**（`(stock_code, trade_date)` 不变 → 幂等覆盖语义不变，
  QMT 恢复后用真实 QMT 数据覆盖同一行是有意行为，符合「QMT 是首选源」的定位）。

### 2.6 财务数据（按报告期，不是快照）

- 契约与 `2-财务数据采集-tdx.py` 一致：**只采 0331/0630/0930/1231**，
  只采**已结束**的报告期（10 月才采当年三季报，见 `latest_due_period` 逻辑）；
- **已有 `(stock_code, report_date)` 不覆盖**（与 QMT/akshare 版共用一张表）；
- 字段映射与比率公式**沿用现有 `financial_storage` / QMT 版同一套**（ROE/ROA/毛利率/净利率/
  资产负债率/流动比率由基础字段现算），不引入第二套公式；
- `data_source` 列已存在于 `trade_stock_financial`，通达信写入标 `tdx`。

### 2.7 前置条件与就绪探测（本机实测结论）

**⚠️ 硬前置**：通达信必须**先做过「系统 → 盘后数据下载」**。
本机实测（2026-10-18）：`F:\new_tdx` 已安装，但 `vipdoc/{sh,sz,bj}/lday/` **均为 0 个文件**——
没有这一步，日K源是空的。

→ 新增就绪探测（复用 spec 81 `kline_probe` 的位置）：
`TdxSource.check_connection()` 返回 False 时，**降级不生效**，采集任务记
「QMT 不可用且通达信本地无数据」并明确提示用户去下载，**不得静默写入 0 行**。

**依赖选型（实测结论，与原计划的偏差）**：

| 原计划 | 实测结论 | 采用 |
|---|---|---|
| `mootdx`（课程参考实现用） | **与项目环境三个硬冲突**：要求 `httpx<0.26`（项目 0.28.1，被 agently/openai/ddgs/lark-oapi 依赖）、`py-mini-racer<0.7`（项目 0.14.1，被 akshare 依赖）、`tenacity<9`（项目 9.1.4）。强装会破坏 AI 栈与 akshare | ❌ **不用** |
| — | `tdxpy`（mootdx 的底层库）**只依赖 pandas**，且提供 `TdxDailyBarReader`（本地日线）、`TdxHq_API.get_xdxr_info`（在线除权）全部所需能力 | ✅ **用** |

实测证据（`demo/_probe_tdxpy.py`）：合成 `.day` 解析正确；主站 `180.153.18.170:7709` 连通，
`600519` 取回 45 条除权记录（`category=1` 含 `fenhong`/`songzhuangu`/`peigu`）；
在线 `get_security_bars` 返回 0 根（与参考材料「在线 K 线不给数据」一致，印证 §2.2）。

### 2.8 明确不做（本 spec 范围外）

| 项 | 原因 |
|---|---|
| 把通达信做成可 `switch()` 的激活数据源 | §2.1：会废掉实时/账户/交易，且违反 09-SPEC |
| 实时行情/分时/五档的备源 | §2.2：通达信不给这些数据 |
| 分钟线落库 | 本地 `minline` 未下载，且 spec 32 已废弃分钟线库 |
| 「数据源管理」前端页面加 tdx 选项 | `settings_api.py` 三处硬编码 `qmt_http` 维持现状（§2.1 不改 active） |
| gbbq（本地除权文件）解析 | §调研：实测**已加密**（193650 条记录、前 8 字节仅 91 种取值、`gbbq.map` 索引与记录数不匹配），逆向成本超出合理范围 → 改走在线 xdxr |

## 3. 验收标准

- [x] **本地日线解析**：合成 `.day` 的 dates/OHLC/volume/amount 解析正确，volume 单位是手
      （`test_tdx_source.py::test_parse_day_file`、`::test_volume_unit_is_hand`）
- [x] **前复权正确性**：除权日**之前**的价格按 `(价×10 - 分红 + 配股×配股价) / (10 + 配股 + 送转股)`
      调整，除权日及之后**不动**（`::test_qfq_applied_only_before_ex_date`）；
      成交量/成交额不参与复权（`::test_qfq_leaves_volume_untouched`）
- [x] **无除权股票**：xdxr 为空时输出等于不复权价（`::test_qfq_no_xdxr_returns_raw`）
- [x] **取不到除权必须抛错**：不静默输出错价（`::test_qfq_raises_when_xdxr_unavailable`、
      `::test_no_online_means_no_qfq`）
- [x] **流通股本**：base.dbf 的 LTAG(万股) × 10000 转股；文件缺失不抛异常
      （`::test_float_volumes_from_dbf`、`::test_float_volumes_missing_dbf`）
- [x] **股票列表**：按**市场目录**判定 A 股，排除基金/指数/债券
      （`::test_stock_list_excludes_fund_and_index`、`::test_is_a_share`）
- [x] **股票名称**：取自 `infoharbor_ex.code`（`::test_stock_names`）
- [x] **vipdoc 为空**：`check_connection()` 返回 False；采集任务**不写 0 行**并明确报错
      （`::test_check_connection_empty_vipdoc`、
      `test_kline_collector.py::TestTdxFallback::test_no_source_when_tdx_not_ready`）
- [x] **降级触发**：QMT 不可用时**一次 QMT 取数都不发**、改走 TdxSource
      （`::test_fallback_uses_tdx_when_qmt_down`）；QMT 本批取数为空亦切换（`::test_batch_level_switch_when_qmt_returns_empty`）
- [x] **不误降级**：QMT 可用且取数正常时行为不变、`source == "qmt_http"`
      （`::test_no_fallback_when_qmt_up`、`::test_qmt_rows_tagged_qmt_http`）；
      财务侧「无事可做」也不降级（`test_tdx_financial.py::test_no_fallback_when_nothing_to_do`）
- [x] **财务降级**：QMT 不可用或取数全失败时走 gpcw；备源自身失败不抛
      （`test_tdx_financial.py::TestFinancialSourceFallback` 4 用例）
- [x] **财务字段口径已用真实数据交叉验证**：营业总收入(col502×10000)/净利润/每股收益/
      经营现金流/资产总计/所有者权益 与库内 QMT **同期值逐一核对一致**（相对误差 <1e-7，
      即 float32 精度）；比率公式同 QMT 版（**roe 例外**，见 §2.6 注）
      （`test_tdx_financial.py::test_ratios_match_qmt_formula` 等）
- [x] **来源标注**：通达信写入标 `data_source='tdx'`，QMT 标 `'qmt_http'`
      （`::test_rows_tagged_with_source`、`test_tdx_financial.py::test_data_source_tagged_tdx`）
- [x] **幂等**：财务按 `(stock_code, report_date)` 跳过已有行，不覆盖 QMT 数据
      （`test_tdx_financial.py::test_skips_existing_pairs`）；日K沿用既有唯一键
- [x] **回归**：`pytest tests/ -q` = **29 failed / 3107 passed**，与改动前基线
      **29 failed / 3039 passed** 失败数完全一致（**零回归**；基线是用 `git stash` 实测的对照）
- [x] 类型检查：`mypy client/services/tdx_source.py client/services/tdx_financial.py` **0 错误**
- [x] **生产库迁移**：`trade_stock_daily` 加 `data_source` 列
      （570 万行，`ALTER` 0.18s；既有行保持 `qmt_http`）
- [x] **财务端到端实测**：`demo/_verify_tdx_financial_e2e.py` 采 600519 的 2026-06-30 一期，
      下载 → 解析 → 转换 → 落库全通，`data_source='tdx'`，净利润/每股收益与财报一致
- [ ] **日K端到端（阻塞中）**：需用户先在通达信执行「系统 → 盘后数据下载」——
      本机 `vipdoc/{sh,sz,bj}/lday` 当前 **0 个文件**，无法验证真实日线采集与真实前复权
- [ ] **前端提示条扩展**：区分「无备源可用 / 已切通达信备源」两态（见 §2.4 第 3 条）—— 属独立小项，留后续

## 4. 风险与前置依赖

- **前置依赖（阻塞项）**：
  1. **用户在通达信里做「盘后数据下载」**——本机实测 `vipdoc` 当前为空；
  2. 新增依赖 `tdxpy`（写进 `requirements.txt`）；
  3. `trade_stock_daily` 加 `data_source` 列（`ALTER TABLE`）。
- **风险等级**：**中**（只在 QMT 失败路径生效，但触及采集主流程）。

| # | 风险 | 缓解 |
|---|---|---|
| R1 | **在线 xdxr 是每股票一次请求**，全市场 6000 只 × 串行会很久 | 线程池并发（参考实现用 8）+ 进程级缓存；且**只在需要前复权的批次才拉**。实测单次要几百毫秒，8 并发下全市场约 1~2 分钟，可接受 |
| R2 | 前复权算法与 QMT 口径**不一致**，导致同一交易日两个源写出的价不同 | 口径对齐用**同一批已入库数据交叉验证**（对比 TDX 与库内 QMT 同一天的 close，容差 1e-4）；不一致则**不写入**并告警，宁可数据不变也不写错 |
| R3 | 通达信本地数据**滞后**（用户忘了下载），写入比 QMT 旧的数据 | 只写 `trade_date > 库内 MAX(trade_date)`（既有增量逻辑），滞后的数据天然写不进去 |
| R4 | 用户误以为接入通达信 = QMT 挂了也能交易 | §2.2 的诚实边界写进提示条文案与 spec，不含糊 |
| R5 | 主站限流/改地址导致 xdxr 拿不到 | 多主站候选列表（实测 5 个地址里 1 个可用，需逐个回退）+ 失败时**明确报错不静默**；已下载的历史数据不受影响 |

- **预计工作量**：2 ~ 3 天（含测试）。

## 5. 实现锚点（implemented 时填）

- 实现：
  - `client/services/tdx_source.py`（**新增**：`.day` 自解析、base.dbf 解析、
    名称表解析、前复权、在线 xdxr 多主站回退；`TdxSource`）
  - `client/services/tdx_financial.py`（**新增**：gpcw 季报下载/解析/字段映射/按报告期采集；
    `TdxFinancial`）
  - `client/services/kline_collector.py`（`_resolve_source` / `_switch_to_tdx` 选源 +
    `_save_rows` 带来源写库 + `collect_all` 返回 `source`/`fallback`）
  - `client/services/qmt_http_source.py`（门面层新增 `collect_all_financial` 的备源分支）
  - `Mysql/QTrader.sql`（`trade_stock_daily` 加 `data_source`，已对生产库执行 ALTER）
- 测试：`tests/test_tdx_source.py`（36 用例，含合成 `.day` 与 DBF fixture）、
  `tests/test_tdx_financial.py`（25 用例）、`tests/test_kline_collector.py`
  （`TestTdxFallback` 6 用例 + 既有断言同步）、`tests/conftest.py`
  （`_no_tdx_real_network` 拦截测试期真实联网）
- 配置：`client/settings.yaml` 的 `data_source.tdx`（`enabled` / `tdx_path` / `online`）
- 实测脚本：`demo/_probe_tdx_local.py`、`_probe_gbbq*.py`、`_probe_tdxpy.py`、
  `_probe_gpcw_fields.py`、`_verify_tdx_financial_e2e.py`
- 依赖：`requirements.txt` 加 `tdxpy==0.2.7`

## 6. 兼容性影响

- **新增列** `trade_stock_daily.data_source`：有默认值，**不影响既有 INSERT**（不写该列时取默认值）；
  既有行保持 `qmt_http`。**不改唯一键** → 幂等覆盖语义不变。
- **`KlineCollector.__init__` 签名**：`src` 参数保持，新增可选 `fallback_src`；不传时行为与改动前一致。
- **`collect_all` 返回值**：**新增** `source` / `fallback` 键，不删既有键
  （既有 `tests/test_kline_collector.py::test_no_codes_returns_zero` 的整字典断言已同步更新）。
- **`QmtHttpSource.collect_all_financial`**：新增门面覆盖；QMT 路径能给出结果时**逐字节不变**。
- **`/api/health`、`DataSourceBanner`**：本次**未改**（文案扩展见 §3 未完成项）。
- **不改**：`DataSourceManager.active`、`settings_api.py` 的 `qmt_http` 白名单、QMT 熔断器。
- **新增依赖**：`tdxpy==0.2.7`（仅依赖 pandas）；**未采用** mootdx（三个版本冲突，见 §2.7）。

## 7. 变更记录

| 日期 | 改了什么 | 关联 |
|---|---|---|
| 2026-10-18 | 初稿：基于本机实测（vipdoc 空、gbbq 加密、mootdx 三冲突、tdxpy 可行、主站可达）立稿；定位为**采集层备源**而非激活源替换，明确通达信**不能**覆盖交易与实时行情 | 用户诉求「QMT 经常维护且后续可能不可用」 |
| 2026-10-18 | **代码与测试落地**（状态 → `partially`）。依赖选型改 `mootdx` → `tdxpy`（实测 mootdx 0.11.7 要求 httpx<0.26 / py-mini-racer<0.7 / tenacity<9，与项目现有 0.28.1 / 0.14.1 / 9.1.4 冲突，强装会破坏 agently 与 akshare）；**前复权字段口径用真实数据交叉验证**（col502 营业总收入×10000、col095 净利润等 6 项与库内 QMT 同期值误差 <1e-7）；生产库 `trade_stock_daily` 加 `data_source` 列（570 万行，0.18s）；**回归 `29 failed / 3107 passed` 与基线 `29 failed / 3039 passed` 失败数完全一致（零回归）**。**实现期两处勘误**：① 财务降级判据最初写成「collected 与 skipped 均为 0」，导致「无事可做」被误判为「取数失败」而空跑联网 → 改为 `failed > 0 且 collected == 0`；② 该缺陷曾在一次全量测试中触发真实下载，拉下 **372MB** gpcw 缓存并把测试耗时从 2.8 分钟拖到 7 分钟 → 新增 `conftest._no_tdx_real_network` 拦截 `TdxHq_API.connect`，并把缓存目录锚定项目根。**剩余**：日K端到端待用户做「盘后数据下载」后验证；前端提示条两态文案 | 用户诉求 |
