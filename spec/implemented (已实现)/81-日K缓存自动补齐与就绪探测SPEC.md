# 81-日K缓存自动补齐与就绪探测 SPEC

- **状态**:implemented
- **领域(feature-domain)**:market-data
- **更新于**:2026-11-15
- **负责人**:Claude Code + 用户

全市场日 K 定时采集已由通达信文件导入接管，`kline_probe` 与 `kline` 任务已于 2026-11-15 退役。以下记录原 QMT 缓存补齐方案，现行日 K 调度见 Spec 103。

## 1. 背景 / 目标

QMT 的 `market_data_ex` 只读终端本地缓存、不回源:缺缓存的日期返回**占位数据**
(量额全 0 且四价相等,spec 18 §2.1.1 事故)。此前占位修复全靠:

1. 用户**手动**在 QMT 终端「数据管理-补充数据」补齐(实测全市场 < 1 分钟);
2. 程序逐只 `/api/data/download_history` 回退下载——桥接在 tornado IOLoop 内
   **同步**执行,客户端 4 并发实际服务端串行(单只 2~10s,300 只 ≈ 10~50 分钟),
   且下载期间 IOLoop 被阻塞,行情/持仓/下单请求全部排队(盘中触发 = 卡死交易链路);
3. 批量路由 `batch_download_history` 为循环调用逐只同步接口,实测整体失败。

目标:用户已启用 QMT 终端「收盘清盘」自动补数据(全市场补日线/除权/分笔,
沪深北三所全勾)作为主通道;程序侧把「下载」自动化为纵深防御——**用户不再需要
手动去 QMT 终端补数据**。

## 2. 契约

### 2.1 三层防线(自上而下,上层失败下层兜底)

| 层 | 触发 | 职责 |
|---|------|------|
| 1 收盘清盘 | QMT 终端每日自动(用户已在数据管理面板启用,勾选 SSE/SZSE/BSE 三所 + 日线/除权/分笔) | 全市场当日增量入库 QMT 本地缓存(实测 < 1 分钟) |
| 2 就绪探测 + 程序化补下载 | 程序 15:20 定时任务 `kline_probe` | 抽样 200 只验证缓存真实占比 ≥95%;未就绪 → 全市场按缺口窗口补下载 → 复测 |
| 3 采集护栏 | 程序 15:30 `kline`(spec 18,不变) | repair_placeholder 定向补下载 + kline_quality 日级闸门(坏日显式拒写) |

### 2.2 桥接批量下载协议(`qmt_collect/CY_QMT_API.py`,需在 QMT 内重载策略生效)

- `POST /api/data/batch_download_history`:
  - `codes` 为**列表**(新协议):线程池内调用 `xtdata.download_history_data2`
    (官方批量引擎,内部多线程),**立即返回** `{"task_id", "total"}`;
    data2 抛异常时回退线程池逐只两段式下载(仍不阻塞 IOLoop)。
  - `codes` 为**逗号字符串**(旧协议):保留原逐只同步循环行为(兼容)。
  - 下载全部在 `ThreadPoolExecutor(max_workers=4)` 执行,**不再阻塞 tornado
    IOLoop**——消除"盘中采集卡死交易链路"。
- `GET /api/data/batch_download_progress?task_id=`:返回
  `{"finished", "total", "results": {code: {"ok", "error"}}}`;任务完成后保留 600s 清理。
- `codes` 列表提交时可覆盖全市场(7000 只一次 HTTP 提交)。
- `_cb` 回调未覆盖到的代码补 `ok=True`(QMT 对无错情形不产出失败条目;
  宁可信其成由客户端 market_data_ex 复读验证,避免无谓全量逐只重下)。

### 2.3 客户端 `QmtQuoteApi.download_history_batch`(按响应特征自动适配协议)

- POST 得 `task_id` → 按 `poll_interval`(默认 2s)轮询进度端点至
  `finished >= total`,按 `results.ok` 计数;`poll_timeout`(默认 600s)超时或
  **进度端点无响应(旧桥接)** → 立即回退逐只;
- POST 直接返回 `results` 且部分成功 → 直接用;全失败 → 回退逐只;
- 逐只回退 `_download_history_serial` 真并发 `max_workers` 默认 8、**上限 8**
  (瓶颈在 QMT 下载引擎并发度,客户端线程堆多无益);
- 回退语义保持 spec 18 兼容:任何路径 `ok==0` 都回退逐只,不静默成功。

### 2.4 `client/services/kline_probe.py`(新模块)

- `pick_sample_codes(sample=200)`:库内最新交易日股票等距抽样(复用
  demo/check_kline_source.py 逻辑);
- `probe_recent(days=5, codes=None)`:只读探测(不触发下载),按
  `kline_quality.placeholder_flags` 统计每日真实/占位比特;某日抽样**整体无数据**
  也判坏日(宁可误报多幂等下载一次,不可漏报让占位入库);无交易日/无股票抛
  `ValueError`;
- `MIN_REAL_RATIO=0.95`(正常日仅 ~0.2% 停牌占位,阈值留足余量);
- `download_window(bad_days)`:起点 = 最早坏日 - 5 自然日,终点 = 今天;
- `run_probe(repair=True)`:探测 → 未就绪时全市场补下载 → 复测,返回
  `{"ready", "bad_days", "real_ratio", "downloaded", "window", "recheck", ...}`;
  `repair=False` 只探测不动手;复测仍未就绪**不抛异常**(第三层闸门兜底);
  库内无股票(首次部署)返回 `{"skipped": True}`。

### 2.5 定时任务

- `task_registry.TASKS` 新增 `kline_probe`(第 0 个,调度 15:20 早于 kline 15:30);
- `task_scheduler.CRON_JOBS` 同步注册(工作日 15:20);
- `data_inventory.NON_COLLECTOR_TASKS` 加入 `kline_probe`(只下载不落库,
  不参与数据新鲜度矩阵);`data_gap_alert.TASK_SCHEDULE` **不登记**
  (该表只登记写数据的采集任务,探测断档不值得告警)。

## 3. 验收标准

- [x] 桥接:codes 列表 → 异步批量 + 进度端点;下载不阻塞 IOLoop;AST/GBK 编解码校验通过
- [x] 客户端:两种协议自动适配,全失败/超时/端点缺失按契约回退,回退并发上限 8(9 用例)
- [x] kline_probe:抽样/判定/窗口/全流程 14 用例全绿;未就绪→补下载→复测;复测失败不抛
- [x] 任务注册:`kline_probe` 在 TASKS 第 0 位,15:20 cron 注册,早于 15:30 采集(2 用例)
- [x] 既有回归:test_kline_collector / test_kline_quality / test_qmt_http_source /
      test_qmt_fallback / test_task_api 全绿
- [ ] **实测待验证(需要 QMT 终端重载桥接策略后)**:download_history_data2 在现网
      终端可用性;15:20 探测 + 15:30 采集无人值守跑通一轮

## 4. 实现锚点

- 桥接:`qmt_collect/CY_QMT_API.py`(BatchDownloadHistoryHandler 重写 +
  BatchDownloadProgressHandler + 路由 /api/data/batch_download_progress)
- 客户端:`client/services/qmt_quote_api.py`(download_history_batch 协议适配)
- 探测:`client/services/kline_probe.py`
- 任务:`client/services/task_registry.py`(_fn_kline_probe + TASKS) +
  `client/services/task_scheduler.py`(CRON_JOBS) +
  `client/services/data_inventory.py`(NON_COLLECTOR_TASKS)
- 测试:`tests/test_kline_probe.py`(14)、`tests/test_batch_download.py`(9)、
  `tests/test_task_scheduler.py`(+2)
- 辅助:重写脚本 `demo/_rewrite_bridge_download.py`(GBK 文件变更留痕,不入库)

## 5. 兼容性影响

- 桥接旧协议(逗号字符串 codes)行为不变——但**客户端已切新协议**,旧客户端若直接
  调 POST 会走回逐只同步,行为与重写前一致;
- `download_history_batch` 签名新增 `poll_interval/poll_timeout` 关键字参数,
  既有位置参数调用兼容;`max_workers` 默认 4→8(上限 8 不变);
- 等待实测确认 `download_history_data2` 可用性;若其异常,桥接自动退线程池逐只,
  行为仍正确(只是速度回到分钟级)。

## 6. 变更记录

| 日期 | 改了什么 | 关联 |
|---|---|---|
| 2026-10-08 | 初版:用户启用收盘清盘后,桥接批量下载重写(data2+线程池+异步进度)、客户端协议适配、15:20 就绪探测任务 | spec 18 §2.1.1 |
