# 售后对话如何使用 ReAct

消费者可能只想查退款进度，可能希望先查资格再决定是否申请，也可能补充原因后突然改为换货。对话层负责选择下一步，后端负责身份、资格和资金相关的状态变更。模型只能准备确认单，用户单独确认后生成待审核申请。审批、入队和模拟支付沿用已有实现。

[三组实测与失败案例](architecture-results.md) · [对话样本](../evaluations/dialogues.py) · [评测脚本](../evaluations/architecture.py)

## 同一句话为何需要不同的工具链

以“先查有没有申请，只有没申请过才查退款资格”为例。已存在申请时，查询状态后结束。无申请时，把工具返回的 `none` 发回模型，再检查签收时间与退款窗口。两种状态下用户文字完全相同，区别来自工具的观察结果。测试 C03 和 C04 专门检查这一点。

```mermaid
flowchart TD
    A[客户消息与会话版本] --> B{服务端绑定一笔订单}
    B -->|多笔| Ask[追问一笔订单]
    B -->|单笔或待补充| C{选择执行方式}
    C -->|A 固定| D[一次提取意图和查询项]
    D --> E[按固定顺序执行]
    C -->|B 或 C 的复杂请求| F[DeepSeek 选择动作]
    C -->|C 命中简单查询| G[只读工具]
    F -->|查询| G
    G -->|工具结果| F
    G -->|简单查询直接返回| R[根据数据库事实生成答复]
    E --> R
    F -->|结束或追问| R
    F -->|申请退款| H{后端校验订单与资格}
    E -->|申请退款| H
    H -->|缺信息或不符合| R
    H -->|符合| I[五分钟确认单]
    I -->|用户单独确认并再次校验| J[创建工单和待审核申请]
    J --> K[客服审批与后台 Worker]
```

| 方案 | 何时调用 DeepSeek | 如何处理退款 |
| --- | --- | --- |
| A · `fixed` | 单次提取意图、查询类别、原因。后端按固定顺序读取，不会根据观察追加工具 | 后端检查资格并补问 |
| B · `react` | 模型根据观察决定继续查询、准备申请、追问、结束或建议人工处理 | 要求模型先查资格，缺少资格结果就拒绝生成确认单 |
| C · `hybrid`（默认） | 对简单单项查询使用规则，其余由 ReAct 决策 | 准备申请时由后端补齐资格检查，省去一次模型决策 |

A 沿用了原固定工作流的思路，新增统一的对话意图提取和确认步骤。原 `POST /refund-intake` 是明确办理退款的兼容接口，字段完整时仍会直接提交。它没有进入三组对照，不能把这一组结果解释为原端点的成绩。现有 `evaluations.compare` 的规则、模型、混合对比关注语言理解，和本次执行架构对比是两项不同的实验。

## 使用方式

在项目根目录配置本机 `.env` 中的 `AFTERSALES_DEEPSEEK_API_KEY` 和 `AFTERSALES_DEEPSEEK_MODEL=deepseek-flash`。只使用合成订单演示。模型会收到当前消息、必要的订单号和草稿、当轮工具观察。请勿放入真实个人资料。使用的接口见 [DeepSeek Tool Calls](https://api-docs.deepseek.com/guides/tool_calls/)。

```powershell
uv sync --locked
uv run --locked alembic upgrade head
uv run --locked python -m aftersales.seed
$env:AFTERSALES_ENABLE_DEMO_AUTH = "true"
$env:AFTERSALES_ASSISTANT_MODE = "hybrid"
uv run --locked --env-file .env uvicorn aftersales.api:create_app --factory
```

应用启动时选择策略，客户端不能覆盖。无模型密钥时，混合模式仍可执行命中规则的简单查询。需要模型的请求会返回 `model_error`，不会自动提交。演示订单只在缺失时插入，已有订单可能已超过七天或已有申请。运行实验会创建独立临时数据库。

在另一个 PowerShell 窗口中发起查询和申请。

```powershell
$headers = @{ Authorization = "Bearer demo-alice" }
$base = "http://127.0.0.1:8000/assistant/sessions"
$session = Invoke-RestMethod -Method Post -Uri $base -Headers $headers
$url = "$base/$($session.session_id)"
function Send-AfterSalesMessage([int]$Version, [string]$Message) {
    $data = @{ version = $Version; message = $Message } | ConvertTo-Json
    Invoke-RestMethod -Method Post -Uri "$url/turns" -Headers $headers `
        -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($data))
}
$query = Send-AfterSalesMessage 0 "DEMO-1001 可以退款吗？"
$query.answer
$draft = Send-AfterSalesMessage $query.version "鞋底开裂，请帮我申请退款"
$draft | ConvertTo-Json -Depth 6
```

仅当客户核对订单号、退款原因、金额和币种并明确确认时执行下面的独立请求。也可以发送下一条消息，旧确认单随新一轮保存而失效。

```powershell
if ($draft.status -eq "awaiting_confirmation") {
    $body = @{ confirmation_id = $draft.confirmation_id } | ConvertTo-Json
    Invoke-RestMethod -Method Post -Uri "$url/confirm" -Headers $headers `
        -ContentType "application/json" -Body $body
}
$snapshot = Invoke-RestMethod -Uri $url -Headers $headers
$snapshot.version
```

## 执行边界

- `POST /assistant/sessions` 创建仅当前客户可见的会话。通过 `GET /assistant/sessions/{id}` 恢复版本、订单和有效确认单。客户只能查看自己的订单，陌生订单和不存在订单统一返回 `not_found`。多订单会追问，换单会清除原草稿。
- `POST …/turns` 只接受消息和版本。LangGraph 按 `decide → act → decide` 运行。模型不能传客户身份、退款金额、审批决定或支付命令。查询工具由后端绑定订单，回答只渲染实际观察。换货会建议联系人工，尚未自动创建换货单。
- 一轮最多 8 次决策、6 次只读调用、每种读取最多 2 次。单次读取等待 5 秒，图运行限时 30 秒。超时中断等待，已经发出的只读数据库查询可能在后台结束。调用模型时不持有数据库事务。模型同时返回多个工具时，仅接受名称互异、无额外参数的只读批次，先完整校验再顺序执行。
- `POST …/confirm` 只接受服务端生成的确认标识。申请绑定客户、会话、订单、原因、金额、币种和有效期。后端在事务内检查订单归属、金额、时限及重复申请，再提交工单。重复确认在下一轮前返回同一笔申请。相同版本的并发操作只允许一次状态更新，其余返回 409，客户端可重新读取会话。
- `conversations` 保存当前草稿和确认状态。`assistant_turns` 保存动作、读取结果码、耗时、调用数和 Token 统计。不会记录完整提示词或模型推理文本。服务端会话不是完整聊天历史，暂不支持跨多笔订单比较、长期记忆或生产级身份认证。

## 代码入口

- [LangGraph 路由和预算](../src/aftersales/assistant/graph.py)
- [DeepSeek 工具定义与校验](../src/aftersales/assistant/planner.py)
- [订单查询和答复渲染](../src/aftersales/assistant/tools.py)
- [会话、版本与事务确认](../src/aftersales/assistant/routes.py)
- [安全边界回归](../tests/test_assistant.py) 和 [对照实验回归](../tests/test_architecture.py)
