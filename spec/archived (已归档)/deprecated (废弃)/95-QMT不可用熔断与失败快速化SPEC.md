# QMT 不可用熔断与失败快速化 SPEC

- **状态**：archived（deprecated，2026-11-02 归档：HTTP 通道及熔断器已删除，由共享内存通道的健康判定取代）
- **领域（feature-domain）**：market-data
- **更新于**：2026-11-02

> **归档说明（2026-11-02）**：本 spec 的熔断机制绑定 `qmt_http_client`。用户决策删除
> HTTP 通道后，熔断器与相关测试一并移除；当前数据源健康判定见
> `implemented (已实现)/105-QMT共享内存数据源SPEC.md` 与 `client/app/server.py`。
- **负责人**：QTrader
- **审查依据**：`docs/2026-10-17-QMT不可用行为审查报告.md`（6 个问题的实测证据）
- **复现脚本**：`demo/_probe_qmt_down_cost.py`、`demo/_list_datasource_methods.py`

## 1. 背景 / 目标

QMT 终端未启动时，桥接 `127.0.0.1:15588` 不可达。实测暴露的问题**不是「连不上」，
而是「连不上之后系统怎么反应」**：

| 实测现象 | 数值 |
|---|---|
| 单次失败的 QMT HTTP 调用 | **6.73 s**（= 3 次尝试 × 本机 ~2.03 s 连接拒绝 + 退避） |
| `Retry(total=2)` 对连接类错误的放大 | 2.06 s → **6.71 s**（**重试 3 倍纯浪费**） |
| `GET /api/local/market/overview` | **35.3 s**（5 次调用，**熔断 0 次**） |
| `GET /api/local/sim/conditions` | **53.9 s**（逐只调未熔断的 `get_realtime_quote`） |
| QMT 连接失败次数（按分钟） | 27 → 40 → 61 → 92 → **102**（持续放大） |
| `GET /api/health` | **`{"status":"ok"}`**（对数据源故障零可见性） |
| 未熔断的数据源方法 | **31 个**（`QmtHttpSource` 只覆盖了 4 个） |

**目标**（本 spec 只做 F2 + F1，其余见 §2.8 后续项）：

1. **F2 失败快速化**：连接类错误不重试，单次失败 6.73 s → **2.06 s**。
2. **F1 熔断**：QMT 已知不可用时，**不再发起 HTTP**，让 35 s / 54 s 级请求降到**亚秒**。
3. **兜底语义**（用户指定）：能走 MySQL 兜底的走 MySQL 兜底、**不报错**，同时**提示用户连接 QMT**。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 F2：重试策略分层

**实现点**：`client/services/qmt_http_client.py::_get_http_session()`（约 `:145-149`）。

```python
retry_strategy = Retry(
    total=2,                      # 读超时 / 5xx 仍最多重试 2 次（桥接繁忙属可恢复）
    connect=0,                    # ★ 连接类错误**不重试**：10061 重试必然同样失败
    backoff_factor=0.3,
    status_forcelist=[500, 502, 503, 504],
)
```

**实测对照（本机、桥接未启动，`demo/_probe_qmt_down_cost.py` 同款测法）**：

| 配置 | 单次失败耗时 |
|---|---|
| 现状 `total=2` | 6.71 s |
| **F2 `total=2, connect=0`** | **2.06 s**（−69%） |
| `total=0`（全禁） | 2.06 s |
| `total=2, connect=0, read=2` | 2.05 s |

**不变量**：
1. **只削减连接类重试**，`read` / 5xx 重试次数**维持 2 次不变**（否则会把「桥接短暂繁忙」误判为永久失败）；
2. `timeout` 默认值（GET/POST `6s`、下单/撤单 `20s`）**不变**；
3. **POST 不在 urllib3 默认可重试方法内**，下单/撤单不会被重复提交 —— 本项改动不得破坏这一点。

### 2.2 F1：熔断（唯一收口点）

**为什么不在 31 个方法里各加判断**：`requests.Session` 只在 `qmt_http_client.py:143` 创建，
**无任何旁路**（已核：`qmt_*.py` 内无其他 `requests.get/post/urlopen`），
且 `_api_get` / `_api_post` 共 **42 个调用点** —— 收口处改 2 个方法即可覆盖全部 31 个方法，
且**零调用方改动**（所有调用方本来就按「桥接随时可能失败」写，已处理 `None`）。

**契约：`QmtHttpClient._api_get` / `_api_post` 在熔断打开时立即返回 `None`，不发起任何 HTTP。**

```
                 ┌─────────────── closed（正常）───────────────┐
                 │  正常发 HTTP                                  │
                 │  连接类失败 → fail_streak += 1                │
                 │  fail_streak >= 1 → 立即 open（见 2.2.1）      │
                 └───────────────────────┬──────────────────────┘
                                         │ 连接类错误（ConnectionError / ConnectTimeout）
                                         ▼
                 ┌─────────────── open（熔断）─────────────────┐
                 │  _api_get/_api_post 直接 return None          │
                 │  不建连、不重试、不记 warning（记 debug）      │
                 │  到期（open_until）→ half-open                │
                 └───────────────────────┬──────────────────────┘
                                         │
                                         ▼
                 ┌──────────── half-open（半开探测）────────────┐
                 │  放行**恰好 1 个**请求（互斥锁保证）           │
                 │  成功 → closed（清 fail_streak、退避复位）     │
                 │  失败 → open，且 open 时长按退避延长           │
                 └──────────────────────────────────────────────┘
```

**2.2.1 打开条件（写死）**：仅 **连接类错误** 打开熔断。

> **⚠️ 实现期实测勘误（2026-10-17，由 `test_read_timeout_still_retried` 抓出）**
>
> 原稿写「即 `requests.exceptions.ConnectionError`」—— **这是错的，且错得危险**。
> 实测：`requests` 会把 urllib3 重试耗尽后的**所有传输错误**统一包成
> `requests.exceptions.ConnectionError`，消息形如
> `Max retries exceeded with url: /x (Caused by ReadTimeoutError(...))`。
> 若只看类型，**「桥接活着但读超时」会被误判成「桥接没起」而熔断**。
>
> **正确做法**：沿因果链 BFS 分类（`reason` / `__cause__` / `__context__` /
> **`args` 里的异常对象** —— 实测 `requests` 抛的是 `ConnectionError(MaxRetryError(...))`，
> `MaxRetryError` 在 **`args`** 而非因果链上，漏掉它就分类不出来）：
>
> | 因果链中的错误 | 含义 | 是否熔断 |
> |---|---|---|
> | `NewConnectionError`（含 WinError 10061） | 桥接没监听 | ✅ 是 |
> | `ConnectTimeoutError` | 连不上（丢包/防火墙） | ✅ 是 |
> | `NameResolutionError` | 域名解析不了 | ✅ 是 |
> | `ReadTimeoutError` | **连上了**但读超时（桥接忙） | ❌ **否** |
> | `ResponseError` | **连上了**，响应有问题（5xx 重试耗尽） | ❌ **否** |
> | 无法判定 | — | ✅ 是（保守：读超时也要付 6s，比连接拒绝 ~2s 更贵） |
>
> 实现锚点：`qmt_http_client._is_connect_class_error()`；
> 回归测试：`tests/test_qmt_circuit_breaker.py::test_error_classification_connect_vs_read`
> 与 `::test_read_timeout_still_retried`（用**挂起 socket** 端到端验证「读超时仍重试 2 次、且不熔断」）。

- **HTTP 错误（有响应的 4xx/5xx）不打开熔断** —— 桥接是活的，只是该请求有问题；
  保持现有「记 warning + 返回 None」行为，以免把配置错误（如 401 token 错）伪装成「QMT 未启动」。
- **首次连接类失败即打开**（`fail_streak >= 1`）：实测连接被拒要 2 s 才返回，
  再验证一次就是白付 2 s；且桥接「短暂抖动」由 `half-open` 在 `CIRCUIT_TTL` 后自动恢复。
- **⚠️ 新增不变量（实现期发现）**：同一次心跳 / 体检**不得重复探测**。
  实测 `client/app/server.py:68-70` 与 `client/app/account_api.py:172-178` 均为
  「先 `check_connection()`、失败再 `ensure_connected()`」，而对 qmt_http 数据源两者是
  **同一实现**（`data_source.py:53-55`「HTTP 桥接无需连接/重连，直接检测」）→
  QMT 不可用时每次白付 ~2s，日志表现为**两条「熔断延长」相隔 2 秒**。已收敛为只探一次。

**2.2.2 时长与退避（写死）**：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `CIRCUIT_TTL` | **30 s** | 首次打开后的熔断时长（与既有 `_PROBE_TTL=30` 对齐） |
| `CIRCUIT_MAX_TTL` | **300 s** | 连续打开时退避上限 |
| 退避序列 | 30 → 60 → 120 → 240 → **300**（封顶） | 每次「半开探测又失败」加倍 |
| 复位 | 半开探测**成功** | `fail_streak=0`、退避序列复位 |

**2.2.3 半开互斥**：半开期间只放行 **1 个** 请求（`threading.Lock` + 标志位）。
不得出现「多个线程同时探测」——否则行情页四个接口并发冷启动会同时打桥接（与既有
`_get_shared_tick` 的 single-flight 是同一类防护）。

**2.2.4 单一真源（不变量）**：`is_qmt_up()` 是「QMT 是否可用」的**唯一状态**，
由 `client/services/qmt_http_client.py` 持有；`client/services/qmt_fallback.py::qmt_available()`
**改为委托**该函数（保留原函数名与签名，`reset_probe_cache()` 同步清熔断状态）。

**理由**：既有 `qmt_available()` 的 30 s 探测缓存与新的熔断状态若各存一份，必然漂移 ——
出现「门面以为 QMT 可用、收口处已熔断」这种自相矛盾的状态。

**2.2.5 探测本身也要便宜**：半开探测走一次 `_api_get("/api/sys/python_version", timeout=PROBE_TIMEOUT)`，
`PROBE_TIMEOUT = 3`（**短于常规 6 s**）且**不重试**（由 F2 的 `connect=0` 天然保证）。
→ 冷探测成本由实测 **6.74 s** 降到 **~2 s**（本机连接拒绝的物理下限，见 §4 R3）。

**2.2.6 日志级别**：熔断打开期间**每个调用不再打 WARNING**（实测一分钟 102 条，刷满日志），
改为：打开/关闭/退避延长各打 **1 条 WARNING**，熔断期间的调用打 **DEBUG**。

**2.2.7 连续读超时快速熔断（2026-10-24 补强）**：连接被拒会立即熔断，但 QMT 桥接
“能接受连接、却不返回数据”时异常类型是 `ReadTimeoutError`，原先永不熔断。实测该状态下
4 分钟产生 **56 个慢请求（38 个 >10 s）**，行情页多个 6~15 s 请求会占满浏览器连接池，
连懒加载的新页面 chunk 都无法及时获取，表现为“整个项目瘫痪、页面切不动”。

契约：

- **单次读超时**：保留既有 GET 重试语义，且**不打开熔断**；
- **连续 2 次读超时**：按“桥接持续无响应”处理，立即打开熔断；成功后计数清零；
- 熔断打开后仍在途的旧请求**不得重复延长 TTL**，避免一轮并发把 30 s 指数放大；
- half-open 探测读超时仍按失败处理并延长退避。


### 2.3 兜底语义：能兜的走 MySQL，不能兜的明确告知（用户指定）

**总原则（写死）**：QMT 不可用时，接口**一律返回 HTTP 200 且不抛异常**；
数据要么来自 **MySQL 真实历史数据**（带 `stale` 标记），要么是**明确的空态**，
**绝不伪造、绝不用占位值**；同时通过 §2.5 的通道**提示用户连接 QMT**。

| 类别 | 代表方法 | QMT 不可用时 | MySQL 有来源？ | 返回契约 |
|---|---|---|---|---|
| 日K | `get_kline` | 既有兜底 → `trade_stock_daily` | ✅ | 带 `source="mysql"` / `as_of` / `stale=true` |
| 股票代码 / 名称 | `get_all_stock_codes`、`get_stock_names` | 既有兜底 | ✅ | 同上 |
| 分时 | `get_intraday`、`get_5day_intraday`、`get_intraday_batch` | 读 `intraday_cache` | 🟡 **仅缓存过当天访问的标的** | 命中 → 带 `stale`；未命中 → **空态** |
| 实时行情 | `get_realtime_quote(s)` | 熔断 → **立即 `None`** | ❌ 无实时价 | **空态**（不得用日K收盘价冒充实时价） |
| 市场概览 / 涨跌停 / 情绪 / 板块 | `get_market_overview`、`get_limit_up_down_stats`、`get_market_sentiment`、`get_all_sectors_performance`、`get_sector_*` | 熔断 → 立即 `None` | ❌ 需全市场实时 | **空态**（既有「返回 None 而非全 0 广度」的行为保留） |
| 财务 / 采集 | `collect_financial`、`collect_all_financial`、`search_stocks` | 熔断 → 立即 `None` | ❌ | 任务记失败，**不抛异常** |
| **账户 / 持仓 / 委托 / 成交** | `get_account_info`、`get_positions`、`get_orders`、`get_deals`、`get_portfolio_summary` | 熔断 → 立即 `None` | ❌ **券商侧状态，库里没有** | **明确不可用 + 提示连接 QMT**（见 §2.4） |
| **下单 / 撤单** | `place_order`、`cancel_order` | 熔断 → `None` / `False` | ❌ | **fail-closed**：**绝不可显示成功**（见 §2.4） |

### 2.4 ⚠️ 诚实边界：有两类**无法**「转 MySQL 兜底」

用户希望「转 MySQL 兜底」—— 该诉求对**行情类**成立（日K/代码/名称/分时快照确实存在库里），
但对下面两类**物理上不成立**，本 spec 明确写清，**不用假数据填坑**：

1. **账户 / 持仓 / 委托 / 成交**：这是**券商侧状态**，本项目库里只有模拟盘 `sim_*` 表，
   **与真实账户无关** → 不可冒充。契约：返回「不可用」，前端显示
   **「需连接 QMT 才能查看账户」**，**不得显示 `0.00 资产 / 0 只持仓`**（那会被误读为「空仓」）。
2. **下单 / 撤单**：熔断时 `place_order` 返回 `None`、`cancel_order` 返回 `False` ——
   **fail-closed 已由既有代码保证**（已核：`if ret and ret.get("status") == "success"`、
   `bool(ret and ...)`），本 spec **不得破坏**这条。前端与 `order_proposal` 必须把
   `None`/`False` 呈现为**「未提交」**，绝不能呈现为成功。

### 2.5 提示用户的契约（「提示连接 QMT」，不报错）

1. **后端**：`GET /api/local/account/health` 已返回 `connected` / `error` / `last_check` / `source`
   —— **保留字段与语义不变**，并**复用熔断状态**（`connected == is_qmt_up()`），不新增探测。
2. **后端**：`GET /api/health` **纳入数据源状态**（新增字段，不删既有 `python` / `status`）：
   ```json
   {"python": "...", "status": "ok",
    "data_source": {"source": "qmt_http", "connected": false, "degraded": true,
                    "reason": "qmt_http 未连接", "checked_at": "2026-10-17 00:31:02"}}
   ```
   - `status` **不因数据源断开而改为 error**（服务本身是健康的）；降级信息放 `data_source.degraded`。
3. **前端**：新增**全局提示条**（数据源未连接时显示，文案写死）：
   - `数据源未连接：实时行情与账户不可用。历史数据来自 MySQL 兜底（非实时），请启动 QMT 终端后重试。`
   - 兜底数据（`stale=true`）在展示处带 **「历史」徽标**，与实时数据可区分。
   - 提示条**不阻断**页面渲染与轮询（用户仍能看到兜底数据）。

**2.5.1 MySQL 最近快照兜底与日期标识（2026-10-24 补强）**：

- 触发条件：实时源不可用，或实时源返回空；
- 覆盖：`GET /api/local/market/overview`、`GET /api/local/market/limit-up-down`、
  `GET /api/local/market/sentiment`；
- 数据来源：`market_snapshot_cache` 中该缓存键**最近交易日**的真实快照（允许已过期）；
- 响应必须附加 `source="mysql"`、`as_of="YYYY-MM-DD"`、`stale=true`，
  其中 `as_of` 取数据库 `trade_date`，**不得用当前日期猜测**；
- 前端对应卡片必须显示「历史数据（截至 YYYY-MM-DD）」，不能只显示时间 `HH:MM:SS`；
- 无任何历史快照时返回 HTTP 200 + `data=null` + 明确空态文案，不伪造全 0 数据；
- QMT 已熔断时直接查最近快照，不再先调用实时源；
- 账户、真实持仓、委托、成交没有 MySQL 历史来源，不得套用本兜底。

**全局提示条文案**：`数据源未连接：实时行情与账户不可用。历史数据来自 MySQL 兜底（非实时），请检查 QMT 数据源连接后重试。`

### 2.6 不变量汇总（review 时逐条核对）

1. **QMT 可用时，行为与改动前逐字节一致** —— 所有改动只在「失败路径」上生效。
2. `_api_get` / `_api_post` **签名不变**（`(path, body=None, timeout=6)` / `(path, timeout=6)`），
   返回值域不变（成功 `dict` / 失败 `None`）。
3. `qmt_available()` **函数名与签名不变**（`qmt_http_source.py` 等 4 处调用点零改动）。
4. HTTP 错误（4xx/5xx）**不打开熔断**，仍记 warning。
5. 下单/撤单 **fail-closed 语义不变**。
6. 无 MySQL 来源的能力**不伪造数据**（沿用 `qmt_fallback.py:1-11` 的合规边界）。
7. 熔断期间不打 WARNING 刷屏（改 DEBUG）。
8. `reset_probe_cache()` 同时清熔断状态（测试隔离依赖它）。

### 2.7 已知可疑行为（保留现状，不在本 spec 改）

- `tests/test_market_review.py:696` 断言 `len(TASKS) == 9`，实际已 10（spec 81 加了 `kline_probe`）
  —— **既有测试滞后**，与本 spec 无关，**不要顺手修**（见方案 §0.3.1）。
- 前端 `SimPage.vue:108` 的 `15 s` 轮询 `/sim/conditions`：本 spec **不改前端轮询间隔** ——
  F1 把该接口从 **54 s 降到亚秒**后，「周期 < 响应时间」这一堆积条件**自动消失**。
  该页自身仍可在后续补充同 endpoint 的 in-flight 守卫（见 §2.8）。
- 单次读超时仍不立即熔断：这不是遗漏，而是保留桥接短暂繁忙时的恢复机会；
  连续两次才说明持续无响应。

### 2.8 明确不在本 spec 范围

| 项 | 说明 |
|---|---|
| F3 探测提效（独立项） | 其中**必要部分**（探测短超时、不重试、退避）已并入 §2.2.5/§2.2.2；其余（如手动「重连」按钮）留后续 |
| F4 其他页面 in-flight 守卫 | 本 spec 已落地“切页取消旧只读 GET + 行情子组件离页停轮询”；其他页面同 endpoint 去重留后续 |
| F5 全局提示条 | **部分并入** §2.5 第 3 条（提示条 + 徽标）；更完整的告警路由（复用 spec 50）留后续 |

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] **F2**：`Retry` 配置为 `total=2, connect=0, backoff_factor=0.3, status_forcelist=[500,502,503,504]`；连接被拒时单次失败 **< 2.5 s**（`tests/test_qmt_circuit_breaker.py::test_connect_error_not_retried`）
- [x] **F2 不误伤**：读超时与 5xx **仍重试 2 次**（`tests/test_qmt_circuit_breaker.py::test_read_timeout_still_retried`）
- [x] **连续读超时熔断**：单次读超时不打开；连续 2 次打开且后续 HTTP 调用为 0（`tests/test_qmt_circuit_breaker.py::test_consecutive_read_timeouts_open_circuit`）
- [x] **前端切页优先**：`router.beforeEach` 取消旧页未完成的只读 GET，避免 QMT 慢请求占满浏览器连接（`client/ui/src/api/api.test.ts`）
- [x] **MySQL 最近快照兜底**：概览/涨跌停/情绪的实时源为空时返回最近快照，且 `source=mysql / as_of / stale=true`（`tests/test_market_stale_fallback.py`）
- [x] **日期徽标**：概览/涨跌停/情绪卡片展示「历史数据（截至日期）」；无快照时显示明确空态（`SectionEmptyStates.test.ts`）
- [x] **行情子组件离页清理**：KeepAlive 失活后停止 sparkline 30 s 刷新与补下载 5 s 重试，旧响应不得回写（`LimitUpDownSection.test.ts`）
- [x] **F1 打开**：连接类错误 → 熔断打开；**其后 `_api_post` 返回 `None` 且不产生任何 HTTP 请求**（用 monkeypatch 计数的 session 断言调用次数为 0）（`test_circuit_opens_on_connection_error`）
- [x] **F1 不误开**：HTTP 401/500（有响应）**不打开**熔断（`test_http_error_does_not_open_circuit`）
- [x] **F1 半开**：`CIRCUIT_TTL` 到期后放行**恰好 1 个**请求；成功 → 关闭；失败 → 延长（`test_half_open_single_probe`、`test_half_open_failure_extends_ttl`）
- [x] **F1 退避**：连续失败时长序列为 `30 → 60 → 120 → 240 → 300`（封顶）（`test_backoff_sequence_capped`）
- [x] **F1 并发**：多线程同时触发半开时**只有一个**真实 HTTP（`test_half_open_mutex_concurrent`）
- [x] **单一真源**：`qmt_fallback.qmt_available()` 与 `is_qmt_up()` 恒等；`reset_probe_cache()` 同时清熔断（`test_single_source_of_truth`）
- [x] **性能回归（核心验收）**：桥接不可达时
      `get_market_overview()` **< 1 s**（改动前实测 **33.72 s**）、
      `strategy_conditions` 的逐只 `get_realtime_quote` 路径 **< 1 s**（改动前 **53.9 s**）（`test_market_overview_fast_when_down`）
- [x] **日志不刷屏**：熔断期间 100 次调用产生的 **WARNING 行数 ≤ 2**（打开/关闭各 1），其余为 DEBUG（`test_no_warning_flood`）
- [x] **下单 fail-closed 不破**：熔断时 `place_order() is None`、`cancel_order() is False`（`test_order_fail_closed_when_circuit_open`）
- [x] **不伪造数据**：熔断时 `get_realtime_quote()` 返回 `None` 而**不是**日K收盘价或 `0.0`（`test_no_fabricated_price`）
- [x] **`/api/health` 纳入数据源**：含 `data_source.connected` / `degraded` / `reason`，且 `status` 仍为 `ok`（`tests/test_health_api.py`，**新增 5 用例**）
  - 真机实测（2026-10-17）：`{"status":"ok","python":"...","data_source":{"source":"qmt_http","connected":false,"degraded":true,"reason":"qmt_http 未连接","checked_at":"01:00:33"}}` —— **`status` 保持 `ok`**，降级只在 `data_source.degraded`；端点 **0.003s**（纯状态读取、无 IO），可安全 30s 轮询
  - 兼容性：既有测试只断言 `200`，新增字段不影响；**扁平结构未改成 `{code,data}` 信封**（外部监控/Docker HEALTHCHECK 依赖现状）
- [x] **`account/health` 语义不变**：字段与文案不变，且 `connected` 与熔断状态一致（真机实测 `connected:false`、`error:"qmt_http 未连接"`）
- [x] **前端提示条**：数据源未连接时显示固定文案、兜底数据带「历史」徽标；**空数据不崩**（`DataSourceBanner.test.ts`、`StaleBadge.test.ts`、`SectionEmptyStates.test.ts`）
  - ✅ **已落地**：`DataSourceBanner.vue`（30s 轮询 `/api/health`，`degraded===true` 才显示；文案写死「…请启动 QMT 终端后重试。」；`role="status"`）+ `AppLayout.vue` 挂载 + **8 个组件测试**（正常隐藏 / degraded 显示 / `data_source` 缺失不崩 / 响应为 null 不崩 / reason 缺失只隐藏原因行 / **后端不可达不误报** / 恢复后消失 / 卸载停轮询）；vitest **66 文件 674 用例全绿**；`client/static` 已重建
  - 🟡 **组件已备、接线未做**：**逐页「历史」徽标**（`stale=true` 时在展示处标注）—— 展示组件已就绪：`client/ui/src/components/common/StaleBadge.vue` + **9 条 vitest 用例**（`stale!==true` 一律不渲染、`asOf` 兼容 `20260926` 与 `2026-09-26` 两种写法、`title` 以「非实时行情」为语义核心）；**剩余 = 接线**（需改动 Holdings/Market/StockDetail 等多页，属独立项）。注意 `IntradayChart` / `KlineChart` 里的 `stale-badge` 是各自的**内联实现**（同名不同物，勿混）。当前由全局提示条承担区分职责
- [x] **QMT 可用时行为不变**：全量 `pytest tests/ -q` → **3609 passed / 10 skipped**；QMT 可用路径的既有用例全绿
- [x] 类型检查：对 QMT 核心文件运行 `mypy --follow-imports=skip --ignore-missing-imports client/services/qmt_http_client.py client/services/qmt_fallback.py client/app/account_api.py` → **no issues**。全项目历史 378 个 mypy 错误不在本 spec 范围
- [x] 文档：审查报告 §5 的 F1/F2 标记为已修，附改动前后实测数字，并补充账户离线提示

## 4. 风险与前置依赖

- **前置依赖**：无外部依赖。依赖既有 `qmt_fallback.py`（09-03 spec）的 MySQL 兜底能力、
  `account_api` 的健康端点、`client/app/server.py` 的 `/api/health`。
- **风险等级**：**中**（触及所有数据源调用路径，但只在失败路径生效）。
- **主要风险**：

  | # | 风险 | 缓解 |
  |---|---|---|
  | R1 | 熔断误开 → 把「桥接短暂抖动」当成「长时间不可用」，用户看到 30 s 空数据 | 打开条件是**连接类错误**（非 5xx）；`half-open` 在 30 s 后自动恢复；首次失败即开的代价由退避上限 300 s 兜住 |
  | R2 | 熔断状态与 `qmt_available()` 漂移 | §2.2.4 单一真源 + 专门测试 |
  | R3 | **本机连接拒绝要 ~2 s**（环境层，非代码问题）→ 亚秒目标对「冷探测那一次」不可达 | 这是物理下限：半开探测仍需 ~2 s。**验收标准只要求业务请求亚秒**（熔断后不发 HTTP），不要求探测本身亚秒。**该 2 s 需在报告里如实说明来源** |
  | R4 | 改动 `Retry` 影响「桥接启动中」的容错 | 保留 `read` 与 5xx 的 2 次重试；只有「连接被拒」这类**必然失败**的错误不重试 |
  | R5 | 下游把 `None` 误当「空数据」而非「未连接」 | §2.4 明确「账户类不得显示 0 资产/0 持仓」；前端提示条承担区分职责；下单已有 fail-closed |

- **预计工作量**：1.5 ~ 2 天（含测试与前端提示条）。

## 5. 实现锚点

- 实现（预计）：
  - `client/services/qmt_http_client.py`（**核心**：`Retry(connect=0)`、熔断状态机 `is_qmt_up()` / `_circuit_open()` / `_circuit_on_failure()` / `_circuit_on_success()`、`_api_get` / `_api_post` 前置短路、`PROBE_TIMEOUT`）
  - `client/services/qmt_fallback.py`（`qmt_available()` 改为委托 `is_qmt_up()`；`reset_probe_cache()` 同步清熔断）
  - `client/app/server.py`（`/api/health` 新增 `data_source` 字段）
  - `client/app/account_api.py`（`/account/health` 复用熔断状态）
  - `client/ui/src/components/layout/DataSourceBanner.vue`（**新增**）+ `AppLayout.vue` 挂载
  - `client/ui/src/api/health.ts`（如无）与 `stores/` 复用
  - `client/services/qmt_http_client.py`（连续读超时阈值 2 + half-open/在途请求保护）
  - `client/ui/src/api/client.ts` + `router/index.ts`（切页取消只读 GET）
  - `client/ui/src/pages/market/LimitUpDownSection.vue`（KeepAlive 失活停轮询、旧请求代际隔离）
  - `client/services/market_cache.py::get_latest_cached_snapshot()`（最近快照 + 交易日）
  - `client/app/market_api.py`（概览/涨跌停/情绪最近快照兜底与时效字段）
  - `client/ui/src/pages/market/{OverviewSection,LimitUpDownSection,SentimentSection}.vue`（历史日期徽标）
- `client/ui/src/stores/holdings.ts`（QMT 未连接时不请求资产/持仓，明确提示需连接 QMT）
- 测试（预计）：
  - `tests/test_qmt_circuit_breaker.py`（**新增**：F2 + F1 全部状态机用例，含性能回归与并发）
  - `tests/test_health_api.py`（**新增**：`/api/health` 的 `data_source` 契约）
  - `client/ui/src/components/layout/__tests__/DataSourceBanner.test.ts`（**新增**，`.test.ts` —— 见方案 §0.4 硬规则 9）
  - `client/ui/src/components/layout/__tests__/Sidebar.test.ts`（**不改** —— 提示条不是菜单项，菜单计数不变）
  - `client/ui/src/api/api.test.ts`（切页取消只读 GET）
  - `client/ui/src/pages/market/__tests__/LimitUpDownSection.test.ts`（失活后后台轮询停止）
- 文档：
  - `docs/2026-10-17-QMT不可用行为审查报告.md`（F1/F2 标记已修 + 前后数字）
  - `spec/README.md` 索引；`AGENTS.md` 若涉及新增前端组件则同步 `CLAUDE.md`

## 6. 兼容性影响

- **公共 import / API 路径**：
  - `QmtHttpClient._api_get` / `_api_post` **签名不变**；
  - `qmt_fallback.qmt_available()` / `reset_probe_cache()` **签名不变**（4 处调用点零改动）；
  - **新增** `qmt_http_client.is_qmt_up()`（纯新增 public 函数）；
  - `GET /api/health` **新增字段** `data_source`，**不删不改**既有 `python` / `status`；
  - `GET /api/local/account/health` **字段与语义完全不变**。
- **行为变更点（有意，共 3 处）**：
  1. 连接类失败的**耗时**由 ~6.7 s 降到 ~2.1 s（F2），且连续失败后**不再发 HTTP**（F1）→
     依赖「失败要慢」的测试若存在会变红（已核查：无此类断言）。
  2. 熔断期间 QMT 相关调用**不再打 WARNING**（改 DEBUG，只在状态跃迁时打 1 条）→
     依赖日志断言的测试需更新（`test_alert_router` 等采集告警用例**不在此列**，
     它们走 `alert_router` 而非 QMT 客户端）。
     实测效果：改动前桥接不可用时**一分钟 102 条**「连接失败」warning，改动后仅剩
     `熔断 30s` → `延长 60s` → `120s` → `240s` → `300s` 五条状态跃迁。
  3. **连续两次 QMT 读超时也会熔断**：单次读超时行为不变；若桥接持续无响应，
     后续 QMT 请求最多 30 s 内直接失败，恢复探测由 half-open 心跳负责。
  4. **切页会取消旧页未完成的只读 GET**：旧页不会再用过期响应回写；写请求不受影响。
  5. **`qmt_available()` 语义变更：不再自己发探测，改为委托熔断状态（无 IO）** ——
     这是 §2.2.4 单一真源的必然结果（两处各存一份必然漂移）。
     → `tests/test_qmt_fallback.py::TestProbe` 的 3 个用例按**原意图**重写
     （由「探测并缓存 30s」变为「查状态且 0 次探测」，意图「不重复探测 / 异常不冒泡 /
     reset 后复位」全部保留且更严格），**不是删除断言**：
     `test_probe_uses_cache` → `test_available_does_not_probe`（更强：一次都不探）、
     新增 `test_available_follows_circuit_state`（恒等断言）、
     `test_reset_clears_cache` → `test_reset_clears_circuit_state`。
     副作用（正向）：全量测试耗时从 ~412s 降到 **~103s**（QMT 相关路径不再每条等 6.7s）。
- **弃用**：无。`qmt_fallback._probe` 内部状态改为委托后**保留变量名**以免破坏测试的 monkeypatch。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-17 | 初稿：基于 `docs/2026-10-17-QMT不可用行为审查报告.md` 的实测根因，立 F2（重试分层）+ F1（收口点熔断）；兜底语义按用户指定「转 MySQL 兜底、不报错、提示连接 QMT」，并明确账户/交易两类**无法**兜底的诚实边界 | QMT 不可用行为审查 |
| 2026-10-17 | **F2 + F1 后端落地并实测**（状态 → `partially`）。实现锚点：`qmt_http_client.py`（`_request` 唯一出口 + 熔断状态机 + `_is_connect_class_error` + `Retry(connect=0)` + `check_connection(force=True)`）、`qmt_fallback.py`（`qmt_available()` 委托 `is_qmt_up()`）、`server.py` 心跳与 `account_api.py` 去重复探测。**实测收益**：`market/overview` 35.34s→**0.05s**、`sim/conditions` 53.89s→**0.01s**、`limit-up-down` 20.34s→**0.05s**、`account/orders` 6.75s→**0.00s**；单次失败 6.71s→**2.06s**。**回归**：`13 failed / 2460 passed`（失败数＝基线 13，零回归），且全量耗时 **412s → 103s**。**实现期两处勘误**：① §2.2.1 的连接类错误判定不能只看 `ConnectionError`（`requests` 把读超时也包成它）→ 改因果链 BFS，由 `test_read_timeout_still_retried` 挂起 socket 抓出；② 心跳/体检存在**重复探测**（check + ensure 同实现），已收敛。**未完成**：§2.5 的 `/api/health` 字段与前端全局提示条 | QMT 不可用行为审查 |
| 2026-10-17 | **F5（§2.5 故障可见性）落地**：`/api/health` 新增 `data_source` 块（`status` 语义保持「服务健康」，**不因数据源断开变 error**；端点无 IO、真机 **0.003s**，可安全 30s 轮询）+ 全局提示条 `DataSourceBanner.vue` 挂载进 `AppLayout`（文案写死、`role="status"`、后端不可达时不误报）。**测试**：`tests/test_health_api.py` **5 用例** + `DataSourceBanner.test.ts` **8 用例**全绿；vitest **66 文件 / 674 用例**全绿；`client/static` 已重建。**剩余**：逐页「历史」徽标（`stale=true` 的展示层标注，需动 Holdings/Market/StockDetail 多页，属独立项）、F4（收益已被 F1 覆盖） | QMT 不可用行为审查 |
| 2026-10-24 | **补齐“QMT 可连但读超时”故障模式**：连续 2 次读超时打开熔断；成功响应清零计数；熔断后在途旧请求不延长 TTL。前端路由切换取消旧只读 GET，`LimitUpDownSection` 在 KeepAlive 失活时停止 sparkline/补下载轮询并用请求代际阻止旧响应回写。实测日志依据：4 分钟 56 个慢请求、38 个 >10 s、累计等待 890 s。真实 socket 验证：两次 0.27 s 读超时后打开熔断，第三次 **0.000010 s** 且仅建立 2 条连接。目标测试：pytest 21 通过；vitest 2 文件 17 通过 | QMT 读超时卡死 |
| 2026-10-24 | **MySQL 最近快照兜底与日期标识落地**：概览/涨跌停/情绪在实时源不可用或返回空时读取 `market_snapshot_cache` 最近记录，返回 `source=mysql / as_of / stale=true`；三张卡片显示「历史数据（截至日期）」，无历史时返回 200 空态。QMT 熔断时直接走快照，不再先等实时源。真机实测三接口分别 **0.358s / 0.024s / 0.010s**，最近日期 **2026-10-21** | 用户要求：无数据源时提示检查连接并用 MySQL 最近数据兜底 |
| 2026-10-24 | 收口为 implemented：持仓页补 QMT 离线明确提示，前端提示条/历史徽标/账户边界验收完成；全量 pytest 3609 passed / 10 skipped，vitest 81 文件 / 799 例，vite build 通过，QMT 核心文件定向 mypy 无错误 | spec 95 |
