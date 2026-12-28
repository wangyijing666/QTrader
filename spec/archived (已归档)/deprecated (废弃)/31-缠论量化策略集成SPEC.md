> **状态：deprecated（2026-09-21）** — 该功能已从代码中移除（裁剪非核心模块：选股工作台 / 缠论 / ML 分时 / 海龟策略 / 模拟盘），本文档仅保留设计决策与历史。

# 31-缠论量化策略集成 SPEC

> Status: **implemented**
> Created: 2026-08-25
> Updated: 2026-08-25 (实现完成)
> Implemented: 2026-08-25
> Priority: P2
> Actual: 1天

## §0 实现记录

### §0.1 实现锚点

| 文件 | 说明 |
|------|------|
| `client/chanpy/` | chan.py 库（完整复制，含 DataAPI/QmtHttpAPI.py 适配器） |
| `client/services/chan_service.py` | ChanService 缠论服务封装 |
| `client/domain/strategies/chan_strategy.py` | 缠论策略（ChanThirdBuyStrategy / ChanFirstBuyStrategy） |
| `client/app/chan_api.py` | 缠论 API 端点 |
| `client/services/strategy_loader.py` | 策略注册（chan-third-buy / chan-first-buy） |
| `client/services/backtrader_engine.py` | 回测引擎（缠论数据返回 + 股票代码标准化） |
| `client/ui/src/components/chart/BacktestChart.vue` | K线图缠论结构叠加 |
| `client/ui/src/pages/strategy/KlineSignalChart.vue` | 缠论结构分析面板 |
| `spec/implemented (已实现)/31-缠论量化策略集成SPEC.md` | 本 spec |

### §0.2 已实现功能

- [x] CQmtHttpApi 数据适配器（MySQL trade_stock_daily → chan.py 格式）
- [x] ChanService 服务封装（分析/结构提取/缓存）
- [x] ChanThirdBuyStrategy 缠论三买策略
- [x] ChanFirstBuyStrategy 缠论一买策略
- [x] 缠论 API 端点（/api/local/chan/analyze）
- [x] BacktestChart 缠论结构叠加（笔/中枢/买卖点）
- [x] 缠论结构分析面板（文字解释）
- [x] 股票代码自动转换（600519 → 600519.SH）
- [x] 日期格式统一（2024/08/09 → 20240809）
- [x] 测试用例（test_chan_service.py）

### §0.3 测试结果

```
tests/test_chan_service.py::TestChanService::test_import_chan_service PASSED
tests/test_chan_service.py::TestChanService::test_import_qmt_http_api PASSED
tests/test_chan_service.py::TestChanService::test_import_chan_strategy PASSED
tests/test_chan_service.py::TestChanService::test_import_chan_api PASSED
tests/test_chan_service.py::TestChanServiceAnalysis::test_analyze_with_mock_data PASSED
tests/test_chan_service.py::TestChanStrategyRegistration::test_strategy_loader_has_chan_strategies PASSED
tests/test_chan_service.py::TestChanStrategyRegistration::test_chan_third_buy_strategy_class PASSED
tests/test_chan_service.py::TestChanStrategyRegistration::test_chan_first_buy_strategy_class PASSED

8 passed, 1 skipped
```

### §0.4 已知限制

1. **三买信号较少**：600519.SH 在测试期间未出现三买信号（需要满足特定条件）
2. **线段未实现**：首版只实现笔，未实现线段（更复杂的结构）
3. **多级别未实现**：只支持日线级别，未支持多级别联立（区间套）
4. **ML增强未实现**：可后续添加特征工程和机器学习模型

### §0.5 后续迭代方向

- [ ] 多级别联立（区间套）
- [ ] 线段识别
- [ ] ML增强（特征工程 + LightGBM/XGBoost）
- [ ] 全市场缠论信号扫描
- [ ] 缠论信号集成到交易计划

## §1 概述

### §1.1 背景

缠论（Chan Theory）是由"缠中说禅"创立的一套技术分析理论体系，通过 **K线包含处理 → 分型识别 → 笔 → 线段 → 中枢 → 买卖点** 的递进式结构化分析，将市场走势分解为可量化、可回测的交易信号。

本方案直接使用开源 `chan.py` 库（22000+ 行，经过 20000+ 股票实盘验证），而非自己实现。

### §1.2 chan.py 库介绍

| 属性 | 说明 |
|------|------|
| 来源 | `本地参考资料（路径略）` |
| 代码量 | 22000+ 行（公开版约 5300 行） |
| Python 版本 | 3.11+（与项目一致） |
| 功能 | 分型/笔/线段/中枢/买卖点/多级别联立/区间套/500+特征 |
| 数据源 | 支持 futu/baostock/akshare/csv，可扩展 |
| 验证 | 全量 A 股/港股/美股 20000+ 股票计算无错 |

### §1.3 目标

1. **数据适配**：实现 `CQmtHttpApi` 对接 QMT HTTP 数据源
2. **服务封装**：创建 `ChanService` 封装 chan.py 调用
3. **策略集成**：基于 chan.py 创建缠论策略（继承 ABaseStrategy）
4. **前端可视化**：K线图叠加缠论结构（笔/中枢/买卖点）

### §1.4 不在范围内

- 机器学习增强（ML打分/特征工程/AutoML）—— 后续迭代
- 线上交易引擎对接 —— 使用现有模拟盘/实盘引擎
- 多级别联立（区间套）—— 首版只用日线级别

---

## §2 架构设计

### §2.1 模块结构

```
client/
├── services/
│   ├── chan_service.py              # 缠论服务（封装 chan.py）
│   └── chan_api.py                  # 缠论 API 端点
├── domain/
│   └── strategies/
│       └── chan_strategy.py         # 缠论策略基类 + 三买/一买策略
└── chanpy/                          # chan.py 库（作为子模块引入）
    ├── Chan.py
    ├── ChanConfig.py
    ├── Bi/
    ├── Seg/
    ├── ZS/
    ├── BuySellPoint/
    ├── KLine/
    ├── DataAPI/
    │   └── QmtHttpAPI.py           # 新增：QMT HTTP 数据适配器
    ├── Common/
    ├── Math/
    └── ...
```

### §2.2 数据流

```
trade_stock_daily (MySQL)
        │
        ▼
QmtHttpAPI.get_kl_data()  ← 适配 chan.py 数据接口
        │
        ▼
CChan(code, data_src="custom:QmtHttpAPI")
        │
        ├──→ bi_list (笔)
        ├──→ seg_list (线段)
        ├──→ zhongshu_list (中枢)
        └──→ bsp_list (形态学买卖点)
              │
              ▼
        ChanService.get_structure() → 前端叠加
        ChanService.get_signals()  → 策略/AI评审
```

### §2.3 与现有系统的集成点

| 现有模块 | 集成方式 | 说明 |
|----------|---------|------|
| `ABaseStrategy` | 继承 | 缠论策略继承 ABaseStrategy，复用 ADX 门控 |
| `AShareBroker` | 调用 | 撮合层复用，T+1/涨跌停规则 |
| `trade_stock_daily` | 读取 | K线数据来源 |
| `feature_extractor` | 扩展 | 增加缠论特征（笔数量/中枢状态/买卖点类型） |
| `signal_reviewer` | 扩展 | LLM 评审时参考缠论结构 |
| `trade_plan.py` | 注入 | 交易计划 prompt 注入缠论信号 |
| `BacktestChart.vue` | 叠加 | K线图叠加缠论结构 |

---

## §3 数据适配器实现

### §3.1 QmtHttpAPI 类

继承 `CCommonStockApi`，从 MySQL `trade_stock_daily` 读取数据并转换为 chan.py 格式。

```python
# client/chanpy/DataAPI/QmtHttpAPI.py

from DataAPI.CommonStockAPI import CCommonStockApi
from KLine.KLine_Unit import CKLine_Unit
from Common.CEnum import DATA_FIELD, KL_TYPE
from Common.CTime import CTime

class CQmtHttpApi(CCommonStockApi):
    """QMT HTTP 数据源适配器（对接 MySQL trade_stock_daily）"""

    def __init__(self, code, k_type, begin_date, end_date, autype):
        super().__init__(code, k_type, begin_date, end_date, autype)
        self._data = None

    def SetBasciInfo(self):
        """设置股票基本信息"""
        self.name = self.code  # 简化处理
        self.is_stock = True

    def do_init(cls):
        pass

    def do_close(cls):
        pass

    def get_kl_data(self):
        """
        从 MySQL 读取 K线数据，yield CKLine_Unit

        chan.py 需要的数据格式：
        {
            DATA_FIELD.FIELD_TIME: CTime,
            DATA_FIELD.FIELD_OPEN: float,
            DATA_FIELD.FIELD_CLOSE: float,
            DATA_FIELD.FIELD_HIGH: float,
            DATA_FIELD.FIELD_LOW: float,
            DATA_FIELD.FIELD_VOLUME: float,
            DATA_FIELD.FIELD_TURNOVER: float,
        }
        """
        import pandas as pd
        from client.services.db_pool import get_connection

        # 从 MySQL 读取数据
        conn = get_connection()
        query = f"""
            SELECT trade_date, open, high, low, close, volume, amount
            FROM trade_stock_daily
            WHERE stock_code = '{self.code}'
              AND trade_date >= '{self.begin_date}'
              AND trade_date <= '{self.end_date}'
            ORDER BY trade_date
        """
        df = pd.read_sql(query, conn)
        conn.close()

        # 转换为 chan.py 格式
        for _, row in df.iterrows():
            date = row['trade_date']
            if isinstance(date, str):
                from datetime import datetime
                date = datetime.strptime(date, '%Y-%m-%d')

            klu_dict = {
                DATA_FIELD.FIELD_TIME: CTime(
                    date.year, date.month, date.day, 0, 0
                ),
                DATA_FIELD.FIELD_OPEN: float(row['open']),
                DATA_FIELD.FIELD_CLOSE: float(row['close']),
                DATA_FIELD.FIELD_HIGH: float(row['high']),
                DATA_FIELD.FIELD_LOW: float(row['low']),
                DATA_FIELD.FIELD_VOLUME: float(row['volume']),
                DATA_FIELD.FIELD_TURNOVER: float(row['amount']),
            }
            yield CKLine_Unit(klu_dict)
```

### §3.2 注册数据源

在 `chan.py/Common/CEnum.py` 的 `DATA_SRC` 枚举中添加：

```python
class DATA_SRC(Enum):
    FUTU = "futu"
    BAO_STOCK = "bao_stock"
    AKShare = "akshare"
    CCXT = "ccxt"
    CSV = "csv"
    QMT_HTTP = "qmt_http"  # 新增
```

或者使用 chan.py 的自定义数据源机制：

```python
chan = CChan(
    code="600519",
    data_src="custom:DataAPI.QmtHttpAPI.CQmtHttpApi",  # 自定义数据源
    lv_list=[KL_TYPE.K_DAY],
    config=config,
)
```

---

## §4 服务封装

### §4.1 ChanService 类

```python
# client/services/chan_service.py

import sys
import os
from typing import Optional, Dict, List
from datetime import datetime

# 添加 chan.py 到路径
CHANPY_PATH = os.path.join(os.path.dirname(__file__), '..', 'chanpy')
if CHANPY_PATH not in sys.path:
    sys.path.insert(0, CHANPY_PATH)

from Chan import CChan
from ChanConfig import CChanConfig
from Common.CEnum import KL_TYPE, AUTYPE
from Plot.PlotDriver import CPlotDriver


class ChanService:
    """
    缠论服务

    封装 chan.py 的调用，提供简化的接口
    """

    def __init__(self):
        self._cache = {}  # 简单缓存

    def analyze(
        self,
        stock_code: str,
        start_date: str = None,
        end_date: str = None,
        config: dict = None,
    ) -> Dict:
        """
        执行缠论分析

        返回：
        {
            "bi_list": [...],         # 笔列表
            "seg_list": [...],        # 线段列表
            "zhongshu_list": [...],   # 中枢列表
            "bsp_list": [...],        # 买卖点列表
            "signals": [...],         # 信号列表（简化版）
        }
        """
        # 构建配置
        chan_config = CChanConfig(config or {})

        # 创建分析器
        chan = CChan(
            code=stock_code,
            begin_time=start_date,
            end_time=end_date,
            data_src="custom:DataAPI.QmtHttpAPI.CQmtHttpApi",
            lv_list=[KL_TYPE.K_DAY],
            config=chan_config,
            autype=AUTYPE.QFQ,
        )

        # 获取结果
        day_data = chan[KL_TYPE.K_DAY]

        return {
            "bi_list": self._extract_bi_list(day_data.bi_list),
            "seg_list": self._extract_seg_list(day_data.seg_list),
            "zhongshu_list": self._extract_zhongshu_list(day_data.zs_list),
            "bsp_list": self._extract_bsp_list(day_data.bs_point_lst),
            "signals": self._extract_signals(day_data),
        }

    def get_structure_for_plot(
        self,
        stock_code: str,
        start_date: str = None,
        end_date: str = None,
    ) -> Dict:
        """
        获取用于前端绘图的缠论结构

        返回适合 ECharts 叠加的数据格式
        """
        result = self.analyze(stock_code, start_date, end_date)

        return {
            "bi": self._format_bi_for_plot(result["bi_list"]),
            "zhongshu": self._format_zhongshu_for_plot(result["zhongshu_list"]),
            "signals": self._format_signals_for_plot(result["signals"]),
        }

    def _extract_bi_list(self, bi_list) -> List[Dict]:
        """提取笔列表"""
        result = []
        for bi in bi_list:
            result.append({
                "start_index": bi.start.klu.idx,
                "end_index": bi.end.klu.idx,
                "start_date": str(bi.start.klu.time),
                "end_date": str(bi.end.klu.time),
                "start_price": bi.start.klu.close,
                "end_price": bi.end.klu.close,
                "direction": "up" if bi.btype.value > 0 else "down",
            })
        return result

    def _extract_zhongshu_list(self, zs_list) -> List[Dict]:
        """提取中枢列表"""
        result = []
        for zs in zs_list:
            result.append({
                "ZG": zs.zg,
                "ZD": zs.zd,
                "center": (zs.zg + zs.zd) / 2,
                "start_index": zs.start.klu.idx if zs.start else None,
                "end_index": zs.end.klu.idx if zs.end else None,
                "bi_count": len(zs.zs_bi) if hasattr(zs, 'zs_bi') else 0,
            })
        return result

    def _extract_signals(self, day_data) -> List[Dict]:
        """提取买卖点信号"""
        signals = []
        for bsp in day_data.bs_point_lst:
            signals.append({
                "date": str(bsp.klu.time),
                "price": bsp.klu.close,
                "type": bsp.bsp_type.name,  # BS_TYPE.BUY1, SELL3 等
                "is_buy": bsp.is_buy,
            })
        return signals

    def _format_bi_for_plot(self, bi_list) -> List[List]:
        """格式化笔数据用于绘图 [[x1,y1], [x2,y2], ...]"""
        result = []
        for bi in bi_list:
            result.append([
                [bi["start_index"], bi["start_price"]],
                [bi["end_index"], bi["end_price"]],
            ])
        return result

    def _format_zhongshu_for_plot(self, zs_list) -> List[Dict]:
        """格式化中枢数据用于绘图"""
        result = []
        for zs in zs_list:
            result.append({
                "x": [zs["start_index"], zs["end_index"]],
                "y": [zs["ZD"], zs["ZG"]],
            })
        return result
```

---

## §5 策略实现

### §5.1 缠论策略基类

```python
# client/domain/strategies/chan_strategy.py

import sys
import os
from typing import Optional

# 添加 chan.py 到路径
CHANPY_PATH = os.path.join(os.path.dirname(__file__), '..', '..', 'chanpy')
if CHANPY_PATH not in sys.path:
    sys.path.insert(0, CHANPY_PATH)

import backtrader as bt
from client.domain.strategies.base import ABaseStrategy
from client.services.chan_service import ChanService


class ChanBaseStrategy(ABaseStrategy):
    """
    缠论策略基类

    继承 ABaseStrategy，复用 ADX 门控
    """

    # 缠论参数
    params = (
        # 缠论计算参数
        ('zs_combine', True),      # 中枢合并
        ('bi_algo', 'normal'),     # 笔算法: normal/fx
        ('bi_strict', True),       # 严格笔
        ('divergence_rate', 0.9),  # 背驰比例
        ('min_zs_cnt', 1),         # 最少中枢数
    )

    def __init__(self):
        super().__init__()

        self.chan_service = ChanService()
        self.chan_data = None
        self._current_signal = None

    def prenext(self):
        """在数据不足时也尝试计算缠论"""
        pass

    def next(self):
        """每根K线执行"""
        # 计算缠论（简化：只在有新数据时计算）
        if len(self.data) % 10 == 0:  # 每10根K线计算一次，避免性能问题
            self._calculate_chan()

        # 调用子类的信号判断逻辑
        self._next_logic()

    def _calculate_chan(self):
        """计算缠论结构"""
        # 获取当前数据范围
        # 注意：这里需要简化，因为 chan.py 需要完整数据
        # 实际实现时需要优化性能
        pass

    def _next_logic(self):
        """子类实现具体的交易逻辑"""
        raise NotImplementedError


class ChanThirdBuyStrategy(ChanBaseStrategy):
    """
    缠论第三类买点策略

    入场: 三买信号（突破中枢后回踩不进入中枢）
    止损: 跌回中枢（收盘价 < ZG）
    止盈: 固定比例 或 三卖信号
    """

    params = (
        ('take_profit_pct', 0.15),  # 止盈比例
        ('stop_loss_mode', 'zhongshu'),  # 止损模式: zhongshu/fixed
        ('fixed_stop_pct', 0.07),  # 固定止损比例
    )

    def __init__(self):
        super().__init__()
        self.entry_price = None
        self.stop_price = None

    def _next_logic(self):
        """三买策略逻辑"""
        if not self.position:
            # 入场条件: 三买信号
            if self._has_signal('third_buy'):
                self.buy()
                self.entry_price = self.data.close[0]
                # 止损设为中枢 ZG
                self.stop_price = self._get_latest_zg()
        else:
            # 止损: 跌回中枢
            if self.stop_price and self.data.close[0] < self.stop_price:
                self.close()
                return

            # 止盈: 达到目标涨幅
            if self.entry_price:
                profit_pct = (self.data.close[0] / self.entry_price) - 1
                if profit_pct >= self.p.take_profit_pct:
                    self.close()
                    return

            # 三卖信号离场
            if self._has_signal('third_sell'):
                self.close()

    def _has_signal(self, signal_type: str) -> bool:
        """检查是否有指定类型的信号"""
        # 从 chan_data 中检查
        if not self.chan_data:
            return False
        for sig in self.chan_data.get("signals", []):
            if sig["type"] == signal_type:
                # 检查信号日期是否是当前K线
                if sig["date"] == str(self.data.datetime.date(0)):
                    return True
        return False

    def _get_latest_zg(self) -> Optional[float]:
        """获取最新中枢的 ZG"""
        if not self.chan_data:
            return None
        zs_list = self.chan_data.get("zhongshu_list", [])
        if zs_list:
            return zs_list[-1].get("ZG")
        return None
```

### §5.2 策略注册

在 `strategy_loader.py` 中注册缠论策略：

```python
# 策略注册表新增
STRATEGY_REGISTRY = {
    # ... 现有策略
    "chan-third-buy": {
        "name": "缠论三买",
        "class": "chan_strategy.ChanThirdBuyStrategy",
        "description": "缠论第三类买点：突破中枢后回踩不进入中枢",
        "params": {
            "take_profit_pct": {"default": 0.15, "min": 0.05, "max": 0.30},
            "divergence_rate": {"default": 0.9, "min": 0.7, "max": 1.0},
        }
    },
}
```

---

## §6 API 端点

### §6.1 缠论分析端点

```python
# client/app/chan_api.py

from flask import Blueprint, request, jsonify
from client.services.chan_service import ChanService

chan_bp = Blueprint('chan', __name__)
chan_service = ChanService()


@chan_bp.route('/api/local/chan/analyze', methods=['GET'])
def analyze():
    """
    缠论分析

    参数:
        code: 股票代码
        start: 开始日期 (可选)
        end: 结束日期 (可选)

    返回:
        {
            "bi_list": [...],
            "seg_list": [...],
            "zhongshu_list": [...],
            "signals": [...],
        }
    """
    code = request.args.get('code')
    start = request.args.get('start')
    end = request.args.get('end')

    if not code:
        return jsonify({"error": "code is required"}), 400

    result = chan_service.analyze(code, start, end)
    return jsonify(result)


@chan_bp.route('/api/local/chan/structure', methods=['GET'])
def structure():
    """
    获取用于前端绘图的缠论结构

    参数:
        code: 股票代码
        start: 开始日期 (可选)
        end: 结束日期 (可选)

    返回:
        {
            "bi": [...],      # 笔数据
            "zhongshu": [...], # 中枢数据
            "signals": [...], # 信号数据
        }
    """
    code = request.args.get('code')
    start = request.args.get('start')
    end = request.args.get('end')

    result = chan_service.get_structure_for_plot(code, start, end)
    return jsonify(result)
```

---

## §7 前端可视化

### §7.1 K线图叠加层

在 `BacktestChart.vue` 或 `KlineChart.vue` 中增加缠论结构叠加：

```typescript
// 新增缠论数据接口
const fetchChanStructure = async (code: string, start: string, end: string) => {
  const res = await fetch(`/api/local/chan/structure?code=${code}&start=${start}&end=${end}`)
  return res.json()
}

// ECharts 配置：叠加缠论结构
const chanSeries = [
  // 笔连线
  ...structure.bi.map((bi: number[][]) => ({
    type: 'line',
    data: bi,
    lineStyle: { color: bi[0][1] < bi[1][1] ? '#e74c3c' : '#27ae60' },
    symbol: 'none',
  })),
  // 中枢方框
  ...structure.zhongshu.map((zs: any) => ({
    type: 'rect',
    shape: {
      x: zs.x[0],
      y: zs.y[0],
      width: zs.x[1] - zs.x[0],
      height: zs.y[1] - zs.y[0],
    },
    style: { fill: 'rgba(52, 152, 219, 0.2)' },
  })),
  // 买卖点标记
  ...structure.signals.map((sig: any) => ({
    type: 'scatter',
    data: [[sig.date, sig.price]],
    symbol: sig.is_buy ? 'triangle' : 'pin',
    symbolSize: 15,
    itemStyle: { color: sig.is_buy ? '#e74c3c' : '#27ae60' },
  })),
]
```

### §7.2 缠论信号卡片

在行情页或个股详情页增加缠论信号卡片：

```
┌─────────────────────────────────────┐
│ 缠论分析                    [详情] │
├─────────────────────────────────────┤
│ 笔: 12 笔 (上升6 下降6)           │
│ 线段: 3 段                          │
│ 中枢: 2 个                          │
│ 当前结构: 上涨趋势                  │
├─────────────────────────────────────┤
│ 最新信号:                           │
│   2026-08-20 三买 价格=45.20       │
│   2026-08-15 一买 价格=42.10       │
└─────────────────────────────────────┘
```

---

## §8 依赖管理

### §8.1 requirements.txt 新增

```
# chan.py 依赖（无额外依赖，使用项目已有的 numpy/pandas）
```

### §8.2 项目结构调整

```
client/
└── chanpy/              # chan.py 库作为子模块
    ├── .git/           # 独立 git 仓库
    ├── Chan.py
    ├── ChanConfig.py
    ├── DataAPI/
    │   ├── CommonStockAPI.py
    │   └── QmtHttpAPI.py   # 新增
    └── ...
```

或者使用 git submodule：

```bash
cd client
git submodule add <chan.py-repo-url> chanpy
```

---

## §9 测试用例

### §9.1 单元测试

| 测试文件 | 测试用例数 | 覆盖范围 |
|----------|-----------|---------|
| `test_qmt_http_api.py` | 5+ | 数据适配器（数据格式转换） |
| `test_chan_service.py` | 10+ | 服务封装（分析/结构提取） |
| `test_chan_strategy.py` | 10+ | 策略（入场/止损/止盈） |
| `test_chan_api.py` | 5+ | API 端点 |

### §9.2 验收标准

- [ ] `CQmtHttpApi` 能正确从 MySQL 读取数据并转换为 chan.py 格式
- [ ] `ChanService.analyze()` 能返回正确的笔/线段/中枢/信号
- [ ] `ChanThirdBuyStrategy` 能正常回测
- [ ] 缠论策略与 ABaseStrategy 的 ADX 门控兼容
- [ ] 前端能正确显示缠论结构叠加
- [ ] 全量 pytest 通过（新增 + 回归）

---

## §10 实现计划

### Phase 1: 数据适配器（0.5天）

- [ ] 将 chan.py 复制到 `client/chanpy/`
- [ ] 实现 `CQmtHttpApi` 数据适配器
- [ ] 编写 `test_qmt_http_api.py`
- [ ] 验证数据格式转换正确

### Phase 2: 服务封装（0.5天）

- [ ] 实现 `ChanService` 服务类
- [ ] 编写 `test_chan_service.py`
- [ ] 验证分析结果正确

### Phase 3: 策略实现（1天）

- [ ] 实现 `ChanBaseStrategy` 和 `ChanThirdBuyStrategy`
- [ ] 在 `strategy_loader.py` 中注册
- [ ] 编写策略回测测试
- [ ] 验证与 AShareBroker 撮合兼容

### Phase 4: API 与前端（0.5-1天）

- [ ] 实现 `/api/local/chan/analyze` 和 `/api/local/chan/structure` 端点
- [ ] 前端 K线图叠加层
- [ ] 缠论信号卡片

---

## §11 变更记录

| 日期 | 版本 | 说明 |
|------|------|------|
| 2026-08-25 | v1.0 | 初始版本 |
| 2026-08-25 | v1.1 | 改为使用 chan.py 库，不再自己实现 |
