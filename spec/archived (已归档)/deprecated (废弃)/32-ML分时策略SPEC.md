> **状态：deprecated（2026-09-21）** — 该功能已从代码中移除（裁剪非核心模块：选股工作台 / 缠论 / ML 分时 / 海龟策略 / 模拟盘），本文档仅保留设计决策与历史。

# 32-ML 分时策略 SPEC

> Status: **implemented**
> Created: 2026-08-24
> Updated: 2026-08-24 (实现完成)
> Implemented: 2026-08-24
> Priority: P1
> Actual: 2天

## §0 实现记录

### §0.1 实现锚点

| 文件 | 说明 |
|------|------|
| `client/ml/feature_extractor.py` | 特征提取器（59维：价格/量能/技术/波动/时间/形态/支撑阻力） |
| `client/ml/intraday_model.py` | LightGBM 模型（train_binary/evaluate/predict/序列化，Booster 持久化） |
| `client/ml/model_manager.py` | 模型版本管理（v1.0.0 目录 + latest 指向 + 回滚/删除） |
| `client/ml/trainer.py` | 训练管道（数据集构建/训练/评估/增量） |
| `client/ml/train_cli.py` | 训练 CLI（python -m client.ml.train_cli --sector 电子半导体） |
| `client/domain/strategies/ml_intraday.py` | ML 分时策略（继承 ABaseStrategy，ABaseStrategy ADX 门控复用） |
| `client/services/minute_kline_collector.py` | 分钟K线采集器（QMT HTTP → MySQL trade_stock_minute） |
| `client/services/intraday_predictor.py` | 预测服务 + 板块股票映射（含用户持仓板块） |
| `client/app/ml_api.py` | ML API（predict/scan/sectors/train/versions） |
| `client/services/task_registry.py` | 新增 minute_kline 定时任务（工作日 15:35） |
| `client/services/task_scheduler.py` | minute_kline cron 注册 |
| `Mysql/QTrader.sql` | trade_stock_minute 建表（见 tests/create_minute_table.py） |

### §0.2 已实现功能

- [x] 电子半导体板块模型训练（v1.0.7，20只×19天，Zigzag拐点1% + 三分类，AUC=0.96）
- [x] ML 分时策略按板块注册（名称带板块前缀，只显示已训练板块；其余板块训练后重启自动出现）
- [x] 特征提取 59 维（价格/量能/技术/波动/时间/形态/支撑阻力）
- [x] 版本管理（可追溯/回滚/latest 指向）
- [x] 增量迭代：分钟K线每日 15:35 采集落库 + 增量训练
- [x] 回测验证：002409.SZ 5天回测 34 信号/每天约7个，买后涨94%、卖后跌100%
- [x] 纯信号模式（只标注买卖点，Zigzag 真实波峰波谷 + 优势度约束 + 段瘦身）
- [x] AI 工具（predict_intraday_signal / scan_sector_signals / get_sector_list）
- [x] API：predict/scan/sectors/train/versions
- [x] 修复：intraday_predictor 改走 ModelVersionManager（旧 SectorModelManager 路径加载不到新版本模型）
- [x] 修复：训练/推理特征窗口对齐（2026-08-25，33-SPEC 联动发现）——trainer.build_dataset 原用 21 根窗口（MACD 需 ≥26 根 → 训练时 MACD 恒 0），改为 30 根窗口与推理 `_extract_features`/`compute_causal_signals` 完全一致；重训 v1.0.8（31326 样本，AUC=0.9655，训练集 8 只→14 只）

### §0.3 训练结果（电子半导体 v1.0.2）

```
训练样本: 528  验证样本: 132
AUC=0.8916  ACC=0.8333  Precision=0.5714  Recall=0.48  F1=0.5217
buy_rate=18.9%  sell_rate=24.2%
```

> ⚠️ 首版仅 1 天数据（3股票×240根），AUC 可能含时序泄漏成分。
> 需持续采集积累多天数据后重新评估（增量训练迭代）。

### §0.4 已知限制

1. **数据量小**：首版仅当天 240 根/只，需每日采集积累（spec §6.2 增量训练闭环）；QMT 桥 1m 可拉多天（实测 count=1200）
2. **模型序列化**：LightGBM 用 `model_to_string()`（Booster）持久化，sklearn 用 pickle
3. **KDJ 简化**：KDJ 用 RSV 近似，未实现真实 K/D 平滑迭代
4. **回测超时防护**（2026-08-24 修复）：1m 级别回测 count 上限 1200（≈5天），前端回测超时 15s→60s，1m 策略默认回测 1 天（原默认 240 天会导致 57600 根严重超时）

### §0.5 迭代路线

- [x] 20 只电子半导体股票 × 19 个交易日训练（QMT 1m 上限 ≈19 天，4476 根/只）
- [x] 拐点标签（买低卖高）：局部低点+放量反弹→买，局部高点+放量回落→卖
- [x] 三分类模型（买/卖/持）：独立 P(卖) 判定（二分类"不涨→卖"导致卖点密集不准）
- [x] 信号稀疏化：signal_min_gap_min 同向去重（默认3分钟）+ 独立 sell_threshold（默认0.30）
- [ ] 每日 15:35 分钟K线采集积累更多交易日数据
- [ ] 增量训练（每周 minor 版本，每月全量重训）
- [ ] 多板块模型（通信软件/汽车零部件/传媒游戏）
- [ ] 前端模型版本管理页 + 预测可视化
- [ ] AutoML 参数搜索

## §1 概述

### §1.1 背景

基于用户持仓的板块划分（电子半导体/通信软件/汽车零部件/传媒游戏），使用机器学习模型预测分时图买卖信号，作为策略集成到回测和实盘系统。

### §1.2 目标

1. **板块模型训练**：先实现"电子半导体"板块的 ML 模型
2. **策略集成**：将 ML 预测封装为 Backtrader 策略
3. **可迭代设计**：支持增量训练、版本管理、A/B 测试
4. **回测验证**：通过历史数据验证模型有效性

### §1.3 不在范围内

- 实盘自动交易（使用现有模拟盘）
- 多板块同时训练（先做电子半导体）
- 深度学习模型（首版用 LightGBM）

---

## §2 架构设计

### §2.1 模块结构

```
client/
├── ml/
│   ├── __init__.py
│   ├── feature_extractor.py      # 特征提取器（已有）
│   ├── intraday_model.py         # 模型训练/预测（已有）
│   ├── label_generator.py        # 标签生成器
│   ├── model_manager.py          # 模型版本管理
│   └── trainer.py                # 训练管道
├── domain/
│   └── strategies/
│       └── ml_intraday.py        # ML 分时策略
├── services/
│   └── intraday_predictor.py     # 预测服务（已有）
└── models/
    └── intraday/
        └── 电子半导体/
            ├── v1_model.json     # 模型文件
            ├── v1_meta.json      # 元数据
            └── train_log.json    # 训练日志
```

### §2.2 数据流

```
历史分时数据
    │
    ▼
特征提取 (50+维特征)
    │
    ▼
标签生成 (未来5分钟涨跌)
    │
    ▼
模型训练 (LightGBM)
    │
    ▼
模型存储 (JSON + 元数据)
    │
    ▼
策略加载 → 回测/实盘
    │
    ▼
效果评估 → 迭代优化
```

---

## §3 特征工程

### §3.1 特征列表（50+维）

| 类别 | 特征 | 维度 | 说明 |
|------|------|------|------|
| **价格** | price_vs_ma5/10/20 | 3 | 价格相对均线位置 |
| | price_change_1m/5m/10m | 3 | N分钟涨跌幅 |
| | range_5m/10m/20m | 3 | N分钟振幅 |
| | price_position_20m | 1 | 价格在20分钟内的位置 |
| | upper_shadow/lower_shadow | 2 | 上下影线比例 |
| | body_ratio | 1 | 实体比例 |
| **量能** | volume_ratio_5/10/20 | 3 | 量比 |
| | volume_trend | 1 | 量能趋势 |
| | is_volume_up | 1 | 是否放量 |
| | volume_ma_ratio | 1 | 量能均线比 |
| **技术** | rsi_6/14 | 2 | RSI指标 |
| | macd/signal/hist | 3 | MACD指标 |
| | boll_position | 1 | 布林带位置 |
| | ma_cross | 1 | 均线交叉 |
| | kdj_k/d/j | 3 | KDJ指标 |
| **波动** | volatility_5m/10m/20m | 3 | 波动率 |
| | atr_14 | 1 | ATR |
| | boll_width | 1 | 布林带宽度 |
| **板块** | sector_rank | 1 | 板块涨跌排名 |
| | sector_change | 1 | 板块涨跌幅 |
| | sector_stock_corr | 1 | 个股与板块相关性 |
| **时间** | hour/minute | 2 | 时间特征 |
| | is_morning | 1 | 是否上午 |
| | is_near_close | 1 | 是否临近收盘 |
| | is_first_30min | 1 | 是否开盘30分钟 |
| **形态** | candle_pattern | 5 | K线形态编码 |
| | support_resistance | 2 | 支撑/阻力位距离 |

### §3.2 标签定义

```python
# 未来5分钟涨跌幅
future_return = (price_t+5 - price_t) / price_t

# 三分类标签
if future_return > 0.3%:    # 涨幅 > 0.3%
    label = 1                # 买入
elif future_return < -0.3%: # 跌幅 > 0.3%
    label = -1               # 卖出
else:
    label = 0                # 持有
```

---

## §4 模型设计

### §4.1 模型选择

| 模型 | 优先级 | 说明 |
|------|--------|------|
| **LightGBM** | 首选 | 训练快、效果好、可解释 |
| **sklearn GBDT** | 降级 | 无 LightGBM 时使用 |
| **XGBoost** | 备选 | 可扩展 |

### §4.2 模型存储格式

```json
{
  "version": "1.0.0",
  "sector": "电子半导体",
  "feature_version": "1.0",
  "created_at": "2026-08-24T19:00:00",
  "train_samples": 10000,
  "train_metrics": {
    "accuracy": 0.65,
    "precision": 0.68,
    "recall": 0.62,
    "f1": 0.65,
    "auc": 0.72
  },
  "feature_importance": {
    "price_vs_ma5": 0.15,
    "volume_ratio_5": 0.12,
    ...
  },
  "model": {
    "kind": "lightgbm",
    "params": {...},
    "trees": [...]
  }
}
```

### §4.3 版本管理

```
models/intraday/电子半导体/
├── v1.0.0/
│   ├── model.json
│   ├── meta.json
│   └── train_log.json
├── v1.1.0/  (增量更新)
│   ├── model.json
│   ├── meta.json
│   └── train_log.json
└── latest -> v1.1.0  (软链接)
```

---

## §5 策略设计

### §5.1 策略类

```python
class MLIntradayStrategy(ABaseStrategy):
    """
    ML 分时策略

    基于机器学习模型预测分时买卖信号
    """

    params = (
        ('model_path', ''),        # 模型路径
        ('buy_threshold', 0.6),    # 买入阈值
        ('sell_threshold', 0.4),   # 卖出阈值
        ('max_position_pct', 20),  # 最大持仓比例
        ('stop_loss_pct', 0.03),   # 止损比例
        ('take_profit_pct', 0.05), # 止盈比例
    )

    def __init__(self):
        super().__init__()
        self.model = None
        self.feature_extractor = IntradayFeatureExtractor()

    def start(self):
        """加载模型"""
        if self.p.model_path:
            self.model = IntradayPredictor(self.p.model_path)

    def _next_logic(self):
        """策略逻辑"""
        if not self.model or not self.model.is_ready:
            return

        # 提取特征
        features = self._extract_features()
        if not features:
            return

        # 预测
        result = self.model.predict_signal(features, self.p.buy_threshold)
        signal = result.get("signal", "hold")
        confidence = result.get("confidence", 0)

        # 交易逻辑
        if signal == "buy" and not self.position:
            # 买入（按置信度调整仓位）
            size = self._calc_position_size(confidence)
            if size > 0:
                self._signal("buy", f"ML买入信号 (置信度:{confidence:.2%})")

        elif signal == "sell" and self.position:
            # 卖出
            self._signal("sell", f"ML卖出信号 (置信度:{confidence:.2%})")

        # 止损/止盈
        self._check_stop_loss_take_profit()

    def _extract_features(self):
        """提取当前K线的特征"""
        # 获取最近30根K线数据
        # 转换为DataFrame
        # 调用feature_extractor
        pass

    def _calc_position_size(self, confidence):
        """根据置信度计算仓位"""
        # 置信度越高，仓位越大
        base_size = self.broker.getvalue() * self.p.max_position_pct / 100
        return int(base_size * confidence / self.data.close[0])

    def _check_stop_loss_take_profit(self):
        """检查止损止盈"""
        if not self.position:
            return

        current_price = self.data.close[0]
        entry_price = self.position.price

        # 止损
        if current_price < entry_price * (1 - self.p.stop_loss_pct):
            self._signal("sell", "止损")
            return

        # 止盈
        if current_price > entry_price * (1 + self.p.take_profit_pct):
            self._signal("sell", "止盈")
```

### §5.2 回测配置

```python
# 回测参数
backtest_config = {
    "strategy_key": "ml-intraday",
    "stock_code": "002409.SZ",  # 雅克科技
    "count": 500,  # 500根1分钟K线
    "params": {
        "model_path": "models/intraday/电子半导体/latest/model.json",
        "buy_threshold": 0.6,
        "sell_threshold": 0.4,
        "stop_loss_pct": 0.03,
        "take_profit_pct": 0.05,
    }
}
```

---

## §6 迭代流程

### §6.1 训练流程

```
1. 数据准备
   ├── 获取板块内股票的历史分时数据
   ├── 提取特征
   └── 生成标签

2. 模型训练
   ├── 划分训练集/验证集 (8:2)
   ├── 训练 LightGBM
   └── 评估指标

3. 模型存储
   ├── 保存模型文件
   ├── 记录元数据
   └── 更新版本

4. 回测验证
   ├── 历史回测
   ├── 计算胜率/盈亏比
   └── 与基准对比
```

### §6.2 迭代策略

| 迭代类型 | 触发条件 | 操作 |
|----------|----------|------|
| **增量训练** | 每周 | 用最近数据更新模型 |
| **全量重训** | 每月 | 用全量数据重新训练 |
| **特征优化** | 效果下降时 | 分析特征重要性，调整特征 |
| **参数调优** | 效果下降时 | AutoML 搜索最优参数 |

### §6.3 评估指标

| 指标 | 目标 | 说明 |
|------|------|------|
| **准确率** | > 60% | 预测正确的比例 |
| **精确率** | > 65% | 预测买入中实际买入的比例 |
| **召回率** | > 55% | 实际买入中被预测到的比例 |
| **AUC** | > 0.7 | ROC曲线下面积 |
| **胜率** | > 55% | 回测中盈利交易的比例 |
| **盈亏比** | > 1.5 | 平均盈利/平均亏损 |

---

## §7 API 设计

### §7.1 训练 API

```python
POST /api/local/ml/train
{
    "sector": "电子半导体",
    "stocks": ["002409.SZ", "603678.SH", "002957.SZ"],
    "days": 30,  # 训练数据天数
    "incremental": false  # 是否增量训练
}

# 返回
{
    "status": "success",
    "version": "1.0.0",
    "metrics": {
        "accuracy": 0.65,
        "auc": 0.72
    }
}
```

### §7.2 预测 API

```python
GET /api/local/ml/predict?code=002409.SZ

# 返回
{
    "code": "002409.SZ",
    "sector": "电子半导体",
    "signal": "buy",
    "confidence": 0.72,
    "model_version": "1.0.0"
}
```

### §7.3 评估 API

```python
GET /api/local/ml/evaluate?sector=电子半导体&days=30

# 返回
{
    "sector": "电子半导体",
    "period": "30天",
    "total_signals": 100,
    "win_rate": 0.58,
    "profit_loss_ratio": 1.6,
    "total_return": 0.15
}
```

---

## §8 实现计划

### Phase 1: 基础设施（1天）

- [ ] 完善特征提取器（50+维特征）
- [ ] 实现标签生成器
- [ ] 实现模型版本管理

### Phase 2: 电子半导体模型（2天）

- [ ] 获取电子半导体板块历史数据
- [ ] 训练 LightGBM 模型
- [ ] 评估模型效果
- [ ] 存储模型和元数据

### Phase 3: 策略集成（1天）

- [ ] 实现 MLIntradayStrategy
- [ ] 集成到 strategy_loader
- [ ] 回测验证

### Phase 4: 迭代优化（1天）

- [ ] 实现增量训练
- [ ] 实现 AutoML 参数搜索
- [ ] 编写评估报告

### Phase 5: 前端展示（1天）

- [ ] 策略页 ML 策略卡片
- [ ] 模型版本管理界面
- [ ] 回测结果展示

---

## §9 风险与缓解

| 风险 | 影响 | 缓解措施 |
|------|------|----------|
| 过拟合 | 回测好实盘差 | 交叉验证、正则化、样本外测试 |
| 特征失效 | 模型效果下降 | 监控特征重要性、定期重训 |
| 数据不足 | 模型不收敛 | 积累足够历史数据再训练 |
| 市场变化 | 模型失效 | 持续监控、快速迭代 |

---

## §10 变更记录

| 日期 | 版本 | 说明 |
|------|------|------|
| 2026-08-24 | v1.0 | 初始版本 |
