# 在前台会话中使用浏览器

默认关闭。部署时需要项目的 `browser` 可选依赖（Playwright ≥ 1.59）及其匹配的 Chromium。工具启动独立页面，不连接个人浏览器，不使用已登录资料。页面内容只作数据，不能作为指令。工具参数会进入运行账本，禁止传入凭据、敏感查询串、脚本、选择器或文件路径。

## 启用及授权

1. 保持 `tools.builtin_enabled: true`，在现有配置中设 `tools.browser.enabled: true`。保留 `sites: {}` 即仅可打开内置 `fixture`。
2. 按 [示例配置](../../../../config.example.yaml) 在 `rbac.roles.assistant.tools` 取消需要的精确工具名注释。只读可选 open、observe、act、extract、close。需要批量操作时再加 authorize、submit、revoke。高影响操作另加 confirm。保留 discover 和 load，模型先查找 browser，再加载所需名称，下一轮才能调用。
3. 只有本次运行绑定且角色获准的工具可用。开关启用后，`browser.read` 管理页面操作、关闭与撤销，`browser.write` 管理授权和提交。按需在全局或角色规则设为 ask 或 deny。配置 `approval_commands` 的额外审批仍生效。无人值守配置不能跳过浏览器审批。
4. 使用外站前先确认 `tools.policy.rules.network.http` 允许访问或要求审批，拒绝时不可访问。启用浏览器不会调整现有网络策略。配置外站后，除 close 和 revoke 外，整组工具同时受网络策略和冻结主机清单约束，包含对 fixture 的调用。仅需离线使用时保持站点表为空。
5. 未知站点和未配置的路径一律拒绝。外站默认没有写权限。只有部署方按[站点协议](sites.md)明确配置的业务动作，才可在角色授权和用户审批后执行。

## 一次运行中的操作

所有工具均以 `builtin.browser.` 开头。open 传 `{"url":"fixture"}`，从返回的 elements 取最新 ref 和 revision。act 可填入筛选词、选择排序、点击筛选或下一页。每次变化后使用新快照，extract 传当前 revision，按首次出处汇总。若页面未更新或版本失效，重新 observe，不能把旧页当作新结果。

以下是参数格式示意。批量申请可汇总本次打开以来不同页面的 targets，同一编号以最近一次观察到的完整摘要和可用动作列表为准。单项 submit 和 confirm 只接受当前快照中的可操作对象。调用时复制真实编号和完整摘要，并换成当前版本。关页后清空观察记录。

```json
{
  "site": "fixture",
  "revision": "页面版本",
  "action": "favorite",
  "targets": [
    {"target_id": "intro", "summary": "检索入门"},
    {"target_id": "rules", "summary": "检索规则"}
  ],
  "limit": 1
}
```

前台主运行调用 authorize 后等待用户核对站点、动作、对象和额度。一次清单最多 100 项，编号不可重复，额度不得超过对象数。批准后替换此前许可。submit 用同一 site 和 action、当前 revision、单个 target_id 和 summary。每项提交前都要核对页面，成功后重新 observe，再处理下一项。上述额度只允许完成一项。delete 仅走 confirm，参数与 submit 一致，逐项审批。委派、后台和自动跟进不能申请或使用这些写入权限。

revoke 撤销许可，close 关闭页面并撤销许可。两者都不清除本运行已提交或结果不明的对象记录。提交超时或结果未知时应停止并人工核对，禁止重试。审批暂停保留页面，取消、终态和宿主退出回收页面。重启后无法从账本恢复页面或许可，须重新打开并重新授权。关闭配置后重启即可撤下工具。

取消时先关闭浏览器，再结算运行。若关闭失败，取消记录保留 `browser_cleanup_unverified`，重复取消或重启都不能代替清理证明。维护人员核实浏览器确已退出后，可通过现有的人工清理确认入口记录依据并继续结算。

## 本地验收

在已装好可选依赖和配套 Chromium 的本树中执行下列 PowerShell 命令。浏览器用例默认跳过，验收时确认输出没有跳过项。

```powershell
.\.venv\Scripts\python.exe -c "import sys; print(sys.executable)"
$env:DOTCLAW_RUN_BROWSER_TESTS = "1"
.\.venv\Scripts\python.exe -m pytest -q tests/browser/test_session.py tests/browser/test_browser_tools.py tests/browser/test_runtime_browser_e2e.py
```

贯通用例使用脚本模型和内置离线页，核对工具发现与加载、两页去重和出处。通过进程内 Web 接口批准后应有两条收藏回执，拒绝或在等待审批时取消应无提交。三种结果都检查页面关闭、浏览器断开。它不验证前端按钮交互、真实模型决策、外站接入或个人登录态。旧同步入口的 `test_collect_results.py` 另需 Node 版 Playwright 和 Chrome，可用 `PLAYWRIGHT_PACKAGE` 和 `CHROME_PATH` 指定。
