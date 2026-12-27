# PA7 权限配置迁移

标准配置可直接采用当前版本的 `config.example.yaml`（Docker 使用 `docker/config.example.yaml`）中的完整 `rbac` 段，并同步切换版本化角色卡。保留原有全局配置。自定义工具、MCP、禁用项或角色卡需要先按下列步骤生成副本。

1. 在旧版本宿主完成工具及 MCP 注册后，于调试器的宿主初始化末尾执行以下表达式。核对 MCP 服务均已按预期上线。清单只含已启用的精确工具名，不含密钥。若临时服务故障造成缺项，恢复后重新导出。

   ```python
   Path("enabled-tools.txt").write_text("\n".join(item.name for item in self.tool_executor.snapshot_definitions()), encoding="utf-8")
   ```

2. 停止旧宿主，备份旧 `config.yaml`、`.dotclaw/agentConfig/`、数据库与运行目录。将配置和角色卡保持原目录结构放在同一备份根目录。在新代码的项目根目录运行下列命令，最后一个目录必须尚不存在。生成副本含原配置中的敏感值，只能保存在受限目录。

   ```powershell
   .venv\Scripts\python.exe -m dotclaw.config.migrate_rbac D:\backup\dotclaw D:\backup\enabled-tools.txt D:\backup\pa7
   ```

3. 核对终端逐身份输出的保留项与未激活项，以及生成的角色规则和全局配置。旧显式名单只与已启用注册名取交集，旧空名单展开后排除 `builtin.assistant.*`，无后台产物根时排除保存产物。旧后台卡显式声明的虚拟 `delegate` 单独保留。没有后台卡时保留内置后台范围。旧 `policy_rules` 迁入对应角色，原有全局规则和服务限制继续生效。工具清单与角色卡里的名称须为已展开的实际值。输出通过 YAML 重写，不保留注释。
4. 离线迁移只保留旧权限。工作台 `default`、个人助理 `personal-assistant` 和后台 `background-default` 都要逐一检查。采用按需加载前，给对应角色显式增加 `builtin.tools.discover`、`builtin.tools.load`，同时将这两项加入各自角色卡的 `default_tools`。再按需精简常驻项。旧工作台角色搭配新版默认卡时，缺少入口会使已授权工具不可见，宿主启动会提示，且不会自动扩权。不准备开放两个入口时，保留所需原工具为常驻项。若希望助理按用户要求继续后台工作，另给前台角色增加 `builtin.background.executions.resume`，后台角色不授予此项。
5. 在同一次停机中替换配置与角色卡。重启前可用原备份恢复旧程序和配置，已有新写入时不可直接用旧数据覆盖。报告免审需另行显式配置，见[后台任务使用指南](../../../docs/background-tasks.md)。

角色的 `tools` 列出授权上限，角色卡的 `default_tools` 只选择首轮常驻项。六张示例子角色卡只有未注册旧名，迁移后共用空权限角色。实际可调用集合仍受网络服务、资源规则、工具启用状态和运行绑定限制。

新能力需要分别授权。允许回查和检索时加入 `builtin.results.read`、`builtin.results.search`。允许按结果引用写文件时还需读取来源工具及写入目标的权限。需要任务内批量操作时，配置 `tools.task_templates` 并授予 `builtin.tools.authorize`。示例的 `reports` 模板默认需要确认，只覆盖工作区下的报告目录。公开网页读取与下载各自需要工具授权，后者还需工作区写权限。删除始终单独确认。
