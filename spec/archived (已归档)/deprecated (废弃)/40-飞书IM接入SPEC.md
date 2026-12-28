# 飞书 IM 接入 SPEC

- **状态**：archived / deprecated
- **领域（feature-domain）**：ai-agent / im-integration
- **更新于**：2026-12-04
- **负责人**：Claude Code
- **前置 SPEC**：`10-AI工具集SPEC.md`（38 个 AI 工具）、`04-01-Agent系统实现计划SPEC.md`（对话 API）

---

## 1. 背景 / 目标

2026-12-04 起弃用飞书。服务启动、独立机器人命令、签名聊天、晨报和告警均已撤下飞书收发。旧状态接口报告 `retired`，旧管理和晨报推送接口返回 HTTP 410。凭据、历史会话、订阅及 Trace 按原归属保留。下文记录弃用前的设计。

QTrader 的 AI 对话能力（38 个工具 + 多轮 ReAct 循环）目前只能通过浏览器 Web 界面使用。为了让团队成员在飞书里直接与 AI 交互（查行情、查持仓、生成交易计划等），需要将 AI 对话接入飞书 IM。

**参考实现**：`本地参考资料（路径略）`（lark-oapi 飞书长连接 + CardKit 流式卡片）

### 需求确认（2026-09-02）

- **使用场景**：单聊（不需要群聊 @机器人）
- **AI 对话**：直接复用现有 `/api/agent/chat-stream` API（38 个工具）
- **输出方式**：流式卡片（CardKit streaming card），实时显示生成过程
- **工具展示**：流式展示工具调用进度（正在调用 XXX → 成功/失败）
- **会话管理**：支持 `/new` 命令清除上下文
- **消息格式**：Markdown 格式（友好展示）
- **部署方式**：本地运行

### 进阶需求（2026-09-02）

- **自动启动**：Flask 启动时自动启动飞书机器人（daemon 线程）
- **心跳机制**：WebSocket 断线自动重连 + 定期心跳包保活
- **前端控制**：设置页显示连接状态 + 启动/停止按钮
- **跨端共享**：飞书会话与网页会话共享上下文（同一用户看到相同历史）

### 主动推送需求（2026-09-02）

- **场景**：交易计划告警触发时，同时推送到飞书（与网页端 WebSocket 广播并行）
- **前提**：用户需先和机器人聊过一次天（激活 chat_id），后续才能收到主动推送
- **chat_id 存储**：首次对话时记录到 `feishu_users` 表（chat_id 持久稳定，不因重启变化）
- **通知开关**：前端设置页可开启/关闭飞书推送
- **推送内容**：告警类型 + 股票代码 + 触发条件 + 操作建议

### 目标

- 飞书机器人接收用户单聊消息，转发到 QTrader AI 对话引擎
- AI 回复以 **Markdown 格式**一次性输出到飞书
- 支持**多轮对话**（按 chat_id 隔离会话上下文）
- 支持 `/new` 命令清除上下文重新开始
- 工具调用过程在卡片中可见

---

## 2. 契约（对外行为）

### 2.1 架构

```
飞书用户
  ↓ 发送消息
飞书开放平台（WebSocket 长连接）
  ↓ im.message.receive_v1 事件
Flask 后端（FeishuBotManager daemon 线程）
  ↓ 调用 QTrader AI 对话
  ↓ 消息存入 MySQL
  ↓ 回复飞书
飞书用户（收到 Markdown 回复）
```

### 2.2 输入 / 接口

**飞书消息输入**：
- 单聊：用户直接发送文本消息
- 忽略：机器人消息、非文本消息、空消息
- 支持 `/new` 命令清除会话上下文

**环境变量配置**（`.env`）：
```
FEISHU_APP_ID=cli_xxxx          # 飞书应用 App ID
FEISHU_APP_SECRET=xxxx          # 飞书应用 App Secret
FEISHU_ENCRYPT_KEY=xxxx         # 事件加密密钥（可选）
FEISHU_VERIFICATION_TOKEN=xxxx  # 事件验证 Token（可选）
```

**数据库表**：

| 表名 | 说明 |
|------|------|
| `feishu_users` | 飞书用户表（chat_id, user_id, notify_enabled） |

**后端 API 端点**：

| 端点 | 方法 | 说明 |
|------|------|------|
| `/api/local/feishu/status` | GET | 获取飞书机器人连接状态 |
| `/api/local/feishu/start` | POST | 启动飞书机器人 |
| `/api/local/feishu/stop` | POST | 停止飞书机器人 |
| `/api/local/feishu/notify` | POST | 发送飞书通知（内部调用） |

### 2.3 输出 / 行为

**流式输出**：使用 CardKit 流式卡片，实时显示生成过程

- 工具调用阶段：显示"**调用工具：** XXX..."
- 工具结果：显示"→ XXX：成功/失败"
- 文本生成：实时追加内容
- 最终完成：关闭流式，显示完整回复

**心跳机制**：
- WebSocket 断线后自动重连（最多 5 次，指数退避）
- 定期发送心跳包保活（每 30 秒）
- 连接状态实时更新（online/offline/reconnecting）

**主动推送机制**：
- 用户首次对话时自动记录 `chat_id`（持久稳定，重启不变）
- 告警触发时，同时推送到飞书（与网页端 WebSocket 广播并行）
- 推送内容：告警类型 + 股票代码 + 触发条件 + 操作建议
- 前端设置页可开启/关闭推送

**会话共享**：
- 飞书 chat_id 映射到 QTrader session_id
- 同一用户在飞书和网页看到相同历史

### 2.4 不变量 / 边界

- 飞书消息文本需清洗（去除 @提及标签、SDK 占位符、连续空格）
- 机器人自身消息不处理（避免循环）
- 断线重连期间消息缓存，重连后补发
- 消息大小限制：飞书单条消息最大 30KB

---

## 3. 技术方案

### 3.1 核心依赖

| 依赖 | 版本 | 用途 |
|------|------|------|
| `lark-oapi` | >=1.7.2 | 飞书 SDK：FeishuChannel（WebSocket 长连接）+ CardKit 流式卡片 |
| `python-dotenv` | - | 加载 `.env` 配置 |

> **无需公网服务器**：lark-oapi 的 FeishuChannel 通过 WebSocket 长连接接收事件，本地开发即可跑通。

### 3.2 飞书开发者后台配置

1. 创建企业自建应用 → 获取 App ID / App Secret
2. 添加「机器人」能力
3. 事件订阅 → 选择**长连接（WebSocket）模式** → 订阅 `im.message.receive_v1`
4. 开通权限：

| 权限 scope | 用途 | 必须 |
|------------|------|------|
| `im:message` | 消息 API 基础权限 | 是 |
| `im:message.p2p_msg:readonly` | 接收单聊消息 | 是 |
| `im:message.group_at_msg.include_bot:readonly` | 接收群聊 @消息 | 群聊场景 |
| `im:message:send_as_bot` | 发送消息/卡片 | 是 |
| `cardkit:card:read` | 读取 CardKit 卡片 | 是 |
| `cardkit:card:write` | 创建/更新 CardKit 卡片 | 是 |

5. 发布版本 → 企业管理员审批

### 3.3 模块设计

```
client/
├── feishu/                    # 新增：飞书接入模块
│   ├── __init__.py
│   ├── config.py              # 环境变量加载与校验
│   ├── channel.py             # FeishuChannel 初始化与连接
│   ├── message.py             # 消息接收、文本提取、@清洗
│   ├── card.py                # 流式卡片：创建、追加、更新、完成
│   ├── bridge.py              # 核心桥接：飞书消息 → QTrader API → 飞书卡片
│   └── commands.py            # 斜杠命令处理（/new, /help 等）
├── feishu_bot.py              # 入口脚本：启动飞书长连接常驻进程
```

### 3.4 核心流程（bridge.py）

```python
async def handle_message(channel, text, chat_id, message_id):
    """处理一条飞书消息：调用 QTrader API → 流式输出到卡片"""

    # 1. 获取/创建 QTrader 会话
    session_id = get_or_create_session(chat_id)

    # 2. 创建流式卡片
    async def card_producer(stream):
        # 调用 QTrader chat-stream API（SSE）
        async for event in call_chat_stream(session_id, text):
            if event.type == "chunk":
                await stream.append(event.content)
            elif event.type == "tool":
                await stream.append(f"\n> 调用工具: {event.name}...\n")
            elif event.type == "tool_result":
                status = "成功" if event.ok else "失败"
                await stream.append(f"> {event.name}: {status}\n")
            elif event.type == "error":
                await stream.append(f"\n**错误**: {event.message}\n")

    await stream_markdown_card(channel, chat_id, card_producer, reply_to=message_id)
```

### 3.5 QTrader API 调用方式

桥接层通过 `httpx` 调用 QTrader 现有的 SSE 端点：

```python
async def call_chat_stream(session_id: str, message: str):
    """调用 QTrader /api/agent/chat-stream，yield SSE 事件"""
    async with httpx.AsyncClient() as client:
        async with client.stream(
            "POST",
            "http://127.0.0.1:5858/api/agent/chat-stream",
            json={"message": message, "session_id": session_id},
            timeout=120,
        ) as resp:
            async for line in resp.aiter_lines():
                if line.startswith("data: "):
                    yield parse_sse_event(line[6:])
```

---

## 4. 验收标准

- [x] Flask 启动时自动启动飞书机器人 daemon
- [x] 飞书机器人能接收单聊文本消息并回复
- [x] AI 回复以流式卡片形式输出（实时显示生成过程）
- [x] 工具调用进度在卡片中可见（正在调用 → 成功/失败）
- [x] 多轮对话正常（上下文保持）
- [x] `/new` 命令能清除会话上下文
- [x] WebSocket 断线后自动重连（最多 5 次）
- [x] 定期心跳包保活（每 30 秒）
- [x] 设置页显示连接状态（online/offline/reconnecting）
- [x] 设置页有启动/停止按钮
- [x] 用户首次对话时自动记录 chat_id
- [x] 告警触发时同时推送到飞书（代码已实现，待告警触发验证）
- [x] 前端设置页可开启/关闭飞书推送
- [x] 机器人自身消息不处理（无循环）

## 4.1 实现进度表

| 模块 | 功能 | 状态 | 文件 | 备注 |
|------|------|------|------|------|
| **核心桥接** | 飞书消息接收 | ✅ 完成 | `bridge.py` | WebSocket 长连接 |
| **核心桥接** | AI 对话调用 | ✅ 完成 | `ai_bridge.py` | httpx SSE 解析 |
| **核心桥接** | 流式卡片输出 | ✅ 完成 | `bridge.py` | CardKit stream() |
| **核心桥接** | 工具进度展示 | ✅ 完成 | `bridge.py` | 中文标签映射 |
| **会话管理** | 多轮对话 | ✅ 完成 | `bridge.py` | chat_id → session_id 映射 |
| **会话管理** | /new 命令 | ✅ 完成 | `bridge.py` | 清除会话上下文 |
| **生命周期** | 自动启动 | ✅ 完成 | `manager.py` | Flask daemon 线程 |
| **生命周期** | 断线重连 | ✅ 完成 | `manager.py` | 指数退避，最多 5 次 |
| **生命周期** | 心跳保活 | ✅ 完成 | `manager.py` | 30 秒间隔 |
| **生命周期** | 启动/停止控制 | ✅ 完成 | `manager.py` | API + 前端按钮 |
| **数据存储** | chat_id 记录 | ✅ 完成 | `users.py` | MySQL feishu_users 表 |
| **数据存储** | 通知开关 | ✅ 完成 | `users.py` + `api.py` | 前端 toggle 开关 |
| **推送通知** | 告警飞书推送 | ⏳ 待验收 | `notify.py` | 代码已实现，等告警触发验证 |
| **推送通知** | 前端控制 | ✅ 完成 | `SettingsPage.vue` | 连接状态 + 通知开关 |
| **配置管理** | .env 加载 | ✅ 完成 | `config.py` | App ID/Secret 等 |
| **消息处理** | 文本清洗 | ✅ 完成 | `message.py` | @提及 + SDK 占位符 |
| **后端集成** | Flask 路由注册 | ✅ 完成 | `server.py` | /api/local/feishu/* |
| **后端集成** | 告警集成 | ✅ 完成 | `plan_monitor.py` | plan_alert 触发时推送 |
| **前端集成** | API 接口 | ✅ 完成 | `api/feishu.ts` | status/start/stop/notify |
| **前端集成** | 设置页 UI | ✅ 完成 | `SettingsPage.vue` | 状态+按钮+通知开关 |

---

## 5. 风险与前置依赖

### 前置依赖

- QTrader 后端正常运行（Flask 5858 端口）
- AI 对话 API 可用（`/api/agent/chat-stream`）
- 飞书企业账号 + 管理员权限（创建自建应用）

### 风险等级：低

| 风险 | 概率 | 影响 | 缓解措施 |
|------|------|------|---------|
| 飞书 SDK 版本兼容性 | 低 | 中 | 锁定 lark-oapi>=1.7.2，参考已验证的 demo |
| WebSocket 长连接断开 | 中 | 低 | SDK 内置自动重连机制 |
| QTrader API 响应慢 | 中 | 中 | 设置合理超时 + 用户友好的等待提示 |
| 飞书权限审批周期 | 高 | 低 | 提前申请；开发阶段用测试企业 |

### 预计工作量

- 2-3 天（桥接层核心逻辑 + 流式卡片 + 多轮会话）
- 0.5 天（飞书后台配置 + 权限申请）

---

## 6. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|------|---------|----------------|
| 2026-09-02 | 初稿 | - |
| 2026-12-04 | 归档飞书渠道。网页聊天、晨报正式稿和本机告警继续使用。 | Spec 50、112、118 |
| 2026-09-02 | 完成全部实现：飞书接入 + 流式卡片 + 心跳重连 + 告警推送 + 前端控制 | commit 8f3a34d |
