# 第二周测试报告

2026 年 11 月 28 日 · AfterSalesAgent 0.2.0

第二周实现了 LangGraph 工单分流、客服审批和模拟退款。SQLite 和 PostgreSQL 各通过 30 项自动化测试，包括 14 项第一周回归测试。Docker Compose 构建、实际 HTTP 请求和容器重建均通过验收。

## 测试环境与结果

| 验证 | 环境 | 结果 |
| --- | --- | --- |
| `uv run --locked pytest -q` | Windows，Python 3.13.9，独立 SQLite 测试库 | 30 通过，0 失败 |
| 设置 `AFTERSALES_TEST_POSTGRES_URL` 后运行同一套测试 | Docker 内 PostgreSQL 16.16，每个用例使用独立 schema | 30 通过，0 失败 |
| `ruff check`、`ruff format --check` | 项目 `.venv` | 通过 |
| `alembic upgrade head`、`alembic check` | 项目已有 SQLite 演示库 | 从 `0001_initial` 升级到 `0002_refund_workflow`，模型与迁移一致 |
| Docker Compose 集成验证 | Docker Linux 29.9.3，PostgreSQL 命名卷 | 镜像构建、启动、HTTP 验收及容器重建通过 |

## 验收覆盖

| 场景 | 实测结果 |
| --- | --- |
| LangGraph 分类和业务分流 | 退款进入人工审核建议，超期和未签收返回政策原因，换货、物流与其他诉求进入客服队列 |
| 身份和访问控制 | 客户审批或执行返回 `403`，其他客户查询回执返回 `404` |
| 退款状态 | 审批通过后按 `pending_review → approved → refunded` 流转。拒绝后进入 `rejected`，后续审批或执行被拦截 |
| 并发审批与执行 | 两条理由不同的并发审批请求一条成功、一条 `409`。并发执行返回同一回执，数据库只写入一条审批、一条执行和两条对应审计事件 |
| 数据库升级 | 第一周已有的 `pending_review` 申请升级后可审批。已有第二周流水时，迁移拒绝降级，历史状态和记录保留 |
| DeepSeek 适配 | 使用 HTTP 模拟验证有效分类、无效 JSON、非法意图、`429` 和超时。后四种情况自动退回本地规则 |

## 容器实测记录

1. 从空 PostgreSQL 启动 API，Alembic 迁移到 `0002_refund_workflow`。`/health`、`/docs` 和 `/openapi.json` 均正常响应。
2. Alice 为 `DEMO-1001` 创建工单。客服执行分流，返回 `refund / refund_review`，来源为 `rules`。
3. Alice 提交 ¥129.90 的退款申请。审批前执行返回 `409`，Alice 自行审批返回 `403`。
4. 客服批准并模拟执行。退款状态变为 `refunded`，生成回执 `SIM-1`。重复执行返回同一回执。
5. 执行 `docker compose down` 后重新启动。确认 API 和 PostgreSQL 容器 ID 均变化，仍可查询原分流结果、审批、退款回执和五条审计事件。

## 验证范围

本次没有调用线上 DeepSeek，实际模型的分类质量和延迟待配置项目专用 API Key 后验证。并发首次分流可能发起多次模型调用，数据库只保存一条分流结果和对应事件。退款执行在本地数据库生成模拟回执。端点、角色和复现步骤见 [README](../README.md)。
