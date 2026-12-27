# W · 独立 Windows 客户端

## 问题与边界

在新电脑安装、配置和直接使用 dotClaw，关闭窗口后仍能收提醒，点通知回到原对象。只负责 Windows 客户端。移动端、IM 和远程投递归 E。

## 当前方案

用户授权按本基线完成计划和开发。采用 Tauri 2、WebView2、内置 React 和私有 Python 运行环境。默认托管独立本地服务，可选择已有服务。复用业务接口、消息状态、通知认领和宿主调度。Windows 独立组织导航、输入、工作页、设置与窗口交互。按 Interface Design 和 Impeccable 的层级、排版和交互建议，通过真实窗口验收。

## 当前讨论点

无待用户裁决的事项。基线没有通用远端认证，远端只接受已有 HTTPS 认证网关。不擅自发布安装包或操作个人数据。

## 重要决定

- 用户确认 A。窗口关闭隐藏到托盘，明确退出停止所管进程，外部服务不受影响。不安装常驻系统服务。
- 用户要求学习 Codex 和 Orca，解决沿用网页样式、常用功能未适配的问题。参考 [Codex Windows 界面](https://developers.openai.com/images/codex/windows/codex-windows-dark.webp) 的侧栏、正文宽度与输入区，参考 [Orca 工作区](https://github.com/stablyai/orca/blob/main/docs/assets/readme-hero.jpg) 的多标签及[快速跳转](https://orca.dev/docs/model/quick-open)。保留 dotClaw 的助理、事务、通知与后台工作流程。
- 两次独立审美评审先看 Windows 实机截图。参考 [WinUI 桌面设计指引](https://github.com/openai/skills/tree/main/skills/.curated/winui-app) 和 [Impeccable 评审维度](https://github.com/pbakaus/impeccable/blob/main/plugin/skills/impeccable/reference/critique-rubric.md)，用同一任务改版前后的首屏、操作路径和窄窗反馈检验结果。依照 [Windows 标题栏指引](https://learn.microsoft.com/en-us/windows/apps/design/basics/titlebar-design) 保留原生窗口标题栏，移除重复品牌与常驻标签行，改用“已打开”和快捷键。助理短汇报靠近输入区，明确追问后再引用。后台任务先显示结果和文件。
- 依据开发目标能判断的技术、交互和验收细节由 W 负责人确定。只讨论无法据此消解的需求分歧。
- 保护已有数据优先。新装使用专属目录，连接旧部署走接口，不自动接管旧库。
