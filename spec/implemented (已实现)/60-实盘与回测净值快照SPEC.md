# 真实账户与回测净值快照 SPEC

- **状态**：implemented
- **领域**：strategy / data
- **更新于**：2026-11-26

## 1. 契约

记录 QMT 账户资产和 Backtrader 回测净值，提供日期对齐的只读比较。程序不发送真实交易指令，也不据净值差异推断策略是否有效。

- 净值存于 trade_pnl_snapshot，按日期、来源、策略、证券组成唯一键。真实账户键的策略和证券为空；回测按证券和策略分别保存。
- 同一键在一次写入语句内更新，重复调用不增加行数，失败不删除已有净值。
- 账户取到可用总资产后才保存。回测快照对应实际回测末日净值；请求日期与行情不符时明确返回错误。
- 从各自序列最早有效记录取净值归一基准。只对同日存在的账户和回测点做区间比较，少于两个共同日时呈现真实序列并说明不能比较。
- 定时账户快照随当日盘后任务执行；回测页面可主动为所选标的和策略保存及回读比较。回测收益与账户收益的范围在界面明确标注。

| 请求 | 用途 |
|---|---|
| GET /api/local/performance/snapshots | 某来源净值序列 |
| GET /api/local/performance/compare | 共同日期与区间收益差值 |
| POST /api/local/performance/snapshot | 保存账户以及可选策略回测快照 |

手动快照使用 `POST /api/local/performance/snapshot` 的 `run_id` 锁定已完成回测，沿用该次运行的实际现金、市值、末日和收益。无此运行返回 404，旧运行未存末日净值返回 409，写入失败返回 503。同一运行重试按原日期覆写同一条快照。覆盖或补录序列首日时，同一事务更新后续日期的归一净值。定时任务和原参数入口继续可用。

## 2. 验收

- [x] 收益以序列首日归一，比较只取共同日期。
- [x] 重复保存保持唯一键，回测日期错误或回测失败时不写。
- [x] 实际回测引擎、API 注册、错误状态及回测页面单测通过。
- [x] 使用三日实际 QMT 账户归档与 600519.SH 真实日线，在 QTrader_test 的连接级临时表中运行回测与查询接口。三个共同日期为 2026-10-09、2026-10-19、2026-11-12；该次只验证日期对齐、实际读写和比较契约。

## 3. 实现锚点

- client/services/pnl_snapshot.py、client/app/performance_api.py、Mysql/QTrader.sql
- client/ui/src/pages/strategy/BacktestPanel.vue、client/ui/src/components/chart/PerformanceComparePanel.vue
- tests/test_pnl_snapshot.py、BacktestPanel.test.ts、PerformanceComparePanel.test.ts

## 4. 变更记录

2026-11-26 核对应有的回测入口，修正日期归属及同日覆盖方式。隔离实测使用既有真实记录，验证产物不写生产净值表。
