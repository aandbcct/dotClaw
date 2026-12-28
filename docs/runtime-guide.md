# dotClaw 运行机制与开发参考

[返回项目首页](../README.md) · [开发者 Wiki](wiki/readme.md) · [后台任务与数据迁移](background-tasks.md)

这里以一次普通对话为例，说明运行隔离、工具审批和中断恢复。个人助理与后台任务共用运行内核，各自管理业务记录和权限。桌面本机模式也使用这个内核，外部连接则将工作区请求转发到已有服务。

- **追踪一次执行**　[总体架构](#总体架构) · [请求时序](#一次请求如何运行) · [核心设计](#核心设计) · [数据与运行事实](#数据与运行事实)
- **配置与扩展**　[CLI 命令](#cli-命令) · [配置入口](#配置入口) · [最小 Agent 配置示例](#最小-agent-配置示例) · [工具失败与重试](#工具失败反馈与任务内限制)

## 总体架构

```mermaid
flowchart TB
    User["用户 / 外部输入"] --> Channel["Channel / CLI"]
    Channel --> App["SessionInteractionService"]
    App --> Session["Session / Conversation"]
    App --> Coordinator["RunCoordinator（运行协调器）<br/>按 RunScope 协调"]
    Coordinator --> Runtime["RuntimeEngine + RunExecution"]

    Config["Config + AgentIdentity"] -.启动与策略输入.-> App
    Config -.配置输入.-> Runtime

    Runtime --> State["AgentRunState<br/>Created / Running / Suspended / Ended"]
    State --> Transition["transition(event)<br/>next state + AgentAction"]
    Transition -.驱动下一项动作.-> Runtime

    Runtime --> Context["ContextPort"]
    Runtime --> LLM["LLMPort"]
    Runtime --> Tool["ToolPort"]
    Runtime --> Delegation["DelegationPort"]
    Runtime --> Facts["Run Repository<br/>State / Message / Event / ContextVersion / Checkpoint.action"]
    Facts -.只读重建.-> Trace["Trace<br/>显式查询与导出"]
    Trace --> Eval["Eval<br/>Case / Playback / Gate"]

    Context --> Memory["静态知识 / 可选个人 Hub"]
    Context --> Skills["Skills"]
    Context --> AgentDir["Agent Directory"]

    LLM --> Providers["Model Providers"]
    Tool --> Builtin["Builtin Tools"]
    Tool --> MCP["MCP Tools"]
    Delegation --> Orchestration["Task / Broker / Async Child Run"]

    Facts -.成功后投影.-> Session

    Host["ApplicationHost<br/>组合根与生命周期"] -.装配.-> App
    Host -.装配.-> Runtime
    Host -.装配.-> Context
    Host -.装配.-> LLM
    Host -.装配.-> Tool
    Host -.装配.-> MCP
    Host -.按需装配.-> Eval
```

关键边界：

1. `ApplicationHost` 是组合根，不参与正常请求的业务处理；
2. `SessionInteractionService` 是普通请求的应用入口；
3. `RunCoordinator`（按运行归属协调提交、恢复与取消的运行协调器）按 `RunScope`（表示一次运行的隔离归属）管理并发；Session、固定助理和后台运行不需要伪造彼此的会话；
4. `AgentRun.state` 是单个 Run 唯一的持久化控制状态；
5. 所有状态变化来自 `transition()`，RuntimeEngine 只执行返回的 `AgentAction`；
6. Runtime 只通过 Port 调用能力模块；
7. MCP 是 Tool 来源，不在 Runtime 中建立独立调用分支；
8. Scheduler 持久化扫描个人提醒并驱动后台任务；Journal 仍未接入 ApplicationHost 主链。
9. Trace / Eval 是后置控制面：它们只读取既有运行事实或执行隔离 Run，不参与普通请求的执行和恢复。

---

## 一次请求如何运行

```mermaid
sequenceDiagram
    actor User as 用户
    participant Channel as CLI / Channel
    participant App as SessionInteractionService
    participant Coord as RunCoordinator
    participant Runtime as RuntimeEngine
    participant State as AgentRunState / transition
    participant Context as ContextPort
    participant LLM as LLMPort
    participant Tool as ToolPort
    participant Delegation as DelegationPort
    participant Repo as Run Repository
    participant Session as Session

    User->>Channel: 输入消息
    Channel->>App: submit(session, message)
    App->>Coord: submit_prepared()
    Coord->>Coord: 获取 Session 锁并冻结 RunRequest
    Coord->>Runtime: execute(request)
    Runtime->>Repo: 创建 AgentRun 与输入事实
    Runtime->>State: RunStarted
    State-->>Runtime: Running(CALLING_LLM) + INVOKE_LLM
    Runtime->>Repo: 持久化 state 与 checkpoint.action
    Runtime->>Context: 构造 ContextBundle
    Context-->>Runtime: messages + tools + metadata
    Runtime->>LLM: 模型调用

    alt 模型返回最终回答
        LLM-->>Runtime: response
        Runtime->>State: LLMResponseProduced(final=true)
        State-->>Runtime: Ended(COMPLETED) + FINALIZE
        Runtime->>Repo: 执行可补偿成功提交
        Repo->>Session: 投影 Conversation
    else 模型返回普通 Tool Call
        LLM-->>Runtime: tool calls
        Runtime->>State: LLMResponseProduced(final=false)
        State-->>Runtime: Running(EXECUTING_TOOLS) + EXECUTE_TOOLS
        Runtime->>Repo: 保存 state、action 与 pending calls
        Runtime->>Tool: execute(invocation)

        alt Tool 需要审批
            Tool-->>Runtime: approval required
            Runtime->>State: ToolApprovalRequired
            State-->>Runtime: Suspended(APPROVAL) + SUSPEND
            Runtime->>Repo: 保存审批记录与 Checkpoint
        else Tool 执行完成
            Tool-->>Runtime: ToolResult
            Runtime->>State: ToolBatchCompleted
            State-->>Runtime: Running(CALLING_LLM) + INVOKE_LLM
        end
    else 模型请求委派
        Runtime->>State: DelegationRequested
        State-->>Runtime: HANDOFF_TARGET
        Runtime->>Delegation: 异步提交 child AgentRun
        Delegation-->>Runtime: child_run_id
        Runtime->>State: DelegationSubmitted
        State-->>Runtime: Suspended(DELEGATION) + SUSPEND
        Runtime->>Repo: 保存父 Run 挂起状态与 child 引用
    end

    Runtime-->>Coord: RunResult
    Coord-->>App: RunResult
    App-->>Channel: 结构化结果
    Channel-->>User: reasoning / response / 状态
```

普通用户消息总是创建新 Run。已有 Run 的结构化控制入口包括：

- `resolve_approval()`：恢复 `Suspended(APPROVAL)`；
- `resume_delegation()`：子 Run 结束后恢复 `Suspended(DELEGATION)`；
- `resume_run()`：根据 `Checkpoint.action` 恢复未结束 Run；
- `cancel()` / `abandon_run()`：将未结束 Run 收口。

CLI 的 `/retry <run_id>` 是 `resume_run()` 的交互命令名；可恢复性由未结束状态与有效 Checkpoint 共同决定。

---

## 核心设计

dotClaw 不是把 `LLM → Tool → Answer` 串起来的单次调用 Demo。项目重点处理的是 Agent 进入多轮工具调用、审批等待、上下文增长、进程重启恢复和子 Agent 协作后，如何保持执行隔离、事实一致和模块可替换。

下面按一次运行的生命周期说明关键设计。

### 1. Run 级隔离与并发模型

**问题：**多个请求共用一个长期存活的 Agent 或 Runtime 对象时，“当前消息、当前状态、取消标记和待审批操作”容易相互污染；但为每次请求重新创建整套模型、工具和仓储基础设施，又会增加资源成本并破坏统一生命周期管理。

**机制：**

```text
一条用户消息
→ 一个 AgentRun
→ 一个 RunExecution
→ 一套独立的消息游标、预算、取消令牌和控制数据
```

`RuntimeEngine` 是可复用执行协调器，不保存“当前 Agent”“当前 Session”或活动 Run 状态；`RunExecution` 只承载单次 Run 的易变运行数据。

并发边界由 `RunCoordinator` 统一维护：

```text
同一 RunScope
→ 按该归属串行执行

不同 RunScope
→ 可以并行执行
```

取消操作绕过 Session 锁直接发送控制信号，避免“Run 持锁等待外部调用，取消又等待同一把锁”的死锁。

**工程价值：**隔离单位明确到 Run，共享基础设施不会引入共享业务状态；Session 并发约束、取消语义和请求快照冻结都集中在稳定边界中，而不是散落在 Agent、Channel 或 Tool 内。

### 2. 分层、动作驱动的持久化状态机

**问题：**把生命周期、执行阶段、等待原因和终态结果压进一组扁平枚举，会产生大量本不应该存在的状态组合，也会迫使 Engine 直接根据状态名编排控制流。

**机制：**

`AgentRunState` 使用判别联合表达单个 Run 的唯一持久化控制状态：

```text
Created
Running(stage)
Suspended(reason, control_id, resume_stage)
Ended(outcome)
```

其中：

```text
RunStage
├── CALLING_LLM
└── EXECUTING_TOOLS

SuspendReason
├── APPROVAL
└── DELEGATION

RunOutcome
├── COMPLETED
├── FAILED
├── CANCELLED
└── ABANDONED
```

所有状态变化都经过纯函数：

```text
AgentRunEvent
→ transition(current_state, event)
→ StateTransition(next_state, AgentAction)
→ RuntimeEngine 执行下一项动作
```

Engine 不直接决定业务状态，只消费：

```text
INVOKE_LLM
EXECUTE_TOOLS
HANDOFF_TARGET
SUSPEND
FINALIZE
```

非法事件会被拒绝，原状态保持不变，并追加结构化审计事实。

**工程价值：**联合状态排除了生命周期、阶段、等待原因和结果之间的非法笛卡尔积；状态机可以脱离 LLM、Tool、Channel 和仓储单独测试，Engine 也从“状态判断器”收敛为动作执行器。

### 3. Operation-node 恢复与补偿提交

**问题：**一次 Agent 执行会跨越模型调用、工具副作用、审批等待、子 Run 和多个本地文件。只保存一个状态名无法回答“当前应继续执行哪个操作”，也无法避免“最终回答已生成，但 Conversation 尚未写入”的半提交状态。

**机制：**

```text
AgentRun.state     唯一持久化控制状态
RunMessage         LLM / Tool / Delegation 正文事实
RunEvent           按顺序追加的审计事实
ContextVersion     某次模型调用的稳定输入版本
Checkpoint.action  当前 operation node / 下一项动作
Checkpoint.pending 工具、审批或委派恢复引用
ApprovalRecord     approval_id 与原 Run 的关联
SuccessCommitIntent
                   Conversation 投影与 Run 完成的补偿控制记录
```

每次非终态迁移后，Runtime 会在下一次外部副作用前持久化新的 `AgentRun.state` 和与之匹配的 `Checkpoint.action`。

恢复不再依赖额外的“中断”业务状态：

```text
未结束 AgentRun + 有效 Checkpoint
→ resume_run(run_id)
→ 读取 Checkpoint.action
→ 恢复 INVOKE_LLM 或 EXECUTE_TOOLS operation node
```

工具节点会从 `Checkpoint.pending` 恢复待执行调用，避免退化为重新调用模型；但外部副作用仍不保证跨崩溃 exactly-once。审批通过后继续原 `run_id`。成功路径先进入 `Ended(COMPLETED)`，再通过 `SuccessCommitIntent` 幂等补齐 Conversation、完成事件和 Run 终态。

**工程价值：**可恢复性成为“非终态 Run + operation node + 持久化事实”的组合，而不是额外业务状态。进程在执行或跨文件提交中途退出后，可以从明确节点继续或补齐提交，同时保留副作用边界的真实限制。

### 4. Context 版本与确定性预算

**问题：**多轮 ReAct 会持续累积 Conversation、工具结果和动态事实。简单截断最近消息既会破坏工具调用语义，也无法说明某次模型调用到底看到了什么。

**机制：**

- Context 按 Agent、Session、Run 和 Global Owner 组合 Slot；
- 稳定 Slot 固化为 `ContextVersion`，动态 RunMessage 通过事实引用进入下一轮；
- 使用显式 tokenizer 对实际可枚举输入进行确定性计数；
- 超限时压缩最旧的完整 Conversation，而不是切断单条工具交互；
- 历史压缩结果先暂存当前 Run，只有 Run 成功才提交到 Session。

```text
Context Plan
→ Slot 加载与降级
→ ContextBundle
→ Token 计数
→ 继续 / 压缩 / 拒绝
→ ContextVersion
```

**工程价值：**模型输入可审计、预算决策可复现；取消、失败和未结束 Run 不会污染长期会话摘要。

### 5. 声明式 Tool 安全系统

**问题：**工具描述只能说明“这个工具通常做什么”，真正风险取决于本次参数：写工作区文件、写 `.env` 和写工作区外路径需要完全不同的决策。

**机制：**

```text
ToolDefinition + 已验证参数
→ CapabilityBroker 解释本次资源请求
→ PolicyEngine 计算 allow / ask / deny
→ Runtime 持久化审批或直接执行
→ ToolHandler
→ 统一 ToolResult 与审计事件
```

全局 Policy 是安全上限，Agent 级 Policy 只能继续收窄。Builtin 与 MCP Tool 进入同一个 Registry 和执行链；Runtime 主路径把审批转换为可持久化控制事件，而不是让 Tool 直接向用户提问。

**工程价值：**工具声明、实际资源访问和审批流程形成可测试边界；增加新工具时不需要在 Agent 主循环中重新实现安全判断。

### 6. 模型路由、调用韧性与双通道输出

**问题：**模型调用不仅会失败，还涉及不同用途、Provider 限流、暂时故障、模型禁用和 reasoning 格式差异。将这些逻辑写进 Agent 循环会让业务状态机与供应商细节耦合。

**机制：**

- `Purpose → Model → Provider` 三级选择；
- Provider 级重试、速率限制和熔断；
- 候选模型按优先级降级；
- 模型逻辑名与供应商 `model_id` 分离；
- Provider 输出统一归一为 reasoning 与 response 两类事件；
- CLI 通过运行级 `LLMOutputPort` 展示增量，不把 reasoning 写入 Conversation。

**工程价值：**Runtime 只处理标准化 LLM 结果，不感知具体 SDK；模型切换、故障编排和输出协议变化被限制在 LLM 边界内。

### 7. 异步子 Agent 委派与独立 Run

**问题：**在父 Run 内直接切换 Agent 身份，会把两套消息、工具权限、取消状态和恢复事实混在同一个执行上下文中；同步阻塞父 Engine 等待子任务，也难以表达真实的外部等待状态。

**机制：**

```text
delegate ToolCall
→ DelegationRequested
→ AgentAction.HANDOFF_TARGET
→ RuntimeDelegationAdapter 异步提交 child AgentRun
→ DelegationSubmitted
→ 父 Run 进入 Suspended(DELEGATION)
```

子 Agent 使用独立 Run，并通过 `parent_run_id`、`root_run_id` 和委派事件与父 Run 关联。子 Run 结束后：

```text
resume_delegation(child_run_id)
→ 写入 DELEGATION_RESULT
→ DelegationCompleted
→ 父 Run 恢复为 Running(CALLING_LLM)
```

子 Run 的成功、失败、取消或放弃都会作为结构化结果回灌父模型，由父 Agent 决定后续；父 Run 取消时，取消信号可以传播到当前 child Run。

**工程价值：**多 Agent 能力复用同一状态机、审批、Context 和持久化模型，不需要另建第二套 Runtime。父 Run 的外部等待被显式建模为 `Suspended(DELEGATION)`。当前 Task、等待映射和异步任务主要保存在内存，因此跨进程恢复仍是明确边界。

## CLI 命令

| 命令 | 作用 |
|---|---|
| `/new [标题]` | 创建并切换到新对话 |
| `/list` | 列出 Session |
| `/switch <id>` | 切换 Session |
| `/delete <id>` | 删除 Session |
| `/tools` | 查看已注册 Tool |
| `/mcp` | 查看 MCP Server 状态 |
| `/skills` | 查看已加载 Skill |
| `/cancel <run_id>` | 取消指定 Run |
| `/retry <run_id>` | 按 `Checkpoint.action` 恢复未结束 Run |
| `/abandon <run_id>` | 显式放弃未结束 Run |
| `/model` | 查看 chat active 模型并切换当前 Session 的模型 |
| `/eval list\|show\|review\|confirm\|run ...` | 管理评测 Draft / Dataset，或运行 Playback、Re-execution |
| `/help` | 查看帮助 |
| `/quit` | 退出 |

危险 Tool 需要审批时，CLI 会显示结构化确认并在原 Run 上继续或取消。

对已确认的数据集执行回放检查，将 DATASET_NAME 换成数据集名称。

```bash
dotclaw --eval-ci DATASET_NAME
```

该命令仅执行 Playback：全部通过返回 0；行为回退或评测基础设施错误返回非零。

---

## 配置入口

### `config.yaml`

从 `config.example.yaml` 复制得到的本地应用配置：

```text
Agent 默认值
RBAC 身份绑定、工具授权与资源规则
Tool / Network / MCP
Skills / Knowledge / Shared Memory（可选）
Session
Eval（Dataset 默认目录：`./data/datasets`）
Debug
```

### 个人记忆与静态知识

需要跨会话记忆时，按[个人 Hub 接入指南](../docker/shared-memory.md)联合启动或连接已有实例。原生宿主在 `config.yaml` 填写 `shared_memory`，使用本机可达地址及本安装独有的 `client_id`。启用后普通完整对话会在轮末自动提交，模型可按需查询；本人明确要求时可记住、更正或调整用途。禁用工具和角色授权仍然有效。

未配置时长期记忆关闭。Hub 故障不会回退旧库。会话、个人事务、助理历史和 `skills/knowledge/*.md` 静态知识独立保留。`knowledge.embedding_dimensions` 同时用于本地知识与助理历史，须匹配宿主向量模型。旧 `memory` 段已停用，请先保全资料，再按指南移除失效配置。原文件不会自动上传或删除。

### `model_router_config.yaml`

从 `model_router_config.example.yaml` 复制得到的本地模型路由配置：

```text
Provider
Model
Purpose
Reasoning
Retry / Rate Limit / Circuit Breaker
```

### `.dotclaw/agentConfig/*.yaml`

Agent Identity：

```text
agent_id
agent_name
agent_prompt
default_tools
context_slot_ids
max_loop_steps
tool_repeat_failure_limit
```

`max_loop_steps` 默认是 `10`，设为 `0` 可关闭模型总轮数上限；正整数达到上限后，Runtime 会先完成该轮已返回的工具批次，再在下一次模型调用前以 `iteration_limit` 结束未完成任务，不额外调用模型。`tool_repeat_failure_limit` 默认是 `3`，用于限制同一工具和规范化参数组合的连续执行失败。

### `.env`

从 `.env.example` 复制得到的本地 Secret 和环境变量。不要提交真实密钥；模板只能保留占位值。

---

## 最小 Agent 配置示例

```yaml
agent_id: coding
agent_name: "Coding Assistant"
description: "面向代码阅读与修改的本地 Agent"

workspace: "."

default_tools:
  - builtin.files.read_text
  - builtin.files.write_text
  - builtin.files.list_directory
  - builtin.process.execute

max_loop_steps: 12

agent_prompt: |
  你是 {agent_name}，一个代码助手。
  修改代码前先阅读相关文件。
  对有副作用或高风险操作先请求确认。

context_slot_ids:
  - identity
  - tools
  - skills
```

将文件保存到：

```text
.dotclaw/agentConfig/coding.yaml
```

在 `config.yaml` 的现有 `rbac` 下合并以下条目，保留其他身份和角色。每个身份绑定一个角色，多个身份可以共用角色。角色授予具体工具，角色卡的 `default_tools` 仅决定哪些已授权工具常驻模型请求，空列表表示无常驻工具。

```yaml
rbac:
  bindings:
    coding: code-worker
  roles:
    code-worker:
      tools:
        - builtin.files.read_text
        - builtin.files.write_text
        - builtin.files.list_directory
        - builtin.process.execute
      rules:
        workspace.write: ask
        process.exec: ask
```

重启后配置生效。执行时还会检查全局策略、实际资源和运行绑定。后台报告的受限预授权见[后台任务使用指南](background-tasks.md)。

个人助理和后台执行者的示例配置都将 `builtin.tools.discover` 和 `builtin.tools.load` 列为已授权的常驻工具。前者按名称或描述查找其他已授权工具，后者按准确名称加载。加载成功后，模型从下一轮起才能调用对应工具。新运行不继承上一次的加载清单，恢复原运行时会再次过滤已经撤销的权限。

---

## 工具失败反馈与任务内限制

工具失败会作为工具结果消息回灌给模型，保留状态、工具错误码/类型、错误说明、执行证据和副作用确定性。普通工具失败不会自动结束整个 Run；当前批次结果齐备后，Runtime 才继续下一轮模型调用。持久化、状态或恢复契约错误仍是运行控制故障。

审批拒绝会产生 `APPROVAL_DENIED` 结果并继续任务。同一 Run 内，相同调用及已冻结的文件读写资源操作不会再次执行或重复请求审批；默认配置下，同工具、同规范化参数的连续执行失败达到 3 次后，第 4 次调用会被准入规则拦截。成功结果会清零该组合的连续失败计数；预检失败、审批等待/拒绝、运行时拦截、恢复和取消不计入执行失败。

限制从当前 Run 的调用账本派生并随账本恢复，不跨 Run 共享。副作用未知或声明未知的调用会保存为 `uncertain`，并只在当前 Run 内封禁该工具名称；模型仍可使用其他工具。声明无副作用的未知结果以失败和未知执行证据回灌，不封禁工具。运行时不查询外部系统来确认副作用，也不提供解封操作；

## Tool 与 MCP

Builtin Tool 使用 `@tool` 声明并在启动时自动发现，当前覆盖工作区文件、进程执行、系统信息、计算以及 Tavily、Open-Meteo 等固定网络 Provider。配置个人 Hub 后，宿主另行注册 `builtin.memory.lookup` 与 `builtin.memory.change`。

所有 Tool 都经过统一 Registry、安全策略和执行结果契约。网页读取与下载还需通过网络访问策略。浏览器操作需要[单独配置站点和权限](Development/tool/browser/usage.md)。

MCP Tool 使用：

```text
mcp.<server>.<tool>
```

接入同一 ToolRegistry。当前只注册 MCP tools；resources 和 prompts 保留 Client 原生接口。Server 连接与 Tool 调用分别受 `mcp.connect`、`mcp.call` 策略控制，仓库默认没有配置 MCP Server。

---

## 数据与运行事实

以下为源码运行时的默认布局。Docker、桌面及自定义工作区的实际路径由配置和挂载决定。Session 只保存真实会话元数据和成功投影；运行事实按 Run 独立存放，后台产物归属后台任务：

```text
data/
├── personal-assistant.sqlite3
├── mobile.sqlite3        # 开启手机访问后生成，保存主机身份和设备绑定
├── mobile.key            # 主机私钥，Windows 上由当前系统用户保护
├── sessions/
│   └── {session_id}/session.json
├── runtime/
│   ├── approvals/{approval_id}.json
│   └── runs/{run_id}/
│       ├── run.json
│       ├── messages.json
│       ├── events.jsonl
│       └── checkpoint.json
├── background-workspace/
│   └── jobs/{job_id}/executions/{execution_id}/artifacts/
└── datasets/<dataset-name>/
    ├── drafts/<draft-id>.draft.json
    └── cases/<case-id>.json
```

其中：

- `session.json` 保存真实 Session 元数据、成功 Conversation 和已提交历史摘要；没有真实投影的后台、跟进及委派运行不会创建伪 Session；
- `runtime/runs/{run_id}` 保存 `AgentRunState`、活动引用、staged 压缩候选和提交意图；
- `messages.json` 保存 RunMessage 与 ContextVersion；
- `events.jsonl` 保存追加式 RunEvent 审计事实；
- `checkpoint.json` 保存当前 `AgentAction`、事件/消息游标、活动 ContextVersion，以及 Tool、审批或 Delegation 的 pending 恢复引用。
- Dataset 中的 Draft 是待人工审核资产；只有确认后的 Case 会被 Playback / CI 加载。
- 个人事务、提醒、关注、采集和后台任务共用 `personal-assistant.sqlite3`，升级前请先[离线备份并核对回退条件](background-tasks.md#个人助理数据库升级和回退)。
- 后台任务的配置、权限、文件产物和旧数据迁移说明见[后台任务使用指南](background-tasks.md)。

状态与 Checkpoint 的关系是：

```text
AgentRun.state
→ 当前唯一持久化控制状态

Checkpoint.action
→ 从哪个 operation node 继续执行

Checkpoint.pending
→ 恢复该 operation 所需的最小引用
```

详细状态迁移、数据契约和恢复顺序见 [Runtime 模块 Wiki](wiki/Runtime%20模块总体说明.md)。
