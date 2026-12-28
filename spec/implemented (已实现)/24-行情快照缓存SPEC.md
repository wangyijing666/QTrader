# 行情快照缓存 SPEC

- **状态**：implemented
- **领域（feature-domain）**：market-data
- **更新于**：2026-12-21
- **负责人**：Claude

## 1. 背景 / 目标

### 问题
- 行情页面加载时需要扫描全市场数据（涨跌停统计、市场情绪、板块排名等）
- 每次扫描耗时 ~20秒，严重影响用户体验
- 收盘后数据固定不变，但每次访问仍需重新扫描
- Flask 重启后，之前扫描的结果丢失

### 目标
- 实现行情统计数据的持久化缓存（MySQL），避免重复扫描计算
- 优化查询性能：从 ~20秒/次 降低到 ~0.05秒/次（缓存命中时）
- 减少全市场扫描压力，提升系统整体性能

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 数据库表结构

```sql
CREATE TABLE IF NOT EXISTS market_snapshot_cache (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    cache_key VARCHAR(50) NOT NULL COMMENT '缓存键',
    trade_date DATE NOT NULL COMMENT '交易日期',
    data_json JSON NOT NULL COMMENT '完整数据',
    data_source VARCHAR(20) DEFAULT 'qmt_http' COMMENT '数据源标识',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    expires_at DATETIME COMMENT '过期时间',
    UNIQUE KEY idx_snapshot_key_date (cache_key, trade_date),
    INDEX idx_snapshot_expires (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='行情快照缓存';
```

### 2.2 缓存键设计

| 缓存键 | 数据说明 | 交易时段 TTL | 收盘后 TTL |
|--------|---------|-------------|-----------|
| `limit_up_down` | 涨跌停统计 | 30 秒 | 当天有效 |
| `market_sentiment` | 市场情绪 | 30 秒 | 当天有效 |
| `market_env` | 市场环境 | 5 分钟 | 当天有效 |
| `sector_rankings_{N}` | 板块排名（前 N 名） | 60 秒 | 当天有效 |
| `market_overview` | 市场概览 | 30 秒 | 当天有效 |
| `calendar_events` | 财经日历 | 当天 | 当天有效 |

#### 市场概览的版本与时间边界

- `GET /overview` 只复用 [05-01](<05-01-行情深度挖掘实现计划SPEC.md>) 定义的 `traded_v1` 名录样本。实时源可用且遇旧版本时重新读取。手动 `refresh=1` 跳过缓存，离线时只读取已保存的历史快照。
- `checked_at` 表示核验时刻，采用带时区的北京时间。核验时刻不得晚于当前时间或跨自然日。行情日 `dated.as_of` 必须符合可信日历。开盘撮合前与休市日允许使用最近开市日，交易日 09:25、09:30、11:30、13:00 和 15:00 到达时不沿用前一时段的缓存。开盘撮合后至连续竞价前及连续竞价中最多复用 30 秒。午休和盘后在本时段内复用，避免重复读取全市场。
- 历史快照的 `as_of` 仅为保存日。旧样本在响应副本上标注 `legacy` 及口径提示，不改库中原值。若概览已核实行情日，配套涨跌停必须具有相同的 `trade_date`。错日和无法核实分别返回 `limit_status=date_mismatch`、`date_unverified`，保留概览并置 `limit_up_down=null`。回归见 `tests/test_market_stale_fallback.py`、`tests/test_market_aggregate.py`。
- 概览根部及实际展示的 `dated` 同日子集均须核对指数价格、变动额和涨跌幅的数值有效性，以及股票和 ETF 分组结构。已知行情日晚于保存日或子集损坏时返回 `market_snapshot_invalid`。同日仅指数有效时保留指数点位，涨跌分布留空。

### 2.3 查询顺序

```
内存缓存（热数据，30-300秒 TTL）
    ↓ 未命中
数据库缓存（交易时段按数据类型 TTL/收盘后当天有效）
    ↓ 未命中
扫描计算（最慢，~20秒）
    ↓ 计算后
写入内存缓存 + 数据库缓存
```

### 2.4 公共 API

**market_cache.py 提供的函数**：

```python
def get_cached_snapshot(cache_key: str) -> Optional[Any]:
    """获取缓存的行情快照数据
    返回：dict/list，未命中返回 None
    """

def set_cached_snapshot(cache_key: str, data: Any) -> bool:
    """缓存行情快照数据
    Args:
        cache_key: 缓存键（如 limit_up_down, market_sentiment）
        data: 要缓存的数据（会被 JSON 序列化）
    Returns: True=成功，False=失败
    """

def cleanup_expired_snapshots() -> int:
    """清理过期的行情快照缓存
    Returns: 清理的记录数
    """

def get_snapshot_cache_stats() -> dict:
    """获取行情快照缓存统计信息
    Returns: {total, valid, expired, today, by_key, memory_cache_size}
    """

def get_market_status() -> dict:
    """获取市场状态（供前端判断是否需要刷新）
    Returns: {is_trading, is_closed, next_update_at, cache_expired, current_time}
    """
```

### 2.5 集成点

**market_api.py 的数据接口**：
- `GET /limit-up-down` → 涨跌停统计缓存
- `GET /sentiment` → 市场情绪缓存
- `GET /sectors/rankings` → 板块排名缓存

**server.py 启动时**：
- 调用 `cleanup_expired_snapshots()` 清理过期数据

### 2.6 不变量 / 边界

- 每天每种缓存键只有 1 条记录（trade_date = 今天）
- 数据以 JSON 格式完整存储（不拆分字段）
- 缓存过期后删除，不跨天保留
- `refresh=1` 参数强制清除缓存并重新计算
- 数据库操作失败不阻塞主流程（降级到无缓存模式）

### 2.7 已知可疑行为

- 市场环境数据（market_env）使用独立的内存缓存机制，未集成到 market_cache（可后续优化）
- 缓存写入为同步操作，在首次扫描时可能略微增加延迟（~50ms）

## 3. 验收标准（CI 和人都能据此判定"做完了"）

- [x] 数据库表 `market_snapshot_cache` 已创建
- [x] market_cache.py 提供 5 个核心函数（含 get_market_status）
- [x] market_api.py 的 3 个数据接口 + 1 个状态接口已集成缓存
- [x] 前端 MarketPage.vue 实现3分钟定时刷新（交易时段）
- [x] server.py 启动时自动清理过期缓存
- [x] 测试用例覆盖：缓存写入/读取/过期清理/内存缓存/统计
- [x] 10 个测试用例全部通过
- [x] 文档已更新（spec、CLAUDE.md、tests/README.md）

## 4. 实现锚点

- 实现：
  - `client/services/market_cache.py` — 缓存服务核心
  - `client/app/market_api.py::get_limit_up_down` — 涨跌停统计缓存集成
  - `client/app/market_api.py::market_sentiment` — 市场情绪缓存集成
  - `client/app/market_api.py::sector_rankings` — 板块排名缓存集成
  - `client/app/server.py::_prewarm_scan_cache` — 启动时清理
  - `Mysql/QTrader.sql` — 表结构定义
- 测试：
  - `tests/test_market_cache.py` — 10 个测试用例
- 文档：
  - `spec/implemented (已实现)/24-行情快照缓存SPEC.md` — 本文件
  - `CLAUDE.md` — 项目进度表更新

## 5. 兼容性影响

- **公共 import / API 路径**：
  - 新增 `from client.services.market_cache import ...`
  - API 路由无变化（内部缓存，对前端透明）
- **弃用**：
  - 无弃用（scan_cache 内存缓存保留，market_cache 为新增持久化层）
- **依赖**：
  - 依赖 `client.services.db_pool`（已存在）
  - 依赖 MySQL `market_snapshot_cache` 表（需执行建表 SQL）

## 6. 性能收益

### 6.1 查询性能对比

| 场景 | 优化前 | 优化后 | 提升 |
|-----|-------|-------|-----|
| 行情页首次加载 | ~25秒（全扫描） | ~25秒 + 写缓存 | 0% |
| 行情页重复加载（交易时段） | ~25秒（重新扫描） | ~0.1秒（读缓存） | **99.6%** |
| 行情页收盘后访问 | ~25秒（重新扫描） | ~0.05秒（读缓存） | **99.8%** |
| Flask 重启后 | ~25秒（重新扫描） | ~0.05秒（读缓存） | **99.8%** |

### 6.2 全市场扫描压力减少

假设每天访问行情页面 20 次：

| 指标 | 优化前 | 优化后 |
|-----|-------|-------|
| 全市场扫描次数 | 20 次/天 | 1-2 次/天（仅首次） |
| 扫描耗时 | 500 秒/天 | 20-40 秒/天 |
| 数据库查询次数 | 0 | ~200 次/天（轻量） |

### 6.3 用户体验提升

| 指标 | 优化前 | 优化后 |
|-----|-------|-------|
| 首次打开行情页 | 等待 25 秒 | 等待 25 秒（首次） |
| 再次打开行情页 | 等待 25 秒 | **立即显示**（< 0.1秒） |
| 收盘后查看行情 | 等待 25 秒 | **立即显示**（< 0.05秒） |
| 刷新页面 | 等待 25 秒 | **立即显示**（缓存有效期内） |

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-08-21 | 初稿：实现行情快照三层缓存（内存→数据库→扫描计算） | - |
| 2026-08-26 | 涨跌停 sparkline 优化：跳过当天逐只 `_ensure_data_cached`（改用批量 `market_data_ex`）；前端预取所有涨跌停股票 sparkline + 30 秒定时刷新 | - |
