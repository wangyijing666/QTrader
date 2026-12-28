# RAG 评测资产（`tests/eval/rag/`）

spec 89 §2.8 的评测集与消融 runner。**这里的数字是否可用，取决于 `cases.meta.json` 里的 `reviewed`。**

## 文件

| 文件 | 说明 |
|------|------|
| `cases.json` | 300 条 QA（270 可答 / 30 `should_abstain=true`），`gold_chunk_ids` 指向 `kb_chunk` |
| `cases.meta.json` | 元信息：`data_version` / `reviewed` / `gold_source` / 复核统计 |
| `data_version.txt` | `sha256(cases.json)` 前 12 位（**题集一变就必须重算**，runner 会写入报告头部） |
| `runner.py` | 三模式消融：`bm25` / `vector` / `hybrid_rerank`（含 `--reranker noop` 干净对照轴） |
| `gold_review_sheet.html` | **生成物、不入库**（约 2.1 MB = 1.22 M 字符，中文 3 字节/字）：复核工作台，由 `demo/_build_gold_review.py` 产出 |
| `gold_review_log.jsonl` | 复核落盘的审计日志（append-only，一行一次） |

## 两条纪律

1. **`reviewed: false` 时绝对数字不得进入正式报告正文 / 简历**（spec 89 §2.8）。
   相对结论（混合+重排优于单路）不受限。
2. **`data_version` 是报告数字的身份证**：报告头部必须写它；题集变了，旧报告全部作废。

## 复核流程（把 `reviewed` 变成 `true` 的唯一途径）

```powershell
# ① 生成工作台：问题 + gold 原文 + 当前检索 top-5 原文（top-N 取自同 data_version 的最新报告）
.venv/Scripts/python.exe demo/_build_gold_review.py

# ② 浏览器打开 tests/eval/rag/gold_review_sheet.html
#    键盘 1=正确 / 2=改 gold（先在 top-N 里点「设为 gold」）/ 3=改为应拒答 /
#         4=待定 / 5=建议剔除；← → 翻页；u 下一条待复核；g 跳转；进度自动存本地
#    复核人姓名填在页头（会写进 cases.meta.json）
#    过完点「导出复核结果 JSON」→ 存成 tests/eval/rag/gold_review.json

# ③ 先 dry-run（只校验、不动文件），确认后再落盘
.venv/Scripts/python.exe demo/_apply_gold_review.py --patch tests/eval/rag/gold_review.json
.venv/Scripts/python.exe demo/_apply_gold_review.py --patch tests/eval/rag/gold_review.json --write

# ④ 题集变了 → 数字全部作废，按脚本打印的命令重跑三行消融 + 拒答扫描，再更新报告
.venv/Scripts/python.exe -m tests.eval.rag.runner --mode bm25
.venv/Scripts/python.exe -m tests.eval.rag.runner --mode vector
.venv/Scripts/python.exe -m tests.eval.rag.runner --mode hybrid_rerank
```

**为什么要有第 ③ 步的 dry-run**：`--write` 会改 `cases.json`（数字的根基）与 `data_version`，
所以校验与写盘必须是同一条 `plan_changes`（不允许"打印一套、写另一套"），且 gold chunk 的
存在性一律回 `kb_chunk` 真查 —— 语料漂移必须被看见，而不是被静默当成"这题没 gold"。

回归测试：`tests/test_rag_gold_review.py`（36 条，含格式往返 / 覆盖率门禁 / 幂等重放 /
`</script>` 转义 / 按钮 verdict 静态断言）。

## LLM 复核（不想人工逐条看时的替代路径）

```powershell
# ① 跨家族双判官独立判一遍 + 分歧交第三方家族仲裁（可断点续跑）
.venv/Scripts/python.exe demo/_llm_gold_review.py --concurrency 6

# ② 落盘（**LLM 复核必须显式 --accept-llm-review** 才解门禁）
.venv/Scripts/python.exe demo/_apply_gold_review.py --patch tests/eval/rag/gold_review_llm.json --accept-llm-review
```

**它与人工复核不是一回事，数据里分得清**：落盘后 `review_source=llm_judge`、
`human_reviewed=false`、`gold_source=llm_reviewed`、`reviewer=llm:<判官们>`；
不加 `--accept-llm-review` 则判定照常落盘但 `reviewed` 保持 `false`。
**对外引用 LLM 复核的数字时必须写明「LLM 复核、未经人工逐条确认」**。

判官可信度靠四条挣：① 跨模型双判官（出题模型是 `deepseek-v4.1-flash`，判官刻意不同源）；
② 分歧交第三方框架仲裁，仍无有效判定就**保持原状并进 flags 清单**（不猜）；
③ 判官给的 `evidence_span` 回 `kb_chunk` 取全文做**逐字核验**，且选中的 chunk 必须来自候选白名单
（模型编的 id 一律拒绝）；④ 报告如实写一致率、抢救条数、未核验条数。
回归测试：`tests/test_llm_gold_review.py`（38 条：解析/抢救、语义归一化、证据核验、
4xx 不重试、`reviewed` 与 `human_reviewed` 的分离）。

### 2026-10-17 实际复核结果（本目录 `gold_review_llm.json`）

| 项 | 值 |
|---|---|
| 判官 | `longcat-2.5-preview-free`（正查）+ `beam-free`（反方质证）；仲裁 `beam-free`（正查+双方理由） |
| 调用量 | **652** 次（判官 600 + 仲裁 40 + 复问 12）；首批 600 次实测 ≈ 135.5 万 token |
| 结论 | **300 条全部维持原 gold（`n_changed=0`）** |
| 两判官都有效 | 260 / 300，其中一致 **100%** |
| 遗留 | 4 条判官**改写引用**（判定正确，证据核验不过）；若干条判官未出有效 JSON（按原样保留并登记） |

**关键后果**：因为 `n_changed = 0`，`cases.json` **逐字节未变**、`data_version` 仍是
`ae49c77ae146` —— **三行消融与拒答阈值无需重跑，原有数字继续有效**。
`cases.meta.json` 变为 `reviewed=true` / `review_source=llm_judge` / `human_reviewed=false`
/ `gold_source=llm_reviewed`。详见 `docs/2026-10-17-RAG-gold-LLM复核报告.md`。
