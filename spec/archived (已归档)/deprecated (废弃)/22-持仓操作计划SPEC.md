# 22-持仓操作计划 SPEC

> 状态：**deprecated**（2026-09-24 归档；原 implemented 2026-08-18）
> 领域：market-data / trade-plan
> 定位：持仓操作计划——基于真实持仓 + 行情/大盘环境 + AI 分析，生成加仓/持有/减仓/止损建议。
>
> **归档原因**：本 spec 描述的落库方案是 **Markdown 文件工作流**（写入 `.md` + 文件锁 + 路径穿越防护 + 确认指令格式），该方案已被 **MySQL `trade_plan` 表**取代——见 `28-交易计划持续生效整改SPEC.md`（§1.1 明确"当前 `trade_plan` 把交易计划按当日快照建模"）与 `client/services/trade_plan.py`。本文件保留作为初版设计的留档；**现行契约以 28-spec 为准**。文末「验收标准」章节的条目（写文件 / 文件锁 / 路径穿越等）均属已废弃契约，不予维护。

## 背景

持仓页（HoldingsPage）展示真实持仓行情，但缺乏**操作建议**；交易计划页（PlansPage.vue）是占位页（"即将上线"）；AI 工具只可被动问答调用，无法主动为用户生成结构化的持仓操作方案。

本功能落地"持仓 → AI 操作建议 → Markdown 文件 → 前端展示"闭环：手动点击"生成计划"，通过多轮对话调用 AI Agent，为每只持仓股生成详细交易计划并写入 Markdown 文件，前端解析并以卡片形式展示。

## 系统架构

### 架构图

```mermaid
graph TB
    subgraph 前端
        UI[PlansPage.vue]
        ChatPanel[AI 对话面板]
    end

    subgraph 后端
        API[plans_api.py]
        TradePlan[trade_plan.py]
        StockFileTools[stock_file_tools.py]
        ChatAPI[chat_api.py]
    end

    subgraph AI Agent
        Ethan[Ethan 交易策略师]
        Tools[内置工具集]
    end

    subgraph 数据存储
        MySQL[(MySQL)]
        Files[Markdown 文件]
    end

    UI -->|点击生成按钮| ChatPanel
    ChatPanel -->|SSE 流式| ChatAPI
    ChatAPI -->|调用| Ethan
    Ethan -->|调用| Tools
    Tools -->|get_positions| MySQL
    Tools -->|get_market_env| MySQL
    Tools -->|get_market_quote| API
    Tools -->|write_stock_file| StockFileTools
    StockFileTools -->|写入| Files
    Files -->|读取| API
    API -->|返回| UI
```

### 数据流程图

```mermaid
sequenceDiagram
    participant User as 用户
    participant UI as PlansPage
    participant Chat as AI 对话面板
    participant Agent as Ethan Agent
    participant Tools as 内置工具
    participant Files as Markdown 文件

    User->>UI: 点击"生成交易计划"
    UI->>Chat: 发送第一轮提示词
    Note over Chat: 第一轮：获取基础数据
    Chat->>Agent: 调用 get_positions
    Agent-->>Chat: 返回持仓信息
    Chat->>Agent: 调用 get_market_env
    Agent-->>Chat: 返回大盘环境
    Chat->>Agent: 调用 get_market_quote
    Agent-->>Chat: 返回实时行情
    Agent->>Agent: 分析数据并生成计划预览
    Agent-->>Chat: 展示交易计划预览

    Chat-->>User: 显示交易计划预览
    User->>Chat: 确认写入交易计划
    Chat->>Agent: 调用 write_stock_file
    Agent->>Tools: 写入交易计划.md
    Tools->>Files: 写入文件
    Files-->>Tools: 写入成功
    Tools-->>Agent: 返回成功
    Agent-->>Chat: 显示完成消息

    Chat-->>UI: 显示"交易计划已生成"
    UI->>UI: 自动刷新加载交易计划
    UI->>Files: 读取交易计划.md
    Files-->>UI: 返回文件内容
    UI->>UI: 渲染 Markdown 为卡片
```

## 接口定义

### 1. 用户交互流程

**入口**：`PlansPage.vue` → 点击"生成交易计划"按钮 或 AI对话面板

**用户体验流程**：
```mermaid
sequenceDiagram
    participant User as 用户
    participant UI as PlansPage
    participant Chat as AI 对话面板
    participant Agent as Ethan Agent
    participant Tools as 内置工具
    participant Files as Markdown 文件

    User->>UI: 点击"生成交易计划"按钮
    UI->>Chat: 发送简单提示词
    Note over Chat: "帮我生成xxx股票的交易计划"
    Chat->>Agent: 识别意图
    Agent->>Tools: 调用 get_positions
    Agent->>Tools: 调用 get_market_env
    Agent->>Tools: 调用 get_market_quote
    Agent->>Agent: 分析数据并生成计划预览
    Agent-->>Chat: 展示交易计划预览

    Chat-->>User: 显示交易计划预览
    User->>Chat: 确认写入交易计划
    Chat->>Agent: 调用 write_stock_file
    Agent->>Tools: 写入交易计划.md
    Tools->>Files: 写入文件
    Files-->>Tools: 写入成功
    Tools-->>Agent: 返回成功
    Agent-->>Chat: 显示完成消息

    Chat-->>UI: 显示"交易计划已生成"
    UI->>UI: 自动刷新加载交易计划
```

**前端触发流程**：
```typescript
function doGenerate() {
  // 发送简单提示词，让AI自动识别意图并执行流程
  const prompt = `帮我生成 ${stockName}(${stockCode}) 的交易计划`
  chatStore.sendMessage(prompt)
  errMsg.value = '正在生成交易计划...'
}
```

**AI自动执行流程**：
1. AI识别"生成xxx股票的交易计划"意图
2. 自动调用工具获取数据（get_positions、get_market_env、get_market_quote）
3. 生成交易计划预览
4. 展示给用户确认
5. 用户确认后调用write_stock_file写入文件

### 2. AI 工具调用

**工具列表**（按调用顺序）：

| 工具名称 | 功能 | 输入 | 输出 |
|---------|------|------|------|
| `get_positions` | 获取持仓信息 | 无 | `{data: [{stock_code, stock_name, volume, avg_price, last_price, ...}]}` |
| `get_market_env` | 获取大盘环境 | 无 | `{data: {label, trending_ratio, avg_adx}}` |
| `get_market_quote` | 获取实时行情 | `{code: string}` | `{data: {price, change_pct, volume, ...}}` |
| `write_stock_file` | 写入交易计划 | `{code, filename, content}` | `{data: {filename, path, size}}` |

### 3. 后端 API

**端点列表**：

| 方法 | 路径 | 功能 | 参数 | 返回 |
|------|------|------|------|------|
| `GET` | `/api/local/plans/stock-plan` | 读取交易计划 | `code` | `{code:200, data: {exists, content, path}}` |
| `POST` | `/api/local/plans/stock-plan/delete` | 删除交易计划 | `{code}` | `{code:200, data: {deleted, msg}}` |
| `POST` | `/api/local/plans/generate` | 生成交易计划 | `{stock_code?}` | `{code:200, data: {...}}` |

## 数据结构

### 交易计划 Markdown 格式

```markdown
# {股票名称}({股票代码}) 交易计划

> 更新日期：{日期} | 现价 {价格}（{涨跌幅}）

## 一、当前操作建议：**{建议}**
{详细说明}

## 二、仓位计划
| 项目 | 数值 |
|---|---|
| 当前持仓 | {数量} 股 |
| 持仓成本 | {成本} 元 |
| 持仓市值 | 约 {市值} 元 |
| 占总资产 | 约 {占比}% |
| 目标仓位 | {目标} |
| 下一步行动 | {行动} |

## 三、出场计划
### 止盈条件
- **第一目标**：{条件}
- **第二目标**：{条件}

### 止损条件
- **硬止损**：{条件}
- **预警线**：{条件}

## 四、加仓计划
### 1. 跌补（回踩企稳加仓）
- **触发条件**：{条件}
- **操作**：{操作}

### 2. 突破加仓（趋势确认）
- **触发条件**：{条件}
- **操作**：{操作}

## 五、判断逻辑
{详细分析}
```

### JSON 输出约束

```json
{
  "action": "add|hold|reduce|stop_loss",
  "confidence": 0-100,
  "reason": "操作理由",
  "risk": "风险提示"
}
```

## 前端展示

### 页面布局

```mermaid
graph LR
    subgraph 左侧面板
        A[持仓列表]
        B[文件列表]
    end

    subgraph 右侧面板
        C[持仓摘要卡片]
        D[操作建议卡片]
        E[仓位计划卡片]
        F[出场计划卡片]
        G[加仓计划卡片]
        H[判断逻辑卡片]
        I[K线图卡片]
    end

    A -->|点击选中| C
    B -->|切换文件| D
    C --> D
    D --> E
    E --> F
    F --> G
    G --> H
    H --> I
```

### 组件说明

| 组件 | 功能 | 显示条件 |
|------|------|---------|
| 持仓摘要 | 显示股票名称、代码、持仓数量、成本、现价、盈亏 | 始终显示 |
| 操作建议 | 显示当前建议（加仓/持有/减仓/止损）+ 说明 | planExists = true |
| 仓位计划 | 显示当前持仓比例、目标占比、下一步行动 | planExists = true |
| 出场计划 | 显示止盈止损条件 | planExists = true |
| 加仓计划 | 显示跌补和突破加仓条件 | planExists = true |
| 判断逻辑 | 显示详细分析（可折叠/展开） | judgmentLogic 非空 |
| K线图 | 显示 60 日 K 线 + MA20/MA60 + 触发线 | planExists = true |

### K 线图配置

```typescript
{
  // 触发线配置
  markLine: {
    data: [
      { yAxis: 成本价, label: '放量站上成本线加仓 {价格}' },
      { yAxis: MA60, label: '回踩 MA60 企稳加仓 {价格}' },
      { yAxis: 止损价, label: '止损线 {价格}' }
    ]
  },
  // 图例位置
  legend: { top: 30, left: 'center' },
  // 网格间距
  grid: { left: '5%', right: '5%', bottom: '25%' }
}
```

## 安全性与健壮性

### Critical 级别（必须修复）

#### 1. 用户确认流程（采用方案 A：预览+人工确认）

**设计决策**：采用"预览+人工确认"模式，金融场景必须人工确认。

**流程定义**：
```mermaid
sequenceDiagram
    participant User as 用户
    participant UI as PlansPage
    participant Chat as AI 对话面板
    participant Agent as Ethan Agent
    participant Tools as 内置工具
    participant Files as Markdown 文件

    User->>UI: 点击"生成交易计划"
    UI->>Chat: 发送简单提示词
    Note over Chat: "帮我生成xxx股票的交易计划"
    Chat->>Agent: 识别意图
    Agent->>Tools: 调用 get_positions
    Agent->>Tools: 调用 get_market_env
    Agent->>Tools: 调用 get_market_quote
    Agent->>Tools: 调用 get_kline_data
    Agent->>Agent: 分析数据并生成计划预览
    Agent-->>Chat: 展示交易计划预览（JSON + Markdown）

    Chat-->>User: 显示交易计划预览
    Note over UI: 显示"确认写入"/"取消"按钮
    User->>UI: 点击"确认写入"
    UI->>Chat: 发送确认指令
    Note over Chat: "/confirm_plan 600519.SH"
    Chat->>Agent: 识别确认指令
    Agent->>Tools: 调用 write_stock_file
    Tools->>Files: 写入交易计划.md
    Files-->>Tools: 写入成功
    Tools-->>Agent: 返回成功
    Agent-->>Chat: 显示完成消息

    Chat-->>UI: 显示"交易计划已生成"
    UI->>UI: 自动刷新加载交易计划
```

**前端实现**：
```typescript
// 生成预览（不写入文件）
async function doGenerate() {
  if (!selectedCode.value) return
  const stockName = selectedPos.value?.stock_name || selectedCode.value

  // 发送简单提示词
  const prompt = `帮我生成 ${stockName}(${selectedCode.value}) 的交易计划`
  chatStore.sendMessage(prompt)
  errMsg.value = '正在生成交易计划预览...'

  // 显示确认按钮
  showConfirmButtons.value = true
}

// 确认写入
function doConfirmWrite() {
  if (!selectedCode.value) return
  const confirmPrompt = `/confirm_plan ${selectedCode.value}`
  chatStore.sendMessage(confirmPrompt)
  showConfirmButtons.value = false
  errMsg.value = '正在写入交易计划...'

  // 30秒后自动刷新
  setTimeout(() => loadPlan(), 30000)
}

// 取消
function doCancel() {
  showConfirmButtons.value = false
  errMsg.value = '已取消生成'
}
```

**AI Skill 定义**：
```markdown
## 工作流程

### 第一步：生成预览（不写入文件）
1. 调用 get_positions 获取持仓信息
2. 调用 get_market_env 获取大盘环境
3. 调用 get_market_quote 获取实时行情
4. 调用 get_kline_data 获取 60 日 K 线
5. 生成交易计划预览（JSON + Markdown）
6. **仅展示预览，不调用 write_stock_file**

### 第二步：等待用户确认
1. 展示预览后，在末尾提示："如需写入文件，请点击'确认写入'按钮"
2. **不要主动调用 write_stock_file**

### 第三步：用户确认后写入文件
1. 收到确认指令（如 "/confirm_plan 600519.SH"）
2. 调用 write_stock_file 写入文件
3. 显示完成消息

## 确认指令格式
- 用户点击"确认写入"按钮 → 发送 "/confirm_plan {stock_code}"
- AI 收到后执行 write_stock_file
```

**关键约束**：
- AI 在第一步**绝对不能**调用 write_stock_file
- 必须等待用户点击"确认写入"按钮
- 前端显示"确认写入"/"取消"按钮，用户必须手动确认

#### 2. K 线图工具注册给 AI

**问题**：AI 工具列表未包含 `get_kline_data`，导致 AI 无法获取历史 K 线数据，交易计划中的 MA60 价格与前端 K 线图不一致。

**解决方案**：
```python
# 在 client/tools/market_tools.py 中注册新工具
def get_kline_data(**kwargs) -> dict:
    """获取历史 K 线数据（用于计算 MA、生成交易计划）"""
    from client.services.market_service import get_market_service
    ms = get_market_service()
    kline = ms.get_kline(code, period=period, count=count)
    if not kline:
        return {"error": f"获取 K 线数据失败: {code}"}
    return {"data": kline}
```

#### 3. 文件写入安全漏洞（路径穿越）

**解决方案**：
```python
import re
SAFE_FILENAME_PATTERN = re.compile(r'^[\w\-\.]+\.md$')
SAFE_CODE_PATTERN = re.compile(r'^[A-Z0-9.]{6,12}$')

def write_stock_file(**kwargs) -> dict:
    code = kwargs.get("code", "")
    filename = kwargs.get("filename", "")

    if not SAFE_CODE_PATTERN.match(code):
        return {"error": f"股票代码不合法: {code}"}
    if not SAFE_FILENAME_PATTERN.match(filename):
        return {"error": f"文件名不合法: {filename}"}
    if ".." in filename or "/" in filename or "\\" in filename:
        return {"error": "文件名包含非法路径字符"}
```

#### 4. 并发写入与数据竞态

**解决方案**：
```python
import portalocker
import tempfile

def write_stock_file(**kwargs) -> dict:
    stock_dir = _resolve_stock_dir(code)
    lock_path = stock_dir / ".write.lock"

    with portalocker.Lock(lock_path, timeout=10):
        tmp_fd, tmp_path = tempfile.mkstemp(dir=stock_dir, suffix=".tmp")
        try:
            with os.fdopen(tmp_fd, 'w', encoding='utf-8') as f:
                f.write(content)
            Path(tmp_path).rename(file_path)
        except Exception as e:
            os.unlink(tmp_path)
            raise e
```

#### 5. Markdown 解析的脆弱性

**解决方案**：采用结构化 JSON + Markdown 混合模式

```typescript
interface TradePlanJson {
  action: 'add' | 'hold' | 'reduce' | 'stop_loss'
  action_label: string
  action_reason: string
  confidence: number
  position_plan: {
    current_weight: string
    target_weight: string
    next_actions: Array<{price: number, shares: number, distance: string, amount: string}>
  }
  exit_plan: {
    take_profit: Array<{condition: string, action: string, price: string}>
    stop_loss: Array<{condition: string, action: string, price: string}>
  }
  add_plan: Array<{type: string, condition: string, action: string, price: string, distance: string}>
  judgment_logic: string
  raw_data: {kline_ma20: number, kline_ma60: number, cost_price: number, current_price: number}
  markdown: string
}
```

#### 6. AI 工具调用失败的无感降级

**解决方案**：
```markdown
## 工具调用规则（必须遵守）
- tool_ok=true：工具调用成功，使用返回数据
- tool_ok=false：工具调用失败，必须终止流程
- **绝对禁止**编造数据或使用缓存数据
- get_positions 返回空数组 → 回复"您当前无持仓，无法生成计划"
- get_market_quote 返回空 → 回复"行情数据获取失败，请稍后重试"
- get_kline_data 返回空 → 回复"历史K线数据不足，无法计算MA"
```

### High 级别（强烈建议）

#### 7. stock_code 本身的安全校验

**解决方案**：
```python
SAFE_CODE_PATTERN = re.compile(r'^[A-Z0-9.]{6,12}$')

def write_stock_file(**kwargs) -> dict:
    code = kwargs.get("code", "")
    if not SAFE_CODE_PATTERN.match(code):
        return {"error": f"股票代码不合法: {code}"}
    if ".." in code or "/" in code or "\\" in code:
        return {"error": "股票代码包含非法路径字符"}
```

#### 8. 结构化 JSON 输出约束完整定义

（已在 Critical-5 中定义完整 TradePlanJson 接口）

#### 9. 幂等键实现逻辑修正

**解决方案**：
```typescript
// 前端：使用请求级唯一 ID（UUID）
const idempotencyKey = crypto.randomUUID()

// 后端：缓存 Key 仅 5-10 分钟
CACHE_TTL = 300  # 5分钟
```

#### 10. 版本备份淘汰策略

**解决方案**：
```python
# 仅保留最近 10 个版本
backups = sorted(backup_dir.glob(f"{filename}.*.bak"), key=lambda p: p.stat().st_mtime)
while len(backups) > 10:
    oldest = backups.pop(0)
    oldest.unlink()
```

#### 11. 配置文件可配置化

**解决方案**：
```python
import os
STORAGE_ROOT = Path(os.environ.get("TRADE_PLAN_STORAGE_ROOT",
                                    Path.home() / ".qtrader" / "projects" / "stocks"))
```

#### 12. SSE 流式中断后的状态残留

**解决方案**：
```typescript
let currentRequestId: string | null = null

async function doGenerate() {
  if (currentRequestId) {
    errMsg.value = '正在生成中，请稍候...'
    return
  }
  currentRequestId = crypto.randomUUID()
  // ... 发送提示词
  setTimeout(() => {
    if (currentRequestId === requestId) {
      currentRequestId = null
      errMsg.value = '生成超时，请重试'
    }
  }, 60000)
}
```

#### 13. 删除 API 缓存清理

**解决方案**：
```typescript
// 清理所有相关状态
planContent.value = ''
planExists.value = false
operationSuggestion.value = null
positionPlan.value = null
exitPlan.value = null
addPositionPlan.value = null
if (chartInstance) {
  chartInstance.dispose()
  chartInstance = null
}
```

#### 14. AI 工具调用顺序优化

**解决方案**：
```markdown
## 工具调用顺序（严格遵守）
1. 首先调用 get_positions
2. 检查结果：若返回空数组，立即终止
3. 仅当有持仓时，继续调用 get_market_env、get_market_quote、get_kline_data
```

### Medium 级别（优化建议）

#### 15. 空持仓或未登录状态
```typescript
const canGenerate = computed(() => {
  return positions.value.length > 0 && !loadingGenerate.value && !currentRequestId
})
```

#### 16. 价格精度与市场变动
```markdown
> 数据截止时间：2026-08-18 15:30:00 (Asia/Shanghai)
> 当前价格可能已变动，请以实时行情为准
```

#### 17. 前端渲染性能
```vue
<KeepAlive>
  <component :is="Component" />
</KeepAlive>
```

#### 18. 测试用例覆盖不足
```python
def test_concurrent_write():
    """模拟并发写入"""
    import threading
    errors = []
    def write_task():
        try:
            write_stock_file(code="600519.SH", filename="交易计划.md", content="test")
        except Exception as e:
            errors.append(e)
    threads = [threading.Thread(target=write_task) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(errors) == 0
```

#### 19. 依赖关系显式声明
```markdown
| 依赖 | 版本要求 | 用途 |
|------|---------|------|
| agently | >=2.0 | AI Agent 框架 |
| echarts | >=5.0 | K 线图渲染 |
| marked | >=15.0 | Markdown 解析 |
| dompurify | >=3.0 | HTML 消毒 |
| portalocker | >=2.0 | 文件锁 |
```

## 实现任务清单

### Critical 级别（必须完成）

#### 1. 用户确认流程实现
- [ ] **前端**：修改 `doGenerate()` 发送简单提示词 `帮我生成xxx股票的交易计划`
- [ ] **前端**：添加 `showConfirmButtons` 状态变量
- [ ] **前端**：实现 `doConfirmWrite()` 发送 `/confirm_plan {stock_code}` 指令
- [ ] **前端**：实现 `doCancel()` 取消生成
- [ ] **前端**：在持仓摘要卡片下方添加"确认写入"/"取消"按钮
- [ ] **AI Skill**：更新 `client/prompts/skills/trade-plan/SKILL.md` 工作流程
- [ ] **AI Skill**：添加意图识别规则（识别"生成xxx股票的交易计划"）
- [ ] **AI Skill**：添加确认指令识别（识别 `/confirm_plan`）
- [ ] **AI Skill**：添加约束"第一步绝对不能调用 write_stock_file"

#### 2. K 线图工具注册给 AI
- [ ] **后端**：在 `client/tools/market_tools.py` 中添加 `get_kline_data` 工具
- [ ] **后端**：在 `TOOLS` 列表中注册新工具
- [ ] **后端**：实现 `get_kline_data` 函数（调用 `market_service.get_kline`）
- [ ] **AI Skill**：更新工作流程，第一步调用 `get_kline_data` 获取 60 日 K 线
- [ ] **AI Skill**：添加约束"MA60 价格必须基于 get_kline_data 返回值计算"

#### 3. 文件写入安全漏洞修复（路径穿越）
- [ ] **后端**：在 `stock_file_tools.py` 中添加 `SAFE_FILENAME_PATTERN` 正则校验
- [ ] **后端**：在 `stock_file_tools.py` 中添加 `SAFE_CODE_PATTERN` 正则校验
- [ ] **后端**：在 `write_stock_file` 中添加路径穿越字符检查（`..`、`/`、`\`）

#### 4. 并发写入竞态修复
- [ ] **后端**：安装 `portalocker` 依赖（`pip install portalocker`）
- [ ] **后端**：在 `write_stock_file` 中实现文件锁（`portalocker.Lock`）
- [ ] **后端**：实现原子操作（先写临时文件，再 `mv` 覆盖）
- [ ] **后端**：添加临时文件清理逻辑（异常时删除 `.tmp` 文件）

#### 5. 结构化 JSON 输出
- [ ] **AI Skill**：定义完整的 `TradePlanJson` 接口（15+ 字段）
- [ ] **AI Skill**：要求 AI 同时输出 JSON（供渲染）和 Markdown（供展示）
- [ ] **前端**：实现 `renderPositionPlan(jsonData)` 函数，使用 JSON 数据渲染卡片
- [ ] **前端**：实现 `renderMarkdown(markdown)` 函数，作为降级展示

#### 6. AI 工具调用失败降级
- [ ] **AI Skill**：添加工具调用规则（tool_ok=false 时终止流程）
- [ ] **AI Skill**：添加空数据处理规则（get_positions 返回空 → 终止）
- [ ] **AI Skill**：添加禁止编造数据约束

### High 级别（强烈建议）

#### 7. stock_code 安全校验
- [ ] **后端**：在 `write_stock_file` 中添加 `SAFE_CODE_PATTERN` 白名单校验
- [ ] **后端**：添加路径穿越字符检查

#### 8. 幂等键实现
- [ ] **前端**：使用 `crypto.randomUUID()` 生成请求级唯一 ID
- [ ] **后端**：实现幂等键缓存（5-10 分钟 TTL）
- [ ] **后端**：添加重复请求检查逻辑

#### 9. 版本备份淘汰策略
- [ ] **后端**：在 `write_stock_file` 中实现备份目录清理逻辑
- [ ] **后端**：仅保留最近 10 个版本

#### 10. 配置文件可配置化
- [ ] **后端**：使用环境变量 `TRADE_PLAN_STORAGE_ROOT` 配置存储路径
- [ ] **后端**：修改 `stock_file_tools.py` 中的路径常量

#### 11. SSE 流式中断修复
- [ ] **前端**：添加 `currentRequestId` 状态变量
- [ ] **前端**：实现请求唯一 ID 防止重复生成
- [ ] **前端**：添加 60 秒超时清理逻辑
- [ ] **前端**：实现 `onAIResponseComplete()` 清除定时器

#### 12. 删除 API 缓存清理
- [ ] **前端**：在 `doDelete()` 中清理所有相关状态
- [ ] **前端**：清理 ECharts 实例（`chartInstance.dispose()`）

#### 13. AI 工具调用顺序优化
- [ ] **AI Skill**：添加工具调用顺序规则（先调用 get_positions，检查结果后再调用其他工具）
- [ ] **AI Skill**：添加空持仓终止规则

### Medium 级别（优化建议）

#### 14. 空持仓校验
- [ ] **前端**：添加 `canGenerate` 计算属性（检查持仓数量和加载状态）
- [ ] **前端**：在按钮上显示"暂无持仓"文案（当无持仓时）

#### 15. 价格精度标注
- [ ] **前端**：在交易计划头部标注数据截止时间（Asia/Shanghai 时区）

#### 16. 前端渲染性能
- [ ] **前端**：使用 `KeepAlive` 缓存已加载的股票计划
- [ ] **前端**：ECharts 使用 `notMerge` 避免内存泄漏

#### 17. 测试用例补充
- [ ] **后端**：添加并发写入测试（`test_concurrent_write`）
- [ ] **后端**：添加磁盘满测试（`test_write_file_disk_full`）
- [ ] **后端**：添加 LLM 返回非标准 JSON 测试（`test_ai_returns_invalid_json`）
- [ ] **后端**：添加 SSE 中断测试（`test_sse_timeout`）

#### 18. 依赖关系声明
- [ ] **文档**：在 `requirements.txt` 或 `pyproject.toml` 中添加 `portalocker>=2.0`
- [ ] **文档**：在 `client/ui/package.json` 中添加依赖版本说明

## 验收标准

- [ ] 用户点击"生成交易计划"按钮，发送简单提示词
- [ ] AI自动识别意图，调用工具获取数据
- [ ] AI生成交易计划预览（JSON + Markdown）
- [ ] 前端显示"确认写入"/"取消"按钮
- [ ] 用户点击"确认写入"后，AI调用 write_stock_file 写入文件
- [ ] 文件写入使用原子操作（临时文件 + mv）
- [ ] 文件写入使用文件锁防止并发冲突
- [ ] stock_code 和 filename 严格校验，防止路径穿越
- [ ] AI工具调用失败时终止流程，不编造数据
- [ ] 前端自动刷新，加载并显示交易计划
- [ ] K线图数据与交易计划中的MA价格一致
- [ ] 支持删除交易计划（同时清理缓存）
- [ ] 错误处理完善，用户友好提示
- [ ] 交互流程自然流畅，符合金融场景安全要求

## 变更记录

| 日期 | 版本 | 变更内容 |
|------|------|---------|
| 2026-08-18 | 1.0 | 初稿，完成基础功能实现 |
| 2026-08-18 | 1.1 | 优化多轮对话，避免超时 |
| 2026-08-18 | 1.2 | 修复 judgmentLogic 正则表达式 |
| 2026-08-18 | 1.3 | 修改流程：人工确认后再写入文件，优化交互体验 |
| 2026-08-18 | 1.4 | 优化用户体验：用户只需说"帮我生成xxx股票的交易计划"，AI自动执行整个流程 |
| 2026-08-18 | 2.0 | 第二轮代码审查：修复架构冲突（用户确认流程、K线工具、幂等键）、添加安全校验、完善结构化JSON输出 |
| 2026-08-22 | 2.1 | **交互式按钮确认**：AI 输出中嵌入交互式按钮 JSON 块，前端自动渲染为可点击按钮（✓确认写入/✗取消），用户无需手动输入确认命令，点击按钮即自动发送，提升 UX 体验 |
| 2026-09-24 | 2.2 | **修复计划页 K 线图"默认进入空白、切页回来才显示"**（用户反馈）：`PlansKlineChart.vue` 只有 `watch(() => [code, planDetail])` 且**没有 immediate**，而该卡是 `v-if="planDetail"`——组件正是在"数据到位"那一刻才被创建，props 挂载时已存在，watch 注册后**永不触发**。无头浏览器实测：默认进入 **0 次** `/kline` 请求、容器 630×400 但无 canvas；侧边栏切走再切回时因 `onActivated` 重新拉取让 `planDetail` 换了对象引用才画出。**修法**：首次绘制改由 `onMounted` 负责（与 KlineChart/IntradayChart/FiveDayChart/BacktestChart/FinancialChart/SimpleKlineChart 已有的 `onMounted + watch` 模式对齐），并补 `ResizeObserver` 让容器尺寸变化时跟随 `resize()`（同屏 AI 面板开合会改变主区宽度，echarts 不会自动跟随）。新增 `PlansKlineChart.test.ts` 9 例（含"带着已存在 props 挂载必须立刻请求并绘制"回归断言——**去掉修复后 9 例中 7 例失败**，确认是有效护栏） |
