# 电商售后工单 Agent 完整测试报告

2026 年 12 月 3 日 · AfterSalesAgent v0.4.0

## 1. 四周验收

| 阶段 | 实现内容 | 验收结果 |
| --- | --- | --- |
| 第一周 | FastAPI、订单与工单、退款资格、用户归属、数据库迁移、Docker Compose | 通过 |
| 第二周 | LangGraph 结构化字段提取、自然语言补问、授权查单和退款申请、人工审批 | 通过本地业务测试与模拟 HTTP 的模型适配测试 |
| 第三周 | 审批与入队同事务，任务租约、退避重试、固定支付幂等键、模拟支付独立提交、异常退出恢复 | 通过自动化和真实容器故障注入 |
| 第四周 | 30 条人工标注评测、CI 工作流、中文 README、演示与简历材料 | 本地验收通过，GitHub Actions 已配置并通过语法检查。远程运行待建立远程仓库后触发 |

## 2. 自动化测试

| 测试套件 | SQLite | PostgreSQL 16 |
| --- | ---: | ---: |
| API、数据库、权限、迁移与 Worker 回归测试 | 53 通过，1 跳过 | 54 通过 |
| 30 条离线场景评测 | 30 通过 | 30 通过 |
| 合计 | **83 通过，1 跳过，0 失败** | **84 通过，0 失败** |

SQLite 跳过的用例特定于 PostgreSQL 行锁。两个环境的样本和业务预期相同，每个场景独立建库或 schema 并导入合成订单。时间敏感的退款边界使用固定时钟。Ruff 检查、格式校验均通过，Alembic `current` 为 `0004_payment_ledger`，`check` 无待生成的迁移。

## 3. 离线工单评测

评测数据由 30 条人工指定预期结果的工单组成。通过标准包含 HTTP 状态、抽取结果或补问、退款及工单最终状态，以及数据库副作用。应拒绝或补问的场景不得新增工单、退款、任务、支付或回执。已批准的成功退款必须只有一条上述业务记录和一组成功审计事件。

| 类别 | 样本数 | SQLite 通过 | PostgreSQL 通过 |
| --- | ---: | ---: | ---: |
| 正常受理及人工拒绝 | 8 | 8 | 8 |
| 缺字段与订单歧义 | 6 | 6 | 6 |
| 身份、权限与订单归属 | 5 | 5 | 5 |
| 退款资格与精确时间边界 | 5 | 5 | 5 |
| 重复操作与故障恢复 | 6 | 6 | 6 |
| **合计** | **30** | **30/30（100%）** | **30/30（100%）** |

这个通过率对应当前人工标注的离线场景集。评测使用本地规则，并包含真实业务 API、数据库事务和故障注入。线上模型的开放式理解能力需独立评估。

数据与机器可读证据见 [工单集](../evaluations/cases.json)、[SQLite 逐条结果](results/eval-sqlite.json) 和 [PostgreSQL 逐条结果](results/eval-postgresql.json)。

## 4. Docker 端到端故障验收

通过 `scripts/compose_smoke.py` 实际构建镜像、启动 PostgreSQL 与 API，停止常驻 Worker 并注入故障。全部检查通过。

| 步骤 | 实测证据 |
| --- | --- |
| 启动及迁移 | API `0.4.0`，Swagger HTTP 200，迁移 `0004_payment_ledger` |
| 自然语言补问 | 「到货时破损，我想退款」返回「请补充订单号」 |
| 权限与资格 | Bob 提交 Alice 的订单返回 404，Alice 的超期订单返回 409，客户自行审批返回 403 |
| 人工审批 | 重复审批返回同一决定，退款任务自动进入 `queued` |
| 支付已成功、响应超时 | 支付键 `refund:1` 已提交，支付流水 1 条，回执查询 404，任务退回 `queued`，错误 `payment_timeout` |
| Worker 退出 | 第 2 次尝试复用支付键，在写回执前以退出码 137 结束，任务保持 `running` |
| 容器重建恢复 | 数据库容器已替换，命名卷保留。第 3 次尝试成功，工单变为 `refunded`，回执 `SIM-1`，金额 ¥129.90 |
| 最终数据库一致性 | 审批、任务、支付、退款回执分别为 `1 / 1 / 1 / 1`，审计事件 5 条且顺序正确 |
| 清理 | 独立验收容器和数据卷清理通过 |

原始实测证据见 [Compose 验收 JSON](results/compose-smoke.json)。

## 5. CI 与演示交付

- [GitHub Actions 工作流](../.github/workflows/ci.yml) 使用 Ubuntu runner，配置 SQLite/PostgreSQL 16 矩阵、Ruff、回归测试、评测及独立 Docker 故障验收任务。用 actionlint 1.7.12 校验通过，各 Action 版本已核对。本地已执行对应命令并验证通过，尚未在 GitHub 远程 runner 上运行。
- [两分钟演示视频](demo.mp4) 采用实际验收 JSON 的请求与数据库结果生成中文字幕演示。MP4 长度为 120 秒，1280×720，H.264、24 fps，共 2880 帧。解码验证成功，并检查了补问与最终恢复画面。
- [中文 README](../README.md) 包含启动、权限演示、异步状态、故障复现、评测与可直接引用的简历描述。

## 6. 复现命令

```powershell
Set-Location D:\AfterSalesAgent
uv sync --locked
uv run --locked pytest -q
uv run --locked python scripts/evaluate.py
uv run --locked python scripts/compose_smoke.py
```

PostgreSQL 评测需另指定专用测试库的 `AFTERSALES_TEST_POSTGRES_URL`，账户必须具有创建 schema 权限。容器验收脚本自动创建独立环境，需要 Docker 引擎处于运行状态。

若希望使用归档结果重新生成视频，可执行以下命令。Windows 默认使用微软雅黑，其他平台可通过 `--font` 和 `--bold` 指定支持中文的字体。

```powershell
uv run --no-project --with pillow --with imageio-ffmpeg python scripts/render_demo.py
```

## 7. 实现边界

退款为模拟服务，支付记录通过独立事务保存到本地数据库。DeepSeek 适配层的成功响应、异常及格式校验已经过自动化测试，本次项目仍使用离线规则和模拟 HTTP 响应，未启用真实 DeepSeek API。远程 CI 需在代码发布后触发。当前测试验证功能、权限、一致性与故障恢复，尚无生产吞吐量或模型真实延迟数据。
