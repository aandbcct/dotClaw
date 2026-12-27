<div align="center">

# 🐾 dotClaw

**面向本地 Agent 应用开发的轻量级 Agent Harness**

声明式 Agent · 可恢复执行 · 模型路由 · 工具安全 · Trace / Eval · MCP · 上下文工程 · 记忆与技能 · 多 Agent 委派

[![Python](https://img.shields.io/badge/Python-3.13%2B-blue.svg)](https://www.python.org/)
[![Version](https://img.shields.io/badge/version-0.5.0-informational.svg)](pyproject.toml)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Last Commit](https://img.shields.io/github/last-commit/aandbcct/dotClaw?color=orange)](https://github.com/aandbcct/dotClaw)

</div>

---

## dotClaw 是什么

本地开发和部署也可以由 Docker 统一管理：见 [Docker 开发与部署](docs/docker.md)。开发版在单容器中启动前后端并挂载源码自动重载；部署版由后端提供构建后的前端。

需要隔离执行代码时，在工作台或 CLI 输入 `/sandbox 汇总 data/orders.csv，取回 summary.csv`。请先配置[本地离线沙箱](docs/sandbox.md)和受信镜像。授权只覆盖本次任务，普通消息不会自动进入沙箱。

dotClaw 是一个使用 Python 构建的本地 Agent Harness。它将 Agent 的身份、模型、工具、上下文与知识能力，与一次请求的执行、审批、恢复和持久化过程分开管理。

项目关注两类问题：

- **能力层**：Agent 是谁、能调用什么、模型在当前时刻应该看到什么；
- **执行层**：一次请求如何隔离运行、调用外部能力、等待审批或 delegation 等外部挂起，并在成功后可靠提交结果。

dotClaw 当前适合：

- 学习和验证 Agent Harness 的工程边界；
- 构建本地、单进程的 Agent 应用；
- 研究 Runtime、Context、Tool、MCP 和多 Agent 委派的协作方式；
- 在不绑定特定模型供应商或工具实现的前提下扩展 Agent 能力。

---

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

以下七项均已进入当前主链，不是仅停留在设计文档中的规划。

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

子 Agent 使用独立 Session 和 Run，并通过 `parent_run_id`、`root_run_id` 和委派事件与父 Run 关联。子 Run 结束后：

```text
resume_delegation(child_run_id)
→ 写入 DELEGATION_RESULT
→ DelegationCompleted
→ 父 Run 恢复为 Running(CALLING_LLM)
```

子 Run 的成功、失败、取消或放弃都会作为结构化结果回灌父模型，由父 Agent 决定后续；父 Run 取消时，取消信号可以传播到当前 child Run。

**工程价值：**多 Agent 能力复用同一状态机、审批、Context 和持久化模型，不需要另建第二套 Runtime。父 Run 的外部等待被显式建模为 `Suspended(DELEGATION)`。当前 Task、等待映射和异步任务主要保存在内存，因此跨进程恢复仍是明确边界。

---

## 当前能力

| 能力 | 当前状态 | 说明 |
|---|---|---|
| 声明式 Agent | 已接入主链 | YAML Identity、模型、Prompt、工具与 Context 约束 |
| Session 与 Conversation | 已接入主链 | 本地文件持久化成功对话语义 |
| 可恢复 Runtime | 已接入主链 | Run 隔离、分层 `AgentRunState`、action-driven Engine、operation-node Checkpoint 与成功提交补偿 |
| 模型路由 | 已接入主链 | 多 Provider、Purpose 路由、重试、限流和熔断 |
| reasoning / response 双通道 | 已接入主链 | CLI 可显示或隐藏 reasoning 增量 |
| Builtin Tool | 已接入主链 | 文件、进程、系统、记忆、计算和固定网络服务 |
| Tool 安全策略 | 已接入主链 | Capability、allow/ask/deny、审批与 Agent 级收窄 |
| MCP Tool | 可选接入 | 当前默认 `mcp_servers: []`，不会连接 Server |
| Context Slot | 已接入主链 | 多 Owner、缓存、版本、动态事实引用和 Token 预算 |
| 长期记忆 | 可选接入 | 仅通过个人 dotMem Hub 查用与积累，未配置时关闭 |
| Skills | 可选接入 | 当前示例目录默认被跳过，Registry 初始可为空 |
| 多 Agent 委派 | 已接入主链 | 异步 child Run、`Suspended(DELEGATION)` 与结果回灌；Task 和等待映射当前主要在内存 |
| Trace 与 Eval | 按需入口已装配 | 动态 Trace、人工确认 Dataset、9 类确定性评分、Playback Gate、失败归因与显式 OTLP 导出 |
| Journal | 未接入主链 | 代码和配置存在，不作为 Runtime 恢复事实源 |
| Scheduler | 已接入 Web 宿主 | APScheduler 扫描提醒，驱动来源采集、到期判断和后台任务。启动与长间隔恢复时生成汇总 |
| 主动感知与持续关注 | 助理、通知与后台任务 | 可委托等待结果、按条件复查或约定汇报，回查当时依据和更正。默认没有外部持续读取授权 |
| 个人事务、日程与提醒 | 已接入 Web 工作区 | 列表和日、周视图共用本地事务。网页编辑及查空闲无需模型 |
| 后台任务 | 已接入助理、工作台和 Web 工作区 | 支持立即、指定时刻和周期安排；详见[后台任务使用指南](docs/background-tasks.md) |
| 通知 | Web 与 Windows 工作区 | 站内历史、已读与可选 Windows 原生投递。后台结果按联系时段投递 |
| Windows 客户端 | 独立桌面入口 | 内置工作区、本机托管或连接已有服务、托盘、用户登录启动与通知定位。见 [Windows 使用与构建指南](docs/windows-client.md) |

---

## 快速开始

### Windows 桌面入口

使用 Windows x64 客户端可以直接打开工作区，无需另装 Python 或 Node。首次启动选择在本机运行，填写兼容 OpenAI Chat Completions 的模型接口及模型标识，或连接已有的 dotClaw 服务。本机使用独立数据目录，不自动导入源码目录中的记录。

关闭窗口后仍在系统托盘运行。按 `Ctrl+Alt+Space` 唤起个人助理，快捷键被占用时可通过托盘打开。要停止本机托管服务，选择托盘菜单中的“退出 dotClaw”。[安装、设置、升级与回退](docs/windows-client.md)。

### 源码运行环境要求

- Python 3.13+
- 至少一个可用的模型 Provider API Key
- Git

### 1. 克隆并安装

```bash
git clone https://github.com/aandbcct/dotClaw.git
cd dotClaw

python -m venv .venv
```

激活虚拟环境：

```bash
# Windows PowerShell
.\.venv\Scripts\Activate.ps1

# Linux / macOS
source .venv/bin/activate
```

安装运行依赖：

```bash
pip install -e .
```

需要运行测试时安装开发依赖：

```bash
pip install -e ".[dev]"
```

### 2. 创建本地配置

首次克隆后，从仓库模板创建本地配置：

```bash
cp .env.example .env
cp config.example.yaml config.yaml
cp model_router_config.example.yaml model_router_config.yaml
```

PowerShell：

```powershell
Copy-Item .env.example .env
Copy-Item config.example.yaml config.yaml
Copy-Item model_router_config.example.yaml model_router_config.yaml
```

`.env`、`config.yaml` 和 `model_router_config.yaml` 都是本地文件，已被 Git 忽略；需要共享默认配置时，只修改对应的 `*.example` 模板。

从旧版本升级时，请在启动前按[权限配置迁移说明](src/dotclaw/config/RBAC迁移.md)同步更新角色卡和 `config.yaml` 的 `rbac` 段。已有自定义授权时先导出旧宿主的工具清单，避免覆盖本地配置。

当前模板的 `purposes.chat.priority` 首选模型来自 Qwen。在项目根目录的 `.env` 中填写：

```dotenv
QWEN_API_KEY=your_api_key
```

可选网络工具：

```dotenv
TAVILY_API_KEY=your_tavily_api_key
```

项目根 `.env` 优先于同名系统环境变量，便于为当前项目固定 Provider 凭证。

使用其他 Provider 时，修改本地文件：

```text
model_router_config.yaml
config.yaml
```

并提供相应环境变量，例如：

```text
DEEPSEEK_API_KEY
OPENAI_API_KEY
GEMINI_API_KEY
```

### 3. 启动 CLI

```bash
python -m dotclaw
```

安装后也可以直接使用：

```bash
dotclaw
```

隐藏 reasoning 展示：

```bash
dotclaw --hide-thinking
```

---

### 4. 启动本地 Web 工作区（feat/gui）

已安装项目及 `gui` 可选依赖后，在仓库根目录打开两个 PowerShell 终端：

```powershell
# 终端一：只监听本机 8765。
.venv\Scripts\python.exe -c "from dotclaw.channel.web.app import main; main()"
```

```powershell
# 终端二：Vite 将 /api 代理至 8765。
Set-Location frontend
npm install
npm run dev
```

访问 `http://127.0.0.1:5173/`。事务入口提供独立事务管理和一次性/周期提醒；数据保存在 `data/personal-assistant.sqlite3`，默认时区为 Asia/Shanghai。提醒由宿主扫描，即使网页关闭也会写入站内通知；浏览器系统通知要求网页保持打开且用户授权。事务支持关键词、截止日期范围和逾期筛选，列表附带提醒摘要并可加载更多；修改截止或结束事务后显示关联提醒的实际变化。首次发送才创建会话，支持切换已配置模型、搜索历史、逐轮执行详情、Markdown 导出和本机置顶。设置中模型/运行参数只读，已有工具/技能开关与 MCP 重连可用。刷新运行中的页面只恢复状态及最终结果，不重放逐字增量。

事务 HTTP 列表 `GET /api/v1/personal-tasks` 默认返回最多50条，使用 `offset`、`limit`（1—100）及返回的 `total` 分页；旧客户端不能再假定一次返回全部事务。支持 `filter`、`keyword`、`deadline_from`、`deadline_until`、`overdue_only`；截止日期范围按应用时区，起始包含、结束不包含。详情包含完整提醒，事务修改/状态响应中的 `reminder_changes` 为同次提交实际产生的联动结果。非网页调用复用事务及提醒服务，详细契约见 [PA2 spec](docs/Development/personal-assistant/pa2-RemindersNotifications/spec.md)。

### Android 手机接续

在同一受信局域网，电脑 Web 进入 **设置 → 手机访问**，选择电脑网卡并开启访问。Android 扫码申请，两端六位数字一致时在电脑确认。手机访问默认关闭，启用后只提供独立的 HTTPS 端口 8766。无需把完整 Web 工作区开放给手机。

手机可接续个人助理、查事务和站内动态、明确完成事务，以及处理受支持的前台批量审批。电脑离线时能起草和查看最近一页事务缓存。重新连接先核对回执，不自动提交草稿。当前无公网中继和锁屏推送。安装、授权及失机处理见 [Android 使用说明](android/README.md)。

### 自然语言个人助理（#64）

每轮执行过程采用紧凑事件列表：模型或工具名称、状态和时间同行，参数、结果及思考正文默认折叠，按需展开；执行记录仍跟随对应回复，不汇总到事务侧栏。

Web 工作区提供固定的“个人助理”入口。助理会话不能重命名、归档或删除，可以切换模型、停止和恢复运行。事务查询快照与操作回执可在右侧“事务结果”中按需查看。待澄清请求独立保存在助理记录中，通过对话继续补充或放弃。日程待决在对应回复下展示，侧栏查阅不会代替确认。

助理会记录明确属于用户的事件，分别保存事件发生时间、任务安排时间和截止时间。时间不完整时保留原文并追问，不默认创建提醒。内部工具仍受已配置的权限和审批策略约束。旧版身份若缺少日历工具权限，请对照 `config.example.yaml` 和个人助理角色卡核对，只授予需要的能力。此前的规划流程见[计划增量规格](docs/Development/personal-assistant/pa3-NaturalLanguageAssistant/planning-extension.md)。

### 查空闲、安排和改期

- 在“事务”切到“周视图”或“日视图”查看本地安排，按应用时区查空闲。在“可排窗口”保存每周允许、禁止、偏好和避让时段。截止和提醒不占时间，只有日期或缺少结束的忙碌项会标为待补，明确不占用的事项仍会显示。
- “明天下午有哪段能健身 90 分钟”只查候选。明确要求“把健身排进明天下午，留 90 分钟”时，助理可在可用范围内直接安排。仅要计划或让助理重新分配已排时段时，先看差异再接受。逐项指定时间的无冲突改期可直接办理。
- 遇到时间重叠或待补风险，请核对原安排、受影响的提醒和跟进，再改选、放弃或明确接受。请在原入口处理。用对话确认时，要等对应回复下的完整内容出现后再发出决定。已报告的改期在解决前保留原安排和提醒，新时间标为待核实。
- 事务页的“日程回执与撤销”可核对网页操作。助理操作可在原对话追问回执或要求撤销。事务、提醒或跟进已变化时不会覆盖后续修改。已触发的提醒和已发送的消息无法撤回。
- 当前默认只核对本地事务。未连接的外部日历不计为已核对，保存成功也不等于通知已送达。详见[日程规格](docs/Development/personal-assistant/calendar/spec.md)和[验证记录](docs/Development/personal-assistant/calendar/verification.md)。

上述 #64 能力的设计及验证边界见 [PA-03 计划](docs/Development/personal-assistant/pa3-NaturalLanguageAssistant/plan.md)、[规格](docs/Development/personal-assistant/pa3-NaturalLanguageAssistant/spec.md) 与 [验证记录](docs/Development/personal-assistant/pa3-NaturalLanguageAssistant/verification.md)。自然语言解释仍需用户核对关键对象和时间。

### 事务持续跟进（#65）

用户明确授权后，助理按事务计划、截止及约定时刻检查进展，必要时通过主动消息联系用户。回复可以更新进展、阻碍、处理安排或截止；“明天再问”只调整联系下限。完成、取消或明确停止会结束跟进；没有回复不会被写成未完成事实，也不会自动停止责任。后台检查使用现有运行时的无工具模式，不向普通聊天写入内部判断 JSON。

跟进详情沿用事务页面，主动消息集中在助理页右侧可收起的“事务跟进”栏，不占用主聊天时间线。通知和历史引用可打开侧栏定位原消息；选择回复后，引用随本次用户消息保存。网页写入与助理工具共用版本检查和幂等事务；旧通知保留原事务引用，点击时读取最新状态。原提醒业务继续保留，快捷录入、每日汇总、执行委派及其他连接器不属于本阶段。

近期已发生的事件可进入基础关注，由后台审视是否需要询问结果；这不等于用户已授权持续执行。明确委托持续跟进后，助理按约定跟进。用户反馈可以补充进展、预期结果时间和明确的下次联系时间，联系安排不代替截止时间；没有新依据时等待，完成、取消或明确停止后不恢复跟进。

默认 `personal_tasks.followup_enabled: true`、`personal_tasks.native_notifications_enabled: false`，主动扫描仍受 `scheduler.enabled` 总开关控制。Windows 原生后端可用项目解释器安装可选依赖：`.venv\Scripts\python.exe -m pip install -e ".[windows]"`，并在配置中明确开启原生投递，设置可信本机 `personal_tasks.web_origin`（默认 `http://127.0.0.1:8765`）。原生开启后浏览器停止认领系统弹窗；原生关闭时，浏览器系统通知仍要求网页打开且已授权。Docker/Linux 可继续运行普通功能，不提供宿主通知桥。

原生后端须在当前 Windows 用户环境中保持运行。独立客户端可以在托盘常驻，登录启动需在桌面设置中主动开启。系统接受通知不等于用户已看到。崩溃留下的投递未知记录不自动重发，明确失败可手动重试。

### 主动感知与持续关注

在助理中可以说“帮我等报销结果，周五 15 点还没收到再问我”，也可以明确要求“周五 15 点无论有没有结果都汇报”。前者到时复查，后者保留汇报约定。独立关注可以关联事务，事务完成不代表报销结果已经收到。

默认 `awareness.read_grants: []`，不会自动读取邮箱等外部来源。需要外部信息时，先按[后台任务指南](docs/background-tasks.md#持续读取授权)配置只读范围，再让助理试读和登记。首次完整采集建立基线，此前的内容不会作为新消息主动汇报。覆盖有缺口时，“未查到”不能证明没有发生。

从通知或助理“事务跟进”栏查看原话、当时依据和最新进展，也可以直接追问“你上次说报销有什么进展，依据是什么？”旧消息被更正后仍保留原文，当前授权决定可见范围。“后台任务”页面可查来源采集、持续关注和后台委托，分别停止采集、停止某项关注或停止任务安排。

自动采集和判断依赖 `scheduler.enabled`。关闭 `personal_tasks.followup_enabled` 只关闭事务进度判断。升级前请先[离线备份并确认 v13 回退条件](docs/background-tasks.md#个人助理数据库升级和回退)。以下旧阶段的验证记录不覆盖此次升级。

已在独立数据中动态验证真实模型的授权跟进、主动联系、引用反馈、延后联系、改期与完成停止；Windows 通知的实际显示与点击由用户确认。第一阶段收尾重新核对了此前 31 项 Runtime 失败，维护当前接口测试并修复委派未知结果恢复，相关 Runtime 回归已通过；不据此宣称全仓库测试全绿。详细范围见 [第一阶段收尾验收](docs/Development/personal-assistant/phase-one-closing-verification.md)、[PA-04 规格](docs/Development/personal-assistant/pa4-TaskFollowup/spec.md) 和 [原验收记录](docs/Development/personal-assistant/pa4-TaskFollowup/verification.md)。

实施范围、测试、前后截图及限制见[前端补齐与视觉改造开发说明](docs/Development/gui/前端与ChatGPT差距及补齐建议.md#9-实施结果与验收记录2026-10-23)。当前入口面向本地使用。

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

在 CI 中运行冻结 Dataset 的回归闸门：

```bash
dotclaw --eval-ci <dataset>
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

需要跨会话记忆时，按[个人 Hub 接入指南](docker/shared-memory.md)联合启动或连接已有实例。原生宿主在 `config.yaml` 填写 `shared_memory`，使用本机可达地址及本安装独有的 `client_id`。启用后普通完整对话会在轮末自动提交，模型可按需查询；本人明确要求时可记住、更正或调整用途。禁用工具和角色授权仍然有效。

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

重启后配置生效。执行时还会检查全局策略、实际资源和运行绑定。后台报告的受限预授权见[后台任务使用指南](docs/background-tasks.md)。

个人助理和后台执行者的示例配置都将 `builtin.tools.discover` 和 `builtin.tools.load` 列为已授权的常驻工具。前者按名称或描述查找其他已授权工具，后者按准确名称加载。加载成功后，模型从下一轮起才能调用对应工具。新运行不继承上一次的加载清单，恢复原运行时会再次过滤已经撤销的权限。

---

## 工具失败反馈与任务内限制

工具失败会作为工具结果消息回灌给模型，保留状态、工具错误码/类型、错误说明、执行证据和副作用确定性。普通工具失败不会自动结束整个 Run；当前批次结果齐备后，Runtime 才继续下一轮模型调用。持久化、状态或恢复契约错误仍是运行控制故障。

审批拒绝会产生 `APPROVAL_DENIED` 结果并继续任务。同一 Run 内，相同调用及已冻结的文件读写资源操作不会再次执行或重复请求审批；同工具、同规范化参数的连续执行失败达到 3 次后，第 4 次调用会被准入规则拦截。成功结果会清零该组合的连续失败计数；预检失败、审批等待/拒绝、运行时拦截、恢复和取消不计入执行失败。

限制从当前 Run 的调用账本派生并随账本恢复，不跨 Run 共享。副作用未知或声明未知的调用会保存为 `uncertain`，并只在当前 Run 内封禁该工具名称；模型仍可使用其他工具。声明无副作用的未知结果以失败和未知执行证据回灌，不封禁工具。运行时不查询外部系统来确认副作用，也不提供解封操作；后续 #52 再处理外部核验与解除封禁。

## Tool 与 MCP

Builtin Tool 使用 `@tool` 声明并在启动时自动发现，当前覆盖工作区文件、进程执行、系统信息、计算以及 Tavily、Open-Meteo 等固定网络 Provider。配置个人 Hub 后，宿主另行注册 `builtin.memory.lookup` 与 `builtin.memory.change`。

所有 Tool 都经过统一 Registry、安全策略和执行结果契约。网络工具只访问代码预声明的服务与主机，不提供 Agent 可控的任意 URL 抓取能力。

MCP Tool 使用：

```text
mcp.<server>.<tool>
```

接入同一 ToolRegistry。当前只注册 MCP tools；resources 和 prompts 保留 Client 原生接口。Server 连接与 Tool 调用分别受 `mcp.connect`、`mcp.call` 策略控制，仓库默认没有配置 MCP Server。

---

## 运行维护

从本机工作区进入「运行维护」，查看调度、模型、重要来源和存储的最近证据，按用途和币种核对模型开销。持续影响使用的故障才发站内通知，恢复时更新原通知。宿主退出后不会继续巡检。遇到失败可从运行详情预览诊断摘要，保存时会重新检查权限和内容。

**旧库首次升级前先停写并创建验证过的备份。** 本版按 v11 → v12 → v13 顺序升级，旧回执与当前数据不一致时停止启动。服务无法启动也可以离线检查。详见[本机检查、价格表、备份和恢复指引](docs/wiki/运行维护.md)。

## 数据与运行事实

默认运行与评测数据保存在本地 `data/` 下。Session 只保存真实会话元数据和成功投影；运行事实按 Run 独立存放，后台产物归属后台任务：

```text
data/
├── personal-assistant.sqlite3
├── mobile.sqlite3        # 开启手机访问后生成，保存主机身份和设备绑定
├── mobile.key            # 主机私钥，Windows 上由当前系统用户保护
├── personal-assistant.sqlite3.operations.sqlite3
├── personal-assistant.sqlite3.maintenance/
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
- 个人事务、提醒、关注、采集和后台任务共用 `personal-assistant.sqlite3`，当前 SQLite `user_version` 为 12。
- 后台任务的配置、权限、文件产物和旧数据迁移说明见[后台任务使用指南](docs/background-tasks.md)。

状态与 Checkpoint 的关系是：

```text
AgentRun.state
→ 当前唯一持久化控制状态

Checkpoint.action
→ 从哪个 operation node 继续执行

Checkpoint.pending
→ 恢复该 operation 所需的最小引用
```

详细状态迁移、数据契约和恢复顺序见 [Runtime 模块 Wiki](docs/wiki/Runtime%20模块总体说明.md)。

---

## 项目结构

```text
dotClaw/
├── src/dotclaw/
│   ├── agent/           # AgentIdentity 与声明加载
│   ├── bootstrap/       # ApplicationHost 与应用入口
│   ├── channel/         # CLI、Web、局域网手机入口和运行级输出适配
│   ├── config/          # 配置模型、加载与兼容
│   ├── context/         # Slot、Plan、缓存与物化
│   ├── eval/            # Fixture 评测、Dataset、Playback、Gate 与失败归因
│   ├── llm/             # Provider、Router、Proxy 与 Reasoning
│   ├── mcp/             # MCP Client、Provider 和 Tool Adapter
│   ├── memory/          # 静态知识分块、索引与检索
│   ├── shared_memory/   # 个人 Hub 取材、维护与轮末交接
│   ├── orchestration/   # Task、Broker 与 Delegation
│   ├── runtime/         # Domain、Application、Ports 与 Adapters
│   ├── scheduler/       # APScheduler 提醒扫描生命周期
│   ├── session/         # Session 与 Conversation
│   ├── skills/          # Skill 扫描与 Registry
│   ├── tools/           # Tool 定义、Registry、安全与执行
│   ├── trace/           # Runtime 事实的只读 Trace 重建与显式导出
│   └── journal/         # 旧观测设施，当前未进入 Runtime 主链
├── .dotclaw/agentConfig/
├── docs/wiki/
├── skills/
├── android/             # 个人助理 Android 客户端
├── tests/
├── .env.example
├── config.example.yaml
├── model_router_config.example.yaml
├── config.yaml                 # 本地文件，Git 忽略
├── model_router_config.yaml    # 本地文件，Git 忽略
└── pyproject.toml
```

---

## 测试

安装开发依赖后运行：

```bash
python -m pytest
```

默认收集整个 `tests/`，包括已迁移的记忆、技能、指标、日志和命令行测试。见[测试迁移清单](docs/Development/test-migration.md)。

按模块运行：

```bash
python -m pytest tests/runtime_v2
python -m pytest tests/tools
python -m pytest tests/context
python -m pytest tests/llm
python -m pytest tests/trace
python -m pytest tests/eval
```

---

## 当前边界

dotClaw 当前明确定位为本地、单进程 Agent Harness：

- Session 协调使用进程内 `asyncio.Lock`，不是跨进程租约；
- Session、Run、Checkpoint 和审批主要使用本地文件存储；
- `AgentRunState` 与 Checkpoint 新格式不兼容旧 phase/status 数据；开发和测试环境升级后需要清理旧 Session/Run 数据；
- `resume_run()` 可以根据 `Checkpoint.action` 恢复 LLM 或 Tool operation node，但有副作用 Tool 不保证跨崩溃 exactly-once；
- Tool 安全链不是操作系统级强沙箱；
- LLM 和 Tool 的取消当前主要是 best effort；
- Delegation 的 child Run 可以异步执行并挂起父 Run，但 Task、结果缓存和等待映射主要保存在内存，进程重启后不能继续原等待关系；
- Config、Agent Identity 和 Tool Registry 不支持运行时热重载；
- Journal 尚未进入 ApplicationHost 主链；Scheduler 扫描依赖单应用进程管理同一 SQLite 数据目录；
- MCP resources 和 prompts 尚未进入 Agent 能力主链。
- Eval 不提供 LLM Judge、真实副作用回放或运行期间进度 UI；Re-execution 不进入 CI Gate，Tool、审批和委派仍必须由 Fixture 覆盖。

这些边界是当前实现状态，不代表已经完成的分布式或生产级能力。

---

## 开发者文档

完整源码地图、模块边界、调用流程、设计取舍和修改入口见：

- [dotClaw 开发者 Wiki](docs/wiki/readme.md)
- [Runtime 模块](docs/wiki/Runtime%20模块总体说明.md)
- [Bootstrap 与应用入口](docs/wiki/Bootstrap%20与应用入口模块总体说明.md)
- [Context 模块](docs/wiki/Context%20模块总体说明.md)
- [Tool 模块](docs/wiki/Tool%20模块总体说明.md)
- [Config 模块](docs/wiki/Config%20模块总体说明.md)
- [Eval 模块](docs/wiki/Eval%20模块总体说明.md)

其余模块由 Wiki 首页统一导航。

---

## License

本项目采用 [MIT License](LICENSE)。

---

<div align="center">

**dotClaw · 用清晰的工程边界组织 Agent 能力与可靠执行**

</div>
