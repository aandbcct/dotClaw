<p align="center">
  <img src="frontend/public/desktop-icon.svg" width="80" alt="">
</p>

<h1 align="center">dotClaw</h1>

<p align="center"><strong>运行在你电脑上的 AI 个人助理，帮你安排日程、跟进事务、在后台完成任务。</strong></p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="docs/windows-client.md">Windows 客户端</a> ·
  <a href="android/README.md">Android</a> ·
  <a href="docs/background-tasks.md">后台任务</a> ·
  <a href="#开发与扩展">开发与扩展</a>
</p>

**「下周的产品演示只有 15 分钟，怎么留出时间给观众提问？」**

在 dotClaw 里，你可以先和模型推敲讲解顺序，再让助理查日历、安排彩排，把演示准备清单交给后台整理。只要后端在运行，关掉网页也能继续处理。回来后，从通知打开清单，或直接追问哪些事项还需要现场确认。

你可以在 **Web 或 Windows** 上使用同一个工作区，配对后用 **Android** 接着聊。开发者可以复用底层的 [Python Agent 运行框架](docs/runtime-guide.md)，为自己的工具接入审批、执行记录和中断恢复。

![Windows 客户端中的演示准备对话，包含时间分配、断网预案和关联的后台整理任务](docs/assets/desktop-chat.png)

<details>
<summary>展开查看后台交付的文件与执行历史（Windows 客户端，示例数据）</summary>

![演示资料整理已完成，可下载准备清单、查看关联事务和执行历史](docs/assets/background-result.png)

以上两张图来自 [Windows 客户端验收](docs/Development/windows-client/audit.md)，使用示例数据。

</details>

## 从一次演示准备开始

[接入模型](#接入模型)后，在 **个人助理** 中逐条发送。每一步都可以在工作区里核对结果。

| 你说 | 在哪里核对 |
| --- | --- |
| 明天 14:00 到 15:00 有组会，帮我记下来。 | 打开 **事务 → 周视图**，核对组会的起止时间。 |
| 明天 13:00 到 18:00 还能在哪些时间彩排 90 分钟？先别安排。 | 查看候选时段。查询不占用时间，默认仅核对本地日程。 |
| 选第一个时段，帮我排上，提前 15 分钟提醒我。 | 在 **事务** 核对彩排和提醒。若有新冲突，在原对话中改选或放弃。 |
| 请在后台整理一份演示准备清单，涵盖投影、音量、断网备用录屏，保存成文件。 | 在 **后台任务** 查看进度、待批准操作和交付文件。 |
| 帮我持续跟进现场设备的准备进度，明天上午 10 点先问我一次。 | 在 **通知** 查看联系记录，从原消息回复进展。 |

**提醒** 到点通知你，**跟进** 会根据你的反馈调整下一次联系，**后台任务** 则由助理实际执行。任务需要审批时，可以先查看目标和拟写入的内容，再决定是否继续。[如何接管或停止任务](docs/background-tasks.md)

<details>
<summary>如果安排变了，或者想知道助理为什么来问？</summary>

- **改期**　告诉助理「组会延长到 16 点，重新安排彩排，先给我看方案」。核对时段、提醒和受影响的安排后，再在原对话确认。可以向助理追问操作回执或要求撤销。
- **跟进**　回复「音响已经确认，投影仪还在等，后天再问我」。推迟联系不会自动修改事务截止时间。
- **追问**　即使没点通知，也可以问「你上次说设备还缺什么？当时的依据是什么？」外部来源需要单独授权，未接入的邮箱或日历不在核对范围内。

</details>

## 快速开始

第一次体验推荐用 Docker 打开 Web 工作区。要配对手机或管理本机连接器，优先选择 [Windows 本机模式](docs/windows-client.md) 或 [源码运行](#从源码运行)。已有服务可直接看[各端如何连接](#选择使用入口)。

### 用 Docker 打开工作区

准备 Git、Docker 和 Docker Compose 2.24+。Windows 上使用 Docker Desktop 的 Linux 容器模式。以下步骤适用于全新目录，已有数据请先读[升级说明](#数据与升级)。

```sh
git clone https://github.com/aandbcct/dotClaw.git
cd dotClaw
docker compose -f compose.yml up --build -d
docker compose -f compose.yml ps
```

服务显示 `healthy` 后打开 [http://127.0.0.1:8765](http://127.0.0.1:8765)。默认模型是占位配置。**无需密钥即可在「事务」手动新建日程、切到周视图并刷新核对。** 要使用对话和后台模型任务，继续下面的配置。

### 接入模型

在仓库根目录将 [model_router_config.example.yaml](model_router_config.example.yaml) 复制为 `model_router_config.yaml`。模板的首选聊天模型和向量模型使用 Qwen。确认账号能调用所选模型，在根目录新建或编辑 `.env`，填入以下两行，替换密钥占位值。

```dotenv
DOTCLAW_ROUTER_CONFIG=./model_router_config.yaml
QWEN_API_KEY=替换为你的密钥
```

<details>
<summary>使用其他兼容 OpenAI Chat Completions 的服务</summary>

改用[单模型模板](docker/model_router_config.example.yaml)创建根目录的 `model_router_config.yaml`，保留上面的 `DOTCLAW_ROUTER_CONFIG` 设置。

1. 把 `providers.local.base_url` 改成接口根地址。容器访问宿主机的模型服务时，使用 `host.docker.internal` 代替 `localhost`。
2. 把 `providers.local.api_key` 改成 `${OPENAI_API_KEY}`，在 `.env` 里用 `OPENAI_API_KEY` 代替 `QWEN_API_KEY`。
3. 将 `models.default.model_id` 改为实际支持工具调用的模型标识。没有向量模型时保留模板里的 `embedding: {priority: []}`。

</details>

重新创建容器，让挂载和环境变量生效。

```sh
docker compose -f compose.yml up -d --force-recreate
```

重新打开 **个人助理**，试着问「我明天有哪些安排？」并和周视图对照。端口冲突时可在 `.env` 中设置 `DOTCLAW_PORT=18765`，重新创建容器后访问新端口。更多选项见 [Docker 部署与开发](docs/docker.md)。

### 选择使用入口

| 入口 | 如何使用 | 数据与运行位置 |
| --- | --- | --- |
| Web | 浏览器打开后端地址 | 后端保存记录。关闭网页后，调度器仍可生成站内通知，浏览器弹窗需要页面打开并授权。 |
| [Windows x64](docs/windows-client.md) | 自行构建安装包，首次启动选「在本机运行」或「连接已有服务」 | 本机模式内置后端，使用独立数据目录。连接模式填写已有服务根地址，与 Web 共用业务记录，退出客户端不停止该服务。 |
| [Android](android/README.md) | 在同一受信局域网，电脑端「设置 → 手机访问」开启并扫码配对 | 通过独立的 HTTPS 端口 `8766` 接续助理、事务和动态。离线可起草和查看缓存，无公网中继或锁屏推送。 |
| [CLI](docs/runtime-guide.md#cli-命令) | 源码安装后从终端启动 | 适合调试工具、审批、恢复和评测。使用本地配置，启动前先退出占用同一数据库的后端。 |

Windows 要沿用已有 Web 的事务和会话，选 **连接已有服务**，填服务根地址，例如 `http://127.0.0.1:8765`。草稿和置顶保存在各自客户端。手机管理和连接器授权只在本机开放，桌面外部连接不转发这些请求。通过 Docker 端口映射访问时，本机校验可能返回 403，默认部署也未映射手机端口。

### 从源码运行

需要 Python 3.13+ 和 Node.js 22.12+。以下为 Windows PowerShell 示例，使用 [uv](https://docs.astral.sh/uv/) 创建虚拟环境。请在新克隆的仓库根目录执行，已有配置请保留。

```powershell
uv venv --python 3.13 --seed .venv
.\.venv\Scripts\python.exe -m pip install -e ".[gui,dev]"
Copy-Item config.example.yaml config.yaml
Copy-Item model_router_config.example.yaml model_router_config.yaml
Copy-Item .env.example .env
```

按[接入模型](#接入模型)填写 `.env` 中的密钥。源码运行直接读取根目录的两个 YAML 文件，无需设置 Docker 路由变量。构建前端并启动本机服务。

```powershell
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
.\.venv\Scripts\python.exe -c "from dotclaw.channel.web.app import main; main()"
```

打开 [本机工作区](http://127.0.0.1:8765)。开发前端时，保持后端运行，在另一终端执行 `npm.cmd --prefix frontend run dev`，访问 [开发页面](http://127.0.0.1:5173)。若只用 CLI，跳过前端构建和 Web 启动，执行 `.\.venv\Scripts\python.exe -m dotclaw`。

## 按需开启的能力

| 想做什么 | 从哪里开始 |
| --- | --- |
| 对照 PDF、表格或截图提问 | [附件问答与语音](docs/Development/multimodal/README.md) · 附件问答只读。要创建事务，先把选中的内容带回助理，核对后发送。识图和转写各需相应模型。 |
| 让助理跨会话记住偏好 | [接入 dotMem](docker/shared-memory.md) · 默认关闭。启用后，完整的普通对话会在轮末自动提交到所配的个人记忆服务。 |
| 跟踪 GitHub Issues 或收件箱变化 | [连接器](docs/Development/connectors/usage.md) · 先试读，再授权持续读取。首次采集建立基线，之后可在后台查看变化。 |
| 让助理操作指定网站 | [浏览器使用指南](docs/Development/tool/browser/usage.md) · 需安装浏览器依赖并配置允许访问的站点和操作。 |
| 在隔离环境中运行代码 | [离线沙箱](docs/sandbox.md) · 配好本机容器引擎和受信镜像后，用 `/sandbox` 发起单次任务。普通消息不会自动进入沙箱。 |

## 数据与升级

- **数据放在哪里**　源码版默认使用 `data/`。Docker 部署版使用命名卷，开发版直接挂载仓库的 `data/` 和 `workspace/`。Windows 本机模式使用 `%LOCALAPPDATA%\app.dotclaw.desktop\host`。同一事务库只应由一个后端管理。
- **哪些内容会离开电脑**　远程模型会收到处理请求所需的消息、工具结果或附件内容。密钥写入本地 `.env`，不要提交到 Git。默认 Web 面向本机单用户，请勿直接暴露到公网。
- **升级前怎么做**　先停止后端，备份数据目录、配置、角色卡和工作区产物。核对[数据库升级与回退](docs/background-tasks.md#个人助理数据库升级和回退)和[角色权限迁移](src/dotclaw/config/RBAC迁移.md)。只更新代码会保留旧授权，新工具可能不可见。

## 开发与扩展

个人助理、普通会话和后台任务共用一套 Python Agent 运行框架。每次运行有独立的消息、工具调用和检查点。审批通过后，框架从原操作继续。外部写入结果不明时，先核对实际结果再重试。

| 开发任务 | 入口 |
| --- | --- |
| 理解一次请求、审批与中断恢复 | [运行机制与时序图](docs/runtime-guide.md) · [运行内核](src/dotclaw/runtime/) · [开发者 Wiki](docs/wiki/readme.md) |
| 新增 Agent 或调整工具权限 | [最小角色示例](docs/runtime-guide.md#最小-agent-配置示例) · [角色卡](.dotclaw/agentConfig/) · [权限配置](config.example.yaml) |
| 修改个人助理与后台执行 | [助理](src/dotclaw/assistant/) · [事务与日历](src/dotclaw/personal_tasks/) · [主动关注](src/dotclaw/awareness/) · [后台任务](src/dotclaw/background/) |
| 修改界面或桌面集成 | [React 工作区](frontend/src/) · [桌面界面](frontend/src/desktop/) · [Tauri 桌面程序](desktop/) · [调试与打包](docs/windows-client.md#在本地构建) |
| 检查行为回归 | [测试目录](tests/) · [执行回放与评测](docs/wiki/Eval%20模块总体说明.md) |

在仓库根目录运行测试。前端与后端的依赖安装见[从源码运行](#从源码运行)。

```powershell
.\.venv\Scripts\python.exe -c "import sys; print(sys.executable)"
.\.venv\Scripts\python.exe -m pytest
npm.cmd --prefix frontend run test -- --dir src
```

## 许可

[项目元数据](pyproject.toml)声明使用 MIT 许可。
