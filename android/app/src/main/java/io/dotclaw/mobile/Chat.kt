package io.dotclaw.mobile

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.Send
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.google.gson.JsonObject

@Composable
internal fun Chat(ui: UiState, client: Client) {
    val device = ui.local!!
    val turns = ui.page?.items.orEmpty()
    val draft = device.draft
    Column(Modifier.fillMaxSize()) {
        LazyColumn(Modifier.weight(1f).fillMaxWidth(), reverseLayout = true,
            contentPadding = PaddingValues(16.dp), verticalArrangement = Arrangement.spacedBy(14.dp, Alignment.Bottom)) {
            if (device.pending != null || ui.host?.active != null) {
                item { Running(ui, client) }
            } else if (ui.online && device.lastResult != null && turns.none { it.required("id") == device.lastResult.turn }) {
                item {
                    Link("查看上次请求的原文和结果") {
                        client.open(Screen.ORIGINAL, device.lastResult.turn)
                    }
                }
            }
            ui.page?.error?.let { message -> item { Empty(message, "可稍后重新同步。") } }
            items(turns, key = { it.required("id") }) { Turn(it, client) }
            if (ui.page?.more == true) item { Link("读取更早的消息", client::more) }
            if (turns.isEmpty() && device.pending == null && ui.host?.active == null && ui.page?.error == null) {
                item {
                    when {
                        !ui.online -> Empty("可以先写下来", "草稿只保存在本机，连接后由你决定何时发送。")
                        ui.page == null -> Empty("正在同步对话", "正在核对电脑上的最近一轮消息。")
                        else -> Empty("今天想交代什么？", "可以安排提醒、调整事务，或从右上角的历史继续。")
                    }
                }
            }
        }
        Column(Modifier.fillMaxWidth().background(palette.surface).padding(horizontal = 14.dp, vertical = 9.dp)) {
            if (draft.reference != null || draft.needsSelection) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Box(Modifier.weight(1f)) {
                        Meta(when (draft.reference?.kind) {
                            "notification" -> "回复动态 #${draft.reference.id} 的原文"
                            "turn" -> "继续指定轮次 · ${draft.reference.id.takeLast(8)}"
                            "episode" -> "继续历史对话 · ${draft.reference.id.takeLast(8)}"
                            else -> "请重新选择引用"
                        })
                    }
                    Link("改为普通输入") { client.edit(Draft(draft.content)) }
                }
            }
            Row(verticalAlignment = Alignment.Bottom, horizontalArrangement = Arrangement.spacedBy(9.dp)) {
                OutlinedTextField(
                    value = draft.content, onValueChange = { client.edit(draft.copy(content = it)) },
                    modifier = Modifier.weight(1f), maxLines = 5, enabled = !ui.writing,
                    shape = RoundedCornerShape(20.dp),
                    placeholder = { Text(when {
                        !ui.online -> "离线草稿"
                        device.pending != null || ui.host?.active != null -> "另写下一条草稿"
                        else -> "告诉助理…"
                    }) },
                )
                FilledIconButton({ client.send() }, enabled = ui.canSend, modifier = Modifier.size(52.dp)) {
                    Icon(Icons.AutoMirrored.Filled.Send, "发送")
                }
            }
        }
    }
}

@Composable
private fun Running(ui: UiState, client: Client) {
    val pending = ui.local?.pending
    val active = ui.host?.active
    val snap = ui.snapshot
    var expanded by remember(pending?.key) { mutableStateOf(false) }
    var stop by remember(snap?.run) { mutableStateOf(false) }
    var discard by remember(pending?.key) { mutableStateOf(false) }
    Panel(tint = palette.secondaryContainer) {
        if (pending != null) {
            Heading(when (ui.check) {
                PendingState.ABSENT -> "暂未查到记录，原请求仍可能在途"
                PendingState.UNAVAILABLE -> "回执暂不可读，稍后再核对"
                PendingState.MISSING -> "此前已接收，现未查到原记录，请回电脑核对"
                PendingState.PREPARE_FAILED -> "已保存，但准备失败"
                PendingState.ACCEPTED -> if (ui.receipt?.phase == "preparing") "已保存，准备中" else "已接收"
                PendingState.CONFLICT -> "请求号与原内容冲突，请先核对"
                PendingState.REJECTED -> "重试已被拒绝，未查到原记录"
                PendingState.CHECK -> "结果待核对"
            })
            if (ui.receipt?.turn != active?.turn || ui.check != PendingState.ACCEPTED) {
                Text(pending.input.content, maxLines = if (expanded) Int.MAX_VALUE else 2,
                    overflow = TextOverflow.Ellipsis, style = MaterialTheme.typography.bodyMedium)
                pending.input.reference?.let { Meta("原引用 · ${it.id}") }
                Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                    Link(if (expanded) "收起" else "核对原文") { expanded = !expanded }
                    if (ui.canRetry) Link(if (ui.check == PendingState.PREPARE_FAILED) "继续这次请求" else "原样重试") {
                        client.send(retry = true)
                    }
                    if (ui.check == PendingState.CONFLICT) Link("移除冲突副本") { discard = true }
                    if (ui.check == PendingState.REJECTED) Link("处理未受理请求") { discard = true }
                }
            }
        }
        if (active != null) {
            Text(when {
                active.prepareFailed -> "本轮准备失败。可在原设备或电脑上继续。"
                active.phase == "preparing" -> "主机正在准备本轮对话"
                snap?.committing == true -> "正在提交结果"
                snap?.canReview == true -> "批量事务等待你核对"
                snap?.status == "waiting_approval" -> "请到电脑处理这项审批"
                else -> label(snap?.status)
            })
            if (snap?.canReview == true) {
                Button({ client.open(Screen.APPROVAL, snap.run) }, enabled = ui.writable) { Text("逐项核对") }
            }
            if (snap != null && !snap.committing && !snap.terminal && snap.status != "cancelling") {
                Link("请求停止本轮") { stop = true }
            }
        }
    }
    if (stop && snap != null) Confirm("停止当前运行？", "已生效的操作不会撤销，最终状态以电脑回执为准。",
        "请求停止", { stop = false }) { client.cancel(snap.run) }
    if (discard && ui.check == PendingState.CONFLICT) Confirm("移除冲突副本？", "这个请求号已对应其他内容。移除本机副本不会操作电脑上的原轮次。",
        "移除", { discard = false }, client::discardConflict)
    if (discard && ui.check == PendingState.REJECTED && pending != null) {
        val empty = ui.local.draft == Draft()
        Confirm("处理未受理的请求？",
            "请先在电脑核对原请求。此操作不会发送或撤销消息。" +
                if (empty) "将原文放回草稿供修改。" else "保留现有草稿并移除被拒绝的原文。",
            if (empty) "退回草稿" else "移除原文", { discard = false }) { client.releaseRejected(pending.key) }
    }
}

@Composable
internal fun Turn(turn: JsonObject, client: Client) {
    val id = turn.required("id")
    val ended = turn.required("phase") == "ended"
    Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(7.dp)) {
        Box(Modifier.fillMaxWidth(), contentAlignment = Alignment.Center) { Meta(stamp(turn.text("accepted_at"))) }
        Surface(Modifier.align(Alignment.End).padding(start = 38.dp),
            color = palette.primaryContainer, shape = RoundedCornerShape(18.dp, 18.dp, 4.dp, 18.dp)) {
            Column(Modifier.padding(13.dp)) {
                turn.child("reply_to_notification")?.let {
                    Link("回复 · ${it.required("title")}") { client.open(Screen.NOTICE, it.required("notification_id")) }
                }
                Text(turn.required("user_text"))
            }
        }
        if (ended || turn.text("assistant_text") != null) {
            Panel(Modifier.padding(end = 22.dp)) {
                Meta("dotClaw · ${label(turn.text("outcome") ?: turn.text("phase"))}")
                turn.text("assistant_text")?.takeIf { it.isNotBlank() }?.let { Text(it) }
                turn.rows("work_refs").forEach { work ->
                    WorkLink(work.required("kind"), work.required("entity_id"), work.text("task_id"), null, client)
                }
                if (ended) {
                    Row(horizontalArrangement = Arrangement.spacedBy(14.dp)) {
                        Link("继续这轮") { client.reference(Reference("turn", id)) }
                        Link("业务回执") { client.open(Screen.RESULTS, turn.required("run_id")) }
                    }
                }
            }
        }
    }
}

@Composable
internal fun WorkLink(kind: String, id: String, taskId: String?, title: String?, client: Client) {
    val route = workRoute(kind, id, taskId)
    val name = when (kind) {
        "reminder" -> "关联提醒"
        "background_job" -> "后台委托"
        "background_execution" -> "执行记录"
        else -> "关联事务"
    }
    if (route == null) {
        if (kind == "reminder") Meta("提醒 · $id")
        return
    }
    val caption = title?.let { "$it · ${id.takeLast(8)}" } ?: id
    Link("$name · $caption") { client.open(route.screen, route.id) }
}
