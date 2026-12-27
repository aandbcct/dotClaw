package io.dotclaw.mobile

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.google.gson.JsonObject

@Composable
internal fun DetailPages(ui: UiState, client: Client, page: Page) {
    val route = ui.route
    val zone = ui.local?.cacheZone
    val rows = page.items
    if (page.error != null) {
        Column(Modifier.padding(16.dp)) {
            Empty(page.error, "请返回重新选择，或稍后再核对。")
            OutlinedButton({ client.refresh(true) }, Modifier.fillMaxWidth()) { Text("重新读取") }
        }
        return
    }
    LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(16.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp), reverseLayout = route.screen == Screen.EPISODE) {
        when (route.screen) {
            Screen.ORIGINAL -> item {
                val turn = page.detail!!
                Turn(turn, client)
                Link("查看整段对话") { client.open(Screen.EPISODE, turn.required("episode_id")) }
            }
            Screen.HISTORY -> {
                if (rows.isEmpty()) item { Empty("还没有历史对话", "助理收到第一条消息后，会在这里按对话分段。") }
                items(rows) { row ->
                    Panel(onClick = { client.open(Screen.EPISODE, row.required("id")) }) {
                        Heading(row.text("title")?.ifBlank { null } ?: "未命名对话")
                        Meta("${stamp(row.text("started_at"))} · ${row.number("turn_count")} 轮")
                    }
                }
            }
            Screen.EPISODE -> {
                item { Button({ client.reference(Reference("episode", route.id)) }) { Text("继续这段对话") } }
                items(rows, key = { it.required("id") }) { Turn(it, client) }
            }
            Screen.RESULTS -> {
                if (rows.isEmpty()) item { Empty("本轮没有业务回执", "对话回复不能用来证明业务操作已经生效。") }
                items(rows) { operation ->
                    Panel {
                        Heading("${label(operation.text("operation"))} · ${label(operation.text("status"))}")
                        operation.text("summary")?.let { Text(it) }
                        operation.rows("changes").forEach {
                            WorkLink(it.required("kind"), it.required("id"), it.text("task_id"), it.text("title"), client)
                            it.text("status")?.let { status ->
                                Meta(label(status) + (it.text("next_fire_at")?.let { time -> " · 下次 ${stamp(time, zone)}" } ?: ""))
                            }
                        }
                    }
                }
            }
            Screen.TASKS -> {
                item {
                    val list = page.first!!
                    Meta("进行中的事务 · 共 ${list.number("total")} 项\n${stamp(list.text("as_of"), zone)} · $zone")
                }
                if (rows.isEmpty()) item { Empty("没有待办事务", "在助理里说出要做的事和时间，就能交代新事务。") }
                items(rows, key = { it.required("id") }) { task -> TaskRow(task, zone, client) }
                item { Link("去助理交代新事务") { client.tab(Screen.CHAT) } }
            }
            Screen.TASK -> item {
                page.detail?.let { TaskDetail(it, zone, ui, client) } ?: Gone(client)
            }
            Screen.JOBS -> {
                if (rows.isEmpty()) item { Empty("暂无关联委托", "当前事务还没有可见的后台工作。") }
                items(rows) { job ->
                    Panel(onClick = { client.open(Screen.JOB, job.required("id")) }) { JobHeader(job, zone) }
                }
            }
            Screen.JOB -> {
                page.detail?.let { job -> item { Panel(tint = palette.primaryContainer) { JobHeader(job, zone) } } }
                if (rows.isEmpty() && !page.more) item { Empty("暂无可见执行记录", "委托已存在，当前没有可查看的执行。") }
                items(rows) { row ->
                    Panel(onClick = { client.open(Screen.EXECUTION, row.required("id")) }) {
                        Heading(stamp(row.text("scheduled_at"), zone))
                        Meta("${executionState(row)} · ${row.required("id")}")
                        row.text("summary")?.let { Text(it) }
                    }
                }
            }
            Screen.EXECUTION -> item {
                val run = page.detail
                if (run == null) Gone(client) else Panel {
                    Heading(run.required("title"))
                    Meta("${executionState(run)} · ${stamp(run.text("scheduled_at"), zone)}")
                    Meta("执行编号  ${run.required("id")}")
                    run.text("summary")?.let { Text(it) }
                    run.text("control_hint")?.let { Text(it, color = palette.primary) }
                    Meta("后台审批与控制请到电脑上处理。")
                    Link("查看所属委托的全部执行") { client.open(Screen.JOB, run.required("job_id")) }
                }
            }
            Screen.FEED -> {
                item { Meta("${ui.unread} 条未读 · 前台自动同步") }
                if (rows.isEmpty()) item { Empty("暂无动态", "提醒、主动汇报和后台进展会出现在这里。") }
                items(rows, key = { it.required("id") }) { notice ->
                    val unread = notice.text("read_at") == null
                    Panel(onClick = { client.open(Screen.NOTICE, notice.required("id")) }) {
                        Text((if (unread) "● 未读 · " else "") + label(notice.text("kind")) + " · " + stamp(notice.text("created_at")),
                            color = if (unread) palette.primary else palette.onSurfaceVariant,
                            style = MaterialTheme.typography.labelMedium)
                        Heading(notice.required("title"))
                        Text(notice.required("body"), maxLines = 2, overflow = TextOverflow.Ellipsis,
                            style = MaterialTheme.typography.bodyMedium, color = palette.onSurfaceVariant)
                    }
                }
            }
            Screen.NOTICE -> {
                item { Notice(ui, client, page) }
                items(rows) { task -> TaskRow(task, zone, client) }
            }
            Screen.APPROVAL -> {
                val card = page.approval
                if (card == null || ui.snapshot?.canReview != true) item { Gone(client) }
                else {
                    item { Meta("核对全部 ${card.items.size} 项变更 · 第 ${card.version} 版\n仅决定本次调用，实际执行以业务回执为准。") }
                    itemsIndexed(card.items) { index, item ->
                        Panel {
                            Heading("${index + 1} · ${label(item.command.text("action"))}")
                            Text(fields(item.target), style = MaterialTheme.typography.bodyMedium)
                            HorizontalDivider()
                            Meta("变更前")
                            Text(fields(item.before))
                            Text("变更后", color = palette.primary, fontWeight = FontWeight.Bold)
                            Text(fields(item.after))
                            HorizontalDivider()
                            Meta("提交内容")
                            Text(fields(item.command), style = MaterialTheme.typography.bodySmall)
                        }
                    }
                    item { key(card) { ApprovalActions(card, ui.writable, client) } }
                }
            }
            else -> error("非详情入口")
        }
        if (page.more) item {
            OutlinedButton(client::more, Modifier.fillMaxWidth(), enabled = !ui.loading) {
                Text(if (route.screen == Screen.EPISODE) "读取更早的消息" else "加载更多")
            }
        }
    }
}

@Composable
private fun Gone(client: Client) {
    Panel {
        Heading("这项内容当前不可用")
        Meta("可能已更新、已处理或不再可见。")
        Link("返回上一级", client::back)
    }
}

@Composable
internal fun CachedTasks(local: LocalData, client: Client) {
    LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(16.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp)) {
        item {
            Meta("最近一页缓存 · ${stamp(local.cacheAt, local.cacheZone)}\n离线期间无法核对最新状态")
            Link("重新连接") { client.refresh(true) }
        }
        if (local.tasks.isEmpty()) item { Empty("没有缓存的事务", "连接电脑后会刷新最近一页。") }
        items(local.tasks) {
            Panel {
                Heading(it.title)
                Meta(label(it.status) + (it.deadline?.let { due -> " · 截止 ${stamp(due, local.cacheZone)}" } ?: ""))
            }
        }
    }
}

@Composable
private fun TaskRow(task: JsonObject, zone: String?, client: Client) {
    Panel(onClick = { client.open(Screen.TASK, task.required("id")) }) {
        val due = task.child("deadline")?.text("value")
        val summary = task.child("reminder_summary")
        Heading(task.required("title"))
        Text(label(task.text("status")) + (due?.let { " · 截止 ${stamp(it, zone)}" } ?: " · 无截止日期"),
            color = if (task.flag("is_overdue")) palette.error else palette.onSurfaceVariant,
            style = MaterialTheme.typography.bodyMedium)
        if (summary != null && summary.number("active_count") > 0) {
            Meta("${summary.number("active_count")} 条提醒 · 下次 ${stamp(summary.text("next_fire_at"), zone)}")
        }
        Meta("编号  ${task.required("id").takeLast(10)}")
    }
}

@Composable
private fun TaskDetail(task: JsonObject, zone: String?, ui: UiState, client: Client) {
    val id = task.required("id")
    val version = task.number("version")
    var complete by remember(id, version) { mutableStateOf(false) }
    Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
        Panel {
            Heading(task.required("title"))
            Meta("${label(task.text("status"))} · 第 $version 版 · $zone")
            task.text("description")?.takeIf { it.isNotBlank() }?.let { Text(it) }
            Text(task.child("deadline")?.let { "截止  ${stamp(it.text("value"), zone)}" } ?: "无截止日期")
            task.child("planning")?.let { plan ->
                plan.child("event_time")?.let { Text("事件  ${stamp(it.text("value"), zone)}") }
                plan.child("scheduled_time")?.let { Text("安排  ${stamp(it.text("value"), zone)}") }
                plan.text("time_text")?.takeIf { it.isNotBlank() }?.let { Meta(it) }
                plan.text("related_task_id")?.let { Link("关联事务 · $it") { client.open(Screen.TASK, it) } }
            }
            Meta("事务编号  $id")
            Meta("更新于  ${stamp(task.text("updated_at"), zone)}")
            if (task.text("status") in setOf("pending", "in_progress")) {
                Button({ complete = true }, Modifier.fillMaxWidth(), enabled = ui.writable) { Text("标记完成") }
            }
            Link("查看关联的后台委托") { client.open(Screen.JOBS, id) }
        }
        Panel {
            val reminders = task.rows("reminders")
            Heading("提醒 · ${reminders.size}")
            if (reminders.isEmpty()) Meta("还没有设置提醒")
            reminders.forEach {
                HorizontalDivider()
                val tz = it.required("timezone")
                Text(ruleText(it.child("rule")!!, tz))
                Meta("${label(it.text("status"))} · 下次 ${stamp(it.text("next_fire_at"), tz)} · $tz")
                it.text("reason")?.let { reason -> Meta(label(reason)) }
            }
        }
        Panel {
            Heading("需要改期或调整提醒？")
            Meta("在助理中说明事务编号和具体变更，发送前可以继续编辑。")
            val draft = ui.local!!.draft
            Link(if (draft.content.isBlank() && draft.reference == null && !draft.needsSelection) "带上事务编号去起草" else "返回已有草稿") {
                if (draft.content.isBlank() && draft.reference == null && !draft.needsSelection) {
                    client.edit(Draft("关于事务「${task.required("title")}」（编号 $id），"))
                }
                client.tab(Screen.CHAT)
            }
        }
    }
    if (complete) Confirm("标记为已完成？", "${task.required("title")}\n编号 $id\n按第 $version 版提交，关联提醒可能随之变更。",
        "确认完成", { complete = false }) { client.complete(id, version) }
}

@Composable
private fun JobHeader(job: JsonObject, zone: String?) {
    Heading(job.required("title"))
    Meta("${label(job.text("lifecycle"))} · 下次 ${stamp(job.text("next_run_at"), zone)}")
    Meta("委托编号  ${job.required("id")}")
}

private fun executionState(row: JsonObject): String =
    label(row.text("state")) + (row.text("outcome")?.let { " · ${label(it)}" } ?: "")

@Composable
private fun ApprovalActions(card: Approval, enabled: Boolean, client: Client) {
    var decision by remember { mutableStateOf<Boolean?>(null) }
    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
        OutlinedButton({ decision = false }, Modifier.weight(1f), enabled = enabled) { Text("拒绝") }
        Button({ decision = true }, Modifier.weight(1f), enabled = enabled) { Text("批准这批操作") }
    }
    decision?.let { approved ->
        val action = if (approved) "批准" else "拒绝"
        Confirm("$action ${card.items.size} 项操作？", "本次决定仅适用于刚核对的第 ${card.version} 版提案。若电脑已处理，将以电脑上的最新状态为准。",
            "确认$action", { decision = null }) { client.decide(card, approved) }
    }
}

@Composable
private fun Notice(ui: UiState, client: Client, page: Page) {
    val notice = page.detail ?: return Gone(client)
    val id = notice.required("id")
    val report = page.report
    Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
        Panel {
            Meta("${label(notice.text("kind"))} #$id · ${stamp(notice.text("created_at"))}")
            Heading(notice.required("title"))
            Text(notice.required("body"))
            if (notice.has("members")) {
                notice.rows("members").forEach { member ->
                    Meta("当时 · ${member.required("title")}  ${member.required("task_id").takeLast(10)}")
                }
            }
            if (notice.text("read_at") == null) {
                val revision = notice.text("revision")
                if (revision != null) Link("将本版标为已读") { client.read(id, revision) }
                else Meta("旧版记录只读")
            } else Meta("已读 · ${stamp(notice.text("read_at"))}")
            notice.text("background_execution_id")?.let {
                Link("查看当前执行状态") { client.open(Screen.EXECUTION, it) }
            }
        }
        if (report != null) {
            if (report.child("current") != null || report.text("superseded_by_id") != null) {
                Panel(tint = palette.secondaryContainer) {
                    Heading("当前变化")
                    report.child("current")?.let {
                        Meta("${label(it.text("relation_kind"))} · ${stamp(it.text("created_at"))}")
                        it.text("summary")?.let { summary -> Text(summary) }
                    }
                    report.text("superseded_by_id")?.let {
                        Link("查看后续动态 #$it") { client.open(Screen.NOTICE, it) }
                    }
                }
            }
            Panel {
                Heading("当时的判断与依据")
                report.text("summary")?.let { Text(it) }
                report.text("suggestion")?.let { Text("当时建议  $it") }
                if (report.text("basis_status") != "available") Meta("当时依据已不可用")
                report.rows("events").forEach {
                    Meta(stamp(it.text("observed_at")))
                    it.get("fields")?.let { selected -> Text(fields(selected)) }
                }
                report.rows("attentions").forEach {
                    HorizontalDivider()
                    it.text("goal")?.let { goal -> Text(goal) }
                    it.text("progress_summary")?.let { progress -> Text(progress) }
                    Meta(label(it.text("status")))
                }
                if (report.flag("can_reply")) {
                    Button({ client.reference(Reference("notification", id)) }, enabled = ui.writable) {
                        Text("追问这条原文")
                    }
                } else Meta("当前不能引用此汇报")
            }
        }
        if (page.items.isNotEmpty()) Heading("关联事务 · 当前状态")
    }
}
