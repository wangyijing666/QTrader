"""RAG 服务包（spec 89）

分层（§2.4 三层可插拔抽象）：

    chunker.py      —— 文本切分（纯函数，无 IO）
    embedding.py    —— EmbeddingProvider：dashscope / gateway / local_bge / fake
    vector_store.py —— VectorStore：mysql（默认）/ memory（测试）/ milvus（Phase 10）
    reranker.py     —— Reranker：noop（默认）/ dashscope / local_bge

**测试一律注入 `FakeEmbedding + InMemoryVectorStore + NoOpReranker`**，
所以 pytest 不依赖 torch、不依赖 Docker、不依赖外网（spec 89 §2.4 的设计理由）。
"""
