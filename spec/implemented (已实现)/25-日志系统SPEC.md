# 日志系统 SPEC

- **状态**：implemented
- **领域（feature-domain）**：system
- **更新于**：2026-08-22
- **负责人**：Claude

## 1. 背景 / 目标

### 问题
- 项目**零日志配置**：约 22 个文件已用 `logging.getLogger(__name__)`，但无任何 handler，所有 info/debug 经根 logger lastResort 静默丢弃，环节是否执行完全不可见。
- 82 处零散 `print()` 无统一 tag 与级层，无法检索/过滤。
- Flask 无全局异常钩子（`errorhandler` 全项目零命中），服务异常靠各接口内部 try/except 消化，出问题难以定位。
- 存量 Bug：`client/app/server.py:83/89` 引用未定义的 `logger`，缓存清理失败分支抛 `NameError`。

### 目标
- 统一日志基础设施（标准库 logging，零新依赖），配置一次即让全部现有 logger 生效（INFO 起）。
- 请求级访问日志 + 全局异常兜底（未处理异常落盘含堆栈）。
- 数据流链路日志：行情采集 → 缓存命中/回源 → 存储 → API 的走向清晰可追踪。
- 前端"日志"页实时查看（滚动落盘 + 过滤/搜索/着色），替代盲调试。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 配置节（client/settings.yaml 新增 `logging`）

```yaml
logging:
  level: INFO          # 根级别
  dir: client/logs     # 日志目录（相对项目根）
  file: app.log        # 日志文件名
  max_bytes: 10485760  # 10MB 滚动
  backup_count: 5
  console: true        # 是否同时输出控制台
```

### 2.2 统一基础设施 API（新增 `client/app/logging_setup.py`）

```python
def setup_logging(cfg: Optional[dict] = None, force: bool = False) -> Path:
    """配置根 logger：RotatingFileHandler + StreamHandler（幂等）。
    cfg 覆盖默认 {level,dir,file,max_bytes,backup_count,console}；force=True 重建（测试隔离）。
    返回日志文件绝对路径。"""

def get_log_path() -> Path:
    """当前日志文件路径（setup 后有效）"""

def tail_log(after: int = 0, level: str = "", keyword: str = "", limit: int = 500) -> dict:
    """读取当前日志文件。
    after=客户端已知文件总行数；after > 实际行数（发生轮转）→ 返回 next=0 让前端清屏。
    level 按行内级别字段过滤；keyword 子串过滤；取尾部 limit 行。
    返回 {"lines": [...], "next": int, "total": int}"""
```

- 日志行格式（恒定，前端解析依赖）：`%(asctime)s | %(levelname)s | %(name)s | %(threadName)s | %(message)s`。
- 幂等保证：根 logger 已含目标文件相同的 RotatingFileHandler 则跳过；`threading.Lock` 保护；测试用 cfg 覆盖路径 + force 重置。

### 2.3 请求访问日志与异常兜底（新增 `client/app/access_log.py`）

```python
def register_access_log(app: Flask) -> None:
    """before_request 记录 per_request 起点；after_request 输出 [API] 行；
    errorhandler(Exception) 未处理异常落盘堆栈并返回统一 500；HTTPException 保持原响应。"""
```

- `@app.after_request`：`logger.info("[API] %s %s %d %.1fms", method, path, status, ms)`；跳过静态资源（`/assets/`、`.js/.css` 后缀）。
- `@app.errorhandler(Exception)`：`isinstance(e, HTTPException)` → 返回其原响应；否则 `logger.exception("[API] %s %s → 500", ...)` + `jsonify({"code":500,"msg":"服务器内部错误"})`。
- daemon 线程裸崩兜底：进程级 `threading.excepthook` → `logger.error("[THREAD] %s: %s\n%s", thread.name, e, tb)`。
- APScheduler 任务异常兜底：`task_scheduler.start_scheduler()` 内 `_scheduler.add_listener` 监听 `EVENT_JOB_EXECUTED/EVENT_JOB_ERROR` → job 失败 `logger.error("[JOB] %s error: %s", job_id, exception)` / 完成 `logger.info("[JOB] %s done", job_id)`（job id 即任务 key）。

### 2.4 日志查询 API（新增 `client/app/log_api.py`，`server.py` 注册 `url_prefix="/api/local"`）

```
GET /api/local/logs?after=&level=&keyword=&limit=
返回 {"code":200, "data": {"lines": [...], "next": int, "total": int}}
```

### 2.5 前端日志页（新增，走现有 get<T> 封装）

- `client/ui/src/pages/LogsPage.vue`：顶部过滤条（级别 select ALL/DEBUG/INFO/WARNING/ERROR + 关键字输入防抖 + 暂停/恢复 + 清屏 + 自动滚动开关）+ 只读日志视口 + 底部"已加载 N 行"。行内着色：`[FLOW]` 金色、`[API]` 青色、ERROR 红、WARNING 橙、DEBUG 灰。
- 更新方式：**5s setInterval + after 游标轮询续读**（不用 SSE）；`next===0` 时清屏重载（文件轮转）。页面隐藏时暂停轮询；前端最多保留 2000 行，后端用 `deque(maxlen=limit)` 只保留尾部候选，避免反复整文件装入内存。
- 路由：`/logs`（name=`logs`，meta.title=日志）；Sidebar `menuItems` 加 `{key:'logs', label:'日志'}`（插在"定时任务"与"设置"之间）；新增 `IconLogs.vue` 参照 IconCron 结构。

### 2.6 数据流链路埋点（`[FLOW]`/`[TASK]`/`[DB]` 前缀，INFO 级为主）

原则：先让"已埋但静默"的 info 生效（根级别设 INFO 后 task_scheduler/kline_collector/task_api 自动可见），再补缺失回源点。行号以实际为准：

| 文件 | 位置 | 埋点 |
|------|------|------|
| `client/services/market_cache.py` | `get_cached_snapshot` 内存/DB 命中、DB 过期三分支（现 debug） | 提 info + `[FLOW] 快照缓存命中[内存/DB]/已过期: <key>` |
| `client/services/intraday_cache.py` | `get_intraday` 内存/DB 命中/过期 | 同上 `[FLOW] 分时缓存...` |
| `client/services/qmt_http_source.py` | `get_intraday`/`get_kline` 回源与写库处 | `[FLOW] 分时/日K回源 <code>` |
| `client/app/market_api.py` | overview/limit-up-down/sentiment/sectors/rankings 缓存未命中重算分支 | `[FLOW] 快照回源重算: <key>` |
| `client/services/task_registry.py` | `run_task` 起点/成功/失败三处（手动+定时共用入口） | `[TASK] <key> 启动 / 完成(%.1fs) / 失败: <err>` |

- `local_db.py`：`logger.debug("[DB] %s", sql[:120])`（debug 防噪）；异常 `logger.exception` 留栈。
- 采集进度 `print()`（news/report/calendar/financial/kline/catalyst collector）迁移为 `logger.info`（承载"采集环节是否执行"）；启动横幅类 print 保留。

### 2.7 集成点

- `client/app/server.py`：模块级补 `logger = logging.getLogger(__name__)`（修复 L83/89 NameError）；`main()` 读 yaml 后、`get_agent()` 前调 `setup_logging()`；`create_app()` 内幂等调 `setup_logging()` + `register_access_log(app)` + 注册 `log_bp`。
- `.gitignore`：新增 `client/logs/`。

### 2.8 不变量 / 边界

- 日志行格式恒定，前端解析依赖其不变。
- 日志文件仅由 RotatingFileHandler 写；`tail_log` 只读不写。
- 轮转后 `next` 重置为 0，前端清屏重载。
- 缓存命中/回源为流程走向关键节点，INFO 保留；`[DB]` SQL 明细维持 DEBUG。
- 全局 errorhandler 不得吞 HTTPException 语义（404 走原响应）。
- 测试不得写入/污染项目真实日志目录。

### 2.9 已知可疑行为

- `client/app/server.py:83/89` 引用未定义 `logger` → 缓存清理失败分支抛 `NameError`（**存量 bug，本 spec 修复**并配回归测试）。
- 22 个文件 logger 命名不统一（`__name__` 与硬编码 "task_scheduler" 混用）——功能正常，不强制统一，列为后续可选清理。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `setup_logging` 幂等（二次调用 handler 不翻倍）、根级别正确、生成 RotatingFileHandler、写入后文件产生行
- [x] `tail_log` 对 after/level/keyword/limit 过滤正确；文件轮转后返回 next=0
- [x] `GET /api/local/logs` 返回 `{code,data:{lines,next,total}}`，参数生效
- [x] 请求 `/api/health` 产生 `[API] GET /api/health 200 xx.xms` 行
- [x] 未处理异常落盘含堆栈并返回统一 500 JSON；HTTPException（404）保持原响应
- [x] `server._prewarm_scan_cache` 在缓存清理抛错时不抛 NameError（回归锁定）
- [x] 行情缓存命中/回源产生 `[FLOW]`；`run_task` 产生 `[TASK]` 启动/完成/失败
- [x] 前端 `/logs` 页实时刷新、级别/关键字过滤、暂停/恢复、清屏、`[FLOW]`/`[API]` 着色
- [x] 测试全绿：新增 test_logging_setup / test_log_api / test_access_log / test_logging_regression + 存量回归（pytest tests/）
- [x] 类型检查通过（mypy client/）；文档已同步（spec、CLAUDE.md、tests/README.md）

## 4. 实现锚点（implemented）

- 实现：
  - `client/app/logging_setup.py` — 基础设施 + tail_log
  - `client/app/access_log.py::register_access_log` — 访问日志 + 异常兜底
  - `client/app/log_api.py::log_bp` — 日志查询 API
  - `client/app/server.py` — 挂载 + logger NameError 修复
  - `client/services/market_cache.py` / `intraday_cache.py` — [FLOW] 缓存命中/过期埋点
  - `client/services/task_registry.py` — [TASK] 启动/完成/失败埋点
  - `client/services/task_scheduler.py::start_scheduler` — APScheduler [JOB] 监听
  - `client/ui/src/pages/LogsPage.vue` + `api/logs.ts` + `router/index.ts` + `layout/Sidebar.vue` + `icons/IconLogs.vue`
- 测试：`tests/test_logging_setup.py`（17）、`tests/test_access_log.py`（9）、`tests/test_logging_regression.py`（2）
- 文档：`client/settings.yaml`（logging 节）、`.gitignore`（client/logs/）、CLAUDE.md、tests/README.md

## 5. 兼容性影响

- **公共 import / API 路径**：
  - 新增 `from client.app.logging_setup import setup_logging, tail_log`；`from client.app.access_log import register_access_log`；`log_bp` 注册 `/api/local/logs`。
  - 已有 logger 调用零改动即受益（仅需项目启动走 `setup_logging`）。
- **弃用**：无（print 采集迁移为并行替换，形成期两者并存无妨）。
- **依赖**：标准库 logging + Flask（均已存在）。

## 6. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-08-22 | 初稿（planned）：统一日志基础设施 + 访问日志/异常兜底 + 链路埋点 + 前端日志页 | - |
| 2026-08-22 | 实现完成（implemented）：logging_setup + access_log + log_api + LogsPage + [FLOW]/[TASK]/[JOB] 埋点 + 28 测试全绿，修复 server.py logger NameError | - |
| 2026-11-03 | 性能修复：轮询 2s→5s、页面隐藏暂停、前端最多 2000 行、后端改为固定内存尾部读取，并补 LogsPage 测试 | - |
