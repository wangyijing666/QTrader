# 模型清单与价格自动获取 SPEC

- **状态**：implemented（2026-10-22）
- **领域**：ai-agent / settings
- **更新于**：2026-10-22
- **负责人**：QTrader

> **当前一句话**：设置页「当前模型」的模型名可一键从上游拉取并选择，价格可从 models.dev 自动获取并按汇率换算成 CNY 填入；两条通道都失败时完全回退手填。

---

## 1. 背景与目标

设置页的模型名原先只能手打。2026-10-22 用户把 `model_name` 改成 `deepseek-v4.1-flash-free` 后整条对话链路 400 失败——模型名在上游不存在，但控制台 Models 页面列着这个条目，肉眼无法判断。

目标：

1. **一键获取模型列表**：用已保存的 Base URL + API Key 问上游 `/models`，把结果做成可选下拉；
2. **自动获取价格**：从 registry 取价并换算成项目使用的 CNY；
3. **失败一律回退手填**：取不到不是错误，只是「这次没拿到」。

---

## 2. 两个数据源的职责（关键前提）

| 维度 | 上游 `/models` | models.dev registry |
|---|---|---|
| 地址 | `{base_url}/models` | `https://models.dev/api.json`（约 6 MB） |
| 给什么 | **只有模型 id** | id + `cost`（**美元**/百万 tokens） |
| 是否可信为「可用」 | **是**（它就是网关自己的回答） | 否（registry 有价不代表渠道在线） |
| 用途 | 模型列表的唯一真源 | 价格参考 |

**为什么必须分开**：实测 `deepseek-v4.1-flash-free` 在 registry 里有价（0/0/0），在上游却返回
`Model is unavailable.`。若用 registry 当列表来源，用户会选到一个点不动的模型。

另注：上游 `/models` 实测返回 37 条，与 OpenCode 控制台 Models 页面列出的模型并非同一集合
（控制台含部分未在 `/models` 暴露的条目）。**列表口径以上游为准**。

---

## 3. 契约

### 3.1 服务层 `client/services/model_catalog.py`（新增）

```python
DEFAULT_USD_CNY_RATE = 7.2

@dataclass
class ModelList:      ok: bool; models: list[str]; reason: str
@dataclass
class RegistryPrices: ok: bool; models: dict[str, dict]; reason: str

def list_upstream_models(base_url: str, api_key: str) -> ModelList
def fetch_registry_prices(provider="opencode", url=REGISTRY_URL) -> RegistryPrices
def usd_to_cny(amount, rate=DEFAULT_USD_CNY_RATE) -> float | None
def build_pricing_entry(usd_price: dict, rate=DEFAULT_USD_CNY_RATE) -> dict[str, float]
```

**不变量**：

1. 上游条目无 `id` / registry 条目缺 `input` 或 `output` → **跳过，不编价**（沿用 spec 92「未知模型不编价」）；
2. 价格允许为 **0**（免费模型是有效价格，不能被当成缺失）；
3. `cache_read` 缺失 → `build_pricing_entry` **不写 `input_cache_hit_per_1m`**，让前端留空，
   而不是填 0 冒充「命中缓存免费」；
4. 汇率为正有限数才参与换算；非法（≤0 / NaN / 非数值 / 布尔）→ 回落 `DEFAULT_USD_CNY_RATE`；
5. 网络异常、超时、JSON 坏数据 → `ok=False` + `reason`，**不抛**给设置页；
6. `_http_get_json` 是**测试注入点**，单测 monkeypatch 它，不打真实网络。

**字段映射（USD → 项目统一价条目）**：

| registry | 项目字段 | 含义 |
|---|---|---|
| `input` | `input_cache_miss_per_1m` | 未命中缓存的输入价 |
| `cache_read` | `input_cache_hit_per_1m` | 命中缓存 |
| `output` | `output_per_1m` | 输出 |

### 3.2 API（`client/app/settings_api.py`，新增两个只读端点）

| 方法 | 路径 | 响应 |
|---|---|---|
| GET | `/api/local/settings/models` | `{ok, models: [id], reason}` |
| GET | `/api/local/settings/models/pricing?rate=` | `{ok, currency:"CNY", source_currency:"USD", rate, models: {name: 统一价条目}, reason}` |

**语义**：外部服务失败时返回 **HTTP 200 + `data.ok=false`**，不是 4xx/5xx——
「这次没获取到」不是服务器错误，前端据 `ok` 决定提示与回退。

**安全**：`/models` 使用已保存的 api_key 请求上游，但**响应体绝不含**明文 Key（有测试锁定）。

### 3.3 前端（`ModelPricingCard.vue`）

- **模型名**：保留手填输入框；获取成功后**追加**一个下拉（`.model-select-current`），选中即填回输入框，
  之后仍可继续手动改。下拉为空时不渲染，只提示。
- **价格**：新增「自动获取价格」按钮。取到价的模型 → 切为**统一价**并填入三格；
  取不到的模型 → **保持原值不动**。提示语包含汇率。
- 失败/空结果只显示 `.msg` / `.msg.err`，不清空任何已填内容。

### 3.4 与「峰谷价」的关系

registry 只有**一档价**，没有高峰/空闲之分。故自动填充会把该模型切到「统一价」，
覆盖原有的峰谷配置。这是有意的：自动获取的值能给多少就给多少，不臆造峰谷时段。
用户需要峰谷价时应手动配置。

---

## 4. 验收标准

- [x] `tests/test_model_catalog.py` **24 条**：上游解析/排序去重/坏条目/网络降级/缺 base_url/异常载荷；
      registry 的 provider 隔离、0 价收录、缺 cost 跳过、非法值跳过、超时降级、缺 provider；
      汇率默认值/非法回落/非法金额返回 None；字段映射与免费模型三项 0
- [x] `tests/test_settings_models_api.py` **7 条**：用已存配置请求、响应不含明文 Key、上游失败仍 200、
      USD→CNY 换算、自定义 rate、非法 rate 回落、registry 失败降级
- [x] `ModelPricingCard.test.ts` 新增 **6 条**（总 12 条）：获取列表后展示、选中填入并可保存、
      失败时展示原因且手填仍可用、空列表不崩、价格填充、价格失败保留手填值
- [x] 前端全量 **80 文件 / 792 用例全绿**；`vue-tsc --noEmit` 仅 2 条既有错误（`BacktestParamsDrawer.vue`）
- [x] 真机（5858 构建产物 + playwright-cli）：点击「获取模型列表」→ 下拉出现 37 项、提示「已获取 37 个模型」；
      选中 `deepseek-v4.1-flash` → 输入框同步；点击「自动获取价格」→ 两个模型均填入且切为统一价
      （`deepseek-v4.1-flash` = 0.0432 / 2.16 / 8.64，`minimax-m3.1-flash-free` = 0 / 0 / 0）

---

## 5. 风险与已知限制

| # | 风险 | 影响 | 缓解 |
|---|---|---|---|
| R1 | **registry 价与真实账单不一致** | 成本看板偏差 | 价格在保存前可见、可改；不自动保存，必须点「保存」才落盘 |
| R2 | **汇率为硬编码常量** | 长期漂移 | `rate` 可通过 URL 参数覆盖；默认值集中在 `DEFAULT_USD_CNY_RATE` 一处 |
| R3 | **自动填价覆盖峰谷配置** | 用户原有峰谷价丢失 | 仅点击按钮后才覆盖；且必须先点「保存」才持久化 |
| R4 | registry 有 6 MB | 首次获取较慢 | 超时 30s，前端用 `TIMEOUT.SLOW`；失败可重试，不影响手填 |
| R5 | 上游 `/models` 与厂商控制台列表不一致 | 用户找不到控制台里看到的模型 | 手填输入框始终保留，不强制从列表选 |

---

## 6. 实现锚点

**后端**

- `client/services/model_catalog.py`（新增）：`ModelList` / `RegistryPrices` / `list_upstream_models` /
  `fetch_registry_prices` / `usd_to_cny` / `build_pricing_entry` / `_http_get_json` / `_positive_number`
- `client/app/settings_api.py`：`list_available_models`（`/models`）、`list_model_prices`（`/models/pricing`）

**前端**

- `client/ui/src/api/settings.ts`：`listAvailableModels` / `listModelPrices` / `ModelListResult` / `ModelPriceResult`
- `client/ui/src/components/settings/ModelPricingCard.vue`：`fetchModels` / `fetchPrices` / `onPickModel`
  与 `.btn-fetch-models` / `.btn-fetch-prices` / `.model-select-current`

**测试**

- `tests/test_model_catalog.py`（24 条）
- `tests/test_settings_models_api.py`（7 条）
- `client/ui/src/components/settings/__tests__/ModelPricingCard.test.ts`（12 条，其中 6 条新增）

---

## 7. 兼容性影响

- **新增**：`client.services.model_catalog`、两个只读 GET 端点、前端两个按钮与一个下拉；
- **不改**：`settings.yaml` 结构、`PUT /model-pricing` 契约、`llm_cost.load_pricing()` 的解析逻辑；
- **不改**：`pricing_currency` 仍固定 CNY（自动获取时已换算，无需改币种校验）；
- **弃用**：无。

---

## 8. 变更记录

| 日期 | 改了什么 |
|---|---|
| 2026-10-22 | 初版落地：`model_catalog.py` 服务层 + 两个只读端点 + 设置页一键获取列表/自动填价；24 + 7 + 6 条测试；真机验证 37 模型与 USD→CNY 换算 |
