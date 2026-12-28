# 策略条件清单实时展示 SPEC

- **状态**:implemented
- **领域(feature-domain)**:execution
- **更新于**:2026-12-21
- **负责人**:QTrader

## 1. 背景 / 目标

模拟盘的条件清单覆盖策略库的全部 27 个内置策略。清单随实时行情更新每项条件的当前值和满足状态，用户可据此查看距离触发还缺什么条件。

探索确认的关键约束:
- loader 用硬编码 `_BUILTIN_METAS`;模块内 `STRATEGY_META` 是死元数据 → 条件集中声明于服务层,不塞进各策略模块。
- `BacktraderEngine.run()` 跑完丢弃 cerebro,`latest_signal` 不含子条件当前值 → 按 `indicators.py` 纯函数**独立重算**指标(口径对齐 `bt.indicators.*`)。
- 复用:`indicators.py`、`signal_runner._get_cached_kline`(进程级 10s TTL)、实时价 `qmt_quote_api`。
- 前端实时链路:`marketWS.on` + 后端 `broadcast`;模拟盘已有 15s 轮询 → 条件清单走**轮询**(不新增 WS topic)。

## 2. 契约(对外行为)

### 2.1 条件声明(11 个指标类策略)

集中声明于 `client/services/strategy_conditions.py::_CONDITIONS`,每条:
`{"label", "side": "buy"|"sell", "type": "cross_above|cross_below|gt|lt", "a": 指标名, "b": 指标名|常量 | "b_param": 策略参数名}`
- **同 side 的全部条件都满足 → 该方向信号成立**(AND 语义,如 kdj 买 = K 上穿 D 且 D 在超卖区)。
- 覆盖:macd-cross / ma-crossover / rsi-14 / boll-band / bias / momentum / kdj / cci / williams-r / donchian-channel / keltner-channel。
- `b_param` 引用 `meta.default_params` 里的阈值(如 oversold/overbought/buy_threshold);`momentum` 的卖出阈值取 `sell_threshold` 取负。

### 2.2 指标注册表 `_INDICATORS`

指标名 → `(kline, params) -> np.ndarray`。复用 `indicators.py`;新增纯函数 `cci`/`kdj`/`williams_r`(补入 `indicators.py`,口径对齐 `bt.indicators.CommodityChannelIndex`/`Stochastic`/`WilliamsR`);`bias`/`donchian`(rolling max/min)现算;**口径与各策略 `bt.indicators.*` 一致**(条件与信号不对齐即失效)。

### 2.3 求值 `evaluate(strategy_key, stock_code, params=None)`

1. `count = 480 if period=="1m" else 120`;`_load_kline` 取 K 线(复用 `signal_runner` 缓存)。
2. 核验交易日及盘中交易段后，对清单中所有日线股票去重、批量读取原生 QMT 快照。只有时效、股票代码、开高低收和成交量均可信时才将观测值更新到日线独立副本，实际股数按每手 100 股换算为手。相同交易日替换该行，新交易日追加。缓存和原始行情不得改变。分钟策略直接使用原始分钟行情，不拼接日快照。无有效预览时按原 K 线标注实际行情日期。
3. 逐条求值 → `{label, side, satisfied, detail}`;按 side 汇总 `buy_ready`/`sell_ready`。
4. 返回 `{"strategy_key","stock_code","timeframe","conditions":[...],"buy_ready","sell_ready"}`。缺少行情或策略条件清单时返回 `error`。MACD 背离已有日 K 但根数不足时，返回数据不足条件，两个方向均为未就绪。
5. 每个求值成功的策略另含 `as_of` 和 `realtime_preview`。`as_of` 是行情源日期或时间，北京时间日线使用 `YYYYMMDD`，分钟及盘中预览使用 `YYYYMMDDHHMMSS`，无可靠时间为 null。仅使用经核验的 QMT 日内快照更新日线时 `realtime_preview=true`。历史日线和原生分钟行情为 false，此值不说明分钟线已收完。出错的策略可只返回标识和 `error`。
6. 唐奇安通道按前一根上轨或下轨比较前后两次收盘，禁止用当日最高最低价判断当日是否突破。指标预热不足、非有限数及缺失参数不得造成就绪信号。

### 2.4 API `GET /api/local/sim/conditions`

- 返回 `{"code":200,"data":{"items":[{"position_key","stock_code","stock_name","strategies":[{"key","name","conditions":[...],"buy_ready","sell_ready"}]}]}}`(按 `get_engine().list_routes()` 组织;组合项含组内每策略)。
- `evaluate_items()` 逐项求值,**异常隔离**(单条失败标 error 字段),端点整体异常 → 空 items + error,**不 500**。

### 2.5 前端 `SimPage.vue`

按股票代码和持仓键匹配挂载，以挂载 ID 控制展开。策略旁显示截至日期或完整时间，只有 `realtime_preview=true` 才标注盘中预览。未核实时间或计算失败时不显示条件满足提示。条件读取失败与暂无条件分开，支持重试。挂载增删、启停、策略切换、回放及账本重置后，旧请求不得覆盖新条件。缺少有效清单的响应显示错误，不得当作空清单。

- 挂载清单每行加「条件」按钮 → 展开该挂载项的条件清单。条件按 `side` **分组显示**:`买入条件` / `卖出条件` / `其他条件(前置/持仓)`。每条:label + 圆点(实心=满足) + detail 当前值 + 该方向是否 `买入条件满足`/`卖出条件满足`。
- 走 15s 轮询(`store.conditions` + `loadConditions`);`api/sim.ts::getSimConditions`。

### 2.6 形态 / 分时条件(`_EVALUATORS`,关键阶段条件)

形态类/`intraday-t`/`nine-turn`/分时 5 个策略的判定是过程式,无"指标穿越"形式 → 用**函数式求值器** `_EVALUATORS[strategy_key] = fn(kline, params) -> [{label,side,satisfied,detail}]`。`evaluate()` 分发:`_CONDITIONS`(指标类)优先,否则 `_EVALUATORS`。返回结构**不变**。

| 策略 | 条件(关键阶段) |
|---|---|
| macd-box / v2 | 绿柱箱体形成 / 突破上沿 / 放量确认(v2 追加: 量能趋势+位置分位);红柱箱体形成 / 跌破下沿 |
| macd-divergence | 复用策略的底背离、顶背离判定与最小 DIF 强度，按本次日 K 窗口重建买卖共用的信号间隔。日 K 未满足预热或回看长度时展示实际根数与所需根数 |
| golden-pit | 收盘上穿 MA20 / 连续站稳 N 天 / 黄金坑形态成立;收盘跌破 MA20 |
| shadow-lure | 前提过滤 / 放量长上影·回踩·震仓 / 站上 MA20;缩量小阴 / 跌破 MA20 |
| intraday-t | 量价维度 / MACD 维度 / 形态维度 / 投票 ≥2 |
| nine-turn | 下跌 Setup 计数 / 低九;上涨 Setup 计数 / 高九 |
| opening-range | 开盘区间形成 / 上破高点;下破低点 |
| dual-thrust | 取前日最高价减最低价，以当日首分钟真实开盘价建立上下轨。仅比较当日相邻两根收盘价，开盘价缺失、区间无效或预热数据不足时不提示买卖。 |
| vwap-breakout | 上穿日内 VWAP;下穿 VWAP |
| vwap-reversion | 价格低于 VWAP 超阈值(超跌);高于(超涨) |
| intraday-momentum | 近 N 分钟 ROC 上穿阈值;下穿负阈值 |

- 形态类/`intraday-t`/`nine-turn` **复用策略模块级纯函数**(`macd_box._find_price_box/_check_breakout`、`macd_box_v2._buy_filter_ok`、`golden_pit._last_cross_up/detect_pattern`、`shadow_lure.detect_pattern/passed_prefilter`、`intraday_t._core_signal`、`indicators.nine_setup`);分时 5 个在服务层**按最近交易日重写**当日逻辑(与 `_next_logic` 同口径)。
- `nine-turn`(5m)在模拟盘不可挂载(仅 1d/1m),求值仅供完整性。

## 3. 验收标准

- [ ] `tests/test_strategy_conditions.py`(28):指标纯函数(cci/kdj/williams_r)、声明完整性(**以策略库为真源反查全覆盖** + 指标名合法)、求值(cross/gt/lt/标量 b/param 引用/detail)、实时价拼 bar(覆盖/追加两分支)、evaluate(结构/未知策略/数据不足)、形态/分时求值器结构 + nine-turn 计数 + opening-range 突破 + spec 79 四策略求值器(自适应双均线/周几效应/趋势回调/黄金分割)与数据不足分支。
- [ ] `tests/test_sim_api.py`(+2):`/conditions` 空挂载返回空 items;mock 服务返回结构。
- [ ] 前端 `stores/sim.test.ts`(+1)、`pages/__tests__/SimPage.test.ts`(+1):loadConditions、展开显示条件清单。
- [ ] 后端 `pytest` 全绿(基线 2080 + 19);前端 `vue-tsc --noEmit && vitest run` 全绿(基线 585 + 2)。

## 4. 风险与前置依赖

- **前置依赖**:`indicators.py`(纯函数)、`signal_runner._get_cached_kline`、实时价 `qmt_quote_api`、`sim_engine.list_routes`。
- **风险等级**:低。
- 条件清单为策略摘要，每次修改需与真实策略输出验证。盘中预览可随行情变化，不作为已收盘信号或交易指令。
- **预计工作量**:1 人天。

## 5. 实现锚点

- 服务:`client/services/strategy_conditions.py`(`_CONDITIONS`/`_INDICATORS`/`_eval_condition`/`_inject_realtime`/`evaluate`/`evaluate_items`)
- 指标:`client/domain/strategies/indicators.py`(+`cci`/`kdj`/`williams_r`)
- API:`client/app/sim_api.py`(`GET /conditions`)
- 前端:`client/ui/src/pages/SimPage.vue`(条件列 + 展开行)、`stores/sim.ts`、`api/sim.ts`、`types/index.ts`(`SimConditionsItem`)
- 测试:`tests/test_strategy_conditions.py`、`tests/test_sim_api.py`

## 6. 兼容性影响

- 新增 `/api/local/sim/conditions` 端点与 `indicators.py` 三个纯函数;**不改任何现有策略实现**。
- 表结构:无。
- 弃用:无。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-06 | 初稿:策略条件清单实时展示(11 指标类策略 + 实时价拼当前 bar + 模拟盘展开显示) | - |
| 2026-10-06 | 扩充:形态(`macd-box`/`macd-box-v2`/`golden-pit`/`shadow-lure`)+ `intraday-t` + `nine-turn` + 分时 5 个也拆(关键阶段条件,`_EVALUATORS` 函数式求值器复用策略模块级纯函数);覆盖 11 → 22,前端零改动 | - |
| 2026-10-06 | 条件清单**按类别分组显示**(买入条件 / 卖出条件 / 其他条件);辅助条件(数据不足/前提过滤/维度证据/计算进度)归 `side="other"`,不计入 `buy_ready`/`sell_ready` | - |
| 2026-10-08 | **补登记 spec 79 移植的 4 个策略求值器**(策略库 22→26 时漏登记,模拟盘展开「条件」显示「无该策略的条件清单」红色报错);声明完整性测试由硬编码 22 键改为**以策略库为真源反查**,策略库再增长时自动失败 | - |
