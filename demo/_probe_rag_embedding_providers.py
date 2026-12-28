"""探针：实测本机已有的 key 能否用上 embedding / rerank（RAG 的两个模型）

背景：`demo/probe_rag_feasibility.py` 已证明**当前 LLM 网关（opencode.ai）的 37 个模型
全是对话模型，没有任何 embedding / rerank**（`/embeddings` 两次 404）。而 RAG 的
「向量」这一段必须要 embedding（rerank 只在「混合+重排」阶段需要）。

本探针针对**本机已存在的供应商 key** 逐个实测，把"文档推荐"变成"实测可用"：
  - DASHSCOPE_API_KEY（阿里云百炼）：text-embedding-v4 / qwen3.7-text-embedding 等
    + qwen3-rerank / gte-rerank-v2
  - ZHIPU_API_KEY（智谱）：embedding-3（0.5 元/百万 tokens，256~2048 维）+ rerank

**只读**：每个请求只发极短输入（一次 embedding 的成本可忽略），不写任何文件。
**不打印密钥**：只报状态码、维度、模型名。

用法：
    $env:DASHSCOPE_API_KEY = [Environment]::GetEnvironmentVariable('DASHSCOPE_API_KEY','Machine')
    $env:ZHIPU_API_KEY     = [Environment]::GetEnvironmentVariable('ZHIPU_API_KEY','Machine')
    .venv/Scripts/python.exe demo/_probe_rag_embedding_providers.py
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

TEXT = "贵州茅台发布2026年半年度报告，营业收入同比增长。"


def _key(name: str) -> str:
    v = os.environ.get(name, "")
    print(f"  {name}: {'有（长度 %d）' % len(v) if v else '**无**'}")
    return v


def try_embedding(label: str, url: str, key: str, models: list[str],
                  extra: dict | None = None) -> None:
    print(f"\n--- {label} / embedding ---")
    print(f"  url = {url}")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    for model in models:
        body = {"model": model, "input": [TEXT]}
        if extra:
            body.update(extra)
        t0 = time.time()
        try:
            r = httpx.post(url, headers=headers, json=body, timeout=45)
            ms = (time.time() - t0) * 1000
            if r.status_code == 200:
                data = r.json()
                items = data.get("data") or []
                vec = (items[0].get("embedding") if items else None) or []
                print(f"  ✅ {model:34} status=200 dim={len(vec)} {ms:.0f}ms")
            else:
                snippet = r.text[:200].replace("\n", " ")
                print(f"  ❌ {model:34} status={r.status_code} {ms:.0f}ms | {snippet}")
        except Exception as e:  # noqa: BLE001
            print(f"  ❌ {model:34} {type(e).__name__}: {e}")


def try_rerank_openai_style(label: str, url: str, key: str, models: list[str]) -> None:
    """OpenAI/Cohere 风格：{model, query, documents}"""
    print(f"\n--- {label} / rerank（{url}）---")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    for model in models:
        body = {"model": model, "query": "贵州茅台营收增长",
                "documents": ["贵州茅台发布半年报，营业收入同比增长。", "今天天气不错。"],
                "top_n": 2}
        t0 = time.time()
        try:
            r = httpx.post(url, headers=headers, json=body, timeout=45)
            ms = (time.time() - t0) * 1000
            if r.status_code == 200:
                data = r.json()
                results = data.get("results") or data.get("data") or []
                first = results[0] if results else {}
                print(f"  ✅ {model:28} status=200 {ms:.0f}ms "
                      f"results={len(results)} top_relevance={first.get('relevance_score', first.get('score'))}")
            else:
                print(f"  ❌ {model:28} status={r.status_code} {ms:.0f}ms | "
                      f"{r.text[:200].replace(chr(10), ' ')}")
        except Exception as e:  # noqa: BLE001
            print(f"  ❌ {model:28} {type(e).__name__}: {e}")


def try_rerank_dashscope_native(key: str, models: list[str]) -> None:
    """百炼原生 rerank 接口形状：{"model", "input": {"query", "documents"}}"""
    url = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
    print(f"\n--- 百炼 / rerank（原生接口 {url}）---")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    for model in models:
        body = {"model": model,
                "input": {"query": "贵州茅台营收增长",
                          "documents": ["贵州茅台发布半年报，营业收入同比增长。", "今天天气不错。"]},
                "parameters": {"top_n": 2, "return_documents": False}}
        t0 = time.time()
        try:
            r = httpx.post(url, headers=headers, json=body, timeout=45)
            ms = (time.time() - t0) * 1000
            if r.status_code == 200:
                data = r.json()
                out = (data.get("output") or {}).get("results") or []
                first = out[0] if out else {}
                print(f"  ✅ {model:28} status=200 {ms:.0f}ms results={len(out)} "
                      f"top_relevance={first.get('relevance_score')}")
            else:
                print(f"  ❌ {model:28} status={r.status_code} {ms:.0f}ms | "
                      f"{r.text[:200].replace(chr(10), ' ')}")
        except Exception as e:  # noqa: BLE001
            print(f"  ❌ {model:28} {type(e).__name__}: {e}")


def main() -> int:
    print("=== 本机 key 可用性 ===")
    ds = _key("DASHSCOPE_API_KEY")
    zp = _key("ZHIPU_API_KEY")

    if ds:
        base = "https://dashscope.aliyuncs.com"
        try_embedding("阿里云百炼（OpenAI 兼容模式）",
                      f"{base}/compatible-mode/v1/embeddings", ds,
                      ["text-embedding-v4", "text-embedding-v3",
                       "qwen3.7-text-embedding", "qwen3.7-text-embedding-flash"])
        try_rerank_dashscope_native(ds, ["gte-rerank-v2", "qwen3-rerank",
                                         "qwen3.7-text-rerank"])
    else:
        print("\n（无 DASHSCOPE_API_KEY，跳过百炼）")

    if zp:
        try_embedding("智谱（bigmodel v4）",
                      "https://open.bigmodel.cn/api/paas/v4/embeddings", zp,
                      ["embedding-3", "embedding-2"])
        try_rerank_openai_style("智谱", "https://open.bigmodel.cn/api/paas/v4/rerank",
                                zp, ["rerank", "rerank-pro"])
    else:
        print("\n（无 ZHIPU_API_KEY，跳过智谱）")

    print("\n（探针结束；未写入任何文件）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
