# 02-13 TA-Lib 技术指标库接入 SPEC

- **状态**：implemented
- **领域（feature-domain）**：strategy
- **更新于**：2026-08-11
- **负责人**：Claude

## 1. 背景 / 目标

项目策略系统的技术指标目前有两个来源，各有限制：

- **策略内（Backtrader 驱动）**：使用 `bt.indicators`（如 `bt.indicators.RSI`、`bt.indicators.MACD`）。Backtrader 内置指标集有限，**没有 K 线形态识别**（CDL_* 系列 61 种），也没有 OBV/ADX/CCI 等一批常用指标。
- **数组级（批量扫描 / 特征工程）**：`client/domain/strategies/indicators.py` 用纯 numpy 手算约 10 个指标（sma/ema/macd/roc/rsi/bollinger/atr/keltner/adx/nine_setup/nine_countdown）。纯 Python 循环实现，扩展成本高、批量性能弱。

TA-Lib 提供 **158 种技术指标 + 61 种 K 线形态识别**，底层 C 实现，速度是 numpy/纯 Python 的数倍。引入后：

- 策略内可调用 `bt.talib.*`（backtrader 对 talib 的原生 Indicator 包装，输出 bt lines，兼容现有 `ABaseStrategy` 三步规范）；
- 批量扫描 / 全市场截面 / 机器学习特征工程可直接 `talib.*(np.ndarray)` 一次算整段；
- 新增 K 线形态策略（锤子线 / 吞没 / 早晨之星等 61 种）与形态选股扫描成为可能。

本 spec 的契约目标是：**建立统一、可复现的 TA-Lib 依赖与调用规范，使项目任何模块（策略 / 扫描 / 特征工程）都能稳定使用 talib，且不破坏存量信号行为。**

> 定位澄清：**backtrader 与 talib 不冲突、层级不同、互补搭配**。backtrader 是回测 / 交易引擎（驱动 K 线数据流、撮合、下单、绩效），talib 是指标计算库（纯算术）。backtrader 内置 `bt.talib` 集成（`backtrader/talib.py`）主动拥抱 talib；引入 talib 是**增量补缺口**（61 种 CDL_* K 线形态、OBV/ADX/CCI 等 bt 缺失指标），**绝不替代 backtrader 引擎**。回测框架继续用 backtrader，指标计算在需要处用 talib。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 依赖声明（requirements.txt）

```
TA-Lib>=0.6.0
```

- 版本约束理由：**0.6.0 起 PyPI 发行包自带（vendored）TA-Lib C 库**，Windows 无需单独安装 C 库、无需本地编译；0.6.0+ 支持 numpy 2.x。本项目 `numpy==2.4.6`，故必须 `>=0.6.0`。
- 安装命令：`.venv/Scripts/pip install "TA-Lib>=0.6.0"`
- 安装验证：

```bash
.venv/Scripts/python -c "import talib; print(talib.__version__, len(talib.get_functions()))"
# 期望输出: 0.7.x 161（函数数 >= 158）
```

### 2.2 输入 / 输出规范

- **输入**：OHLCV 序列**必须为 `np.float64` numpy ndarray**。talib 0.7 不自动转换类型——Python `list` / `float32` / `int64` 输入均抛异常（"input array type is not double"），调用方必须显式 `np.asarray(series, dtype=np.float64)`。
- **输出**：返回与输入**等长**的数组；预热期（数据不足，前 `lookback` 根）为 `NaN`，与 `indicators.py` / `bt.indicators` 的 NaN 语义一致。策略判定前必须跳过 NaN 或保证 `min_bars >= lookback + 1`。
- **空值处理**：talib 对输入中段 NaN 的传播行为与 numpy 手算不同（部分函数 NaN 传染后续全部值）。批量扫描前需确认数据无缺，或按现有 `ema` 的中段前向填充约定先行清洗。
- **CDL 形态注意**：0.7.1 的 61 种 CDL 形态函数需要**足够上下文长度**才触发（吞没 ≥3 根、十字星 ≥11 根等），构造信号样本或批量扫描时必须给足前置 K 线，短序列末尾不判定。

### 2.3 两种调用形态（使用规范）

**形态 A：数组级调用（批量扫描 / 特征工程 / 形态识别，首选）**

```python
import numpy as np
import talib

close = np.asarray(close_list, dtype=np.float64)
sma20  = talib.SMA(close, timeperiod=20)                      # 前 19 根 NaN
macd, signal, hist = talib.MACD(close, fastperiod=12, slowperiod=26, signalperiod=9)
rsi14  = talib.RSI(close, timeperiod=14)

# K 线形态（61 种 CDL_*）：返回值 >0 看涨 / <0 看跌 / 0 无信号
o = np.asarray(open_list, dtype=np.float64)
h = np.asarray(high_list, dtype=np.float64)
l = np.asarray(low_list, dtype=np.float64)
engulf = talib.CDLENGULFING(o, h, l, c)                       # 看涨吞没
```

**形态 B：策略内调用（Backtrader 驱动，兼容 ABaseStrategy 三步规范）**

Backtrader 内置 `bt.talib` 模块：talib 函数自动包装为 bt Indicator，输出 bt lines，可直接作为 `self.data` 派生线使用。

```python
class Strategy(ABaseStrategy):
    def __init__(self):
        # bt.talib.MACD 包装 talib.MACD，输出 lines，与 bt.indicators 用法一致
        self.macd = bt.talib.MACD(
            self.data.close,
            fastperiod=self.p.macd_fast,
            slowperiod=self.p.macd_slow,
            signalperiod=self.p.macd_signal,
        )

    def _next_logic(self):
        if len(self) < self.p.min_bars:
            return
        if self.macd.macd[0] > self.macd.macdsignal[0]:
            self._signal("buy", "金叉")
```

> 说明：`bt.talib` 多输出函数（如 MACD）的 line 命名（`macd`/`macdsignal`/`macdhist`）以 backtrader talib 集成实现为准，落地时用测试锁定；若个别函数 line 命名不符，回退形态 B1（见下）。

**形态 B1：策略内数组累积调用（nine_turn 先例，兜底最稳形态）**

`_next_logic` 累积数组后一次性调 talib（与 `nine_turn.py` 的 `_core_signal` 模式一致，无前视）：

```python
def _next_logic(self):
    self._close.append(float(self.data.close[0]))
    arr = np.asarray(self._close, dtype=np.float64)
    if len(arr) < self.p.min_bars:
        return
    macd, signal, hist = talib.MACD(arr, fastperiod=12, slowperiod=26, signalperiod=9)
    if macd[-1] > signal[-1]:
        self._signal("buy", f"金叉 DIF={macd[-1]:.4f} > DEA={signal[-1]:.4f}")
```

### 2.4 与现有 `indicators.py` 的关系（边界）

- **新增指标优先用 talib**：凡 `indicators.py` 未覆盖、`bt.indicators` 缺失的指标（K 线形态 CDL_*、OBV、ADX、CCI、STOCH 等），一律用 talib。
- **不强制替换存量 numpy 手算实现**：`sma/ema/macd/rsi/bollinger/atr/adx/nine_*` 保持现状，避免重写引入信号行为漂移；如需对齐口径，走独立变更记录。
- **口径差异必须统一**（见 §2.5）：MACD 柱状图等与 A 股软件口径不同，任何新接入处按下表对齐。

### 2.5 已知口径差异（写代码前必读）

| 指标 | talib 口径 | 本项目现状 | 约定 |
|------|-----------|-----------|------|
| MACD histogram | `DIF - DEA` | `indicators.macd` 返回 `2 * (DIF - DEA)`（A 股同花顺口径） | **DIF/DEA 在 EMA 收敛后一致**（talib.MACD 内部 EMA 用首值种子，初期与独立 EMA 存在指数衰减差异，约 100 根内收敛到 0）；hist 以 A 股口径 `2*(DIF-DEA)` 为准，talib 取 `hist` 时乘 2。策略 / 回测 / 前端 MACD 面板统一同花顺口径 |
| EMA | 种子为前 `period` 根 SMA | `indicators.ema` 种子为首个完整窗口均值 | 数值一致，初期可能存在 < 1e-6 级别微小差异，不得逐点硬相等断言 |
| SMA / RSI | Wilder 平滑 | `indicators.sma/rsi` 同口径 | 数值应一致，断言用容差 |

### 2.6 不变量 / 边界

- 现有 9 个内置策略**不改动**：引入 talib 不改变任何策略的信号逻辑、回测口径与测试结果。
- 所有 talib 调用点保持**无前视**：策略内只能在"截至当前根"的数组上计算（当前根 `[0]` 或累积数组末尾），禁止使用未来数据。
- 依赖锁定在 `requirements.txt`，任何环境（CI / 本地）以 `.venv` 统一安装，不引入源码编译。

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] `.venv` 中 `import talib` 成功，`talib.get_functions()` 返回 158+ 个函数
- [x] `bt.talib.SMA` / `bt.talib.RSI` / `bt.talib.MACD` 可用（backtrader 集成生效），`MACD` 多输出 line 命名已用测试锁定
- [x] 特征测试 `tests/test_talib_integration.py` 全绿，覆盖：
  - `talib.SMA` 与 `indicators.sma` 预热段后数值一致（abs < 1e-8）
  - `talib.RSI(14)` 与 `indicators.rsi(14)` 数值一致（abs < 1e-6）
  - `talib.MACD` 的 DIF/DEA 收敛后（跳过前 150 根）与 `indicators.macd` 一致，且 `talib_hist * 2 ≈ indicators_hist`（容差内）
  - K 线形态：构造足够上下文的 K 线验证 `CDLENGULFING` 对阳包阴 / 阴包阳返回 100 / -100，对无形态返回 0
  - 数组级：输入须 float64 ndarray（Python list / float32 / int64 抛异常）；预热段为 NaN、等长返回
  - `bt.talib.SMA` 与 `bt.indicators.SMA` 数值一致（backtrader 集成回归）
- [x] 类型检查 + 测试全绿；**现有 9 策略测试不变量**（引入不破坏存量，不新增 fallback）
- [x] 文档已同步：本 spec 状态对账 + `requirements.txt` 已声明依赖

## 4. 实现锚点（implemented 时填）

- 依赖声明：`requirements.txt`（`TA-Lib>=0.6.0`，实测安装 0.7.1）
- 安装：`.venv/Scripts/pip install "TA-Lib>=0.6.0"`（已完成，0.7.1 cp311 win wheel）
- 测试：`tests/test_talib_integration.py`（16 用例全绿，覆盖 §3 全部验收标准）
- 首个落地场景（建议）：策略系统新增任一 K 线形态策略（如 02-14 吞没形态策略）或形态选股扫描，示范形态 A/B 调用

> 落地实证修正（相对初稿）：talib 0.7.1 MACD 预热 lookback=33；输入强制 float64 ndarray（无自动转换）；CDL 形态需足够上下文长度（吞没≥3 根/十字星≥11 根）；MACD DIF/DEA 收敛后一致（初期指数衰减差异 ~100 根内归零）。详见 §2.2 / §2.5 与 tests/README.md 更新日志。

## 5. 兼容性影响

- **公共 import / API 路径**：新增第三方依赖 `talib`，不改变现有模块公共 API。
- **弃用**：无弃用。`indicators.py` 存量 numpy 实现保留；talib 作为增量能力引入。
- **环境注意**：`TA-Lib>=0.6.0` 为 numpy 2.x 兼容下限；若未来升级 numpy 大版本，先验证 talib 兼容性。

## 6. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-08-11 | 初稿：TA-Lib 接入契约、两种调用形态、口径差异、验收标准 | - |
| 2026-08-11 | 落地实现：安装 talib 0.7.1 + tests/test_talib_integration.py 16 用例全绿；实证修正输入约束（float64 强制）/ MACD lookback=33 与收敛口径 / CDL 上下文长度；移入 implemented | - |
