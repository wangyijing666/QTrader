"""研报知识库 API —— /api/local/kb/*（spec 89 §2.7）

| 端点 | 请求 | 响应 |
|---|---|---|
| `POST /api/local/kb/search` | `{query, top_k?, stock_code?, date_from?}` | `{"code":200,"data":<§2.6 结果契约>}`；`query` 为空 → `{"code":400,...}` HTTP 400 |
| `POST /api/local/kb/reindex` | `{source_types?, since?}` | `{"code":200,"data":{"run_id":N}}`，**后台线程跑 `index_all`，请求线程立即返回** |
| `GET /api/local/kb/stats` | 无 | `{"code":200,"data":{docs,chunks,embedded,last_run}}` |

进度查询走 `stats.last_run`：无运行记录时 `last_run = null`。

**两处实现期补充（spec 未写，但必要）**：
1. `reindex` 先 `begin_run()` 拿到 `run_id` 再交给后台线程 —— 否则「立即返回 run_id」
   与「run 在后台线程里创建」互相矛盾。
2. `reindex` 有**并发护栏**：已有 `running` 运行记录时返回 HTTP 409 而不是再起一个 ——
   两个 `index_all` 同时跑会重复嵌入、浪费额度并互相抢写 `kb_chunk`。
"""
from __future__ import annotations

import logging
import threading
from uuid import uuid4

from flask import Blueprint, Response, jsonify, request

logger = logging.getLogger(__name__)

kb_bp = Blueprint("kb", __name__, url_prefix="/api/local/kb")
_INDEX_ADMISSION_LOCK = threading.Lock()


@kb_bp.route("/search", methods=["POST"])
def kb_search() -> Response | tuple[Response, int]:
    """混合检索 POST /api/local/kb/search {query, top_k?, stock_code?, date_from?}"""
    from client.infra import execution_evidence as observe
    from client.services.rag.retriever import search_research_kb

    body = request.get_json(silent=True) or {}
    query = str(body.get("query") or "").strip()
    if not query:
        return jsonify({"code": 400, "msg": "query 不能为空"}), 400

    try:
        top_k = int(body.get("top_k") or 5)
    except (TypeError, ValueError):
        top_k = 5
    try:
        with observe.execution("rag.search") as run:
            data = search_research_kb(query, top_k=top_k,
                                      stock_code=str(body.get("stock_code") or "").strip(),
                                      date_from=str(body.get("date_from") or "").strip())
            if data.get("ok"):
                run.finish(outcome="completed" if data.get("items") else "no_data")
            else:
                run.finish(status="failed", outcome="failed", error_code="retrieval_failed")
    except observe.EvidenceError:
        return jsonify({"code": 503, "msg": "检索证据保存失败", "error_code": observe.PERSIST_FAILURE}), 503
    response = jsonify({"code": 200, "data": data})
    response.headers["X-QTrader-Trace-Id"] = run.trace_id
    return response


@kb_bp.route("/reindex", methods=["POST"])
def kb_reindex() -> Response | tuple[Response, int]:
    """重建索引 POST /api/local/kb/reindex {source_types?, since?}（后台线程，立即返回）"""
    from client.infra import execution_evidence as observe
    from client.services.rag import indexer

    body = request.get_json(silent=True) or {}
    raw_types = body.get("source_types")
    source_types = [str(t) for t in raw_types] if isinstance(raw_types, list) else None
    since = str(body.get("since") or "").strip() or None

    run_id = None
    trace_id = uuid4().hex
    with _INDEX_ADMISSION_LOCK:
        last = indexer.last_run()
        if last and last.get("status") == "running":
            return jsonify({"code": 409, "msg": "已有索引任务在运行",
                            "data": {"run_id": last.get("run_id")}}), 409
        try:
            with observe.execution("rag.index.request") as admission:
                observe.record("rag.index.request.accept", {"source_types": source_types, "since": since},
                               label="requested_rag_index")
                run_id = indexer.begin_run()
                admission.link_index_run(run_id)
                observe.record("rag.index.request.registered", data={"index_run_id": run_id,
                                                                     "background_trace_id": trace_id})
        except observe.EvidenceError:
            if run_id is not None:
                indexer.fail_run(run_id, observe.PERSIST_FAILURE)
            return jsonify({"code": 503, "msg": "索引任务证据保存失败", "error_code": observe.PERSIST_FAILURE}), 503
        try:
            threading.Thread(
                target=indexer.index_all, kwargs={"source_types": source_types, "since": since, "run_id": run_id,
                                                  "trace_id": trace_id, "origin_trace_id": admission.trace_id},
                name=f"kb-reindex-{run_id}", daemon=True,
            ).start()
        except RuntimeError:
            indexer.fail_run(run_id, "index_worker_start_failed")
            return jsonify({"code": 503, "msg": "索引后台任务未能启动"}), 503
    logger.info("[kb] 已启动索引任务 run_id=%s source_types=%s since=%s",
                run_id, source_types, since)
    response = jsonify({"code": 200, "data": {"run_id": run_id}})
    response.headers["X-QTrader-Trace-Id"] = trace_id
    return response


@kb_bp.route("/stats", methods=["GET"])
def kb_stats() -> Response:
    """索引统计 GET /api/local/kb/stats（前端轮询直到 last_run.status != running）"""
    from client.services.rag import indexer

    return jsonify({"code": 200, "data": indexer.stats()})
