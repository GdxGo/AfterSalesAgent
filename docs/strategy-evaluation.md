# AfterSalesAgent 语言策略对比

这组实验分别回答两个问题。客服能否正确判断客户意图？退款受理流程能否正确提取信息、补问、校验权限并可靠执行？两组指标分开报告，避免将业务通过率当作模型准确率。

## 运行方式

在仓库根目录使用开发环境运行。对比脚本逐例复制完成迁移和初始化的 SQLite 测试库，通过 FastAPI TestClient 调用实际接口。它使用合成订单、固定时钟和模拟支付，不需要启动 API、Worker 或 Docker，也不会操作应用的业务库。

```powershell
Set-Location D:\AfterSalesAgent
uv sync --locked
uv run --locked python -m evaluations.compare --strategy rules --output artifacts/rules.json
```

真实模型测试会把合成工单文本发给 DeepSeek，并产生 API 费用。在本机项目根目录的 `.env` 中设置下面两个变量。请使用新建的密钥，不要将密钥或真实客户信息提交到仓库。

```dotenv
AFTERSALES_DEEPSEEK_API_KEY=替换为本机有效密钥
AFTERSALES_DEEPSEEK_MODEL=deepseek-flash
```

先试跑每个任务的第一条样本。核对模型组有调用记录、没有模型错误，再运行完整对照。每次运行请使用不同的输出文件名，以免覆盖旧报告。

```powershell
uv run --locked --env-file .env python -m evaluations.compare --strategy all --live --limit 1 --output artifacts/smoke.json
uv run --locked --env-file .env python -m evaluations.compare --strategy all --live --output artifacts/comparison.json
```

单独测试某一组时，把 `all` 换为 `model` 或 `hybrid`。只有显式指定联网策略、传入 `--live` 且配置密钥，脚本才会调用真实模型。现有的 `scripts/evaluate.py` 仍然只运行离线业务回归，常规 CI 不触发付费评测。

## 三组策略

| 策略 | 退款申请字段提取 | 工单意图分类 | 调用失败时 |
|---|---|---|---|
| `rules` | 正则与本地规则 | 关键词分类 | 不调用模型 |
| `model` | 模型提取订单号与退款原因 | 模型在四个类别中分类 | 记模型错误和用例失败，不使用规则补全 |
| `hybrid` | 保留规则识别的订单号，模型补充缺失订单号或提炼原因 | 优先采用模型分类 | 使用本地规则，单独统计回退 |

策略只影响语言处理。三组都执行身份鉴权、订单歧义检查、草稿合并、业务规则、审批和幂等检查。模型输出必须满足结构约束，提取的非空字段必须有用户原文依据。分流任务中，模型与混合组使用相同提示词，主要区别是错误时是否回退。混合组保留规则字段不等同于调用失败回退。

## 样本和指标

- [30 条退款受理工单](../evaluations/cases.json)复用[原有业务断言](../evaluations/scenarios.py)，逐条检查 HTTP、业务状态和数据库记录。15 条有订单号和原因标注的工单分别计算订单号准确率和原因关键词命中率。6 条补问工单检查缺失字段列表。提前失败的有标签样本按未命中计算。
- [16 条合成意图工单](../evaluations/intents.json)每类 4 条，涵盖退款、换货、物流和其他诉求。标签先由样本定义，通过客服分流接口取得预测。报告包含分类准确率、混淆矩阵和四类 F1 的算术平均值。无有效预测计为错误，标记为 `no_prediction`。样本不足四类时不计算 Macro-F1。
- `--limit N` 分别截取两种任务的前 N 条，意图样本按类别轮换。完整实验每组 46 个场景，调用次数由多轮对话、规则短路和鉴权结果决定。未调用模型的用例见 `cases_without_calls`。
- `model_errors` 统计请求、格式和原文校验失败。`fallback_rate` 的分母是实际模型调用次数，`passes_with_fallback` 记录发生回退后仍通过的场景数。没有模型调用时回退率为空。
- `reported_tokens` 仅汇总服务端返回的总 Token 数，`calls_with_usage` 表示可计量的调用数。`model_p95_ms` 按调用耗时排序，取向上取整的 95% 分位，包含失败调用。场景耗时另存于每题的 `duration_ms`。
- HTTP 401、402、403 或 429 会在当前用例结束后停止后续评测。检查 `requested`、`results`、`complete` 和 `stop_http_status`，避免把局部结果当作完整实验。模型错误、业务断言失败或未跑完时退出码非零。单纯意图误分类计入质量指标，不单独触发异常退出。

## 已验证的规则基线

本地纯规则组通过全部 30 条业务场景，意图分类正确 9/16（56.25%），Macro-F1 为 0.5706。样本 T06“我不想退款，只想换一件。”的预期类别为换货，规则先命中“退款”导致误判。可通过报告中的用例 ID 对比另外两组在相同输入下的结果。该基线只覆盖这批合成样本。模拟模型响应的测试用于验证程序行为，不代表真实模型分数。
