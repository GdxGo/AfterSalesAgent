# 电商售后工单 Agent

`v0.4.0` · Python / FastAPI / LangGraph / PostgreSQL / Docker Compose

客户可以查询订单、退款进度和资格，也可以在多轮对话中申请全额退款。默认采用 **ReAct 与确定性工作流结合** 的方案。简单查询直接读库，复杂请求由 DeepSeek 根据工具结果选择下一步。用户确认后，后端创建待审核申请，客服审批和 Worker 模拟支付各自独立执行。

- [对话架构与可运行的 PowerShell 示例](docs/assistant.md)
- [真实模型对照实验与失败分析](docs/architecture-results.md) · [28 个合成对话场景](evaluations/dialogues.py)
- [两分钟演示视频](docs/demo.mp4)（基于实际 HTTP 与 Docker 故障验收记录）
- [原退款工作流测试报告](docs/final-test-report.md)
- [30 条人工标注评测工单](evaluations/cases.json)

```mermaid
flowchart TD
    A[客户发消息] --> B{是否命中简单查询}
    B -->|是| S[直接查库并返回]
    B -->|否| C[DeepSeek 决策]
    C -->|查询| D[后端校验权限并执行工具]
    D -->|返回观察结果| C
    C -->|回答或追问| E[渲染已核实的信息]
    C -->|办理退款| P[校验资格并生成确认单]
    P -->|用户独立确认| F[复核并提交待审核申请]
    F --> G{客服审批}
    G -->|拒绝| H[拒绝状态]
    G -->|批准| I[同事务入队]
    I --> J[Worker 领取租约]
    J --> K[按固定幂等键提交模拟支付]
    K --> L[事务写入回执和审计]
    J -->|超时或中断| M[退避或租约到期]
    M --> J
```

## 三组真实模型对照

28 个合成场景各跑两轮，三组共享订单、权限和用户确认流程。严格通过次数为固定流程 51/56、逐步 ReAct 54/56、混合方案 56/56。允许额外的正确读取后，后两组均为 56/56。混合方案相对逐步 ReAct 将模型调用从 128 次降至 80 次，Token 总数减少 39.2%。固定流程延迟最低。以上仅为本次开发集结果，详见[实验设计、逐例数据和局限](docs/architecture-results.md)。

## 在 Windows 本地运行

需要 Python 3.12–3.14 和 `uv`。以下命令在项目根目录执行，使用独立 `.venv` 和项目目录内的 SQLite 数据库。

```powershell
Set-Location D:\AfterSalesAgent
uv sync --locked
uv run --locked alembic upgrade head
uv run --locked python -m aftersales.seed
$env:AFTERSALES_ENABLE_DEMO_AUTH = 'true'
uv run --locked uvicorn aftersales.api:create_app --factory
```

打开 [Swagger UI](http://127.0.0.1:8000/docs)，点击 **Authorize** 并输入演示令牌（无需输入 `Bearer`）。`GET /health` 可检查数据库是否可连接。

在另一个 PowerShell 窗口启动 Worker。本地 API 和 Worker 从同一个项目根目录启动，并使用同一个数据库地址。

```powershell
Set-Location D:\AfterSalesAgent
uv run --locked python -m aftersales.worker
```

## 在 Docker Compose 中运行

启动以下命令后，Compose 会等待 PostgreSQL 通过健康检查，由 `migrate` 服务执行迁移并导入演示订单，然后启动 API 和 Worker。`docker compose ps --all` 中的 `migrate` 成功退出是正常状态。数据库使用命名卷持久化，API 通过本机 `127.0.0.1:8000` 访问。两种启动方式使用同一端口，请一次选一种。

```powershell
docker compose up --build
```

从 `0.3.0` 或更早版本升级已有数据库时，先停止旧 API 与 Worker，再启动新版。新版迁移会用已有退款回执生成对应的模拟支付流水。

已安装 PostgreSQL 时，可在运行迁移、导入数据、启动 API 前设置 `AFTERSALES_DATABASE_URL`。URL 使用 `postgresql+psycopg://用户名:密码@主机:端口/数据库` 格式。

## 演示入口

推荐从 `POST /assistant/sessions` 开始。按[对话示例](docs/assistant.md)用 `--env-file .env` 启动 API 可启用模型。未配置密钥时，默认混合模式可回答“DEMO-1001 可以退款吗？”等简单查询。复杂请求需要模型，调用异常会停止本轮操作。

### 原有退款流程

下面的 `/refund-intake` 为明确办理退款的兼容入口，信息齐全时直接提交申请。请将一般的咨询消息发送到对话入口。

| 令牌 | 能力 |
| --- | --- |
| `demo-alice` | Alice 的订单查询、工单和退款申请 |
| `demo-bob` | Bob 的订单查询、工单和退款申请 |
| `demo-support` | 跨客户查询、工单分流、退款审批和模拟执行、审计查询 |

演示鉴权默认关闭。上述令牌和 Compose 中的数据库密码用于本机演示。

1. 用 `demo-alice` 授权，向 `POST /refund-intake` 发送 `{"message":"到货时破损，我想退款"}`。预期收到 `needs_information` 和补问，并返回已提取的 `draft`。
2. 把上一轮的 `draft` 连同订单号发给同一接口。预期返回 `201`，包含订单、签收状态、工单和处于 `pending_review` 的退款申请。记下工单和退款申请的两个 `id`。

   ```json
   {"message":"DEMO-1001", "draft":{"order_id":null,"reason":"到货时破损"}}
   ```

3. 切换到 `demo-support`，向 `POST /refund-requests/{refund_id}/decision` 提交审批。拒绝时使用 `reject`。

   ```json
   {"decision": "approve", "reason": "已核对订单与商品破损凭证"}
   ```

4. 审批通过时任务已在同一事务中入队。用 `GET /refund-requests/{refund_id}/job` 查询任务状态。成功后，客户可用 `GET /refund-requests/{refund_id}/execution` 获取 `SIM-<id>` 回执。
5. 客服可用 `GET /refund-requests/{refund_id}/payment` 查模拟流水，用 `GET /tickets/{ticket_id}/audit-events` 查审计。完成后工单状态为 `refunded`。

Swagger 也支持逐步调用 `GET /orders/{order_id}`、`POST /tickets` 和 `POST /tickets/{ticket_id}/refund-requests`。客服可用 `POST /tickets/{ticket_id}/triage` 对自由填写的工单做诉求分类。

演示业务规则使用签收后 7 天（含第 7 天整），金额由服务端从订单读取，以分存储。同一订单只允许一条退款申请，重复、超期或未签收均返回 `409`，响应的 `detail.code` 可区分原因。工单或退款申请与各自的审计记录在同一事务内写入。

`DEMO-1002` 可演示超期，`DEMO-1003` 可演示未签收。退款申请由客户提交，审批与拒绝由客服发起。

种子命令可重复执行，已存在订单的签收日期会保留。若演示订单已超期或已申请过退款，可设置 `$env:AFTERSALES_DATABASE_URL = 'sqlite:///aftersales-fresh.db'`，然后对新的演示库重新执行迁移、种子命令和启动命令。

## 异步任务状态和恢复

| 状态 | 说明 |
| --- | --- |
| `queued` | 等待领取，或等待 `run_after` 指定的重试时间 |
| `running` | 已领取，`lease_until` 表示 30 秒租约的到期时间 |
| `succeeded` | 已生成模拟回执，可通过执行记录接口查询 |
| `failed` | 三次尝试已用尽，或审批校验拒绝执行。客服可用 `POST /refund-requests/{refund_id}/job/retry` 重新入队 |

普通支付错误在第 1、2 次失败后分别等待 2、4 秒重试。Worker 停在 `running` 时，后续 Worker 可在租约到期后重新领取。每笔申请使用 `refund:<refund_id>` 作为固定幂等键。模拟支付在独立事务写入流水，同一键的重试复用既有结果。任务完成、退款状态、工单状态、回执和执行审计另在一个事务内提交。

支付已确认时，即使达到三次尝试上限，新 Worker 仍能补写回执。最后一次尝试中如果遇到本地暂时性写入错误，系统还会重试一次补写。持续无法补写时，客服可发起手动重试。两种补写都会复用已确认的流水。

同一退款申请只对应一条任务。升级前已审批的申请可通过 `POST /refund-requests/{refund_id}/job` 手动入队。原同步接口 `POST /refund-requests/{refund_id}/execute` 复用同一个支付幂等键，并在执行成功时同步完成任务。PostgreSQL Worker 领取任务时会跳过其他事务锁定的行。[PostgreSQL 锁定子句](https://www.postgresql.org/docs/16/sql-select.html#SQL-FOR-UPDATE-SHARE)

## 配置 DeepSeek 分类

默认使用离线关键词分类。启动本地 API 前可通过环境变量 `AFTERSALES_DEEPSEEK_API_KEY` 启用 DeepSeek。使用 Compose 时，也可把该变量放进项目根目录的 `.env`。模型默认 `deepseek-flash`，可用 `AFTERSALES_DEEPSEEK_MODEL` 覆盖。[DeepSeek API 文档](https://api-docs.deepseek.com/)

启用后，原有 `/refund-intake` 入口会把当前消息发送给 DeepSeek 提取字段，客服分流会发送工单原因。超时、HTTP 错误或响应格式无效时，LangGraph 会用本地规则。分流会将回退来源记为 `rules_fallback`。同时发起的首次分流请求可能各自调用模型，数据库只保存一次分流结果和一条分流审计事件。

## 代码与测试

| 目录或文件 | 职责 |
| --- | --- |
| `src/aftersales/api.py`、`auth.py` | API 路由、演示鉴权和订单归属校验 |
| `src/aftersales/assistant/` | 受限工具、决策循环、多轮会话和用户确认 |
| `evaluations/architecture.py` | 三种执行架构的同场景对照和数据库副作用检查 |
| `src/aftersales/agent.py` | LangGraph 诉求分类、退款资格和分流建议 |
| `src/aftersales/intake.py` | 自然语言字段提取、查单工具与补问 |
| `src/aftersales/payments.py` | 模拟支付流水和幂等键校验 |
| `src/aftersales/service.py` | 退款资格、审批状态流转、模拟执行和审计写入 |
| `src/aftersales/jobs.py`、`worker.py` | 持久化队列、租约、后台执行与重试 |
| `src/aftersales/models.py`、`migrations/` | ORM 模型、数据库约束和版本迁移 |
| `tests/test_api.py` | 从空数据库迁移和导入演示数据后验证 API 行为 |
| `evaluations/cases.json`、`tests/test_evaluation.py` | 30 条人工定义预期结果的端到端工单，检查响应和数据库副作用 |
| `scripts/evaluate.py`、`scripts/compose_smoke.py` | 自动生成评测结果与真实容器故障验收证据 |
| `.github/workflows/ci.yml` | GitHub Actions 双数据库测试和 Compose 验收 |

```powershell
uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .
```

默认每个测试使用独立的 SQLite 文件。若要在 PostgreSQL 上运行相同的测试，先将 `AFTERSALES_TEST_POSTGRES_URL` 指向一个专用测试库。测试会为各用例创建并清理独立 schema，账户需有创建 schema 的权限。

## 规则、纯模型和混合策略对比

[三组评测操作与指标说明](docs/strategy-evaluation.md)提供 30 条退款工单和 16 条意图分类样本。对比脚本默认离线，真实模型调用需要本地配置密钥并显式启用 `--live`。

```powershell
uv run --locked python -m evaluations.compare --strategy rules --output artifacts/rules.json
# 配置 .env 后先试跑，每组各取一条退款工单和一条意图样本
uv run --locked --env-file .env python -m evaluations.compare --strategy all --live --limit 1 --output artifacts/smoke.json
```

## 评测与故障复现

```powershell
uv run --locked python scripts/evaluate.py
uv run --locked python scripts/compose_smoke.py
```

评测以每条工单的预期 HTTP 响应、业务终态和数据库副作用是否全部满足作为成功标准。默认结果写入 `artifacts/evaluation.json` 和同名 JUnit XML。切换到 PostgreSQL 测试库也可复跑。模拟支付超时与进程崩溃场景使用故障注入。

容器验收脚本使用随机项目名、独立命名卷和临时本机端口。它会在退款审批、模拟支付提交及 Worker 退出各阶段校验实际 API 与账本数据，完成后清理测试容器和数据卷。脚本需要运行中的 Docker 引擎。若启用了线上 DeepSeek，验收仍使用离线规则和合成订单。

GitHub Actions 工作流会在 push、pull request 或手动触发时运行 SQLite 和 PostgreSQL 测试矩阵、评测脚本及独立 Docker Compose 任务。自动上传测试 XML 和 JSON 证据。

## 简历描述参考

- 基于 FastAPI、PostgreSQL 和 LangGraph 构建电商售后 Agent，实现自然语言补问、订单权限校验、人工审批与后台退款工作流。
- 通过数据库事务、任务租约和固定幂等键实现故障恢复，实测支付提交后响应超时及 Worker 异常退出，重建容器后只保留一笔模拟支付和退款回执。
- 建立 30 条人工标注的离线评测工单，在 SQLite 和 PostgreSQL 上均通过 30/30 场景，覆盖业务终态、权限检查和数据库副作用。

阶段验收记录见 [前三周复核报告](docs/weeks-1-3-audit.md)、[第二周测试报告](docs/week-2-test-report.md) 和 [第三周测试报告](docs/week-3-test-report.md)。
