# 个股新闻模块 SPEC

- **状态**：deprecated（已废弃）
- **领域（feature-domain）**：market-data / ai-agent / ui
- **更新于**：2026-08-05（spec 整理：归档 deprecated）
- **负责人**：QTrader

> **废弃说明**：本 spec 描述旧版 SQLite 新闻方案（local_db `news` 表 + tracked_stocks + 30 分钟定时采集），已被 [09-02-新闻采集MySQL方案SPEC.md](../../implemented%20(已实现)/09-02-新闻采集MySQL方案SPEC.md)（MySQL `trade_stock_news` 双通道采集 + 关键词打标 + LLM 分层精析）完整替代。留档作决策参考。

## 1. 背景 / 目标

个股详情页新闻区域目前为占位符。需要完整的新闻功能：由 **Charles（数据官）** 基于 Agently 框架定时采集全市场新闻，分析利好/利空/中性并生成摘要，缓存到本地数据库。前端展示时直接从数据库筛选对应股票新闻，不依赖实时 API。

### 核心原则

```
后台（Charles 负责）                   前台（按需展示）
┌─────────────────────┐              ┌──────────────────┐
│ 定时采集 → 分析 → 缓存 │              │ 从 DB 筛选 → 展示  │
│ (全市场，逐步覆盖)    │              │ (个股详情页触发)   │
└─────────────────────┘              └──────────────────┘
```

- **后台**：Charles 定时采集 + Agently 分析，数据落地 local_db
- **前台**：只从数据库读取，不做实时 API 调用
- **全市场覆盖**：持仓股票定时采集，用户查看过的股票按需补抓并加入跟踪列表
- **新闻保存 30 天**，过期自动清理
- **股票和板块分类**：Charles 分析时一并提取新闻涉及的股票代码和行业板块，一条新闻可关联多只股票和多个板块

### 数据量估算

每日新闻约 200~500 条（跟踪 50~100 只股票，每只日均 3~10 条）。Charles 每次分析 20 条，日均调用 LLM 10~25 轮。

## 2. 数据模型

在 `local_db.py` 的 `_ensure_schema` 中新增 `news` 表：

```sql
CREATE TABLE IF NOT EXISTS news (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stock_code TEXT NOT NULL,          -- 主关联股票代码 "600519.SH"
    title TEXT NOT NULL,               -- 新闻标题
    source TEXT,                       -- 来源（财联社/证券时报...）
    url TEXT NOT NULL UNIQUE,          -- 原文链接（去重依据）
    summary TEXT,                      -- LLM 生成的中文摘要（30 字以内）
    sentiment TEXT,                    -- "bullish" / "bearish" / "neutral" / NULL(待分析)
    sentiment_reason TEXT,             -- LLM 分析理由
    related_stocks TEXT,               -- JSON 数组，涉及的其他股票代码 ["000858.SZ", ...]
    related_sectors TEXT,              -- JSON 数组，涉及的行业板块 ["白酒", "消费", ...]
    raw_title TEXT,                    -- 原始标题（去重备用）
    fetched_at TEXT,                   -- 抓取时间 ISO8601
    analyzed_at TEXT,                  -- AI 分析时间 ISO8601
    created_at TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_news_stock ON news(stock_code);
CREATE INDEX IF NOT EXISTS idx_news_fetched ON news(fetched_at);
```

说明：
- `related_stocks` 示例：`["000858.SZ", "600809.SH"]`（五粮液、山西汾酒）
- `related_sectors` 示例：`["白酒", "大消费"]`
- 前端按 `stock_code` 筛选展示（查白酒板块新闻时，`stock_code` 中填入板块代码）
- 板块新闻：以板块代码（如 `BK0477`）作为 `stock_code` 入库

## 3. 后端 API

### 3.1 新闻查询（前端用）

```
GET /api/local/market/news?code=600519.SH&page=1&page_size=10
```

从 `local_db.news` 表按 `stock_code` 筛选，`fetched_at DESC` 排序，分页返回。

| 参数 | 类型 | 默认 | 说明 |
|------|------|------|------|
| `code` | string | — | 股票代码含后缀，必填 |
| `page` | int | 1 | 从 1 开始 |
| `page_size` | int | 10 | 1~50 |

**响应：**

```json
{
  "code": 200,
  "data": {
    "total": 35,
    "page": 1,
    "page_size": 10,
    "items": [
      {
        "id": 1,
        "title": "贵州茅台：2026年上半年净利润同比增长15%",
        "source": "财联社",
        "url": "https://...",
        "summary": "茅台半年报超预期，净利润增长15%",
        "sentiment": "bullish",
        "sentiment_reason": "净利润增长超预期，基本面改善",
        "related_stocks": ["000858", "600809"],
        "related_sectors": ["白酒", "大消费"],
        "fetched_at": "2026-07-17 10:32:00",
        "analyzed_at": "2026-07-17 11:00:00"
      }
    ]
  }
}
```

`sentiment` 为 NULL 的新闻（尚未分析）仍然返回，前端标签显示"分析中"。

### 3.2 触发采集（内部用）

```
POST /api/local/market/news/fetch?code=000001.SZ
```

用于按需补抓：当用户查看某只股票但 DB 中该股票无新闻时，前端触发此接口。

**行为：**
1. 判断股票是否在 `tracked_stocks` 中
2. 不在 → 执行**初始化采集**（翻页 6 页 × 50 条，同 4.2 节首次初始化策略）
3. 在但最近新闻为空 → 单页补抓 `count=10, page=1`
4. 写入 `news` 表（`sentiment=null`），加入/更新 `tracked_stocks`

**规则：**
- 同一股票 5 分钟内重复调用不重复请求（防刷）
- 返回 `{ "code": 200, "data": { "fetched": true, "count": N } }`
- 采集后仍需等待 Charles 分析才能有 sentiment（异步进行）

### 3.3 错误语义

| 场景 | code | 前端表现 |
|------|------|---------|
| code 为空 | 400 | 不发起请求 |
| 数据库错误 | 500 | 显示"新闻服务暂不可用" |
| 该股票无新闻 | 200 + total=0 | 触发 `/fetch` 补抓，显示"正在加载..." |

## 4. 后台采集策略

### 4.1 跟踪列表（tracked_stocks）

后台采集线程需要知道"该给哪些股票采新闻"。来源：

| 来源 | 说明 | 加入时机 |
|------|------|---------|
| 持仓股票 | 用户持有的股票 | 启动时 + 每分钟同步持仓 |
| 用户查看过的股票 | 通过 `/fetch` 触发的股票 | 按需补抓后自动加入 |
| 自选列表（预留） | 用户关注的股票 | 后续自选功能上线后加入 |

跟踪列表存在 `local_db` 的 `tracked_stocks` 表：

```sql
CREATE TABLE IF NOT EXISTS tracked_stocks (
    stock_code TEXT PRIMARY KEY,
    added_at TEXT DEFAULT (datetime('now', 'localtime')),
    last_fetched_at TEXT,             -- 最近一次采集时间
    init_done INTEGER DEFAULT 0       -- 0=未初始化(需批量补历史), 1=已完成初始化
);
```

`init_done` 标记：
- `0`：首次加入，需要**批量补历史数据**
- `1`：初始化完成，后续只需增量采集最新新闻

### 4.2 采集线程（NewsCollector）

```
┌─────────────────────────────────────────────────────────────┐
│ NewsCollector (daemon thread, 每 30 分钟)                     │
├─────────────────────────────────────────────────────────────┤
│ 1. 从 tracked_stocks 读取所有股票                             │
│ 2. 判断每只股票的阶段：                                       │
│    ├─ init_done=0 且 last_fetched_at IS NULL → 首次初始化     │
│    ├─ init_done=0 但 last_fetched_at 不为空 → 初始化进行中     │
│    └─ init_done=1 → 增量采集                                   │
│ 3. 分批处理（每轮最多处理 5 只，不阻塞太久）                    │
│ 4. 每只股票的采集策略见下方                                   │
│ 5. 休眠到下一个整 30 分                                       │
└─────────────────────────────────────────────────────────────┘
```

**采集策略详情：**

| 场景 | init_done | 策略 | API 调用量 |
|------|-----------|------|-----------|
| 首次初始化 | 0 | 翻页：`count=50, page=1,2,...`，直到无数据或达上限 | 最多 6 次/只（300 条） |
| 增量采集 | 1 | 单页：`count=10, page=1`，只取最新 | 1 次/只 |
| 按需补抓 | (不存在 tracked) | 同首次初始化，然后标记为 tracked | 最多 6 次/只 |

**首次初始化翻页逻辑（伪代码）：**

```
function fetch_stock_history(code):
    all_items = []
    for page in 1..6:            // 最多 6 页（50×6=300 条）
        items = call_eastmoney(code, count=50, page=page)
        if items is empty: break // 无更多数据
        all_items.extend(items)
    // 去重写入 DB
    for item in all_items:
        if url_not_exists(item.url):
            insert_news(item, sentiment=null)
    // 标记初始化完成
    execute("UPDATE tracked_stocks SET init_done=1, last_fetched_at=datetime('now') WHERE stock_code=?")
```

**为什么 6 页 300 条：**

| 维度 | 估算 |
|------|------|
| 日均新闻/股 | 3~10 条 |
| 30 天总量 | 90~300 条 |
| 6 页 × 50 条 | 300 条，覆盖约 30~100 天 |
| 阈值合理性 | 大多数股票 300 条可达 1 个月+；遇到热点股也不至于无限翻页 |

**并发控制：**

- 每轮最多处理 **5 只**股票（避免首次启动时 50 只股票 × 6 页 = 300 次请求堵住）
- 使用 `threading.Semaphore(3)` 控制并发，最多 3 个 HTTP 请求同时进行
- 每只股票完成后 200ms 间隔，避免触发东财限流

### 4.3 按需补抓（/fetch 触发）

当用户查看一只不在 tracked_stocks 中的股票时，执行**初始化+增量**两步：

```
用户查看个股详情
  → 前端调 GET /news → total=0（无缓存）
  → 前端自动调 POST /news/fetch?code=xxx
    → 后端执行初始化采集（翻页 6 页 × 50 条，同首次初始化策略）
    → 写入 news 表 (sentiment=null) + 加入 tracked_stocks (init_done=1)
    → 返回 fetched=true
  → 前端等 2 秒后重新调 GET /news
    → 此时已有数据（但 sentiment=null，显示"分析中..."标签）
```

**与定时采集的关系：**
- `/fetch` 是同步的：用户等待 2~5 秒拿到数据
- 定时采集是异步的：后台默默更新
- Charles 分析不受影响：新入库的新闻不管来源，统一在分析线程处理

此逻辑由前端 NewsList 组件自动处理，用户无感。

## 5. Charles 分析（直调 LLM API 方式）

**实现说明：** 原计划使用 `agently.Agent().request().set_prompt().start()` 方式，但该版本的 Agently `ModelRequest` 对象不可调用。最终改用直接 HTTP 调用 LLM API（与 `chat_api.py` 方式一致），将 **Charles SKILL** 作为 system prompt 注入，实现相同效果。

### 5.1 分析线程（NewsAnalyzer）

```
┌──────────────────────────────────────────────────────────┐
│ NewsAnalyzer (daemon thread, 每 2 小时)                    │
├──────────────────────────────────────────────────────────┤
│ 1. SELECT * FROM news WHERE sentiment IS NULL             │
│    ORDER BY fetched_at ASC LIMIT 20                        │
│ 2. 读取 settings.yaml 中的模型配置                        │
│ 3. 读取 charles-data/SKILL.md 作为 system prompt          │
│    + news_analysis.yaml 中 role 作为补充角色设定            │
│ 4. 对每条新闻，直接 POST /chat/completions 调用 LLM       │
│    分析产出：sentiment + reason + summary + stocks + sectors│
│ 5. 更新 DB                                                │
│ 6. 休眠到下一个整 2 小时                                   │
└──────────────────────────────────────────────────────────┘
```

### 5.2 Agently Agent 构造

```python
import yaml
from pathlib import Path
import agently

ROOT = Path(__file__).resolve().parent.parent.parent

def _create_charles_agent():
    """创建 Charles 专用 Agently Agent（轻量版，无 Action）"""
    settings_path = ROOT / "client" / "settings.yaml"
    with open(settings_path, encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}

    model_cfg = config.get("model", {})
    provider = model_cfg.get("provider", "")
    api_key = model_cfg.get("api_key", "")
    base_url = model_cfg.get("base_url", "")
    model_name = model_cfg.get("model_name", "")

    agent = agently.Agent()
    agent.settings.set(f"model.{provider}.api_key", api_key)
    agent.settings.set(f"model.{provider}.base_url", base_url)
    agent.settings.set(f"model.{provider}.url", base_url)
    agent.settings.set(f"model.{provider}.model", model_name)

    # 加载 Charles SKILL
    skill_path = ROOT / "client" / "prompts" / "skills" / "charles-data" / "SKILL.md"
    if skill_path.exists():
        agent.use_skills([skill_path.read_text(encoding="utf-8")])

    agent.activate_model(provider)
    return agent
```

### 5.3 单条分析调用

```python
def _analyze_news(agent, stock_code: str, title: str, source: str) -> dict:
    """用 Agently 分析单条新闻"""
    prompt = f"""请分析以下新闻：

标题：{title}
来源：{source}
主关联股票：{stock_code}

要求：
1. 判断该新闻对主关联股票是利好（bullish）、利空（bearish）还是中性（neutral）
2. 给出简洁分析理由（一句话）
3. 生成一句中文摘要（30 字以内）
4. 提取新闻中涉及的其他股票代码（A股6位代码，不含交易所后缀，如没有则空数组）
5. 提取新闻涉及的行业板块名称（如"白酒"、"新能源"、"半导体"等，如没有则空数组）

以 JSON 格式返回（不要包含其它文字）：
{{"sentiment": "bullish", "reason": "...", "summary": "...", "stocks": [], "sectors": []}}"""

    try:
        result = agent.request().set_prompt(prompt).start()
        parsed = _parse_json_response(result)
        return {
            "sentiment": parsed.get("sentiment", "neutral"),
            "reason": parsed.get("reason", ""),
            "summary": parsed.get("summary", title[:30]),
            "stocks": json.dumps(parsed.get("stocks", []), ensure_ascii=False),
            "sectors": json.dumps(parsed.get("sectors", []), ensure_ascii=False),
        }
    except Exception:
        return {
            "sentiment": "neutral",
            "reason": "分析暂不可用",
            "summary": title[:30],
            "stocks": "[]",
            "sectors": "[]",
        }
```

### 5.4 成本控制

- 每条新闻只分析一次（`sentiment` IS NULL 过滤）
- 每次最多处理 20 条
- 日均新闻 200~500 条，每 2 小时跑一轮，日均 LLM 调用 10~25 轮（每轮 20 条）
- 分析 prompt 一次完成：sentiment + reason + summary + stocks + sectors 在单次调用中全部搞定，不额外增加调用量

## 6. 前端设计

### 6.1 类型扩展

`client/ui/src/types/index.ts`：

```ts
export interface NewsItem {
  id: number
  title: string
  source: string
  url: string
  summary: string
  sentiment: 'bullish' | 'bearish' | 'neutral' | null
  sentiment_reason: string
  related_stocks: string[]        // 涉及的其他股票代码
  related_sectors: string[]       // 涉及的行业板块
  fetched_at: string
  analyzed_at: string
}

export interface NewsResponse {
  total: number
  page: number
  page_size: number
  items: NewsItem[]
}
```

### 6.2 API 扩展

`client/ui/src/api/market.ts`：

```ts
export function getNews(code: string, page: number = 1, page_size: number = 10) {
  return get<NewsResponse>('/api/local/market/news', { code, page, page_size })
}

export function triggerFetchNews(code: string) {
  return post<{ fetched: boolean }>('/api/local/market/news/fetch', { code })
}
```

### 6.3 Store 扩展

`client/ui/src/stores/market.ts`：

```ts
const newsItems = ref<NewsItem[]>([])
const newsTotal = ref(0)
const newsPage = ref(1)
const newsLoading = ref(false)

async function fetchNews(stockCode: string, page: number = 1) {
  newsLoading.value = true
  try {
    const r = await getNews(stockCode, page, 10)
    if (r.code === 200 && r.data) {
      if (r.data.total === 0 && page === 1) {
        // 无缓存 → 触发按需补抓，2 秒后重试
        await triggerFetchNews(stockCode)
        await new Promise(r => setTimeout(r, 2000))
        const r2 = await getNews(stockCode, 1, 10)
        if (r2.code === 200 && r2.data) {
          newsItems.value = r2.data.items
          newsTotal.value = r2.data.total
        }
      } else {
        if (page === 1) newsItems.value = r.data.items
        else newsItems.value.push(...r.data.items)
        newsTotal.value = r.data.total
        newsPage.value = page
      }
    }
  } catch {
    // 静默失败
  } finally {
    newsLoading.value = false
  }
}

function loadMoreNews(stockCode: string) {
  if (!newsLoading.value && newsItems.value.length < newsTotal.value) {
    return fetchNews(stockCode, newsPage.value + 1)
  }
}
```

`clear()` 中重置：

```ts
newsItems.value = []
newsTotal.value = 0
newsPage.value = 1
newsLoading.value = false
```

### 6.4 NewsList 组件

新增文件：`client/ui/src/components/common/NewsList.vue`

```
┌──────────────────────────────────────────────────┐
│ [利好] 贵州茅台净利润同比增长15%        10:32     │ ← 红底标签
│        茅台半年报超预期                    │
├──────────────────────────────────────────────────┤
│ [利空] 白酒板块遭北向资金净卖出          昨天     │ ← 绿底标签
│        北向资金减持白酒板块              │
├──────────────────────────────────────────────────┤
│ [分析中...] 某公司召开股东大会           07-15    │ ← 灰底标签
│                                                 │ ← 无摘要
├──────────────────────────────────────────────────┤
│ [加载更多]                                        │
└──────────────────────────────────────────────────┘
```

**状态处理：**

| 状态 | 显示 |
|------|------|
| loading（首次） | `<Spinner text="加载新闻..." />` |
| 空数据（total=0） | "暂无相关新闻"（已触发补抓后仍无数据） |
| 网络错误 | "新闻服务暂不可用" |
| 正常 | 新闻列表 |

**sentiment 标签规则：**

| sentiment 值 | 标签文字 | 标签颜色 |
|-------------|---------|---------|
| `"bullish"` | 利好 | 红底 `#e74c3c` |
| `"bearish"` | 利空 | 绿底 `#27ae60` |
| `"neutral"` | 中性 | 灰底 `#999` |
| `null` | 分析中... | 灰底虚线边框 |

其余样式规则同之前版本（标题 2 行截断、点击新窗口打开、加载更多分页）。

### 6.5 StockDetailPage.vue 修改

```vue
<Card>
  <template #header>
    <div class="sd-news-tabs">
      <span class="sd-tab" :class="{ active: newsTab === 'news' }" @click="switchNewsTab('news')">
        新闻 <span class="sd-tab-badge">{{ store.newsTotal || 0 }}</span>
      </span>
      <span class="sd-tab" :class="{ active: newsTab === 'report' }" @click="switchNewsTab('report')">
        研报 <span class="sd-tab-badge">0</span>
      </span>
    </div>
  </template>
  <NewsList v-if="newsTab === 'news' && store.code" />
  <div v-else class="sd-placeholder">研报数据对接后自动展示</div>
</Card>
```

## 7. 后端启动与生命周期

在 `client/app/server.py` 的 `main()` 中：

```python
# 启动新闻采集线程（30 分钟轮询 tracked_stocks）
from client.services.news_collector import start_news_collector
start_news_collector()

# 启动 Charles 分析线程（2 小时轮询未分析新闻）
from client.services.news_analyzer import start_news_analyzer
start_news_analyzer()
```

两个线程均为 `daemon=True`，不阻塞主进程。

清理逻辑由采集线程顺带执行：

```sql
DELETE FROM news WHERE fetched_at < datetime('now', '-30 days', 'localtime')
```

## 8. 文件变更清单

| 操作 | 文件 | 说明 |
|------|------|------|
| 新增 | `client/services/news_service.py` | 东财 API 调用 + 数据解析 |
| 新增 | `client/services/news_collector.py` | 定时采集守护线程 |
| 新增 | `client/services/news_analyzer.py` | Charles(Agently) 分析守护线程 |
| 修改 | `client/services/local_db.py` | 加 `news` 表、`tracked_stocks` 表 |
| 修改 | `client/app/market_api.py` | 加 `GET /news`、`POST /news/fetch` |
| 修改 | `client/app/server.py` | 启动两个守护线程 |
| 修改 | `client/ui/src/types/index.ts` | 加 `NewsItem`, `NewsResponse` |
| 修改 | `client/ui/src/api/market.ts` | 加 `getNews()`, `triggerFetchNews()` |
| 修改 | `client/ui/src/stores/market.ts` | 加新闻状态和 actions |
| 新增 | `client/ui/src/components/common/NewsList.vue` | 新闻列表组件 |
| 修改 | `client/ui/src/pages/StockDetailPage.vue` | 替换新闻占位 |
| 修改 | `client/ui/src/components/common/NewsList.vue` | 页码切换分页 + sentiment 标签 + 摘要 |
| 修改 | `client/ui/src/stores/market.ts` | 分页模式(loadMore → switchNewsPage) |

## 9. 验收标准

- [ ] 启动时自动拉起采集和分析守护线程
- [ ] 采集线程每 30 分钟遍历 tracked_stocks，新新闻写入 news 表
- [ ] 同一条 URL 不会重复入库（UNIQUE 约束）
- [ ] 分析线程处理未分析新闻，标注利好/利空/中性（直调 LLM，Charles SKILL 作为 system prompt）
- [ ] 按需补抓后立即触发分析（无需等待 2 小时间隔）
- [ ] 个股详情页进入时自动加载新闻（无需手动点击选项卡）
- [ ] 新闻条目显示 sentiment 标签（利好红、利空绿、中性灰、分析中灰虚线）
- [ ] 先展示缓存（摘要来自东财原文），后台分析完成后静默刷新
- [ ] 未缓存的股票自动触发按需补抓 + 立即分析
- [ ] 首次采集翻页 6x50 条，覆盖约 1 个月数据
- [ ] 用股票名称搜索 + 标题过滤，排除泛行业新闻
- [ ] 新闻按发布时间排序（最新的优先）
- [ ] 页码切换分页，替代加载更多模式
- [ ] 工具调用显示股票代码/搜索关键词等参数详情
- [ ] SSE 流式逐句实时显示（stream_with_context + 100ms 间隔）
- [ ] AI 面板暗色设计 + 发光头部 + 精致输入框
- [ ] 点击新闻条目在新标签页打开原文链接
- [ ] 加载更多支持分页追加
- [ ] prompt 统一 YAML 管理（news_analysis.yaml + loader.py）
- [ ] TypeScript 类型检查通过
- [ ]  构建成功
## 10. 兼容性影响

- **API**：新增 `GET /news` 和 `POST /news/fetch`，不修改现有接口
- **数据库**：新增 `news` 表和 `tracked_stocks` 表，不影响已有表
- **后端**：新增两个 daemon 线程，不影响现有心跳线程
- **前端**：`marketStore` 新增 action，不修改现有签名

## 11. 变更记录

| 日期 | 改了什么 |
|------|---------|
| 2026-07-17 | 初稿 — 全市场覆盖，Charles(Agently)采集+分析，DB缓存，前端筛选展示 |
| 2026-07-18 | 落地实现 | commit 5a349ba ~ 41863b5 |
| 2026-07-18 | 亮色主题修正、AI面板重设计、流式修复、分页切换 | commit 92258ad ~ 4597b4e |
| 2026-08-03 | **本方案已被 `09-02-新闻采集MySQL方案SPEC.md` 替代**（SQLite → MySQL，采集/精析重构） | — |
