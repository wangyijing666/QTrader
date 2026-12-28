# 分级告警路由 SPEC

- **状态**：implemented
- **领域（feature-domain）**：system / ai-agent
- **更新于**：2026-12-04
- **负责人**：QTrader
- **来源**：参考项目调研报告 `docs/2026-09-23-参考项目调研报告-CASE-AI量化系统.md` §4（P1）

## 1. 背景 / 目标

参考项目有统一的告警分级路由（`alerting/alert_router.py`：`INFO/WARN/CRITICAL/FATAL` 四级 + 控制台/钉钉/企微/邮件四渠道 + INFO 聚合），我方则**各处各写各的**：

- spec 46「数据补充告警」→ 自己 `logger.warning` + `print`
- spec 47「数据完整性看板」→ 只出 API，不推送
- 采集任务失败（`task_registry`）→ 只 `logger.error`
- 交易计划触发（`plan_monitor`）→ 直接调 `feishu.broadcast_alert`

**并且取证到一个正在生效的静默失效**（本次实测）：

```
>>> broadcast_alert("取证：告警路由测试", "...")
NameError: name 'time' is not defined     # client/feishu/notify.py:81
```

`notify.py` 用 `time.time()` 做去重但**从未 `import time`**；`feishu_users` 表中确有 1 个 `notify_enabled=1` 用户，因此 `get_notify_users()` 非空 → 必过 `time.time()` 这行 → 抛错；而调用点 `plan_monitor.py:425` 是 `except Exception: pass`，于是**「交易计划触发」的飞书推送自上线起一直静默失败**，只有前端弹窗在工作。

目标：建立**统一告警路由**（分级 → 渠道 → 聚合 → 去重抑制 → 统计），让"哪里出错、推没推出去、被抑制了几次"都可查；并把任务失败、交易计划触发和手动系统体检接入。同时补上参考项目**没有**的能力：指纹去重、抑制窗口、渠道失败可见。

## 2. 契约（对外行为，必须稳定的那部分）

2026-12-04 起默认只写本机控制台、日志和最近告警。成功落到本机后按指纹抑制重复，弃用的飞书不会产生失败计数或重推积压。显式注入的外部通道仍按原有级别、重试与统计处理。

### 2.1 服务 `client/services/alert_router.py`

```python
class AlertLevel(IntEnum):
    INFO = 0      # 仅记日志 + 入聚合缓冲，不实时推
    WARN = 1      # 实时告警
    CRITICAL = 2  # 实时推 + 升级标记（日志/消息前缀 [CRITICAL]）
    FATAL = 3     # 实时推 + 通道失败重试 3 次

def alert(level, title, message, source="", key=None, now=None) -> dict
def flush_info(now=None) -> dict          # 聚合 INFO 并推送一条汇总
def get_stats() -> dict
def recent(limit=50) -> list[dict]
def reset() -> None                       # 测试隔离
def set_sinks(sinks=None) -> None          # 通道注入（测试/自定义）
```

**路由矩阵**：

| 级别 | 控制台/日志 | 显式注入的外部通道 | 聚合 |
|---|---|---|---|
| INFO | ✅ `info` | ❌ | ✅ 入 deque，攒批 |
| WARN | ✅ `warning` | ✅ | ❌ |
| CRITICAL | ✅ `error` | ✅（前缀 `[CRITICAL]`） | ❌ |
| FATAL | ✅ `critical` | ✅（前缀 `[FATAL]`） | ❌ |

**返回结构**（每次调用都返回，便于调用方判断与日志）：
```json
{"level": "warn", "title": "...", "source": "...", "fingerprint": "ab12…",
 "sent": true, "suppressed": false, "suppressed_count": 0, "channels": {"console": true}}
```

**去重与抑制（参考项目没有）**：
- 指纹 = `key`（显式）或 `sha1(title|message)[:12]`
- 同一指纹在 `DEDUP_WINDOW`（默认 300s）内**只推一次**；后续命中 `suppressed=True` 且 `suppressed_count` 累加，并把**累计次数**在窗口结束时不再单独补发（简化，见 §7）
- `flush_info()` 汇总 INFO 时，对被抑制次数 >0 的指纹在汇总文案里带 `（×N）`

**不变量**：
- `alert()` **绝不抛异常**：通道失败 → 记 `stats.failed` + `logger.exception`，返回值 `sent=False`
- FATAL 通道失败重试 3 次（间隔 0，可注入 `sleep` 以便测试）
- 线程安全（`threading.Lock` 保护缓冲/计数）
- 只读不写业务表；默认 `channels` 仅含 `console`

### 2.2 修复 `client/feishu/notify.py`（**顺带修的既有缺陷**）

- 补 `import time`（`broadcast_alert` 不再 `NameError`）
- 去重 TTL 提为模块常量 `DEDUP_TTL = 300.0`，去重表加锁（线程安全）
- 新增 `reset_dedup()`（测试隔离）
- `broadcast_alert` 保持 `(title, content) -> int`（成功人数）签名不变

### 2.3 生产接入（启动自动告警除外）

| 位置 | 级别 | key（去重指纹） |
|---|---|---|
| `task_registry._run` 任务异常 | `CRITICAL` | `task:{task_key}` |
| `plan_monitor` 计划触发 | `CRITICAL` | `plan_alert:{alert_id}` |
| `system_api.system_health_notify` 手动体检 | `CRITICAL` | `health:{出错项列表}` |

- 三个点走 `alert_router.alert(...)`；`plan_monitor` 不再直连 `broadcast_alert`
- 启动数据缺口与启动系统体检只写日志/页面状态，不自动经 router 推送飞书
- 渠道失败由 router 统计（`get_stats()`），不再静默

### 2.4 API `client/app/alert_api.py`（prefix `/api/local/alerts`）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/stats` | 各级别 发送/抑制/失败 计数 + INFO 缓冲长度 |
| GET | `/recent?limit=50` | 最近告警（倒序，含级别/标题/来源/时间/是否被抑制） |
| POST | `/flush` | 立即聚合推送 INFO 缓冲 |

### 2.5 待重推队列（**实测发现的必要补充**）

实测发现：**启动期告警比飞书通道就绪早**（耗时随网络/飞书侧波动，实测 1~4s：18:45:52 告警 → 18:45:53 ready；2026-09-28 那次 53.36s 告警 → 56.79s ready），因此启动告警的外部推送必然落空——修复前是「静默丢失」，修复后 `failed:1` 可见但仍未送达。

补充契约：外部渠道投递失败（WARN+）的告警进入**待重推队列**（`PENDING_MAX=20` 条 / `PENDING_TTL=600s`），由以下时机补发：

- 服务启动完成、飞书通道**真正就绪**后（`server.py main()` 显式 `retry_pending()`）。就绪判定为**轮询真实状态**（`FeishuBotManager.wait_until_ready(timeout=15)`），不能用固定 sleep 近似——建连耗时波动时固定等待要么白等要么不够（首次落地用 `sleep(2)`，实测短于 3.4s 的建连，补推二次落空、积压留到体检报 error）
- `POST /api/local/alerts/retry`
- 补推成功后同指纹**进入抑制窗口**（视为已推送，避免重复刷屏）；仍失败则留在队列；过期条目丢弃并计数
- **`notify.broadcast_alert` 的去重时间戳只在投递成功后记录**（实测踩坑：发送前记账会让"通道未就绪"的失败尝试占用 300s 去重窗口，把补推挡掉——首次落地时补推因此失败，改为成功才记账后补推即达）

**真实投递证据（2026-09-23 19:02，隐藏方式重启实测）**：

| 时刻 | 事件 | 结果 |
|---|---|---|
| 19:02:36 | 启动自检发 WARN 告警 | `飞书 channel 未就绪，跳过通知` → `0/1` 失败 → 入待重推队列 |
| 19:02:39 | 通道就绪后 `retry_pending()` | **`飞书通知广播完成: 1/1 成功`**（用户飞书收到「数据补充告警」） |
| — | 统计 | `counters={sent:1, retried:1, failed:1}`、`pending` 空 |

**固定 sleep 的竞态与修复（2026-09-28 重启复现）**：

| 时刻 | 事件 | 结果 |
|---|---|---|
| 11:49:53.36 | 启动自检发 WARN「数据补充告警」 | 通道未就绪 → `0/1` 失败 → 入队列 |
| 11:49:55.54 | `sleep(2)` 后 `retry_pending()` | 通道**仍未就绪**（56.79 才 ready）→ 二次失败、条目留队列 |
| 11:49:57.11 | 启动体检读到 `failed=1` | `alerts: error`／失败 1／1 条待重推 |
| 12:43:58.87 | 修复后重启：就绪即补推 | `alerts: ok`／无积压 |

修复两处：①`retry_pending` 前由固定 `sleep(2)` 改为 `feishu_manager.wait_until_ready(timeout=15)` 轮询等真实就绪（未启动、已放弃重连、等待期间被停止均立即返回，不白等）；②`FeishuBotManager.start()` 前置配置校验——缺 `app_id/app_secret` 直接抛，不起一个永远连不上、只会让调用方白等的后台线程。测试 `tests/test_feishu_manager.py` 7 例锁定三态与配置失败。

### 2.6 已知边界

- **无后台定时 flush**：INFO 聚合由"下一次 `alert()` 调用或显式 `/flush`"触发；不引入新线程（Flask 进程内已有调度器，后续可挂 P1-5 健康检查）
- **无告警恢复/关闭**：只做抑制，不做"故障恢复通知"（后续 spec）

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `AlertLevel` 四级别齐全；路由矩阵逐级验证（INFO 不推飞书、WARN+ 推）
- [x] `alert()` 返回结构完整（level/title/source/fingerprint/sent/suppressed/suppressed_count/channels）
- [x] 指纹去重：同 key 在窗口内第二次 `suppressed=True` + 计数累加；不同 key 不受影响；窗口过后可再推（注入 `now`）
- [x] FATAL 通道失败重试 3 次；`alert()` **任何情况下不抛异常**
- [x] `flush_info()` 汇总 INFO（含被抑制 `×N`），清空缓冲；再次 flush 无内容时不推送
- [x] `get_stats()` 计数与操作一致；`recent()` 倒序且受上限约束
- [x] **`broadcast_alert` 不再 `NameError`**（有测试：有用户 + 无 channel → 返回 0 且不抛）
- [x] 生产接入点有测试（任务失败触发 CRITICAL；`plan_monitor` 不再直连 notify；手动体检触发 CRITICAL）；启动数据缺口与启动体检不自动推送
- [x] API 3 端点 200 + 结构；不影响既有端点
- [x] 类型检查 + 测试全绿；文档已同步

## 4. 风险与前置依赖

- **前置依赖**：`client/feishu/notify.py`、`client/feishu/users.py`、`system_health`、`task_registry`、`plan_monitor`
- **风险等级**：中
- **主要风险**：① 接入点改动可能影响既有告警路径（缓解：router 内部兜底 + 原日志保留）；② 去重窗口设太短会刷屏、太长会漏报（默认 300s，与飞书既有 TTL 一致，可注入覆盖）；③ 测试若真发飞书会打扰用户（缓解：测试注入 sink，绝不打真实渠道）
- **预计工作量**：1.5 人天

## 5. 实现锚点

- 实现：`client/services/alert_router.py`（`AlertLevel`/`alert`/`flush_info`/`get_stats`/`recent`/`reset`/`set_sinks`）
- 修复：`client/feishu/notify.py`（`import time` + `DEDUP_TTL` + 锁 + `reset_dedup`）
- 接入：`client/services/task_registry.py`、`client/services/plan_monitor.py`、`client/app/system_api.py`
- API：`client/app/alert_api.py` + `client/app/server.py`（注册 blueprint）
- 测试：`tests/test_alert_router.py`、`tests/test_feishu_notify.py`

## 6. 兼容性影响

- **公共 import**：新增 `client.services.alert_router`；`client.feishu.notify` 增加 `DEDUP_TTL` / `reset_dedup`（既有函数签名不变）
- **行为变更**：任务失败、交易计划触发、手动体检经 router 推送（日志格式统一、新增去重）；启动数据缺口和启动体检不自动推送；`plan_monitor` 的飞书推送**从静默失败变为真正可用**
- **弃用**：无

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-09-23 | 初稿 + 落地（源自调研报告 §4；顺带修复 `notify.py` 缺 `import time` 导致「交易计划触发」推送静默失效）；落地中实测发现「启动告警早于通道就绪 1 秒」，补充**待重推队列**（`retry_pending`）闭环 | - |
| 2026-09-28 | 补推等待由固定 `sleep(2)` 改为 `FeishuBotManager.wait_until_ready` 轮询等真实就绪（修竞态：建连 3.4s > sleep 2s 时补推二次落空、体检误报 `alerts: error`）；`start()` 前置配置校验避免白等；新增 `tests/test_feishu_manager.py` 7 例 | - |
| 2026-10-24 | 取消启动数据缺口与启动体检的自动飞书推送；手动体检、任务失败和交易计划告警保留 | - |
