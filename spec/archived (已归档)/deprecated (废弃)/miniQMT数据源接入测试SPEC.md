# miniQMT 数据源接入测试 SPEC

- **状态**：deprecated（已废弃）
- **领域**：market-data
- **更新于**：2026-07-14
- **废弃原因**：券商下线 miniQMT 数据源（2026）。客户端 xtquant 直连代码
  （`miniqmt_source.py` / `trade_service.py` / `financial_collector.py` /
  `demo/miniqmt_test/` 等）已全部删除，唯一数据源为 **qmt_http**
  （QMT HTTP 桥接）。本文档仅作历史记录。

## 1. 背景 / 目标

miniQMT（XtMiniQmt.exe）是本项目所有实时行情和实盘交易的底层数据源。在开始编写正式的业务代码前，需要先验证 Python 能否成功连接到 miniQMT、获取实时行情、拉取 K 线数据、读取账户信息。

**目标**：在 `demo/` 下编写实验性代码，跑通 miniQMT 数据源的核心读取路径，确认环境可用、数据格式正确、异常可处理。

### 依赖关系

```
miniQMT 数据源 ← 策略系统（信号评估依赖 K 线+实时价）
              ← 交易执行（下单依赖账户持仓+资金）
              ← 行情快照（全市场 tick 依赖 xtdata）
```

**必须先打通 miniQMT，后续所有模块才能开发和测试。**

---

## 2. 测试范围

### 2.1 miniQMT 提供的能力

| 能力 | 对应 xtquant API | 说明 |
|------|-----------------|------|
| 实时行情 (单只) | `xtdata.get_full_tick([codes])` | 最新价/昨收/开盘/最高/最低/量/额 |
| 全市场快照 | `xtdata.get_full_tick(全市场)` | 同上，针对全市场代码 |
| K 线数据 | `xtdata.get_market_data()` | 日/周/月 K 线 open/high/low/close/volume |
| 账户信息 | `XtQuantTrader.query_stock_asset()` | 总资产/可用现金/持仓市值 |
| 持仓列表 | `XtQuantTrader.query_stock_positions()` | 持仓代码/数量/成本/市价 |
| 委托下单 | `XtQuantTrader.order_stock()` | 限价/市价下单 |

### 2.2 本次测试内容

| 编号 | 测试项 | 优先级 | 依赖 |
|------|--------|--------|------|
| T01 | xtquant 环境检测 | P0 | 安装 xtquant |
| T02 | miniQMT 进程连接 | P0 | miniQMT 客户端已启动 |
| T03 | 实时行情单只查询 | P0 | T02 |
| T04 | 实时行情批量查询 | P1 | T02 |
| T05 | 日 K 线数据拉取 | P0 | T02 |
| T06 | 账户资产查询 | P1 | T02 + QMT 已登录 |
| T07 | 持仓列表查询 | P1 | T06 |
| T08 | 异常场景处理 | P1 | - |

---

## 3. 验收标准

- [ ] T01：能 `import xtquant` 成功
- [ ] T02：创建 XtQuantTrader 实例并成功 connect (xtdata 直连行情成功)
- [ ] T03：查询指定股票返回有效价格（lastPrice > 0）
- [ ] T04：批量查询多只股票返回完整数据
- [ ] T05：日 K 线返回包含 close/volume 等必要字段
- [ ] T06：能读取总资产（float > 0）
- [ ] T07：能列出当前持仓列表
- [ ] T08：断网/进程未启动/代码无效 三种场景返回清晰错误而非崩溃

---

## 4. 实现锚点

- 实验代码：`demo/miniqmt_test/test_connect.py`（T01+T03），`demo/miniqmt_test/test_data.py`（T04+T05），`demo/miniqmt_test/test_account.py`（T06+T07）
- 行情服务封装：`client/services/market_service.py::MarketService`
- 交易服务封装：`client/services/trade_service.py::TradeService`
- 行情 API：`client/app/market_api.py`（`/api/local/market/*`）
- 账户 API：`client/app/account_api.py`（`/api/local/account/*`）
- 配置文件：`client/settings.yaml`（`miniqmt.dir` + `miniqmt.account_id`）
- 参考文档：`spec/planned (待实现)/05-行情数据与交易计划SPEC.md` §1.1 市场快照
- 参考文档：`spec/planned (待实现)/01-系统总体架构SPEC.md` §3.1 数据存储架构

---

## 5. 变更记录

| 日期 | 改了什么 |
|------|---------|
| 2026-07-12 | 初稿 — miniQMT 数据源接入测试计划 |
| 2026-07-13 | 全部 8 项测试通过，API 落地，移入 implemented |
| 2026-07-14 | 修正 API 名称（query_asset → query_stock_asset），更新 demo 文件列表，test_account.py 连接增加轮询等待 |

---

## 4. 测试用例

### T01：xtquant 环境检测

```
前提: xtquant SDK 已安装到 Python 环境
步骤:
  1. python -c "import xtquant; print(xtquant.__file__)"
预期: 正常输出模块路径，无 ImportError
异常: "xtquant 未安装" 或 "版本不匹配"
```

### T02：miniQMT 进程连接

```python
前提: miniQMT 客户端 (XtMiniQmt.exe) 已在后台运行
步骤:
  1. 创建 XtQuantTrader 实例
  2. 指定 miniQMT 连接地址 (默认 127.0.0.1:58609)
  3. 调用 connect() 并等待 on_connected 回调
预期: on_connected 被触发，is_connected() 返回 True
异常:
  - 超时 10 秒未连接 → 提示"miniQMT 未启动或端口不对"
  - 连接后断开 → 触发 on_disconnected
```

### T03：实时行情单只查询

```python
前提: T02 通过
步骤:
  1. 调 xtdata.get_full_tick(["600519.SH"])
  2. 解析返回 dict
预期:
  - 返回 dict 包含 key "600519.SH"
  - 子字段含 lastPrice / lastClose / open / high / low / volume / amount
  - lastPrice 为 float > 0
```

### T04：实时行情批量查询

```python
前提: T02 通过
步骤:
  1. 调 xtdata.get_full_tick(["600519.SH", "000300.SH", "300750.SZ"])
预期:
  - 返回 dict 包含 3 个 code key
  - 每只股字段结构与 T03 一致
  - 不存在的代码（如退市股）不在结果中，不抛异常
```

### T05：日 K 线数据拉取

```python
前提: T02 通过
步骤:
  1. 调 xtdata.get_market_data(field_list=[], stock_list=["600519.SH"], period="1d", count=100)
预期:
  - 返回 dict 包含 open / high / low / close / volume / amount
  - 每个字段长度与 count 一致（不足 100 根也正常）
  - close 为 numpy ndarray，最后一个元素为最新收盘价
```

### T06：账户资产查询

```python
前提: T02 通过，QMT 已登录证券账户
步骤:
  1. 调 query_stock_asset(acc)  // acc 来自 query_account_infos()
预期:
  - 返回 AssetInfo 对象
  - total_asset > 0
  - cash > 0
  - market_value >= 0
异常:
  - 未登录账户 → 明确提示"请先登录 QMT"
```

### T07：持仓列表查询

```python
前提: T06 通过
步骤:
  1. 调 query_stock_positions(acc)  // acc 来自 query_account_infos()
预期:
  - 返回 list[PositionInfo]
  - 每项含 stock_code / volume / can_use_volume / avg_cost / last_price
  - volume >= 0
```

### T08：异常场景处理

| 场景 | 操作 | 预期 |
|------|------|------|
| miniQMT 未启动 | 创建连接 | 10s 超时，返回友好错误 |
| 无效股票代码 | get_full_tick(["XXXXXX.SH"]) | 结果 dict 无此 key，不抛异常 |
| xtquant 未安装 | import xtquant | ImportError，提示安装指南 |
| 网络断开 | 连续查询 | 返回最后缓存或明确超时错误 |

---

## 5. 环境准备

### 5.1 安装 xtquant

xtquant 不在 PyPI，需从 miniQMT 安装目录获取：

```
# 找到 miniQMT 目录下的 xtquant 包
/path/to/miniQMT/bin.x64/Lib/site-packages/xtquant/

# 复制到项目虚拟环境
cp -r <miniQMT>/bin.x64/Lib/site-packages/xtquant/ <venv>/Lib/site-packages/xtquant/
```

### 5.2 启动 miniQMT

1. 打开券商 QMT 客户端，登录
2. 确保交易终端已启动（XtMiniQmt.exe 进程在运行）
3. 记下 QMT 的 account_id（在设置中查看）

### 5.3 实验代码位置

所有测试代码写在 `demo/miniqmt_test/` 下：

```
demo/
└── miniqmt_test/
    ├── test_connect.py      ← T01+T03
    ├── test_data.py          ← T04+T05
    └── test_account.py       ← T06+T07
```

---

## 6. 实现锚点（测试通过后填）

- 实验代码：`demo/miniqmt_test/`
- 正式集成：待移入 `client/local_api/market_snapshot.py`（参考架构 spec）
- 参考文档：`spec/planned (待实现)/05-行情数据与交易计划SPEC.md` §1.1 市场快照

---

## 7. 变更记录

| 日期 | 改了什么 |
|------|---------|
| 2026-07-12 | 初稿 — miniQMT 数据源接入测试计划 |
