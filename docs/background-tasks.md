# 后台任务使用指南

后台任务适合需要稍后执行或持续执行的工作。工作台和个人助理都可以登记任务；后台运行使用独立、受限的身份，不依赖前台聊天持续打开。

## 创建、查看与接管

两个入口都支持立即运行、指定时刻运行和周期安排。任务可以独立存在，也可以选择关联一条个人事务；关联只是业务链接，不改变运行归属。Web 工作区的“后台任务”页面可查看任务安排、最近执行状态和产物。

停止安排只阻止未来触发。需要中止当前工作时，在对应执行上选择“停止本次执行”。停止请求受理后，等待执行状态确认是否已经停止。

在后台通知中点击“在助理中处理”，或让助理查找上次工作。定位到唯一执行后，可以查看当前进展和需要处理的操作。后台详情也提供同样的控制。模型能查询或申请继续，没有替你批准的工具。

- 修改原稿前，先核对目标文件、原稿版本和拟写内容，再选择“批准本次”或“拒绝”。批准只对本次变更有效。原稿已变化时需要重新读取和审阅。输入“继续”、关闭页面或将通知标为已读都不会批准操作。
- 等待审批期间可以关闭网页，服务重启后可重新打开原操作。等待暂停系统执行计时，任务硬截止与单轮有效期仍会到期。
- 有安全检查点时，系统尝试继续原执行。暂时失败后可选择“继续执行”。如果无法确认之前的写入是否生效，系统会阻塞该安排并提示核实，不会自动重写。
- 已完成的报告需要修改时，可以告诉助理引用旧报告创建后续委托。旧执行和原有产物都会保留。

后台通知受应用配置的联系时段控制。默认时区为 `Asia/Shanghai`，默认联系时段为每天 09:00–20:00；静默通知仍可在站内查看。Windows 原生通知是可选投递方式，本文不代表系统弹窗已做动态验证。

## 后台身份与写入授权

应用使用专用身份 `.dotclaw/agentConfig/background-default.yaml`。它的权限来自 `config.yaml` 中 `rbac.bindings.background-default` 指向的角色。角色卡只设置常驻工具。资料引用和“不要联网”等工作指令不会改变授权。要强制禁用某个工具，请从对应角色移除它或在全局禁用。

默认保留 `workspace.write: ask`。若要让后台自动交付新报告，在全局和对应角色的规则中都显式允许 `background.artifact.create`。以下示例假设该角色名为 `worker`，只展示需要合并的配置项。保留已有角色绑定、工具列表、其他规则和拒绝路径，确保该角色已获 `builtin.background.save_artifact` 权限。

```yaml
background:
  enabled: true
  model_id: ""
  max_concurrent: 2
  max_run_seconds: 1800
  workspace_root: "./data/background-workspace"

tools:
  policy:
    workspace_root: "." # 按实际文件位置收窄到最小合适父目录
    rules:
      workspace.write: ask
      background.artifact.create: allow

rbac:
  roles:
    worker:
      rules:
        background.artifact.create: allow
```

预授权仅允许在本次执行的产物目录内新建文件，同名文件不会被覆盖。路径禁令、写入拒绝和额外的显式审批要求仍然有效。后台用普通文件工具修改原稿至少需要一次审批。无需为此放开全局普通写入或修改无人值守档案。

后台自动扫描由 `scheduler.enabled` 控制，默认配置为启用；关闭它会停止提醒 Scheduler 的周期 tick，也就不会自动派发到期后台任务。

## 产物和安全边界

`builtin.background.save_artifact` 保存 UTF-8 文本（最多 10 MiB），适用于 Markdown、TXT、JSON、CSV 或 HTML 等内容。文件保存后可从对应任务执行详情下载。引用旧报告时使用登记的产物，保留原文件。

文件访问的哈希校验和短时路径锁用于协调本应用内的受控操作，不约束外部编辑器或其他进程。若文件已落盘、但结果尚未写入工具账本，系统无法确认这次副作用是否完成，因此不会自动重写该文件。若成功回执已入账而产物索引尚未登记，则核验文件哈希后只补索引，不重写文件。

## 旧运行数据迁移

旧版 Session 内的 `agent_runs` 目录是迁移来源。新 Runtime 使用 `runtime.directory`（默认 `./data/runtime`），将运行事实放在 `runs/{run_id}`，审批放在 `approvals/`。Session 元数据默认仍在 `./data/sessions`。个人事务、提醒和后台任务数据库默认是 `./data/personal-assistant.sqlite3`。升级前请一起备份数据库、运行目录及配置，并完成[权限配置迁移](../src/dotclaw/config/RBAC迁移.md)。旧审批缺少原稿版本时不能直接批准覆盖。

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
