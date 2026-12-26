# 使用内置连接器

从本机打开 dotClaw 设置，选「连接器」，输入服务名或按分类筛选。每个条目保存一份配置。先查看接入说明，再填写服务所需的授权信息，默认只读。自定义服务继续通过「MCP」管理。

例如，想知道一个仓库有哪些新问题，可以选择 GitHub Issues，填写仓库所有者、仓库名和仅对该仓库有 Issues 读取权的令牌。安装后先试读，再确认持续读取。试读只验证第一页并显示条数。看到「运行中」且有最近成功时间，才表示完整基线已经建立。此后可在已有来源与主动感知入口查看变化。超限、缺页、返回结构错误或失权时不会以残缺结果替换基线。

## 如何选择

下表按使用目的归组。安装后展开「已注册工具」查看本次实际发现并获准接入的能力。部分服务需要企业应用、订阅、配额或本机软件。目录列出代码支持的范围，未经过真实账号联调。

| 用途 | 接入项 | 边界 |
| --- | --- | --- |
| 邮件与日程 | IMAP / SMTP、Gmail、Google 日历 | IMAP 读取最近 1–100 封信头，SMTP 单收件人纯文本。Gmail 可草拟及发送，日历可创建和修改 |
| 办公 | Google 云端硬盘、文档、表格、幻灯片、Tasks、Chat、联系人 | 分别授权。联系人只读，其他项有单独的写入选项 |
| 组织协作 | Microsoft 365 Work IQ、飞书、腾讯文档 | Work IQ 检索组织资料，飞书使用应用身份读取文档和消息，腾讯文档可创建文档和表格 |
| 定点关注 | 腾讯会议、钉钉待办、企业微信日程 | 需企业应用权限及一个已知对象 ID。仅关注所选对象 |
| 工作和笔记 | 滴答清单、Todoist、语雀、Notion、Obsidian | 可查找和更新。Notion 仅限共享给集成的内容。Obsidian 需本机 Local REST API 插件 |
| 阅读和资料 | 微信读书、百度网盘、Zotero、arXiv | 读取笔记、列出单目录、检索文献。微信读书使用官方 API Key。Zotero 需打开桌面端本地 API |
| 资讯和开发 | RSS / Atom、网页变化、GitHub Issues | 单份完整订阅、静态网页或单个仓库。网页与订阅限公网 HTTPS 最终地址，最多 1 MiB |
| 出行与快递 | 高德、快递100、12306 余票、飞常准、途牛酒店 | 地图、轨迹、余票、航班和酒店查询。飞常准消耗积分。无购票或下单 |
| 个人生活 | Home Assistant、中国节假日、支付宝账单、微信账单 | 单个灯或开关，控制需写授权。节假日仅 2026 年。账单只汇总用户指定的 CSV，XLSX 需先另存 |
| Windows 检索 | Everything、Chrome 书签、Edge 书签 | 指定目录下的文件名或一个浏览器配置的书签。Everything 需额外提供官方 es.exe。不读取历史记录 |

## 授权和恢复

- [Google Workspace](https://developers.google.com/workspace/guides/configure-mcp-servers) 的九个入口各自申请范围。可使用已配置的桌面 OAuth 客户端打开本机浏览器授权，也可手动填访问令牌。手填令牌过期后需要重新授权。其他服务按字段提供个人令牌、应用信息或本机范围。不要把凭据发到聊天中。
- Google 可能在本地审批后要求[第二次确认](https://developers.google.com/workspace/guides/mcp-elicitation)。请在本机网页「个人助理」窗口核对上游提示的内容和目标。持久授权会保存在 Google，后续仍受 dotClaw 本地审批限制。没有交互、取消或超时都不会自动批准。同一宿主同时只处理一份 Google 表单，限时两分钟。
- npm 服务需要 Node.js 和 npm，uv 服务需要 uv 和可用的 Python。安装和更新使用目录锁定的主包版本，更新不会自行追踪 latest。第三方服务进程以本机用户权限运行，安装前请检查发布方和上游权限。请在连接启用时更新。候选服务须通过握手和工具校验，失败后可重连旧版。停止连接保留配置，重新启动 dotClaw 时仅恢复启用的服务。远端和内置实现随上游或 dotClaw 更新。
- 允许写入后，个人助理每次写入仍须审批。若发信、改文档或开关设备超时，先去服务方核对结果，避免重复执行。已发出的请求无法通过断开连接撤回。
- 持续读取只对 IMAP、RSS、网页、GitHub Issues 和三项定点关注开放。需启用调度器，默认十分钟一次。窗口内不再出现不等于上游删除。遇到授权变化或阻塞，先检查服务和权限，必要时停止持续读取、重新授权并试读。更换授权会废止旧工具与旧来源访问权限。
- 在 Windows 上，授权文件由当前用户的 DPAPI 保护。其他系统使用用户私有文件权限。卸载清理本机记录和专用安装目录，已有业务历史保留。要撤销服务方授权，还需在服务方操作。

## 接入依据

[GitHub 官方 MCP](https://github.com/github/github-mcp-server/blob/main/docs/remote-server.md)、[Google 工具表](https://developers.google.com/workspace/guides/mcp-server-tools)、[Home Assistant REST API](https://developers.home-assistant.io/docs/api/rest/)、[微信读书官方接口](https://github.com/Tencent/WeChatReading/blob/main/skills/SKILL.md)、[百度网盘 SDK](https://github.com/baidu-netdisk/baidu-drive-sdk-go/blob/main/baidudriver/api/file_list.go)。其他端点、包名、固定版本、工具原名和说明链接见 `src/dotclaw/connectors/catalog.py` 和相应内置模块。
