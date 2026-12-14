# Video Evidence Agent

**面向课程视频的证据检索与可恢复分析后端。**

上传视频或导入带时间范围的 ASR/OCR 文本，提交分析目标，获得能够追溯到原始片段的结论。使用 Python、FastAPI、Celery、LangGraph、SQLAlchemy、PostgreSQL、Redis、Qdrant 和 MinIO。

这是一个从业务需求出发的 Python 独立实现，设计参考 [DOVideo-AI](https://github.com/Xiaoc7r/DOVideo-AI)。当前版本是可运行的后端初版，提供 Swagger 接口；学习、演示和二次开发均从明确的能力边界开始。

## 可以运行什么

| 能力 | v0.1 行为 |
| --- | --- |
| 离线演示 | 不需要密钥，导入人工编写的课程片段，完成任务、引用和恢复链路；结果明确标注为原文摘录 |
| 真实视频接入 | 流式上传、服务端 SHA-256 去重、FFprobe 校验、60 秒音频切片、OpenAI-compatible ASR；可选定时抽帧和 Tesseract OCR |
| 任务驱动检索 | 局部问题用 BM25；全局总结逐章节处理；比较问题拆成多个查询，再用 RRF 融合 |
| 可选语义召回 | 对原始证据生成 Embedding 并写入 Qdrant；不可用时显式记录词法降级 |
| 证据校验 | 服务端生成稳定 evidence ID；未知引用前置拒绝；原文匹配、数字检查和模型逐条审核分层处理 |
| 局部修复 | 保留已通过结论，失败结论最多补证、修复一次；仍不支持的内容从已确认结论中排除 |
| 可靠任务 | 事务 Outbox、任务认领、续租、失效 Worker 写入拦截、检查点恢复、取消与显式重试 |
| 进度 | SSE 发送当前状态快照；重连后查询最新状态，不提供历史事件逐条重放 |

**有引用表示来源可追溯。**模型审核通过仍可能误判，ASR/OCR 与视频本身也可能错误。`SUPPORTED` 仅表示当前检查认为原始证据支持该结论，不是现实世界事实认证。

## 五分钟离线启动

需要 Python 3.12 或 3.13。先进入仓库根目录：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.lock
pip install --no-deps -e .
cp .env.example .env
video-evidence demo
video-evidence evaluate
```

`demo` 自动执行数据库迁移，使用本地 SQLite 和文件存储，输出带引用的 JSON。素材是 `examples/course.json` 中的人工编写文本，不会假装分析了真实视频。`evaluate` 验证六个合成检索和路由样例，结果不能推算为真实视频准确率。

运行 API 与本地 Worker，分别开启两个终端：

```bash
# 终端一：先初始化数据库，再启动接口
video-evidence init-db
uvicorn video_evidence.api:app --host 127.0.0.1 --port 8000

# 终端二：持续扫描持久化任务
video-evidence worker
```

访问 <http://127.0.0.1:8000/docs>，点击 Authorize，填入 `.env` 中的 `API_KEY`。默认 `local-development-key` 只供本机开发。

```bash
curl -H 'Authorization: Bearer local-development-key' \
  -H 'Content-Type: application/json' \
  --data-binary @examples/course.json \
  http://127.0.0.1:8000/v1/videos/import
```

将响应中的视频 ID 替换进下面的 URL：

```bash
curl -H 'Authorization: Bearer local-development-key' \
  -H 'Content-Type: application/json' \
  -d '{"goal":"比较栈和队列的规则","mode":"auto"}' \
  http://127.0.0.1:8000/v1/videos/VIDEO_ID/analyses
```

接口立即返回持久化的任务 ID。使用 `GET /v1/jobs/JOB_ID` 查询结果，或订阅 `GET /v1/jobs/JOB_ID/events`。SSE 需要 Authorization Header，可使用 `fetch` 流式读取或 `curl -N`。

## Docker 服务栈

需要 Docker Engine 与 Compose v2：

```bash
cp .env.example .env
docker compose up --build -d --wait
docker compose exec -T api python scripts/stack_smoke.py
```

该配置启动 PostgreSQL、Redis、MinIO、迁移任务、API、Celery Worker 和 Beat。API 仅映射到本机 `127.0.0.1:8000`，MinIO 控制台为 `127.0.0.1:9001`；其余服务使用容器网络。Compose 会覆盖数据库、Redis 与存储地址，统一使用 PostgreSQL 和 MinIO。

MinIO 从官方固定 Git 修订构建，避免依赖已经拒绝匿名拉取的发布镜像。首次构建需要下载 Go 模块并编译，耗时取决于网络与机器；后续复用 Docker 缓存。该独立服务遵循 MinIO 自身的许可证。

`stack_smoke.py` 通过真实服务验证持久投递、异步终态、SSE 和对象存储往返，模型使用明确的离线摘录模式。它不访问付费模型。

```bash
docker compose logs -f worker beat
docker compose down        # 保留数据卷
# docker compose down -v   # 明确需要清空本地演示数据时才执行
```

## 使用真实模型和视频

修改 `.env` 后重建/重启 API、Worker 和 Beat，使它们使用相同配置：

```dotenv
PROVIDER=openai
MODEL_BASE_URL=https://your-compatible-provider.example/v1
MODEL_API_KEY=your-own-key
MODEL_NAME=your-chat-model
ASR_MODEL=your-transcription-model
OCR_ENABLED=true
```

服务商必须支持 `/chat/completions`、JSON object 输出与 `/audio/transcriptions`。ASR、Embedding 和对话服务当前共用一个 Base URL 和密钥；不同服务商适配是后续扩展点。本地运行视频链路需自行安装 FFmpeg、FFprobe、Tesseract 及 `chi_sim`、`eng` 语言包，Docker 镜像已经安装。

```bash
curl -H 'Authorization: Bearer local-development-key' \
  -F 'file=@/absolute/path/course.mp4' \
  http://127.0.0.1:8000/v1/videos/upload
```

随后对返回的视频 ID 提交分析目标。真实调用会计费，项目不会自动读取其他应用的模型密钥。不要把 `.env`、真实视频或个人转录提交到 Git。

启用可选 Qdrant 路径：

```dotenv
DENSE_ENABLED=true
EMBEDDING_MODEL=your-embedding-model
EMBEDDING_REVISION=v1
```

```bash
docker compose --profile dense up --build -d --wait
```

初版 Dense 适配器面向不超过 256 条原始证据的单视频案例，每次查询会重新生成并 upsert 向量，超出范围会明确降级；持久向量构建任务和批量 Embedding 缓存列在路线图中。默认词法路径支持更大导入集，中文采用确定性的双字切分，专业术语和多语言效果需要真实数据验证。

## 系统如何执行

```mermaid
flowchart TD
  A[FastAPI 受理] --> B[(PostgreSQL: Job + Outbox)]
  B --> C[Beat 扫描与 Celery 投递]
  C --> D[Worker 原子认领 + 执行令牌]
  D --> E[媒体处理与部分转写恢复]
  E --> F[LangGraph: 目标范围与任务规划]
  F --> G[证据检索 / 全章节处理]
  G --> H[分批生成原子结论]
  H --> I[规则检查 + Claim 级审核]
  I -->|未通过，最多一次| J[局部补证与修复]
  J --> K[再审核]
  I -->|通过| L[保存结果]
  K --> L
  L --> M[SSE 最新状态]
```

LangGraph 负责节点和分支。SQL 中的节点输出检查点负责恢复：重试重新进入图，但已完成节点直接读取持久产物，不重复模型调用。这里没有把内存 Checkpointer 描述为持久恢复，也没有依赖 LangGraph 私有接口。

任务身份为 `(video_id, goal + mode, execution_revision)`。执行版本包含模型、Prompt/工作流修订、检索配置及媒体流水线版本。相同请求返回已有任务；失败或取消的任务可用 `POST /v1/jobs/JOB_ID/retry` 显式恢复。重试保留累计调用预算与已完成节点。变更 Prompt 时应增加 `WORKFLOW_REVISION`，变更识别配置时增加 `PIPELINE_REVISION`，更换同名 Embedding 模型权重时增加 `EMBEDDING_REVISION`。

所有写入需要仍有效的租约令牌。旧 Worker 在取消或被接管后无法保存检查点及终态。任务投递采用至少一次语义；数据库事务和约束保证本地状态边界，第三方请求超时后是否已经扣费仍需核对供应商账单。

## 验证

```bash
ruff check .
ruff format --check .
pytest -q --cov=video_evidence --cov-report=term-missing
video-evidence demo
video-evidence evaluate
```

测试覆盖事务回滚、并发重复提交与认领、执行身份失效、取消、预算、Checkpoint 恢复、引用越界、审核记录缺失、数字变化、无答案拒答，以及 API/SSE 协议。原生媒体测试使用实际 FFmpeg 和固定 ASR 响应；缺少 FFmpeg 时明确跳过。CI 在 Linux 的 Python 3.12/3.13 上运行测试，并单独执行 Docker 服务栈检查。

当前仓库没有真实用户视频的质量基准，也没有生产吞吐指标。参见 [评测计划](docs/evaluation.md) 和 [架构取舍](docs/architecture.md)。

## 当前范围与下一步

当前是单所有者 API Key 模型。公开部署前需要加入用户身份、资源归属检查、上传并发/请求体限制和账号级费用额度。`ENVIRONMENT=production` 会要求至少 32 字符的随机 API Key，但不等于已经实现多租户。

视频上传当前为单次流式请求，可在中断后重传整个文件；分片断点续传、浏览器工作台、跨视频对照、关键帧长期存储与证据播放均属于后续开发。OCR 目前按时间保底采样，尚未加入场景检测与 dHash。媒体部分完成结果持久化到 SQL；静音片段的完成标记在当前任务检查点中保存。

预算同时限制任务期限、外部调用次数和保守估算 Token。Token 预估使用字符数上界近似，并非特定模型的精确 tokenizer；累计调用数也包含 ASR 和 Embedding。没有把这些限制表述为完整人民币/美元费用上限。全局总结超过 120 条原子结论时明确失败，需缩小目标或调整设计。

建议按 [路线图](docs/roadmap.md) 继续完成三个可量化的个人贡献：任务驱动检索、逐条证据修复、真实视频评测。真实实验完成后再填写效果数字。

## 来源与许可证

业务思路参考 [Xiaoc7r/DOVideo-AI](https://github.com/Xiaoc7r/DOVideo-AI)，本仓库使用 Python 重新实现，未复制其 Java/Vue 源码。原项目的成绩、用户数、Stars 与性能数字不属于本项目。没有将受密码保护的飞书文档、会话信息或分享密码纳入仓库。

本项目采用 [MIT License](LICENSE)。初始实现使用 AI 编程辅助，能力以代码、测试及可复现运行结果为准。
