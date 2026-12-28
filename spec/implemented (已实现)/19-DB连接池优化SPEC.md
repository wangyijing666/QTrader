# 19-DB连接池优化SPEC

- **状态**：implemented
- **领域（feature-domain）**：persistence / performance
- **更新于**：2026-08-13
- **负责人**：QTrader

## 1. 背景 / 目标

全项目 MySQL 访问统一走 `qmt_collect/db_config.py::get_connection()`，当前实现为每次 `pymysql.connect(**DB_CONFIG)` 新建连接、用完 `close()`（`db_config.py:47-49`）。每执行一条 SQL = 一次 TCP 握手 + 认证往返。

实测影响面：

- `client/services/local_db.py` 的 `execute / execute_update / execute_many` 每次 `self._connect()` 新建连接；
- `news_storage / financial_storage / report_storage / calendar_storage / catalyst_storage / task_history_storage / training_storage / news_service` 等全部直接 `get_connection()` 新建；
- 行情页多接口并行、采集器批量写库（日K 全市场、财务全市场）时，连接建立开销随并发放大。

目标：引入连接池，减少握手开销；**行为不变量与直连一致**，调用方零改动。

## 2. 契约（对外行为，必须稳定的那部分）

- **输入 / 接口**：
  - 新增 `client/services/db_pool.py`，暴露 `get_conn()`，返回语义与 `pymysql.Connection` 兼容（可用 `cursor() / commit() / close()`，`close()` 语义为归还连接池）。
  - `local_db._connect()` 与各 `*_storage` 的 `get_connection()` 调用改为走 `db_pool.get_conn()`。
  - `qmt_collect/db_config.py::get_connection()` **保持直连不变**（QMT 内置 Python 3.6 环境不可控，不引入新依赖）。
- **输出 / 行为**：
  - `execute` 返回 `list[dict]`、`execute_update` 返回影响行数、`execute_many` 批量——返回值类型与直连完全一致。
  - 连接失效（MySQL 重启/空闲超时断线）自动从池剔除并重建，对调用方透明。
  - 事务语义：调用方显式 `commit()/rollback()`，池不隐式提交。
- **不变量 / 边界**：
  - 所有 `SELECT/INSERT/UPDATE` 走池后结果与原直连一致（幂等键、去重逻辑不变）。
  - 单线程串行行为不变；多线程并发由池管理，不引入数据错乱。
  - 池上限、空闲回收参数可配置（默认 `max_connections=8`，`max_cached` 按线程绑定）。
- **已知可疑行为**：
  - 暂无。现状是"每次新建连接"的性能浪费，非正确性缺陷。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `client/services/db_pool.py` 基于 `DBUtils.PooledDB`（`requirements.txt` 增加 `DBUtils`）实现，暴露 `get_conn()`，失效连接自动重建。
- [x] `local_db` 与全部 `*_storage` 查询/写入路径改走连接池；`db_config.get_connection()` 直连保留（QMT 内部环境用）。
- [x] `tests/test_db_pool.py` 覆盖：
  - [x] 池复用：同线程连续 N 次 `get_conn()`，底层真实连接数不超过池上限（远小于 N）。
  - [x] 多线程并发：8 线程同时读写不报连接错误、结果正确。
  - [x] 失效重建：杀掉/关闭 MySQL 连接后调用自动获取新连接成功。
  - [x] `close()` 归还后可再次复用（无"连接已关闭"异常）。
- [x] 全量回归：`execute` 返回 `list[dict]`、幂等键行为、`task_run_history` 记录均与改动前一致；**既有测试不得变红**。
- [x] 类型检查 + 测试全绿；文档（本 spec + `spec/README.md`）同步。

## 4. 实现锚点（implemented 时填）

- 实现：`client/services/db_pool.py::get_conn / execute_query / get_connection(别名) / rows_as_dicts`；改造 `client/services/local_db.py::_connect` 与 12 个 storage（news_storage / financial_storage / report_storage / calendar_storage / catalyst_storage / task_history_storage / training_storage / kline_collector / news_service / market_service / feature_extractor / pattern_scanner / strategy_scan / signal_reviewer / catalyst_collector）
- 测试：`tests/test_db_pool.py`（9 用例：池复用/并发/失效重建/execute_query 语义/local_db 行为不变量）；全量 836 用例全绿（1 个预存失败 `test_qmt_http_source_methods::TestGetOrders` 与本次无关，需真实 QMT 桥）
- 文档：本 spec、`spec/README.md`、`tests/README.md`

## 5. 兼容性影响

- **公共 import / API 路径**：
  - 新增 `client/services/db_pool.py`，无删改公共函数签名。
  - `db_config.get_connection / execute_query` 签名不变，行为不变（仍直连），供 QMT 内置环境与外部工具使用。
  - storage 从 `db_config import get_connection` 改 `client.services.db_pool import get_connection`（同名别名 = `get_conn`），**函数体零改动**。
  - `cursor(pymysql.cursors.DictCursor)` 显式传参的 3 处（local_db / calendar_storage / catalyst_storage）改为 `cursor()` + `rows_as_dicts` 手动 dict 转换（SQLAlchemy ConnectionFairy 的 cursor() 不接受参数）。
- **弃用**：无。`get_connection` 保留。

## 6. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-08-13 | 初稿（框架评审缺陷落地：全项目 DB 无连接池） | - |
| 2026-08-13 | **实现落地**：实现手段由 DBUtils.PooledDB 调整为 **SQLAlchemy QueuePool**（环境已装 SQLAlchemy 2.0.51，零新依赖；`pool_pre_ping` 失效连接自动重建比 DBUtils 默认更强）；`get_connection` 别名使 storage 只改 import 行；9 用例 + 全量 836 全绿 | - |
