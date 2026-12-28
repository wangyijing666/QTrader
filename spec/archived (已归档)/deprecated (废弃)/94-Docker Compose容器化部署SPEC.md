# Docker Compose 容器化部署 SPEC（已废弃）

- **状态**：deprecated
- **领域（feature-domain）**：infra
- **更新于**：2026-10-18
- **负责人**：QTrader
- **废弃于**：2026-10-18
- **废弃原因**：用户明确「该项目是自用，不需要部署」。容器化的三个收益（一条命令起全栈、环境可复现、可作为交付物）对**单人本地自用**的场景都不成立，而代价是实打实的：镜像体积（`.venv` 822 MB + `client/ui` 385 MB + `demo` 247 MB）、Docker Desktop 常驻开销、以及与本地 `<MySQL安装目录>` 并存的**双份数据**维护负担。
  **本 spec 未实现任何一行代码** —— 仓库至今没有 `Dockerfile` / `docker-compose.yml` / `.dockerignore`。若将来要恢复（例如真要做对外交付），本文的前置依赖核对与实测数据（重资产体积清单、Milvus 自带的 etcd + minio 依赖、`QTrader.sql` 无 `CREATE DATABASE` 这一坑）仍然有效，可直接复用。
- **前置依赖**：`Mysql/QTrader.sql`（42 张表，脚本从 `CREATE TABLE` 起、**无 `CREATE DATABASE`**）；09-03 MySQL 兜底（**已实现**，`tests/test_qmt_fallback.py`）；89-spec 的 `VectorStore` 抽象与 `MySQLVectorStore`（**已落库**：`spec/planned (待实现)/89-研报知识库RAG与向量检索SPEC.md:191-207`，先行且不依赖 Docker）；Docker Desktop（宿主 Windows）

## 1. 背景 / 目标

### 问题（2026-10-16 实测）

- **仓库无任何容器化资产**：根目录仅 15 项，`Dockerfile`、`docker-compose.yml`、`.dockerignore` 三者皆不存在——对应简历清单 2.7 与 `docs/2026-10-16-简历能力补齐SPEC修改方案.md:89`（「仓库无 Dockerfile、无 docker-compose.yml、无 .dockerignore」）。
- **单机起全栈是四件手工活**：① `.venv` 装 94 行依赖（含需底层 C 库的 `TA-Lib>=0.6.0`，`requirements.txt:81`）② 本地 MySQL（`<MySQL安装目录>`）建 `QTrader` 库并导入 42 张表 ③ Milvus standalone 自身还需 etcd + minio 两个依赖容器 ④ Flask(5858) + Vite(5173) 两个进程（`start.bat:11-14`）。
- **仓库里的重资产会污染镜像层**：`client/ui` 384.8 MB、`demo` 246.6 MB、`.venv` 822.1 MB、`client/logs` 57.9 MB（均 2026-10-16 实测），不做 `.dockerignore` 就是 1.5 GB 起步的构建上下文。

### 目标

新增 `Dockerfile` + `.dockerignore` + `docker-compose.yml` + `.env.example`，使 `docker compose up -d --build` **一条命令**拉起 Flask + MySQL 8.0 + Milvus standalone，跑通一次 Agent 对话；业务数据全部落卷可持久化，密钥零进镜像。

### ⚠️ 关键边界：QMT HTTP 桥接**不容器化**（面试加分项，须同时写进 spec 与 `README.md`）

`qmt_collect/CY_QMT_API.py` **不进镜像、不进编排**，理由三条：

1. 它运行在 **QMT 终端的内置 Python** 里（`client/services/db_pool.py:6` 记为「QMT 内置 Python 3.6 运行面」），依赖 QMT 终端进程、券商账号会话与交易通道——容器里没有 QMT 终端，这个运行面无法在容器内构造。
2. 它必须在**交易终端所在那台机器**上随终端同生命周期启停；容器化会切断它与终端的耦合。
3. 该文件含硬编码凭据且**刻意不入 git**（`.gitignore` 末段「QMT HTTP 桥接（2026-10-08 出库）」），进镜像等于泄密。

容器内的 `app` 经 `host.docker.internal:15588` 访问宿主桥接；桥接不可达时走 **09-03 的 MySQL 兜底**（`client/services/qmt_http_source.py:50-57`：日K → `trade_stock_daily`，带 `source`/`as_of`/`stale`）——这正是容器化能在无 QMT 环境下独立验证的前提。

### 不加 Redis（清单硬要求）

全仓库无 Redis：`requirements.txt` 无 `redis` 依赖，`client/**`、`tests/**` 对 `redis` 零引用（2026-10-16 grep 实测 0 命中）。编排里出现 `redis` 服务、`redis` 镜像或 `REDIS_*` 环境变量即违反契约。

## 2. 契约（对外行为，必须稳定的那部分）

### 2.1 新增文件（4 个在仓库根 + 1 个在 `docker/`，共 5 个）

| 文件 | 作用 |
|---|---|
| `Dockerfile` | `app` 镜像构建（多阶段） |
| `.dockerignore` | 构建上下文瘦身 + 密钥排除 |
| `docker-compose.yml` | 5 服务编排 |
| `.env.example` | 环境变量模板（占位值，无真实凭据） |
| `docker/settings.docker.yaml.example` | 容器内 `client/settings.yaml` 模板（占位凭据 + `0.0.0.0` 绑定说明） |

本 spec **不改 `client/` 现有业务代码**；RAG 侧只新增 `MilvusVectorStore` 实现与工厂分支（见 §2.6）。

### 2.2 Dockerfile 契约

- **基础镜像**：`FROM python:3.11-slim`（Debian bookworm，glibc ≥ 2.31）。多阶段构建：`builder`（编译与 wheel）+ 运行阶段（只留运行时）。`WORKDIR /app`。
- **层缓存顺序（不得颠倒）**：`COPY requirements.txt ./` → `RUN pip install ...` → `COPY . .`。
- **TA-Lib 处理（本 spec 主要技术风险，见 §4）**：
  - **首选二进制 wheel**：`pip install --only-binary=TA-Lib -r requirements.txt`。TA-Lib **0.6.5 起**官方 wheel 自带底层 C 库，覆盖 Linux x86_64 / arm64（[PyPI: TA-Lib](https://pypi.org/project/TA-Lib/)，「starting with version 0.6.5, we now build binary wheels … which include the underlying TA-Lib C library」），`python:3.11-slim` 命中该路径。
  - **编译兜底**（目标平台无 wheel，或解析落到 `requirements.txt:81` 的下限 0.6.0–0.6.4 时触发）：builder 阶段 `apt-get install -y --no-install-recommends build-essential wget ca-certificates`；下载 ta-lib **C 库源码** tarball（build-arg `TA_LIB_C_VERSION` 固定取值 `0.8.1`，**禁止 `latest` 与浮动 tag**）→ `./configure --prefix=/usr/local && make && make install` → `TA_INCLUDE_PATH=/usr/local/include TA_LIBRARY_PATH=/usr/local/lib pip install "TA-Lib>=0.6.5"` → 运行阶段 `COPY --from=builder /usr/local/lib/libta-lib.so* /usr/local/lib/` 并执行 `ldconfig`。
  - **失败即构建失败**：任一 `RUN` 非零退出即中断构建；禁止 `|| true`、禁止用 `--no-deps` 静默跳过。
- **非 root 运行**：`RUN useradd -m -u 10001 qtrader` + `USER qtrader`；`/app/client/logs` 属主 `qtrader`（日志目录解析见 `client/app/logging_setup.py:105-123`）。
- **`HEALTHCHECK` 打 `/api/health`**：
  ```
  HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:5858/api/health', timeout=3).status==200 else 1)"
  ```
  端点契约见 `client/app/server.py:417-422`（返回 `{"status":"ok","python":...}`）。**`slim` 镜像不自带 `curl`**，因此健康检查用 `python -c` 而非 `curl`。
- **启动命令**：`CMD ["python", "-m", "client.app.server"]`（与 AGENTS.md「运行 Flask」一致）；`client/app/server.py:599` 以 `server.host`/`server.port` 绑定，容器内须 `server.host: 0.0.0.0`。`EXPOSE 5858`。
- **镜像内不得存在**：`.env`、`client/settings.yaml`、`qmt_collect/CY_QMT_API.py`、`qmt_collect/.env`、`client/logs/**`、`.venv/**`、`demo/**/*.pkl`、`client/ui/node_modules/**`。
- **镜像内必须存在**：`qmt_collect/db_config.py`——`client/services/db_pool.py:25-28` 把 `qmt_collect` 加入 `sys.path` 后 `from db_config import DB_CONFIG`，`client/services/` 下另有 10 余个模块同款依赖（`news_storage.py:25`、`report_storage.py:18`、`feature_extractor.py:28-29` 等），缺该文件 app 直接起不来。

### 2.3 `.dockerignore` 契约

必须逐条包含下列模式（右列为实测体量与原因，2026-10-16）：

| 模式 | 体量 / 原因 |
|---|---|
| `.venv/` | 822.1 MB，容器内重建 |
| `client/logs/` | 57.9 MB 运行期日志，改用卷挂载 |
| `demo/**/*.pkl` | `demo/intraday_calib/data` 下 **109 个 pkl**（`demo` 合计 246.6 MB），可再生 |
| `client/ui/node_modules/` | 384.8 MB 前端依赖，app 镜像不含前端源码 |
| `**/__pycache__/` | 字节码缓存 |
| `.git/` | 版本库 |
| `.mypy_cache/` | 类型检查缓存 |
| `.pytest_cache/` | 测试缓存 |
| `client/settings.yaml` | **真实 LLM api_key / 券商账号 / 桥接 token**（`client/settings.yaml:2`、`:9-11`、`:20`），密钥零进镜像 |
| `qmt_collect/CY_QMT_API.py` | 该文件含硬编码凭据且不入 git，进镜像即泄密 |
| `qmt_collect/.env` | MySQL 口令与桥接 token（模板见 `qmt_collect/.env.example`） |

### 2.4 `docker-compose.yml` 契约

**服务清单（5 个，服务名固定；`redis` 不在其中）**

| 服务 | 镜像（tag 写死，禁 `latest`） | 端口发布 | 卷 |
|---|---|---|---|
| `app` | `build: .`（本仓库），镜像名 `qtrader-app:local` | `127.0.0.1:5858:5858` | `./client/logs:/app/client/logs`、`./client/settings.yaml:/app/client/settings.yaml:ro` |
| `mysql` | `mysql:8.0` | **不发布** | `mysql-data:/var/lib/mysql`、`./Mysql/QTrader.sql:/docker-entrypoint-initdb.d/01-QTrader.sql:ro` |
| `etcd` | `quay.io/coreos/etcd:v3.5.5` | 不发布 | `milvus-etcd:/etcd` |
| `minio` | `minio/minio:RELEASE.2023-03-20T20-16-18Z` | 不发布 | `milvus-minio:/minio_data` |
| `milvus` | `milvusdb/milvus:v2.4.17`（standalone） | `127.0.0.1:19530:19530`、`127.0.0.1:9091:9091` | `milvus-data:/var/lib/milvus` |

- **镜像名固定**：`qtrader-app:local`（compose `app.image`）——`docker history --no-trunc qtrader-app:local`、`docker run --rm ... qtrader-app:local` 等验证命令一律引用该名；禁止 `latest`。
- **named volume 声明 4 个**：`mysql-data`、`milvus-etcd`、`milvus-minio`、`milvus-data`；**业务数据一律落卷，不进镜像层**。
- `app.depends_on`：`mysql` 与 `milvus` 均 `condition: service_healthy`。
- `app.extra_hosts: ["host.docker.internal:host-gateway"]`——容器访问宿主 QMT 桥接（`http://host.docker.internal:15588`）。
- `mysql` 启动参数写死：`--character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci --ngram-token-size=2 --default-authentication-plugin=mysql_native_password`。
  - **ngram 必须可用**：RAG 的 BM25 路依赖 `FULLTEXT ... WITH PARSER ngram`（`Mysql/QTrader.sql:106` 的 `ft_news`），MySQL 8.0 **内置**该解析器，无需安装插件。
  - `utf8mb4` 与建表脚本一致（`Mysql/QTrader.sql:23` 等均为 `CHARSET=utf8mb4`）。
- `mysql` 环境变量：`MYSQL_DATABASE=QTrader`（**必须**：`Mysql/QTrader.sql` 无 `CREATE DATABASE`、首条语句即 `CREATE TABLE`，官方镜像只在设置了 `MYSQL_DATABASE` 时把 `/docker-entrypoint-initdb.d/` 脚本落进该库）、`MYSQL_ROOT_PASSWORD=${MYSQL_ROOT_PASSWORD}`。
- **端口只绑回环**：宿主侧一律带 `127.0.0.1:` 前缀。项目全 API 无鉴权（`client/app/server.py:459-460` 对非回环 host 打警告；`client/settings.yaml.example:18` 明确「全 API 无鉴权，请勿改为非回环地址」），故「容器内 `server.host: 0.0.0.0`」与「宿主侧只绑 `127.0.0.1`」两条必须同时成立。
- **QMT 不在编排内**：不得出现 `qmt_collect` 构建上下文、`CY_QMT_API` 相关服务或命令；compose 内与 QMT 相关的键**只有** `QMT_HTTP_BASE_URL` 一项。
- `client/settings.yaml` 以**只读卷**提供：它是 gitignored 的本地敏感配置（`.gitignore`「本地敏感配置（含 API token / 数据源路径），不提交」）。**前置步骤**：宿主先 `copy client\settings.yaml.example client\settings.yaml` 再填值——宿主文件缺失时 Docker 会在挂载点建同名**目录**，app 读配置随即失败。

**环境变量（`.env.example` 提供模板，compose 只用 `${VAR}` 引用；`.env` 私有且已被 `.gitignore` 覆盖）**

| 变量 | 取值 | 说明 |
|---|---|---|
| `MYSQL_ROOT_PASSWORD` | 占位 `change_me` | `mysql` 容器与 app 同源 |
| `QTRADER_SQL_HOST` | `mysql` | 变量名与 `qmt_collect/db_config.py:52-56` **一致**，app 零改代码即可消费 |
| `QTRADER_SQL_PORT` | `3306` | 同上 |
| `QTRADER_SQL_USERNAME` | `root` | 同上 |
| `QTRADER_SQL_PASSWORD` | `${MYSQL_ROOT_PASSWORD}` | 同上 |
| `QTRADER_SQL_DB` | `QTrader` | 同上 |
| `MILVUS_URI` | `http://milvus:19530` | 与 `rag.vector_store.milvus_uri` 同值（89-spec `:232-233`）；供人工诊断与报告复核，app 运行时从 `settings.yaml` 读连接串 |
| `QMT_HTTP_BASE_URL` | `http://host.docker.internal:15588` | 宿主桥接；不可达走 09-03 兜底 |

- 配置优先级**已在代码里写死**：系统环境变量 > `.env` > 默认值（`qmt_collect/db_config.py:5`、`:32-34`），容器内靠环境变量注入，不需要新的配置加载层。
- **密钥零进镜像**：compose 内所有口令只允许 `${...}` 形式；真实凭据只存在于宿主 `.env` 与宿主 `client/settings.yaml` 两处。

### 2.5 一键命令（写死）

```
copy client\settings.yaml.example client\settings.yaml   # 首次：补宿主敏感配置（见 §2.4）
docker compose up -d --build        # 起全栈（首次含 build + MySQL 初始化 42 表）
docker compose ps                   # 5 服务 running；app/mysql/milvus 为 healthy
curl.exe -s http://127.0.0.1:5858/api/health     # {"status":"ok",...}
docker compose down                 # 停栈；数据留在 named volume
docker compose down -v              # 显式清空数据（含 MySQL / Milvus 卷）
```

### 2.6 Milvus 后端契约（与 89-spec 联动）

- 89-spec 定义 `VectorStore` 抽象（`upsert` / `search` / `stats`）与 **`MySQLVectorStore`（先行、默认、不依赖 Docker）**，三个实现同放 `client/services/rag/vector_store.py`（`spec/planned (待实现)/89-研报知识库RAG与向量检索SPEC.md:191-207`、`:430`）。
- 本 spec 落地 **`MilvusVectorStore`**（89-spec `:206` 把它列为「Phase 10 接」），由配置项 `rag.vector_store.provider: mysql | milvus` 切换（默认 `mysql`；测试专用的 `memory` 由 89-spec `:232` 定义），连接串键为 `rag.vector_store.milvus_uri`（89-spec `:233`），容器内取 `http://milvus:19530`。
- **两后端同契约**：把 89-spec 的 `tests/test_rag_store.py`（89-spec `:384`、`:441`）改为**参数化 fixture**（`mysql` / `milvus`）跑**同一组用例**——`upsert` 幂等、`search` 的 `top_k` 与排序、`filters`（`stock_code` / `source_type` / `published_at >=`）过滤、`stats` 计数、空库返回空列表、向量维度不一致即报错。切换 provider 后调用方代码逐字节不变。
- **不变量**：正文与元数据始终在 MySQL（`kb_document` / `kb_chunk`），Milvus 只存「主键 + 向量 + 过滤字段」；切后端**不迁移业务数据**，只需重跑 `index_all()` 回填向量。
- **惰性依赖**：`pymilvus>=2.4,<2.5`（与 `milvusdb/milvus:v2.4.17` 主次版本对齐）只在 `MilvusVectorStore` 内部 import；`provider: mysql` 路径**不得**加载 `pymilvus`，未装 Docker 的机器全功能可用。89-spec 自身「不新增必装依赖」（89-spec `:402`），`pymilvus` 由**本 spec** 加入 `requirements.txt` 并附注释说明。
- **Milvus Lite 在 Windows 不受支持**（`docs/2026-10-16-简历能力补齐SPEC修改方案.md:781` R4），因此 Milvus 只走 Docker standalone：容器内 URI 为 `http://milvus:19530`，宿主直连为 `http://127.0.0.1:19530`。
- `client/settings.yaml` 由容器与宿主**共用同一份挂载文件**：`provider: mysql`（默认）时 `milvus_uri` 不参与运行，宿主进程不受影响；宿主进程需要使用 Milvus 时把该键改为 `http://127.0.0.1:19530`（切换说明写进 `.env.example` 注释与验证报告）。

### 2.7 不变量 / 边界

- **不装 Docker 也能跑**：`.venv` + 本地 MySQL（`<MySQL安装目录>`）+ `start.bat`（Flask 5858 / Vite 5173）路径**完整保留**；Docker 只是新增交付形态，不是替代品。
- 容器化**不改变任何现有 API、路由、端口与响应契约**；`5858` 与 `/api/health` 语义不变。
- **宿主 MySQL 与容器 MySQL 数据不互通**：容器用独立 `mysql-data` 卷并从 `Mysql/QTrader.sql` 初始化；要迁移须显式 `mysqldump` 导出后导入容器。
- **QMT 桥接代码不进镜像、不进编排**（§1 边界）。
- 业务数据（MySQL 表、Milvus 向量、日志）**一律落卷**，不得写进镜像层。

### 2.8 已知可疑行为

- 容器内 `server.host: 0.0.0.0` 与 `client/settings.yaml.example:18` 的「请勿改为非回环地址」表面冲突：靠宿主侧端口只绑 `127.0.0.1` 化解。`docker/settings.docker.yaml.example` 必须写明这一条，避免后人把端口映射改成 `5858:5858` 从而把无鉴权 API 暴露到局域网。
- MySQL 官方镜像的 init 脚本**只在数据卷为空时执行一次**：改 `Mysql/QTrader.sql` 后必须 `docker compose down -v` 重建，或手工执行增量 DDL，否则新表不出现。这是官方镜像的行为，不做「对齐」。

## 3. 验收标准

- [ ] `docker compose up -d --build` 一条命令起全栈；`docker compose ps` 显示 `app` / `mysql` / `etcd` / `minio` / `milvus` 五服务 `running`（`app`、`mysql`、`milvus` 为 `healthy`）——人工验证，原始输出落 `docs/2026-MM-DD-Docker部署验证报告.md`
- [ ] `curl.exe -s http://127.0.0.1:5858/api/health` 返回 `{"status":"ok",...}`（人工验证）
- [ ] **无 QMT 时**按 09-03 契约走 MySQL 兜底并跑通一次完整 Agent 对话：日K 响应带 `source="mysql"` / `stale=True`，对话 SSE 有正常回复（人工验证；兜底契约见 `spec/implemented (已实现)/09-03-QMT不可用时的MySQL兜底SPEC.md:58-79`，回归见 `tests/test_qmt_fallback.py`）
- [ ] **数据卷持久化验证**：`docker compose restart mysql milvus` 后 `SELECT COUNT(*) FROM trade_stock_daily` 行数与重启前一致、`kb_chunk` 向量检索仍命中（人工验证，命令与前后数字写进报告）
- **镜像检查**：历史验收的命令含本机凭据，公开版本已省略。
- [ ] **TA-Lib 在镜像内可用**：`docker run --rm --entrypoint python qtrader-app:local -c "import talib; print(talib.__version__)"` 打印版本号且退出码 0（验证 §4 风险 1 的缓解生效）
- [ ] **镜像体积达标**：`docker image inspect qtrader-app:local --format "{{.Size}}"` 换算后 ≤ 1.2 GB（验证 §4 风险 2 的上限）
- [ ] **QMT 不容器化的原因写进本 spec（§1）与根 `README.md`（新增「部署形态」小节）**，且 `grep -i qmt docker-compose.yml` 只命中 `QMT_HTTP_BASE_URL` 一项
- [ ] `tests/test_docker_config.py` 全绿（静态校验清单见下）
- [ ] `tests/test_rag_store.py` 全绿：89-spec 的用例改为参数化 fixture，`mysql` / `milvus` 两后端跑同一组用例（89-spec `:384`、`:441`）
- [ ] **RAG 切到 Milvus 后复测 89-spec 的 Recall@5 不劣化**：同一份 `tests/eval/rag/cases.json`（记 `data_version`）、同一真实 embedding provider，`provider=mysql` 与 `provider=milvus` 各跑一次 `.venv/Scripts/python -m tests.eval.rag.runner --mode hybrid_rerank`（89-spec `:358-369`），两次 `Recall@5` 差值 ≤ 1 个百分点；两条命令、`provider` 名与两次真值写进报告
- [ ] `docker compose down && docker compose up -d` 二次启动成功（幂等）
- [ ] 类型检查 + 测试全绿；行为不变的改动不得让既有测试变红（含 `tests/test_qmt_fallback.py`，以及 `tests/test_action_registration.py` 的 `EXPECTED_TOOL_COUNT` 保持 39 不变）
- [ ] 文档 / 示例已同步：`docs/2026-MM-DD-Docker部署验证报告.md`（含 compose 版本、镜像大小、启动耗时、验证日志）、`.env.example`、`client/settings.yaml.example` 补 `rag.vector_store` 段

**`tests/test_docker_config.py` 静态校验清单（逐条断言）**

1. `docker-compose.yml` 的服务集合恰好为 `app`、`mysql`、`etcd`、`minio`、`milvus` 五个
2. **编排内无 `redis`**：文件全文（大小写不敏感）不出现 `redis`
3. **无硬编码密钥**：口令、令牌和密钥通过环境变量注入。
4. **有数据卷**：顶层 `volumes:` 声明 ≥ 4 个 named volume；`mysql` 挂 `/var/lib/mysql`、`milvus` 挂 `/var/lib/milvus`
5. **QMT 不在编排内**：无 `qmt_collect` 构建上下文、无 `CY_QMT_API` 服务
6. `Dockerfile`：`FROM python:3.11-slim`；`COPY requirements.txt` 行号早于 `COPY . .`；含 `USER`（非 root）；含 `HEALTHCHECK` 且命令内含 `/api/health`
7. `.dockerignore`：包含 `.venv`、`client/logs`、`demo/**/*.pkl`、`__pycache__`、`.git`、`.mypy_cache`、`.pytest_cache`、`client/settings.yaml`、`qmt_collect/CY_QMT_API.py`
8. `mysql` init 挂载：`./Mysql/QTrader.sql` → `/docker-entrypoint-initdb.d/`
9. `.env.example` 存在、键名齐备，且不含真实凭据（同第 3 条口径）

## 4. 风险与前置依赖

- **前置依赖**：`Mysql/QTrader.sql`（42 张表，无 `CREATE DATABASE`）；09-03 MySQL 兜底（已实现）；89-spec 的 `VectorStore` 抽象与 `MySQLVectorStore`（**已落库**，`89-研报知识库RAG与向量检索SPEC.md:191-207`）；Docker Desktop 可用。
- **风险等级**：中
- **主要风险**
  1. **TA-Lib 在 `slim` 镜像的编译依赖（主要技术风险）**：`requirements.txt:81` 写的是 `TA-Lib>=0.6.0`，而**自带 C 库的官方 wheel 从 0.6.5 才有**；一旦解析落到 0.6.0–0.6.4，或目标平台无对应 wheel，pip 即转源码编译，缺 C 库时报 `ta-lib/ta_defs.h: No such file or directory`。
     → **缓解**：§2.2 的双路径——`--only-binary=TA-Lib` 优先命中自带 C 库的 wheel；编译兜底在 builder 阶段从源码装 C 库（`TA_LIB_C_VERSION=0.8.1` 固定），运行阶段只拷 `libta-lib.so*`；构建期失败即中断（不产出坏镜像），交付前用 §3 的 `import talib` 验证。
  2. **镜像体积过大**：`.venv` 822.1 MB、`client/ui` 384.8 MB、`demo` 246.6 MB、`client/logs` 57.9 MB（2026-10-16 实测）。
     → **缓解**：多阶段构建 + `.dockerignore` 全量排除；**`app` 镜像上限 1.2 GB**，超限即验收不通过。
  3. **Windows 上 Docker Desktop 的卷性能**：把 `F:\` 目录 bind mount 进 Linux 容器要跨 virtiofs/9p，I/O 慢于容器内卷，MySQL 初始化 42 表与 Milvus 段加载被拖慢。
     → **缓解**：MySQL / Milvus 数据一律用 **named volume**（落在 WSL2 ext4），只有 `client/logs` 与 `client/settings.yaml` 走 bind mount；判据：`up -d` 到 `app` healthy ≤ 180 s、MySQL 建完 42 表 ≤ 90 s，超时即记入报告并视为不通过。
  4. **Milvus standalone 资源占用**：`etcd` + `minio` + `milvus` 三容器常驻内存约 2 GB。
     → **缓解**：Milvus Lite 在 Windows 不受支持（`docs/2026-10-16-简历能力补齐SPEC修改方案.md:781` R4），只能走 standalone；compose 内给 `milvus` 设内存上限，并在报告里记录实测内存。
  5. **MySQL init 脚本只跑一次**：卷非空时改 `Mysql/QTrader.sql` 不生效（§2.8）。
     → **缓解**：报告与 `README.md` 写明「改 DDL 后 `docker compose down -v` 重建」的操作步骤。
- **缓解措施（总）**：容器化资产**全部是新增文件**，不动 `client/` 业务代码；RAG 后端默认 `mysql`，Milvus 为可选切换；先跑 §3 静态校验测试，再跑人工端到端。
- **回退**：**不装 Docker 也能跑**——RAG 走 MySQL 后端（`rag.vector_store.provider: mysql`）+ 本地进程（`start.bat`，Flask 5858 / Vite 5173）零改动可用；删掉 §2.1 的 5 个新文件即完全回到现状。
- **预计工作量**：2–3 人天（与方案 Phase 10 预估一致）。

## 5. 实现锚点（implemented 后填）

- 实现：`Dockerfile`、`.dockerignore`、`docker-compose.yml`、`.env.example`、（implemented 后填）
- 实现：`client/services/rag/vector_store.py::MilvusVectorStore`（**与 89-spec §5 的实现锚点同文件**，三个实现共处一处，见 `89-研报知识库RAG与向量检索SPEC.md:430`）、（implemented 后填）
- 实现：`client/services/rag/vector_store.py::get_vector_store` 的 `milvus` 分支（89-spec 文件，按 `rag.vector_store.provider` 装配）、（implemented 后填）
- 配置：`client/settings.yaml` 的 `rag.vector_store.provider` / `rag.vector_store.milvus_uri`（模板同步到 `client/settings.yaml.example` 与 `docker/settings.docker.yaml.example`）、（implemented 后填）
- 测试：`tests/test_docker_config.py`、`tests/test_rag_store.py`（参数化 fixture 覆盖 `mysql` / `milvus` 两后端）、（implemented 后填）
- 文档：`docs/2026-MM-DD-Docker部署验证报告.md`、根 `README.md`「部署形态」小节、（implemented 后填）

预计文件路径清单（实现时按此落地，不另起目录）：

```
Dockerfile
.dockerignore
docker-compose.yml
.env.example
docker/settings.docker.yaml.example            # 容器内 settings.yaml 模板（占位凭据 + 0.0.0.0 绑定注释）
client/services/rag/vector_store.py            # 补 MilvusVectorStore + 工厂 milvus 分支（89-spec 的文件）
tests/test_docker_config.py                    # 本 spec 新增
tests/test_rag_store.py                        # 89-spec 的文件，改参数化 fixture
docs/2026-MM-DD-Docker部署验证报告.md
docs/2026-MM-DD-Docker部署验证报告/            # compose ps 输出、镜像大小、启动耗时、验证日志
```

## 6. 兼容性影响

- **公共 import / API 路径**：无变化。`VectorStore` 协议与 `MySQLVectorStore` 由 89-spec 定义，本 spec 只新增 `MilvusVectorStore` 与工厂分支，`MySQLVectorStore` 行为不变。
- **端口**：`5858`（app）、`19530` / `9091`（Milvus）新增到宿主，三者均只绑 `127.0.0.1`；MySQL `3306` 不对宿主发布，`<MySQL安装目录>` 现有实例与端口占用不受影响。
- **依赖**：`requirements.txt` 新增 `pymilvus>=2.4,<2.5`（附注释：Milvus 后端专用，`provider: mysql` 时不 import）；Docker 构建依赖只存在于 `Dockerfile`，`.venv` 本地部署路径不受影响。
- **配置**：`client/settings.yaml` 新增 `rag.vector_store.provider` / `rag.vector_store.milvus_uri`（沿用 89-spec `:222-236` 的 `rag` 段，本 spec 不改键名），**默认值等价于当前行为**（`provider: mysql`）；未配置 `rag` 段时既有行为零变化；示例文件同步补段。
- **启动方式**：`start.bat` / `stop.bat` / `restart.bat` 保持不变；`docker compose` 是并列的第二条路径。
- **弃用**：无。

## 7. 变更记录

| 日期 | 改了什么 | 关联 issue / PR |
|---|---|---|
| 2026-10-16 | 初稿：Docker Compose 容器化（Flask + MySQL + Milvus；QMT 桥接不容器化） | 简历能力补齐 · 方案 Phase 10 |
| 2026-10-18 | **废弃（planned → deprecated，文件移入 `archived (已归档)/deprecated (废弃)/`）**：用户决策「该项目是自用，不需要部署」。本 spec 从未实现任何一行代码，仓库至今无 `Dockerfile` / `docker-compose.yml` / `.dockerignore`；原文保留，前置依赖核对与实测数据（重资产体积、Milvus 的 etcd+minio 依赖、`QTrader.sql` 无 `CREATE DATABASE`）可供将来真要交付时复用 | 用户决策：自用不部署 |
