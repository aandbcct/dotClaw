# dotClaw 连接个人记忆 Hub

只选一种方式。已有可信个人 Hub 就直接接入；没有时可在同一台机器联合启动。两种方式都走相同的 HTTP 接口。接入后，本人与助理的普通完整对话会自动交给 Hub；不要把试验实例接到日常资料。

## 宿主配置

在仓库根目录执行。先复制 [容器配置](config.example.yaml) 为 `docker/config.local.yaml`，将 [共享记忆段](shared-memory.example.yaml) 加到顶层，填写本安装独有且重启不变的 `client_id`，例如 `dotclaw-` 加一个新 UUID。外接时改为实际可信的 `base_url`，保留 `/v1/hub`，跨机使用 HTTPS。填入实际本人分区。不要复制旧记忆目录、旧工具规则或旧密钥作为授权。

在仓库根目录的本机 `.env` 中设置以下变量。请替换所有尖括号。实例号和令牌须从可信渠道取得；只有新建空卷时才新生成。使用独立随机令牌，例如 32 字节随机数的十六进制表示。不要提交本机配置或分享含环境变量的完整 Compose 输出。

```dotenv
DOTCLAW_CONFIG=./docker/config.local.yaml
DOTCLAW_PORT=8765
DOTCLAW_HUB_INSTANCE_ID=<实例 UUID>
DOTCLAW_HUB_TOKEN=<个人服务令牌>
```

原有 dotClaw 模型路由仍需自己配置。使用非默认端口时同步修改容器配置中的 `personal_tasks.web_origin`。默认示例没有可用的对话模型。自定义路由时，即使不使用向量模型，也要在 `purposes` 中保留 `embedding: {priority: []}`，以便助理启动时恢复历史。

## 已有 Hub

只启动宿主，不创建 Hub 容器或卷。地址必须从宿主容器可达，容器自己的回环地址不能指向宿主机的原生服务。原生 Windows 或 Linux 的回环 Hub 可经受保护的代理接入。

```sh
docker compose -f compose.yml up -d --build
```

## 同机联合启动

联合配置只使用本机 `dotmem-hub:ad108d4`，不自动拉取。先在 dotMem 提交 `ad108d427505eaea39c102679628361a17d342cf` 的干净源码目录构建，再用 `docker image inspect` 核实并记录本地镜像 ID。不同时间重新解析依赖的构建可能生成不同 ID。

```sh
docker build -t dotmem-hub:ad108d4 .
docker image inspect dotmem-hub:ad108d4 --format '{{.Id}}'
```

联合部署在 Hub 侧启用 `MEMHUB_REDACT_SECRETS=true`。外接已有 Hub 时由服务端管理此设置。使用更正前的原话追溯原因，需要 Hub 支持 `retired_claims`，旧版响应缺少该字段时，不能据此认定原话仍然有效。

回到 dotClaw 根目录，在本机 `.env` 另加 `DOTMEM_MODEL_ENV`，值为仓库外仅供 Hub 使用的模型配置文件绝对路径。空卷初始化后必须保留原项目名、实例号与令牌。宿主使用示例内网地址，Hub 不发布宿主端口。

模型配置文件按下列变量填写。端点须从 Hub 容器可达，维度应匹配所用嵌入模型。此文件不能作为根目录 `.env`，后者也会交给 dotClaw。

```dotenv
MEMHUB_LLM_BASE_URL=<对话接口地址>
MEMHUB_LLM_API_KEY=<对话密钥>
MEMHUB_LLM_MODEL=<对话模型>
MEMHUB_EMBED_BASE_URL=<向量接口地址>
MEMHUB_EMBED_API_KEY=<向量密钥>
MEMHUB_EMBED_MODEL=<向量模型>
MEMHUB_EMBED_DIM=<维度>
MEMHUB_JEV_ENDPOINT=<合并判断端点>
MEMHUB_JEV_API_KEY=<合并判断密钥>
MEMHUB_JEV_MODEL=<合并判断模型>
```

```sh
docker compose -f compose.yml -f compose.memory.yml up -d --build
```

用同样的两个 `-f` 参数执行 `ps` 检查服务。宿主页面能打开只证明宿主可用。用一条获准的合成陈述明确记住，等完成回执后换会话按原话查询核对；仅受理或原话留存不证明已形成事实。要单独停宿主或 Hub，分别执行 `stop dotclaw` 或 `stop dotmem-hub`，用 `start` 恢复已停服务。不要删除卷。Hub 整个 `/data` 用专有卷，与 dotClaw 的 `/app/data`、工作区分开。

## 旧配置与授权

未配置 `shared_memory` 时，长期记忆关闭。加载旧 `memory` 段只给停用提示。保全旧资料后移除该段。静态知识用 `knowledge`，保留与本机向量模型一致的 `embedding_dimensions`，让助理历史继续使用相同维度。索引另用新位置，不能指向旧混合库。

旧记忆读写工具和别名已移除。需要接入的角色要在 `rbac.roles` 明确授予 `builtin.memory.lookup` 或 `builtin.memory.change`，并检查身份配置与禁用列表。后台角色只能按授权查询。单独禁用工具不会停掉普通对话的轮末交接，完全关闭需移除 `shared_memory` 配置并重启。

默认查询免审批。将 `builtin.memory.lookup` 加入 `tools.approval_commands` 后，后台、委派、事务跟进和主动感知都跳过自动查询。模型主动调用该工具时仍需本人批准。

## 故障和切换

- 升级旧试验版 dotClaw 前，先等使用共享记忆的跟进判断完成。恢复在途判断时会逐字校验冻结的提示词，旧版提示词与新版不一致会导致校验失败。
- 升级前尽量等未完成的写入取得回执。旧版待办缺少原脱敏位置，升级后已发请求只查回执，不会自动重发。新版补交明确写入时，若原角色已失去写权限，或当前要求审批但原操作未经批准，也会停止重发。
- 端口占用时换未占用的 `DOTCLAW_PORT` 并重建宿主。Hub 无需换内网端口，也不必另开一份库。
- Hub 不在线不阻塞宿主独立业务。取材失败应说明无法核实。待确认操作保留原请求号，恢复同一实例和本人分区后先按原号查回，不能手动换号重复写入。身份不符、令牌失效或服务缺少 `shared_memory` 时先核对目标和凭据，修正后重新创建宿主，不自动换库或回退。
- 切换前结束或取消尚未完成的旧工具调用，停旧服务。按原配置找齐配置、长期记忆原文、旧索引、引用资料和静态知识，独立保全冷副本。记录相对路径、大小与 SHA-256，在另一空目录恢复并核对全量文件。仅用副本检查旧索引可读，另验新静态知识能查手册、不能查旧私人原文。保全件不挂载给新 Hub，不自动上传。
- 试切失败时停新实例，用验证过的副本和旧版本在独立环境恢复。保留新实例已提交的资料与原回执，不倒灌旧库。切换到另一目标时，不把旧目标未决写入发往新目标。
