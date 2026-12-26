"""托管 MCP 目录。仅列出明确核对过语义的上游工具，不自动放行新增工具。"""

from .contracts import Field, Spec


_ACCESS = (Field("access_token", "OAuth 访问令牌", secret=True, hint="填写对应服务的 access token，不含 Bearer 前缀。"),)
_BEARER = (("Authorization", "Bearer {access_token}"),)
_KEY = (Field("api_key", "API Key", secret=True),)
_TOKEN = (Field("token", "API 口令", secret=True),)


def _google(service: str, name: str, description: str, reads: tuple[str, ...],
            writes: tuple[str, ...] = ()) -> Spec:
    # 各服务按自己的 OAuth 范围独立授权。People 的主机名不含 mcp 后缀。
    host = "people" if service == "people" else f"{service}mcp"
    return Spec(
        f"google_{service}", name, "Google Workspace", description, "remote",
        fields=_ACCESS, reads=reads, writes=writes,
        url=f"https://{host}.googleapis.com/mcp/v1", headers=_BEARER,
        help_url="https://developers.google.com/workspace/guides/configure-mcp-servers",
    )


SPECS: tuple[Spec, ...] = (
    Spec(
        "microsoft365", "Microsoft 365 · Work IQ", "办公", "检索有权访问的组织资料。需租户启用 Work IQ 并授权。", "remote",
        fields=_ACCESS, reads=("retrieve",), url="https://workiq.svc.cloud.microsoft/mcp", headers=_BEARER,
        help_url="https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/work-iq/mcp/overview",
    ),
    _google("gmail", "Gmail", "搜索邮件、读取会话和草稿，可另行授权草拟与发信。",
            ("search_threads", "get_thread", "get_message", "list_labels", "list_drafts", "get_draft"),
            ("create_draft", "update_draft", "send_message", "reply", "forward")),
    _google("calendar", "Google 日历", "查询日程和空闲时间，可创建、修改和回应日程。",
            ("list_calendars", "list_events", "get_event", "search_events", "suggest_time"),
            ("create_event", "update_event", "respond_to_event")),
    _google("drive", "Google 云端硬盘", "检索并读取文件，可创建、复制和更新文件。",
            ("search_files", "list_recent_files", "get_file_metadata", "read_file_content"),
            ("create_file", "copy_file", "update_file")),
    _google("docs", "Google 文档", "读取和编辑文档。", ("read_doc",), ("update_doc",)),
    _google("sheets", "Google 表格", "读取表格，可追加和修改单元格。",
            ("get_spreadsheet", "get_values"), ("append_values", "update_values")),
    _google("slides", "Google 幻灯片", "查看演示文稿与单页，可编辑文稿。",
            ("read_presentation", "read_slide_page"), ("update_presentation",)),
    _google("tasks", "Google Tasks", "查询任务清单，可新增、修改和完成任务。",
            ("list_task_lists", "list_tasks", "get_task"), ("create_task", "update_task", "complete_task")),
    _google("chat", "Google Chat", "搜索会话和消息，可发送消息。",
            ("search_conversations", "search_messages", "list_messages"), ("send_message",)),
    _google("people", "Google 联系人", "查找联系人和组织目录中的人员。",
            ("search_contacts", "search_directory_people", "get_user_profile")),
    Spec(
        "amap", "高德地图", "出行", "地点搜索、地理编码、距离与路线规划。需高德 Web 服务密钥。", "npm",
        fields=_KEY, package="@amap/amap-maps-mcp-server@0.0.8", command="mcp-amap",
        env=(("AMAP_MAPS_API_KEY", "{api_key}"),),
        reads=("maps_geo", "maps_regeocode", "maps_text_search", "maps_around_search", "maps_search_detail",
               "maps_distance", "maps_bicycling", "maps_direction_walking", "maps_direction_driving",
               "maps_direction_transit_integrated"),
        help_url="https://lbs.amap.com/api/mcp-server/gettingstarted",
    ),
    Spec(
        "kuaidi100", "快递100", "生活", "查询快递轨迹、预估运费和时效。需快递100企业 API 授权。", "npm",
        fields=_KEY, package="@kuaidi100-mcp/kuaidi100-mcp-server@1.0.4", command="kuaidi100-mcp",
        env=(("KUAIDI100_API_KEY", "{api_key}"),),
        reads=("query_trace", "estimate_time", "estimate_time_with_logistic", "estimate_price"),
        help_url="https://github.com/kuaidi100-api/kuaidi100-MCP",
    ),
    Spec(
        "dida365", "滴答清单", "任务", "查询清单和任务，可添加、修改和完成任务。使用网页版 API 口令。", "remote",
        fields=_TOKEN, url="https://mcp.dida365.com", headers=(("Authorization", "Bearer {token}"),),
        reads=("search_task", "get_task_by_id", "list_undone_tasks_by_time_query", "list_undone_tasks_by_date",
               "list_completed_tasks_by_date", "filter_tasks", "list_projects", "get_project_with_undone_tasks"),
        writes=("create_task", "update_task", "complete_task"),
        help_url="https://help.dida365.com/articles/7438132116019216384",
    ),
    Spec(
        "feishu", "飞书", "办公", "以自建应用身份读取授权文档及会话消息。需发布应用并开通对应权限。", "npm",
        fields=(Field("app_id", "App ID"), Field("app_secret", "App Secret", secret=True)),
        package="@larksuiteoapi/lark-mcp@0.5.1", command="lark-mcp",
        args=("mcp", "-c", "snake", "-t", "docx.v1.document.rawContent,im.v1.message.list"),
        env=(("APP_ID", "{app_id}"), ("APP_SECRET", "{app_secret}")),
        reads=("docx_v1_document_rawContent", "im_v1_message_list"),
        help_url="https://github.com/larksuite/lark-openapi-mcp",
    ),
    Spec(
        "tencent_docs", "腾讯文档", "办公", "搜索空间文件、读取内容，可用 Markdown 创建文档或表格。", "remote",
        fields=(Field("token", "个人 Token", secret=True, hint="原样填写，不加 Bearer 前缀。"),),
        url="https://docs.qq.com/openapi/mcp", headers=(("Authorization", "{token}"),),
        reads=("search_space_file", "get_content"), writes=("create_smartcanvas_by_markdown", "create_excel_by_markdown"),
        help_url="https://docs.qq.com/open/auth/mcp.html",
    ),
    Spec(
        "obsidian", "Obsidian", "笔记", "社区连接器。需打开笔记库，启用 Local REST API 插件的本机 HTTPS 服务。", "uv",
        fields=_KEY, package="mcp-obsidian==0.2.3", command="mcp-obsidian",
        env=(("OBSIDIAN_API_KEY", "{api_key}"), ("OBSIDIAN_HOST", "127.0.0.1"), ("OBSIDIAN_PORT", "27124")),
        reads=("obsidian_simple_search", "obsidian_get_file_contents", "obsidian_get_recent_changes"),
        writes=("obsidian_append_content", "obsidian_patch_content"),
        help_url="https://github.com/MarkusPfundstein/mcp-obsidian",
    ),
    Spec(
        "notion", "Notion", "笔记", "搜索和编辑已共享给内部集成的页面。需集成密钥。", "npm",
        fields=_TOKEN, package="@notionhq/notion-mcp-server@2.7.0", command="notion-mcp-server",
        env=(("NOTION_TOKEN", "{token}"),),
        reads=("API-post-search", "API-retrieve-a-page", "API-get-block-children", "API-query-data-source"),
        writes=("API-post-page", "API-patch-page", "API-patch-block-children"),
        help_url="https://github.com/makenotion/notion-mcp-server",
    ),
    Spec(
        "rail12306", "12306 余票", "出行", "社区查询工具，使用铁路公开页面查询车站、余票和经停信息，不购票。", "npm",
        package="12306-mcp@0.3.11", command="12306-mcp",
        reads=("get-current-date", "get-stations-code-in-city", "get-station-code-of-citys",
               "get-station-code-by-names", "get-station-by-telecode", "get-tickets",
               "get-interline-tickets", "get-train-route-stations"),
        help_url="https://github.com/Joooook/12306-mcp",
    ),
    Spec(
        "variflight", "飞常准", "出行", "查询航班动态、中转与报价。调用消耗飞友平台积分。", "remote",
        fields=_KEY, url="https://ai.variflight.com/servers/aviation/mcp", headers=(("X-API-Key", "{api_key}"),),
        reads=("searchFlightsByDepArr", "searchFlightsByNumber", "getFlightTransferInfo",
               "flightHappinessIndex", "searchFlightItineraries", "getFlightPriceByCities"),
        help_url="https://ai.variflight.com/zh/docs/aviation",
    ),
    Spec(
        "zotero", "Zotero", "研究", "社区连接器。需打开 Zotero 并允许本机其他应用访问资料库。", "uv",
        package="zotero-mcp==0.3.3", command="zotero-mcp", env=(("ZOTERO_LOCAL", "true"),),
        reads=("zotero_search_items", "zotero_item_metadata", "zotero_item_fulltext"),
        help_url="https://github.com/kujenga/zotero-mcp",
    ),
    Spec(
        "arxiv", "arXiv", "研究", "通过社区连接器搜索公开论文元数据和摘要。", "uv",
        package="arxiv-mcp-server==0.8.3", command="arxiv-mcp-server", reads=("search_papers",),
        help_url="https://github.com/blazickjp/arxiv-mcp-server",
    ),
    Spec(
        "yuque", "语雀", "笔记", "使用个人令牌检索知识库和文档，可新建和编辑文档。", "npm",
        fields=_TOKEN, package="yuque-mcp@1.3.1", command="yuque-mcp",
        env=(("YUQUE_TOKEN", "{token}"), ("YUQUE_HOST", "https://www.yuque.com")),
        reads=("yuque_search", "yuque_list_books", "yuque_get_book", "yuque_list_docs", "yuque_get_doc"),
        writes=("yuque_create_doc", "yuque_update_doc"),
        help_url="https://github.com/yuque/yuque-mcp-server",
    ),
    Spec(
        "tuniu", "途牛酒店", "出行", "查询酒店列表和详情，不下单。需途牛开放平台酒店服务的 OAuth 访问令牌。", "remote",
        fields=_ACCESS, url="https://openapi.tuniu.cn/hybrid/mcp/hotel", headers=_BEARER,
        reads=("tuniuHotelSearch", "tuniuHotelDetail"),
        help_url="https://open.tuniu.com/mcp/docs/guide/mcp-auth.html",
    ),
    Spec(
        "todoist", "Todoist", "任务", "使用个人 API 令牌查找项目和任务，可添加、修改和完成任务。", "npm",
        fields=_TOKEN, package="@todoist/mcp@26.4.0", command="todoist-mcp",
        env=(("TODOIST_API_KEY", "{token}"),),
        reads=("find-projects", "find-tasks", "find-tasks-by-date", "find-completed-tasks", "find-labels"),
        writes=("add-tasks", "update-tasks", "complete-tasks"),
        help_url="https://github.com/todoist/todoist-mcp",
    ),
)
