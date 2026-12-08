# 后台任务使用指南

后台任务适合需要稍后执行或持续执行的工作。工作台和个人助理都可以登记任务；后台运行使用独立、受限的身份，不依赖前台聊天持续打开。

## 创建、查看与停止

两个入口都支持立即运行、指定时刻运行和周期安排。任务可以独立存在，也可以选择关联一条个人事务；关联只是业务链接，不改变运行归属。Web 工作区的“后台任务”页面可查看任务安排、最近执行状态和产物。

停止安排会阻止未来的触发，不等于停止正在执行的本次运行；需要中止当前执行时，应在该次执行上单独选择停止。后台审批与暂停后续跑当前尚未提供，后续由 #67 处理；跨主题统一入口编排也不属于当前能力。

后台通知受应用配置的联系时段控制。默认时区为 `Asia/Shanghai`，默认联系时段为每天 09:00–20:00；静默通知仍可在站内查看。Windows 原生通知是可选投递方式，本文不代表系统弹窗已做动态验证。

## 后台身份与写入授权

应用使用专用身份 `.dotclaw/agentConfig/background-default.yaml`。它只允许配置的文件读写、目录列表、受控网页搜索、产物保存和受限委派，不包含进程执行工具。不要把密钥写进任务提示或本示例。

默认 `workspace.write` 是 `ask`，而 `tools.unattended_allow_profiles` 默认为空。若明确需要后台无人值守写入，必须同时把写入策略设为 `allow`，并在无人值守档案中列出 `workspace.write`。这是全局工具策略，会影响普通交互工具调用；不应误认为它只作用于后台。建议把 `workspace_root` 收窄到包含后台工作区及必要输入文件的最小父目录，并继续让 `process.exec` 保持 `ask`。

```yaml
background:
  enabled: true
  model_id: ""
  max_concurrent: 2
  max_run_seconds: 1800
  workspace_root: "./data/background-workspace"

tools:
  unattended_allow_profiles:
    - workspace.write
  policy:
    workspace_root: "." # 按实际文件位置收窄到最小合适父目录
    rules:
      workspace.write: allow
      process.exec: ask
```

如果不愿意全局放开 `workspace.write`，保留默认 `ask`；无人值守写入不会获得授权。代码仓库中的配置模型提供后台默认值，配置文件可按需显式写出上面的 `background` 段。

后台自动扫描由 `scheduler.enabled` 控制，默认配置为启用；关闭它会停止提醒 Scheduler 的周期 tick，也就不会自动派发到期后台任务。

## 产物和安全边界

`builtin.background.save_artifact` 保存 UTF-8 文本（最多 10 MiB），适用于 Markdown、TXT、JSON、CSV 或 HTML 等内容；不生成 DOCX 或 PDF。文件保存后可从对应任务执行详情下载。写入仍受 `workspace.write` 策略约束。

文件访问的哈希校验和短时路径锁用于协调本应用内的受控操作，不约束外部编辑器或其他进程。若文件已落盘、但结果尚未写入工具账本，系统无法确认这次副作用是否完成，因此不会自动重写该文件。若成功回执已入账而产物索引尚未登记，则核验文件哈希后只补索引，不重写文件。

## 旧运行数据迁移

旧版 Session 内的 `agent_runs` 目录是迁移来源；新 Runtime 使用 `runtime.directory`（默认 `./data/runtime`），将运行事实放在 `runs/{run_id}`，审批放在 `approvals/`。Session 元数据默认仍在 `./data/sessions`。个人事务、提醒和后台任务数据库默认是 `./data/personal-assistant.sqlite3`，SQLite `user_version` 为 7；Runtime 文件格式版本为 5。

先停掉正在运行的 dotClaw，再从仓库根目录检查迁移计划：

```powershell
.venv\Scripts\python.exe -m dotclaw.runtime.migrate_storage --config config.yaml --check
```

检查输出无误后执行：

```powershell
.venv\Scripts\python.exe -m dotclaw.runtime.migrate_storage --config config.yaml --apply
```

`--check` 只扫描并校验；`--apply` 自动在 Runtime 目录旁创建带唯一后缀的备份，并在数据库位于旧 Session 根目录之外时通过 SQLite backup API 另备份数据库。迁移先写入 staging 目录，再发布带完成状态的 `migration_manifest.json`。旧来源目录不会删除。若发现旧 `agent_runs`，应用启动要求目标 Runtime 有与当前来源、目标路径匹配的完成清单；不要让新旧版本同时使用这些数据目录。CLI 没有手工指定备份路径的参数。

2026-12-08 已完成隔离动态回归、真实模型报告链路及本地 Docker 数据迁移验证；具体范围见 [开发计划 §14](Development/personal-assistant/pa5-BackgroundExecution/plan.md)。迁移操作仍需针对部署环境检查路径并保留备份。
