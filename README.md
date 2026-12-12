# Intelligent Test Platform

一个面向 API、UI、功能场景、白盒变更分析与 CI 质量门禁的智能测试平台。后端采用 FastAPI + SQLAlchemy，前端是无需构建的静态 HTML/CSS/JavaScript；支持零外部依赖的 SQLite 演示，也可切换到 PostgreSQL、pgvector 与 MinIO。

> 本仓库的主应用位于 [`ai-test-agent/`](ai-test-agent/)。以下命令除特别说明外，均先进入该目录：
>
> ```bash
> cd ai-test-agent
> ```

## 1. 功能概览

- **API 测试**：OpenAPI 解析、用例生成与导入导出、环境/鉴权/变量、前置脚本、请求执行、断言和证据留存。
- **UI 测试**：页面与元素资产管理、脚本录制/编辑、Playwright 执行、登录态、截图/视频、套件与 CI 混合回归。
- **功能与需求测试**：需求解析、场景生成、独立评审、修订回环、需求—用例—运行追溯矩阵。
- **白盒与 Agent 流程**：Git diff 影响面分析、代码审查、单测生成、失败分类、Orchestrator/Harness 状态机与人工审批。
- **知识检索**：Markdown/PDF/Word 导入、父子分片、TF-IDF/Embedding、DB/Chroma/pgvector 后端与 RAG 问答。
- **调度与 CI**：定时调度、Webhook、服务 Token、API/UI 混合套件、重试与租约恢复、质量门禁、JUnit 和 PR 反馈。
- **平台能力**：项目与成员 RBAC、访问/刷新 Token、证据下载、审计、数据清理和运行指标。

未配置 LLM Key 时使用确定性 Mock，便于本地演示和离线验收；配置 OpenAI 兼容接口后使用真实模型。

## 2. 架构设计

### 2.1 运行时结构

```text
浏览器 / CI Runner / Webhook
            │
            ▼
FastAPI（web/app.py）
  ├── REST API + /api/auth + RBAC
  ├── 静态前端（frontend/）
  ├── API/UI 资产与执行编排
  ├── 调度器、CI runner、报告与质量门禁
  └── 进程内任务队列 / ThreadPoolExecutor
            │
            ├── SQLAlchemy → SQLite（默认）或 PostgreSQL
            ├── 本地证据目录或 MinIO
            ├── 向量检索 → DB / Chroma / pgvector
            └── 执行边界
                 ├── HTTP 请求、pytest、Git/白盒工具
                 └── Node UI Service（Express + Playwright/Midscene）
```

一次测试运行的主要链路：

1. API 路由校验项目权限、输入、资产版本和质量策略。
2. 执行层创建 `AssetRun`/CI Run，解析环境、变量、鉴权、setup 与重试策略。
3. API 执行器或 UI 编排器运行用例；异常、blocked、skip、失败和重试分别归一化。
4. 对响应、证据和元数据进行脱敏及严格 JSON 校验，再持久化结果与产物索引。
5. 质量门禁根据最后一次有效尝试计算通过数、失败数、跳过数、通过率和退出码；JUnit/PR 反馈读取同一批结果。
6. 调度/CI 的租约、owner fence 与 stale recovery 防止过期 worker 覆盖新的执行权。

### 2.2 目录职责

```text
ai-test-agent/
├── web/                 # FastAPI、ORM、执行编排、调度、鉴权、存储与 CI 服务
│   ├── routers/         # 按业务域拆分的 API 路由
│   ├── models.py        # 项目、资产、运行、CI、调度、知识等 ORM 模型
│   ├── execution.py     # 运行元数据、脱敏、严格 JSON 与质量门禁
│   └── runner.py        # 后台任务及 demo 被测服务生命周期
├── agents/              # Orchestrator、API/UI/功能/安全/白盒 Agent
├── harness/             # 状态机、产物契约、护栏和审批
├── knowledge/           # 文档解析、分片、RAG、向量存储与追溯
├── ci/                  # 门禁策略、CI runner、JUnit、Webhook、PR 反馈
├── adapters/            # Python / JavaScript / TypeScript / Go 适配器
├── ui_service/          # Node UI 执行服务与 Playwright runner
├── frontend/            # 无构建步骤的管理控制台
├── scripts/             # SQLite → PostgreSQL 迁移与运维脚本
├── tools/               # 独立验收脚本和测试样本
├── data/                # 运行时数据库、证据与词表（不入库）
├── Dockerfile
└── docker-compose.yml   # PostgreSQL/pgvector + MinIO
```

### 2.3 数据与一致性

- 启动时自动 `create_all`，并以幂等方式补充历史库缺失列、索引和 PG 外键；这不是完整的版本化迁移系统，升级重要数据前仍应备份。
- SQLite 适合单机、演示和单实例调度；指定并发、租约接管和多实例调度验证使用 PostgreSQL。
- 后台 Web 任务队列是进程内实现。即使 PostgreSQL 调度器支持租约与并发，也不应据此把整个 Web 服务直接扩成多副本；多副本部署还需外置/共享任务队列和统一的 Token、密钥及存储配置。
- 数据库保存用例、运行、证据索引和 Token 哈希；截图、视频、JUnit 等文件进入本地存储或 MinIO。
- 历史已经落库的敏感文本不会因后续新增脱敏逻辑而自动清除。

## 3. 本地快速开始

### 3.1 环境要求

- Python 3.11+（镜像使用 3.12）
- macOS/Linux；Windows 需自行调整 shell 命令
- 可选：Node.js 20+，用于真实浏览器 UI 执行
- 可选：Docker + Docker Compose，用于 PostgreSQL/pgvector 和 MinIO

### 3.2 安装并启动

```bash
cd ai-test-agent
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt

# 建议安装：用于加密浏览器登录态；未安装时会退化为非加密强度的兼容实现
pip install 'cryptography>=42'

# 可选：使用 Mock LLM、关闭后台调度线程，仅启动本地 Web
export AI_TEST_LLM_MODEL=mock
export AI_TEST_DISABLE_SCHEDULER=1

python -m uvicorn web.app:app --host 127.0.0.1 --port 8000
```

打开：

- 控制台：<http://127.0.0.1:8000>
- 健康检查：<http://127.0.0.1:8000/api/health>
- OpenAPI 文档：<http://127.0.0.1:8000/docs>（若部署环境关闭 docs，以应用配置为准）

首次启动自动创建 SQLite 数据库 `data/app.db`。内置演示账号为 `admin`、`qa`、`developer`、`viewer`，默认密码均为 `123456`。非本机部署前必须通过 `DEMO_PASSWORD` 修改；这些账号是演示身份体系，不等同于完整的企业用户目录/SSO。

### 3.3 第一个 API 演示

另开终端，启动内置被测 API：

```bash
cd ai-test-agent
source .venv/bin/activate
python -m uvicorn examples.demo_api:app --host 127.0.0.1 --port 8100
```

然后在控制台新建项目/环境，将 Base URL 配为 `http://127.0.0.1:8100`，或导入 `examples/openapi_demo.yaml`。也可以运行非 Web 的 Agent 演示：

```bash
python demo.py --api
python demo.py --functional
python demo.py --orchestrator
```

`demo.py --ui`、`--whitebox` 分别用于 UI 与白盒流程；白盒示例仓库若未初始化，需按脚本提示准备 Git 仓库。

## 4. UI 浏览器执行

仅运行 API/功能/白盒任务时不需要 Node 服务。需要真实 Playwright UI 回放时：

```bash
cd ai-test-agent/ui_service
npm install
npx playwright install chromium

# 单独启动（默认端口 8399）
npm start
```

回到 `ai-test-agent`，按需配置：

```bash
export AI_TEST_UI_SERVICE_URL=http://127.0.0.1:8399
```

部分后台任务在检测到 `ui_service/node_modules` 时也会尝试自动拉起 Node 服务；独立启动更便于查看日志。Firefox/WebKit 需另行执行 `npx playwright install firefox webkit`，未安装浏览器时相关用例不能算作真实浏览器通过。

生产或长期运行环境还应固定登录态加密密钥：

```bash
export AI_TEST_SCRIPT_SECRET='替换为足够长的随机密钥'
```

未设置时使用进程内随机密钥，重启后旧登录态密文不可解密；更换该密钥也会导致旧密文无法解密。

## 5. 配置项

配置优先级为环境变量、`ai-test-agent/.env`、代码默认值。不要把真实 Key、数据库密码或 `.env` 提交到 Git。

| 变量 | 用途/默认值 |
| --- | --- |
| `DATABASE_URL` | 未设置时使用 `sqlite:///ai-test-agent/data/app.db`；PG 示例见下文 |
| `DEMO_PASSWORD` | 四个内置账号的统一初始密码，默认 `123456` |
| `AUTH_ACCESS_TTL` | Access Token 有效期秒数，默认 `900` |
| `AUTH_REFRESH_TTL` | Refresh Token 有效期秒数，默认 `604800` |
| `AI_TEST_LLM_API_KEY` | 主模型 Key；为空时使用 Mock |
| `AI_TEST_LLM_BASE_URL` | OpenAI 兼容接口地址 |
| `AI_TEST_LLM_MODEL` | 主模型名称；离线可设为 `mock` |
| `AI_TEST_REVIEW_API_KEY` / `AI_TEST_REVIEW_BASE_URL` / `AI_TEST_REVIEW_MODEL` | 独立评审模型；不完整时回退主模型 |
| `AI_TEST_EMBEDDING_API_KEY` | 可选 Embedding Key；未配置时使用本地 TF-IDF |
| `AI_TEST_STORAGE_DIR` | 本地证据根目录，默认 `data/storage` |
| `AI_TEST_ARTIFACTS` | Agent 产物目录；通常与 `AI_TEST_STORAGE_DIR` 分开或显式统一规划 |
| `AI_TEST_SCRIPT_SECRET` | 浏览器 storage state 等敏感数据的加密密钥 |
| `AI_TEST_UI_SERVICE_URL` | UI Node 服务地址，默认 `http://127.0.0.1:8399` |
| `AI_TEST_VECTOR_STORE` | `auto` / `db` / `chroma` / `pgvector` |
| `AI_TEST_VECTOR_STORE_DIR` | Chroma 持久化目录 |
| `AI_TEST_DISABLE_SCHEDULER` | 设为 `1` 关闭调度线程，离线测试常用 |
| `AI_TEST_SCHEDULER_TICK` | 调度轮询间隔秒数，默认 `60` |
| `AI_TEST_WEBHOOK_SECRET` | Webhook 签名密钥；暴露 Webhook 时应配置 |
| `MINIO_ENDPOINT` | 设置后启用 MinIO；不设置则使用本地存储 |
| `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` / `MINIO_BUCKET` | MinIO 凭据与桶，默认 `minioadmin` / `minioadmin` / `ai-test` |

调度器仅建议在确认部署模型的单个 Web 实例中自动启动。PostgreSQL 多实例调度验证与 Web 多副本不是同一件事。

## 6. PostgreSQL、pgvector 与 MinIO

### 6.1 启动基础设施

```bash
cd ai-test-agent
docker compose up -d postgres minio
```

Compose 将 PostgreSQL 映射到宿主机 **5434**，MinIO API/控制台分别为 **9000/9001**，默认仅适合本地开发：

```bash
export DATABASE_URL='postgresql+psycopg://ai_test:ai_test@127.0.0.1:5434/ai_test'
export MINIO_ENDPOINT='127.0.0.1:9000'
export MINIO_ACCESS_KEY='minioadmin'
export MINIO_SECRET_KEY='minioadmin'
export DEMO_PASSWORD='请替换为强密码'
export AI_TEST_SCRIPT_SECRET='请替换为稳定随机密钥'

python -m uvicorn web.app:app --host 0.0.0.0 --port 8000
```

数据库驱动使用 `psycopg`（psycopg3）。应用启动时会尝试创建 pgvector 扩展；数据库账号需要相应权限，或由管理员提前执行 `CREATE EXTENSION IF NOT EXISTS vector;`。

### 6.2 从 SQLite 迁移

先备份源数据库，并确认 `DATABASE_URL` 指向目标 PG：

```bash
# 默认读取 data/app.db；可用脚本参数/环境变量指定源库，先查看脚本 --help
python scripts/migrate_sqlite_to_pg.py --help
python scripts/migrate_sqlite_to_pg.py
```

迁移脚本不会覆盖目标表已有数据，并会逐表核对行数及规范化内容摘要；如发现不一致会失败，而不是静默丢数据。它仍不等同于停机、增量、可回滚的完整生产迁移。正式升级前请先备份，并在副本上演练、核对外键和证据文件。

### 6.3 向量后端

`AI_TEST_VECTOR_STORE=auto` 时，PG 会优先尝试 pgvector；Chroma 需额外安装依赖：

```bash
pip install chromadb
```

切换后端或重建本地 TF-IDF 词表后，可从数据库内容重建向量。具体词表路径、维度和重建约束见 `knowledge/vectorstore.py`；不要在未备份的情况下删除词表或向量表。

## 7. Docker 与 Kubernetes

### 7.1 构建应用镜像

```bash
cd ai-test-agent
docker build -t intelligent-test:local .
docker run --rm -p 8000:8000 \
  -e DEMO_PASSWORD='change-me' \
  -e AI_TEST_SCRIPT_SECRET='change-me-too' \
  -v "$PWD/data:/app/data" \
  intelligent-test:local
```

使用宿主机 PostgreSQL/MinIO 时，容器内的 `127.0.0.1` 不是宿主机；请改用可达地址或同一 Docker 网络。镜像不包含 Node UI 服务和浏览器，需要 UI 执行时应另外构建/部署该服务，或在执行机上安装 Node 与 Playwright。

### 7.2 Kubernetes

仓库根目录的 `k8s/base/` 提供单副本 Deployment、PostgreSQL、PVC 和 Service 示例：

```bash
kubectl apply -k k8s/base
```

其中镜像地址、StorageClass、域名、Secret、节点亲和和 overlay 需要按实际环境调整。清单中的 `itest-pg-secret`、`itest-llm-secret`、`itest-auth-secret`、镜像拉取 Secret 需另行创建，不要把真实凭据写入 Git。该示例不是已完成的高可用生产方案。

## 8. CI/CD 接入

1. 在平台创建项目、API/UI 资产、环境和质量策略。
2. 通过平台的 CI 服务 Token 接口创建仅含所需 scope 的 Token，明文只在创建时返回。
3. 在 CI Runner 中配置：

```bash
export AI_TEST_BASE_URL='https://your-test-platform.example.com'
export AI_TEST_CI_TOKEN='<CI_SERVICE_TOKEN>'
export AI_TEST_TRIGGER_FILE="$PWD/ci-trigger.json"
export AI_TEST_JUNIT="$PWD/test-results/junit.xml"
export AI_TEST_FEEDBACK=runner   # 由 Runner 持有 GitHub Token 并回写 PR
bash ci/examples/ci_curl.sh
```

触发文件示例：

```json
{
  "project_id": 1,
  "case_ids": [101],
  "suite_ids": [],
  "ui_case_ids": [],
  "ui_suite_ids": [201],
  "environment_id": 3,
  "browser": "chromium",
  "trace": "retain-on-failure",
  "retry": {
    "max_attempts": 2,
    "ui_infrastructure": true,
    "backoff_seconds": 1
  },
  "gate": {
    "min_pass_rate": 100,
    "max_failed": 0
  }
}
```

脚本退出码约定：

| 退出码 | 含义 |
| --- | --- |
| `0` | 质量门禁通过 |
| `1` | 测试质量不达标 |
| `2` | 执行 error/blocked 等异常 |
| `3` | 等待超时 |
| `4` | 配置或空结果 |
| `5` | CI 协议、等待或 PR 反馈异常 |

GitHub Actions 模板见 `ai-test-agent/ci/examples/ci-workflow.yml`。真实 GitHub/GitLab、云端 Actions、SMTP/MCP、外部 IM 和付费模型需要使用自己的账号与网络配置验证，本仓库的本地验收不代表这些外部服务已经联通。

## 9. 验证与验收

```bash
cd ai-test-agent
python -m compileall -q agents ci core eval knowledge scripts web tools
bash -n ci/examples/ci_curl.sh

# 单项验收；默认使用独立临时 SQLite，不要让测试写入 data/app.db
python tools/verify_execution_contract.py
python tools/verify_p1_ci_protocol.py
python tools/verify_p2_review_r38.py
```

许多 `verify_*.py` 会启动 TestClient、模拟服务或故障注入，并自行设置临时数据库。连接 PostgreSQL 验收时，应显式使用**全新的独立测试库**：

```bash
export DATABASE_URL='postgresql+psycopg://postgres@127.0.0.1:55450/your_new_test_db'
export AI_TEST_VERIFY_DATABASE_URL="$DATABASE_URL"
export AI_TEST_DISABLE_SCHEDULER=1
python tools/verify_p2_review_r38.py
```

不要对开发库或生产库运行会删除项目、清理数据或注入故障的验收脚本。浏览器相关脚本还要求本机存在匹配的 Chrome/Chromium 与驱动；SKIP、缺少浏览器或使用 fake UI boundary 均不能等同于真实端到端浏览器通过。

## 10. 安全与生产注意事项

- 立即修改默认演示密码；通过 HTTPS 暴露服务，并在可信网关或 SSO 后部署。
- 妥善保管 LLM Key、CI Token、Webhook Secret、数据库密码、MinIO 凭据和 `AI_TEST_SCRIPT_SECRET`。
- 测试环境变量、请求头、脚本和证据可能包含业务秘密；不要将真实生产秘密导入演示库或提交到仓库。
- 持续数据库故障可能导致运行终态和错误证据无法写入，需要依赖日志、告警和 stale recovery 做人工核查。
- 未完成的外部能力与规模验证包括：真实云 CI/PR 回写、付费 LLM、SMTP/MCP/IM 云、Firefox/WebKit、Chroma 实库、生产级性能与高可用。部署前应按自己的业务链路重新进行端到端验证。
