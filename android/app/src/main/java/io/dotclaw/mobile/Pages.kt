package io.dotclaw.mobile

import com.google.gson.JsonObject

internal enum class Screen(val title: String) {
    CHAT("助理"), TASKS("事务"), FEED("动态"), DEVICE("设备"),
    HISTORY("历史对话"), EPISODE("过往对话"), ORIGINAL("原始轮次"), RESULTS("业务回执"),
    TASK("事务详情"), JOBS("后台委托"), JOB("执行记录"), EXECUTION("执行详情"),
    NOTICE("动态详情"), APPROVAL("核对批量操作"),
}

internal data class Route(val screen: Screen, val id: String = "", val pages: Int = 1)

internal fun workRoute(kind: String, id: String, taskId: String?): Route? = when (kind) {
    "personal_task", "task" -> Route(Screen.TASK, id)
    "reminder" -> taskId?.let { Route(Screen.TASK, it) }
    "background_job" -> Route(Screen.JOB, id)
    "background_execution" -> Route(Screen.EXECUTION, id)
    else -> null
}

internal data class Page(
    val items: List<JsonObject> = emptyList(),
    val more: Boolean = false,
    val detail: JsonObject? = null,
    val report: JsonObject? = null,
    val approval: Approval? = null,
    val first: JsonObject? = null,
    val error: String? = null,
)

internal data class HostState(
    val current: String?, val active: Receipt?, val serverTime: String,
    val scheduler: Boolean, val push: Boolean,
)

internal suspend fun Transport.state(device: LocalData): HostState {
    val data = call("/state")
    device.verify(data)
    if (data.number("api_version") != 1L) throw ProtocolError("协议版本不兼容，请升级应用后重连")
    return HostState(data.child("current_episode")?.required("id"), data.child("active_turn")?.receipt(true),
        data.required("server_time"), data.flag("scheduler_enabled"), data.flag("push_enabled"))
}

internal suspend fun Transport.activity(run: String): Snapshot =
    call("/runs/${segment(run)}/activity").snapshot().also {
        if (it.run != run) throw ProtocolError()
    }

internal suspend fun Transport.detail(path: String, id: String): JsonObject =
    call("/$path/${segment(id)}").also { if (it.required("id") != id) throw ProtocolError() }

// 从首屏重读已经展开的页。动态会原位改版，历史新页在前，页内顺序由宿主决定。
internal suspend fun Transport.listPage(route: Route, current: String? = null): Page {
    val turns = route.screen == Screen.CHAT || route.screen == Screen.EPISODE
    val (base, key) = when (route.screen) {
        Screen.CHAT, Screen.EPISODE -> {
            val id = if (route.screen == Screen.CHAT) current ?: return Page() else route.id
            "/episodes/${segment(id)}/turns?limit=20" to "before_seq"
        }
        Screen.HISTORY -> "/episodes?limit=20" to "before"
        Screen.TASKS -> "/tasks?filter=active&limit=50" to "offset"
        Screen.JOBS -> "/tasks/${segment(route.id)}/jobs?limit=20" to "before_id"
        Screen.JOB -> "/jobs/${segment(route.id)}/executions?limit=20" to "before_id"
        Screen.FEED -> "/notifications?limit=20" to "before_id"
        else -> error("不是分页入口")
    }
    var cursor: String? = if (route.screen == Screen.TASKS) "0" else null
    var first: JsonObject? = null
    val entries = linkedMapOf<String, JsonObject>()
    for (page in 1..route.pages) {
        val result = call(base + (cursor?.let { "&$key=${segment(it)}" } ?: ""))
        if (page == 1) first = result
        val items = result.rows()
        for (row in if (turns) items.asReversed() else items) {
            entries.putIfAbsent(row.required("id"), row)
        }
        cursor = when (key) {
            "offset" -> if (result.flag("has_more")) (result.number("offset") + items.size).toString() else null
            "before_id" -> result.text("next_before_id")
            else -> result.text("next_cursor")
        }
        if (cursor == null) break
    }
    return Page(entries.values.toList(), cursor != null, detail = first?.child("job"), first = first)
}

// 旧片段可能已有后续对话。只保留命中轮次，绝不以当前或同名片段代替。
internal suspend fun Transport.original(origin: Origin): Page {
    var cursor: Long? = null
    do {
        val path = "/episodes/${segment(origin.episode)}/turns?limit=50"
        val batch = call(path + (cursor?.let { "&before_seq=$it" } ?: ""))
        for (row in batch.rows()) {
            if (row.required("id") != origin.turn) continue
            if (row.required("run_id") != origin.run || row.required("episode_id") != origin.episode) throw ProtocolError()
            return Page(detail = row)
        }
        val next = batch.text("next_cursor")?.toLongOrNull()
        if (cursor != null && next != null && next >= cursor) throw ProtocolError()
        cursor = next
    } while (cursor != null)
    return Page(error = "原轮次已不可见")
}

internal suspend fun Transport.readPage(route: Route, host: HostState, snap: Snapshot?, last: Origin?): Page {
    val id = route.id
    return when (route.screen) {
        Screen.DEVICE -> Page()
        Screen.ORIGINAL -> if (last?.turn == id) original(last) else Page(error = "请求已变化")
        Screen.TASK -> Page(detail = detail("tasks", id))
        Screen.EXECUTION -> Page(detail = detail("executions", id))
        Screen.RESULTS -> Page(items = call("/runs/${segment(id)}/results").rows("operations"))
        Screen.NOTICE -> {
            val notice = detail("notifications", id)
            val report = if (notice.required("kind") == "followup") call("/reports/${segment(id)}") else null
            val tasks = notice.get("task_ids")?.asJsonArray?.map { task ->
                try {
                    detail("tasks", task.asString)
                } catch (e: ResponseError) {
                    if (e.status !in setOf(403, 404)) throw e
                    null
                }
            }.orEmpty().filterNotNull()
            Page(items = tasks, detail = notice, report = report)
        }
        Screen.APPROVAL -> {
            if (snap?.run != id || !snap.canReview) throw ResponseError(409, "stale_approval")
            Page(approval = call("/runs/${segment(id)}/approval").approval(id))
        }
        else -> listPage(route, host.current)
    }
}

internal fun LocalData.cache(tasksPage: JsonObject, at: String) = copy(
    syncedAt = at, cacheAt = tasksPage.required("as_of"), cacheZone = tasksPage.required("timezone"),
    tasks = tasksPage.rows().take(50).map {
        CachedTask(it.required("title"), it.required("status"), it.child("deadline")?.text("value"))
    },
)
