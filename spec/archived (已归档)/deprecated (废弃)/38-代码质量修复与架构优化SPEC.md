# 代码质量修复与架构优化 SPEC

- **状态**：archived（2026-10-21 并入 `spec/implemented (已实现)/45-全量审查修复SPEC.md`，本文件仅保留历史清单与已完成的明细；仍未完成的 4 条已在 45 中跟踪）
- **领域（feature-domain）**：system / architecture
- **更新于**：2026-08-26
- **负责人**：待分配

## 1. 背景 / 目标

> **归档说明（2026-10-21）**：本 spec 与 `45-全量审查修复SPEC.md` 都是「全量审查 → 修复清单」型契约，两份并行清单已产生状态漂移。审查复核后：已完成项不再逐条勾选，仍未完成项（静默吞异常分类、`constants.py` 集中化、`qmt_quote_api.py` 1818 行拆分、覆盖率复核）已并入 45 的「未完成 / 需人工处理」章节，本文件移入 `archived (已归档)/deprecated (废弃)/`。

### 背景
2026-08-26全量审查发现项目存在以下系统性问题：
- **P0严重问题**：qmt_http_source.py超大文件（2282行，**已完成拆分，现 125 行**，拆入 `qmt_http_client` / `qmt_quote_api` / `qmt_data_api` / `qmt_trade_api` / `qmt_fallback` / `qmt_utils`）、裸异常处理（10+处）、长函数chat_stream()（320行）
- **P1重要问题**：类型提示不完整（40%缺失）、重复代码_get_source()（4处）、26个模块无测试覆盖、Spec状态错位
- **P2代码异味**：魔法数字、过深嵌套、未使用的import、TODO/FIXME堆积、pytest分类标记缺失

### 目标
通过系统性修复提升项目代码质量：
1. **代码健壮性**：从6/10提升到8/10
2. **可维护性**：从5/10提升到8/10
3. **测试覆盖率**：从60%提升到85%
4. **文档准确性**：从75%提升到95%

### 修复前后对比

| 指标 | 修复前 | 修复后 | 改进幅度 | 优先级 |
|------|--------|--------|---------|--------|
| **代码健壮性** | 6/10 | 8/10 | +33% | P0 |
| **可维护性** | 5/10 | 8/10 | +60% | P0 |
| **测试覆盖率** | 60% (1062方法) | 85% (1200+方法) | +42% | P1 |
| **文档准确性** | 75% | 95% | +27% | P1 |
| 裸异常处理 | 10+处 | 0处 | -100% | P0 |
| chat_stream()行数 | 320行 | <100行 | -70% | P0 |
| qmt_http_source.py行数 | 2282行 | **已完成拆分：现 125 行**（拆入 `qmt_http_client/quote_api/data_api/trade_api/fallback/utils`） | 拆分 | ✅ 已完成 |
| 类型提示覆盖率 | 40% | 80% | +100% | P1 |
| 重复代码_get_source() | 4处定义 | 1处定义 | -75% | P1 |
| pytest分类标记 | 0个 | unit/integration/e2e | 新增 | P1 |
| 无测试模块数 | 26个 | 0个 | -100% | P1 |
| 魔法数字 | 10+处 | 0处 | -100% | P2 |
| 嵌套深度 | 3-4层 | ≤3层 | 优化 | P2 |

### 修复策略与思路

#### 为什么分三阶段修复？

**阶段化修复的核心原因**：
1. **风险控制**：大规模重构容易引入回归bug，分阶段可以及时发现问题并回滚
2. **优先级导向**：P0问题影响生产和调试，必须立即修复；P1问题影响长期维护，需要尽快处理；P2问题影响代码整洁度，可以逐步优化
3. **资源平衡**：15-20人天的工作量需要合理分配，避免一次性投入过大导致疲劳和质量下降
4. **验证闭环**：每阶段完成后运行完整测试套件，确保修复效果和回归安全

#### 修复思路详解

**阶段一（P0修复）：止血与稳定**
- **重点**：修复最影响生产和调试的问题
- **方法**：
  - 裸异常处理→指定异常类型+logger.exception()记录
  - chat_stream()→职责分离，提取5个子函数（会话管理、工具循环、流式处理、错误处理、验证）
  - Spec迁移→直接移动文件+更新索引
- **验证**：所有现有测试通过，grep检查无裸异常

**阶段二（P1修复）：质量提升与覆盖**
- **重点**：完善类型系统、消除重复、补充测试
- **方法**：
  - 类型提示→按优先级梯度完善（tools/→app/→services/）
  - 重复代码→提取公共函数到deps.py，其他地方import引用
  - 测试补充→TDD方式为26个模块编写单元测试
  - pytest标记→按测试类型分类（unit/fast、integration/slow、e2e）
- **验证**：mypy检查通过，覆盖率≥85%，所有标记可选择性运行

**阶段三（P2修复）：架构优化与规范**
- **重点**：解决结构性问题，消除代码异味
- **方法**：
  - qmt_http_source.py拆分→按职责分离（HTTP客户端、行情API、交易API、数据API）
  - 魔法数字→提取到constants.py，使用有意义的常量名
  - 嵌套优化→early return、提取子函数、Guard语句
  - TODO处理→已完成的删除、未完成的转为Issue跟踪
- **验证**：每个文件<500行，嵌套≤3层，常量统一管理

#### 修复优先级矩阵

| 优先级 | 问题 | 影响 | 工作量 | ROI | 修复方法 |
|--------|------|------|--------|-----|---------|
| 1 | 裸异常处理 | 高（影响调试） | 1天 | ⭐⭐⭐⭐⭐ | 指定异常+logger |
| 2 | 重复代码_get_source() | 中（影响维护） | 0.5天 | ⭐⭐⭐⭐⭐ | 提取公共函数 |
| 3 | chat_stream()拆分 | 高（影响可读性） | 1-2天 | ⭐⭐⭐⭐ | 职责分离 |
| 4 | Spec状态迁移 | 中（影响准确性） | 0.5天 | ⭐⭐⭐⭐ | 文件移动+索引更新 |
| 5 | 类型提示完善 | 中（影响IDE支持） | 3-5天 | ⭐⭐⭐ | 梯度完善 |
| 6 | 测试补充 | 高（影响质量保障） | 5-7天 | ⭐⭐⭐ | TDD方式 |
| 7 | 文件拆分 | 中（影响架构） | 2-3天 | ⭐⭐⭐ | 按职责分离 |
| 8 | pytest标记 | 低（影响效率） | 1天 | ⭐⭐⭐ | 分类注解 |
| 9 | 常量提取 | 低（影响配置） | 1天 | ⭐⭐ | 提取+引用 |
| 10 | TODO/FIXME | 低（影响整洁） | 1天 | ⭐⭐ | 处理/转Issue |

**关键决策**：
- **优先修复P0**：因为这些问题直接影响生产和调试效率
- **渐进式类型提示**：先完善public API（tools/、app/），内部实现可以后续完善
- **测试补充采用TDD**：先写测试再修复代码，确保修复后的代码有测试保护
- **文件拆分保持向后兼容**：保留旧的import路径，内部wrapper调用新模块

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 修复范围（三阶段）

**阶段一（P0修复）：1周内**
- 修复所有裸异常处理（10+处）
- 拆分chat_stream()为5个以下子函数
- 迁移2个错位Spec到implemented
- 更新README锚点表

**阶段二（P1修复）：2-4周**
- 完善类型提示（覆盖率≥80%）
- 消除重复代码（_get_source()统一）
- 补充26个模块的单元测试
- 为退役代码添加DeprecationWarning
- 添加pytest分类标记

**阶段三（P2修复）：1-2个月**
- 拆分qmt_http_source.py为3-4个文件
- 提取魔法数字到constants.py
- 降低嵌套深度（≤3层）
- 处理所有TODO/FIXME
- 补充tests/README.md

### 2.2 不变量 / 边界

**重构不变量**：
- 所有现有测试必须保持通过（不引入回归）
- 公共API端点（/api/*）的行为不变
- 前端组件的调用方式不变

**边界约束**：
- 不改变业务逻辑，只优化代码结构
- 不添加新功能，只修复技术债务
- 不影响生产环境稳定性

### 2.3 已知可疑行为

| 位置 | 行为 | 分类 | 处理方式 |
|------|------|------|---------|
| strategy_scanner.py | 仍可导入，但功能已退役 | 退役代码残留 | 添加DeprecationWarning |
| order_proposal.py | 已实现但Spec标记待实现 | Spec超前 | 更新Spec状态 |
| 37-SPEC | 前置依赖35-SPEC（未实现） | 依赖错误 | 修正依赖标记 |

## 3. 验收标准（CI 和人都能据此判定"做完了"）

### 阶段一验收标准（1周后）

- [ ] **异常处理**：项目中无裸`except Exception:`或`except:`语句（grep检查0处）
- [ ] **chat_stream()拆分**：主函数<100行，拆分出_handle_tool_calls()、_process_streaming_response()、_validate_input()等子函数
- [ ] **Spec迁移**：01-01和06-02已从planned/迁移到implemented/
- [ ] **README更新**：锚点表已删除不存在的trade_service.py和log_service.py引用
- [ ] **测试通过**：所有现有测试通过，无回归

### 阶段二验收标准（1个月后）

- [ ] **类型提示**：tools/*.py、app/*.py、services/*.py的类型提示覆盖率≥80%
- [ ] **重复代码**：_get_source()仅在client/tools/deps.py定义1处，其他地方通过import引用
- [ ] **测试覆盖**：26个模块补充单元测试，总测试方法数从1062增加到1200+
- [ ] **退役标记**：strategy_scanner.py添加DeprecationWarning
- [ ] **pytest标记**：添加unit/integration/e2e分类标记，可选择性运行
- [ ] **测试文档**：tests/README.md更新到最新状态

### 阶段三验收标准（2个月后）

- [ ] **文件拆分**：qmt_http_source.py拆分为3-4个文件，每个<500行
- [ ] **常量提取**：魔法数字提取到client/app/constants.py
- [ ] **嵌套优化**：所有函数嵌套深度≤3层
- [ ] **TODO处理**：所有TODO/FIXME已处理或转为Issue
- [ ] **代码质量评分**：可维护性评分≥8/10

### 通用验收标准

- [ ] **类型检查**：mypy检查通过（无error）
- [ ] **测试全绿**：pytest tests/全部通过
- [ ] **文档同步**：CLAUDE.md已更新反映最新结构
- [ ] **无功能变更**：重构不改变任何对外行为

## 4. 风险与前置依赖

### 前置依赖
- **无外部依赖**：修复工作完全基于现有代码库
- **需要测试套件保护**：现有的1062个测试方法作为回归保障
- **需要文档参考**：spec/README.md作为准确的文档索引

### 风险等级：中

### 主要风险

| 风险 | 概率 | 影响 | 缓解措施 |
|------|------|------|---------|
| 重构引入回归bug | 中 | 高 | 分阶段重构，每阶段后运行完整测试套件 |
| qmt_http_source.py拆分导致循环导入 | 中 | 中 | 按职责单向依赖拆分，避免循环引用 |
| 类型提示修改导致IDE误报 | 低 | 低 | 渐进式添加，优先public API |
| 测试补充覆盖不足 | 中 | 中 | 优先测试核心业务逻辑，mock外部依赖 |

### 缓解措施详细说明

**回归风险缓解**：
1. 使用Git分支隔离每个修复阶段
2. 每个小改动独立提交，便于回滚
3. 运行完整测试套件验证
4. 保留关键业务流程的集成测试

**循环导入风险缓解**：
1. qmt_http_source.py拆分采用单向依赖：
   - qmt_http_client.py（基础HTTP）← qmt_quote_api.py（行情）← qmt_trade_api.py（交易）
   - 其他模块只依赖最底层的client
2. 使用TYPE_CHECKING进行延迟导入
3. 依赖注入替代直接导入

**类型提示风险缓解**：
1. 渐进式添加，一次一个模块
2. 使用`# type: ignore`标记暂时无法修复的类型问题
3. 优先修复public API（tools/、app/），内部实现可以后续完善

### 预计工作量

**总计：15-20人天**

| 阶段 | 工作量 | 主要工作 |
|------|--------|---------|
| 阶段一（P0） | 3-4天 | 异常处理修复、chat_stream拆分、Spec迁移、README更新 |
| 阶段二（P1） | 7-9天 | 类型提示完善、重复代码消除、测试补充、pytest标记 |
| 阶段三（P2） | 5-7天 | 文件拆分、常量提取、嵌套优化、TODO处理 |

## 5. 实现锚点（implemented 时填）

### 阶段一修复锚点

**异常处理修复**：
- 实现：`client/app/chat_api.py`（10+处）
- 实现：`client/app/market_api.py`（3-5处）
- 实现：`client/app/plan_flow_api.py`（2-3处）
- 实现：`client/app/sim_api.py`（2-3处）
- 测试：验证异常日志记录功能

**chat_stream()拆分**：
- 实现：`client/app/chat_api.py::chat_stream()` → `_handle_tool_calls()` + `_process_streaming_response()` + `_validate_input()` + `_manage_session()`
- 测试：`tests/test_chat_stream.py`（拆分后的子函数测试）

**Spec迁移**：
- 实现：`spec/planned (待实现)/01-01-系统架构V2-SPEC.md` → `spec/implemented (已实现)/`
- 实现：`spec/planned (待实现)/06-02-数据持久化SPEC.md` → `spec/implemented (已实现)/`
- 文档：`spec/README.md` 更新索引

### 阶段二修复锚点

**类型提示完善**：
- 实现：`client/tools/*.py`（38个Action函数）
- 实现：`client/app/*.py`（10+个API路由函数）
- 实现：`client/services/*.py`（50+个服务函数）
- 文档：类型提示添加规范说明

**重复代码消除**：
- 实现：`client/tools/deps.py`（新建统一_get_source()）
- 实现：`client/tools/market_tools.py`、`client/tools/trade_tools.py`、`client/app/market_api.py`、`client/app/account_api.py`（改为import引用）
- 测试：验证所有调用路径正常

**测试补充**：
- 实现：26个模块的测试文件（client/chanpy/、client/services/、client/app/等）
- 测试：`tests/test_xxx.py`（每个模块10-20个测试用例）

### 阶段三修复锚点

**qmt_http_source.py拆分**：
- 实现：`client/services/qmt_http_client.py`（HTTP连接管理，~300行）
- 实现：`client/services/qmt_quote_api.py`（行情查询，~500行）
- 实现：`client/services/qmt_trade_api.py`（交易执行，~500行）
- 实现：`client/services/qmt_data_api.py`（数据采集，~500行）
- 测试：`tests/test_qmt_*.py`（拆分后的模块测试）

**常量提取**：
- 实现：`client/app/constants.py`（新建常量文件）
- 实现：所有魔法数字引用改为使用constants模块
- 测试：验证常量值正确

## 6. 兼容性影响

### 公共 import / API 路径

**qmt_http_source.py拆分**：
- 旧路径：`from client.services.qmt_http_source import QmtHttpSource`
- 新路径：保持不变（在qmt_http_source.py中re-export）
- 兼容方案：qmt_http_source.py保留为wrapper，内部import新模块

**_get_source()统一**：
- 旧路径：各文件内部定义
- 新路径：`from client.tools.deps import get_source`
- 兼容方案：直接替换，无外部依赖

### 弃用

| 旧代码 | 新代码 | 弃用时间 | 迁移路径 |
|--------|--------|---------|---------|
| 裸`except Exception:` | `except Exception as e: logger.exception(e)` | 立即 | 全局替换 |
| chat_stream() 320行 | 拆分为5个子函数 | 立即 | 内部重构，API不变 |
| _get_source()重复定义 | client/tools/deps.py单一定义 | 立即 | import路径变更 |

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-08-26 | 初稿：基于全量审查结果创建修复spec | 审查报告 |

---

## 附录A：修复优先级矩阵

### 按影响程度和工作量排序

| 优先级 | 问题 | 影响 | 工作量 | ROI |
|--------|------|------|--------|-----|
| 1 | 裸异常处理修复 | 高 | 1天 | ⭐⭐⭐⭐⭐ |
| 2 | chat_stream()拆分 | 高 | 1-2天 | ⭐⭐⭐⭐ |
| 3 | Spec状态迁移 | 中 | 0.5天 | ⭐⭐⭐⭐ |
| 4 | 重复代码消除 | 中 | 0.5天 | ⭐⭐⭐⭐⭐ |
| 5 | 类型提示完善 | 中 | 3-5天 | ⭐⭐⭐ |
| 6 | 测试补充 | 高 | 5-7天 | ⭐⭐⭐ |
| 7 | qmt_http_source.py拆分 | 中 | 2-3天 | ⭐⭐⭐ |
| 8 | pytest标记添加 | 低 | 1天 | ⭐⭐⭐ |
| 9 | 常量提取 | 低 | 1天 | ⭐⭐ |
| 10 | TODO/FIXME处理 | 低 | 1天 | ⭐⭐ |

## 附录B：具体修复方案

### B.1 裸异常处理修复方案

**当前问题**：
```python
# chat_api.py 第117行
try:
    # 复杂逻辑
except Exception:
    pass  # 异常信息丢失

# market_api.py 第45行
try:
    # API调用
except Exception as e:
    print(f"Error: {e}")  # 使用print而非logger
```

**修复方案**：
```python
# 修复后
try:
    # 复杂逻辑
except Exception as e:
    logger.exception("处理对话流异常: %s", str(e))
    raise

# 修复后
try:
    # API调用
except Exception as e:
    logger.error("市场API调用失败: %s", str(e), exc_info=True)
    return {"error": str(e)}, 500
```

### B.2 chat_stream()拆分方案

**当前结构**（320行）：
```python
def chat_stream():
    # 1. 初始化 (20行)
    # 2. 工具循环 (150行)
    # 3. 流式处理 (100行)
    # 4. 错误处理 (50行)
```

**拆分后结构**：
```python
def chat_stream():
    """主入口，<50行"""
    session = _init_session()
    return _process_chat_loop(session)

def _init_session() -> ChatSession:
    """初始化会话，<20行"""

def _process_chat_loop(session: ChatSession) -> Generator:
    """工具循环，<100行"""
    for _round in range(MAX_ROUNDS):
        try:
            yield from _handle_single_round(session)
        except Exception as e:
            logger.exception("工具循环异常: %s", str(e))
            break

def _handle_single_round(session: ChatSession) -> Generator:
    """单轮处理，<80行"""

def _handle_tool_calls(tool_calls: List) -> List:
    """工具调用处理，<60行"""

def _process_streaming_response(response: Response) -> Generator:
    """流式响应处理，<60行"""
```

### B.3 类型提示完善规范

**优先级1：tools/*.py**（公共API）
```python
# 之前
def get_market_quote(code):
    # ...

# 之后
def get_market_quote(code: str) -> Dict[str, Any]:
    """获取市场报价"""
    # ...
```

**优先级2：app/*.py**（路由层）
```python
# 之前
@app.route('/api/quote')
def quote():
    code = request.args.get('code')
    # ...

# 之后
@app.route('/api/quote')
def quote() -> Tuple[Dict[str, Any], int]:
    """获取股票报价"""
    code: str = request.args.get('code', '')
    # ...
```

**优先级3：services/*.py**（业务层）
```python
# 之前
def calculate_metrics(data):
    # ...

# 之后
def calculate_metrics(data: pd.DataFrame) -> Dict[str, float]:
    """计算绩效指标"""
    # ...
```

---

## 附录C：验收检查脚本

### C.1 P0验收脚本

```bash
# 检查裸异常处理（应返回0处）
grep -r "except Exception:" client/ --include="*.py" | wc -l
grep -r "except:" client/ --include="*.py" | wc -l

# 检查chat_stream()行数（应<100行）
wc -l client/app/chat_api.py | grep "chat_stream" -A 1

# 检查Spec迁移（应0个在planned/）
ls "spec/planned (待实现)/01-01" 2>/dev/null || echo "已迁移"
ls "spec/planned (待实现)/06-02" 2>/dev/null || echo "已迁移"

# 运行测试套件
pytest tests/ -v --tb=short
```

### C.2 P1验收脚本

```bash
# 检查类型提示覆盖率（应≥80%）
mypy client/tools/ --ignore-missing-imports
mypy client/app/ --ignore-missing-imports
mypy client/services/ --ignore-missing-imports

# 检查重复代码（应仅1处定义）
grep -r "_get_source" client/ --include="*.py" | grep "def _get_source" | wc -l

# 检查测试数量（应≥1200）
pytest tests/ --collect-only | grep "test" | wc -l

# 检查pytest标记
pytest --markers | grep "integration\|e2e\|unit"
```

### C.3 P2验收脚本

```bash
# 检查文件行数（应<500行）
wc -l client/services/qmt_http_client.py
wc -l client/services/qmt_quote_api.py
wc -l client/services/qmt_trade_api.py

# 检查常量定义
ls client/app/constants.py

# 检查嵌套深度（使用工具如pylint）
pylint client/ --disable=all --enable=R1720

# 检查TODO/FIXME（应为0或全部转为Issue）
grep -r "TODO\|FIXME" client/ --include="*.py" | wc -l
```

---

## 附录D：执行检查清单

### D.1 阶段一检查清单（P0修复，1周内）

**任务分解与跟踪**

- [ ] **裸异常处理修复**（1天）
  - [ ] 扫描所有`except Exception:`和`except:`语句
  - [ ] 为每个异常添加具体异常类型
  - [ ] 添加logger.exception()或logger.error()记录
  - [ ] 验证异常信息不再丢失
  - [ ] 运行相关测试确保无回归

- [ ] **chat_stream()拆分**（1-2天）
  - [ ] 分析chat_stream()职责和依赖
  - [ ] 提取_init_session()子函数（<20行）
  - [ ] 提取_process_chat_loop()子函数（<100行）
  - [ ] 提取_handle_tool_calls()子函数（<60行）
  - [ ] 提取_process_streaming_response()子函数（<60行）
  - [ ] 验证主函数<100行
  - [ ] 运行对话API相关测试

- [ ] **Spec迁移**（0.5天）
  - [ ] 移动01-01-系统架构V2-SPEC.md到implemented/
  - [ ] 移动06-02-数据持久化SPEC.md到implemented/
  - [ ] 更新spec/README.md索引
  - [ ] 验证文件位置正确

- [ ] **README锚点表更新**（0.5天）
  - [ ] 定位CLAUDE.md中的锚点表
  - [ ] 删除不存在的trade_service.py引用
  - [ ] 删除不存在的log_service.py引用
  - [ ] 替换为实际文件（qmt_http_source.py、logging_setup.py）

**阶段一验收检查**
```bash
# 运行验收脚本
bash scripts/verify_p0.sh

# 核心检查项
grep -r "except Exception:" client/ --include="*.py" | wc -l  # 应为0
grep -r "except:" client/ --include="*.py" | wc -l            # 应为0
pytest tests/ -v --tb=short                                    # 应全绿
```

### D.2 阶段二检查清单（P1修复，2-4周）

**任务分解与跟踪**

- [ ] **类型提示完善**（3-5天）
  - [ ] 优先级1：完善tools/*.py（38个Action函数）
  - [ ] 优先级2：完善app/*.py（10+个API路由函数）
  - [ ] 优先级3：完善services/*.py（50+个服务函数）
  - [ ] 使用mypy验证类型提示正确性
  - [ ] 标记暂时无法修复的类型问题（# type: ignore）

- [ ] **重复代码消除**（0.5天）
  - [ ] 创建client/tools/deps.py
  - [ ] 提取_get_source()到deps.py
  - [ ] 更新market_tools.py、trade_tools.py、market_api.py、account_api.py
  - [ ] 改为import引用而非重复定义
  - [ ] 验证所有调用路径正常

- [ ] **测试补充**（5-7天）
  - [ ] 优先级1：为chanpy核心库补充测试（30+模块）
  - [ ] 优先级2：为采集器补充测试（news_collector、macro_collector等）
  - [ ] 优先级3：为ML模块补充测试（intraday_predictor等）
  - [ ] 优先级4：为策略基类补充测试（base.py、indicators.py）
  - [ ] 每个模块至少10-20个测试用例
  - [ ] 总测试方法数从1062增加到1200+

- [ ] **pytest标记添加**（1天）
  - [ ] 创建pytest标记定义（conftest.py）
  - [ ] 为单元测试添加@pytest.mark.unit
  - [ ] 为集成测试添加@pytest.mark.integration
  - [ ] 为端到端测试添加@pytest.mark.e2e
  - [ ] 验证可选择性运行（pytest -m unit）

- [ ] **测试文档更新**（0.5天）
  - [ ] 更新tests/README.md
  - [ ] 记录所有新增测试文件
  - [ ] 更新测试用例统计

**阶段二验收检查**
```bash
# 运行验收脚本
bash scripts/verify_p1.sh

# 核心检查项
mypy client/tools/ client/app/ client/services/ --ignore-missing-imports  # 应无error
grep -r "_get_source" client/ --include="*.py" | grep "def _get_source" | wc -l  # 应为1
pytest tests/ --collect-only | grep "test" | wc -l  # 应≥1200
pytest --markers | grep "integration\|e2e\|unit"  # 应有标记定义
```

### D.3 阶段三检查清单（P2修复，1-2个月）

**任务分解与跟踪**

- [ ] **qmt_http_source.py拆分**（2-3天）
  - [ ] 分析现有函数职责分布
  - [ ] 创建qmt_http_client.py（HTTP连接管理，~300行）
  - [ ] 创建qmt_quote_api.py（行情查询，~500行）
  - [ ] 创建qmt_trade_api.py（交易执行，~500行）
  - [ ] 创建qmt_data_api.py（数据采集，~500行）
  - [ ] 保留qmt_http_source.py作为wrapper（向后兼容）
  - [ ] 更新内部import路径
  - [ ] 验证所有API调用正常

- [ ] **魔法数字提取**（1天）
  - [ ] 扫描所有硬编码数字（10+处）
  - [ ] 创建client/app/constants.py
  - [ ] 提取为有意义的常量名（如MAX_ROUNDS=10）
  - [ ] 替换所有引用为常量
  - [ ] 验证配置正确

- [ ] **嵌套优化**（2天）
  - [ ] 扫描所有>3层嵌套的函数
  - [ ] 使用early return减少嵌套
  - [ ] 提取子函数降低复杂度
  - [ ] 使用Guard语句简化条件
  - [ ] 验证逻辑等价性

- [ ] **TODO/FIXME处理**（1天）
  - [ ] 扫描所有TODO和FIXME
  - [ ] 已完成的TODO删除
  - [ ] 未完成的TODO转为Issue
  - [ ] 标记技术债务优先级

**阶段三验收检查**
```bash
# 运行验收脚本
bash scripts/verify_p2.sh

# 核心检查项
wc -l client/services/qmt_http_client.py  # 应<500
wc -l client/services/qmt_quote_api.py    # 应<500
wc -l client/services/qmt_trade_api.py    # 应<500
ls client/app/constants.py                 # 应存在
grep -r "TODO\|FIXME" client/ --include="*.py" | wc -l  # 应为0或转为Issue
```

### D.4 通用检查清单（每个阶段后执行）

**必须执行的检查**

- [ ] **回归测试**：`pytest tests/ -v --tb=short` 全绿
- [ ] **类型检查**：`mypy client/ --ignore-missing-imports` 无error
- [ ] **文档同步**：更新相关文档和README
- [ ] **代码审查**：邀请同事或使用工具审查修改
- [ ] **Git提交**：独立提交，便于回滚

**可选检查（推荐）**

- [ ] **性能测试**：验证关键路径响应时间无退化
- [ ] **集成测试**：在开发环境运行完整应用
- [ ] **浏览器验证**：前端变更在浏览器中验证
- [ ] **代码覆盖率**：pytest --cov验证覆盖率提升

### D.5 进度跟踪模板

**阶段进度记录**

```
## 阶段一进度（P0修复）
- 开始日期：____-__-__
- 预计完成：____-__-__
- 实际完成：____-__-__

### 任务完成情况
- [ ] 裸异常处理修复（__处）
- [ ] chat_stream()拆分（__行→__行）
- [ ] Spec迁移（__个文件）
- [ ] README更新

### 问题记录
1. ________
2. ________

### 验证结果
- 测试通过：__/__（通过率__%）
- 类型检查：通过/失败
- 文档同步：完成/进行中
```

（阶段二、三使用相同模板）

---

## 附录E：常见问题解答

**Q1：修复过程中发现新的问题怎么办？**
A：记录到问题清单，评估优先级。如果是P0问题立即修复，其他问题可以后续处理或转为Issue。

**Q2：修复后测试失败怎么办？**
A：立即回滚修改，分析失败原因。可能是重构引入了回归bug，需要仔细检查依赖关系。

**Q3：类型提示修复太耗时怎么办？**
A：优先修复public API（tools/、app/），内部实现可以使用# type: ignore标记暂时跳过。

**Q4：文件拆分后出现循环导入怎么办？**
A：使用TYPE_CHECKING进行延迟导入，或重新设计依赖方向（单向依赖）。

**Q5：如何确保修复不引入回归？**
A：每个小改动独立提交，运行完整测试套件验证，保留关键业务流程的集成测试。

---

**文档版本**：1.1
**最后更新**：2026-08-26
**下一更新**：阶段一完成后
