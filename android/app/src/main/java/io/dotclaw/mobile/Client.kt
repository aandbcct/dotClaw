package io.dotclaw.mobile

import com.google.gson.JsonObject
import com.google.gson.JsonParseException
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import java.io.IOException
import java.security.GeneralSecurityException
import java.security.ProviderException
import java.security.cert.CertificateException
import java.time.Instant
import javax.net.ssl.SSLHandshakeException
import javax.net.ssl.SSLPeerUnverifiedException

internal enum class PendingState { CHECK, ABSENT, MISSING, UNAVAILABLE, ACCEPTED, PREPARE_FAILED, CONFLICT, REJECTED }

private fun IOException.isIdentityFailure() = this is SSLPeerUnverifiedException ||
    this is SSLHandshakeException && generateSequence(cause) { it.cause }.any { it is CertificateException }

internal data class UiState(
    val ready: Boolean = false,
    val foreground: Boolean = false,
    val local: LocalData? = null,
    val code: String? = null,
    val host: HostState? = null,
    val snapshot: Snapshot? = null,
    val receipt: Receipt? = null,
    val check: PendingState = PendingState.CHECK,
    val stack: List<Route> = listOf(Route(Screen.CHAT)),
    val page: Page? = null,
    val unread: Long = 0,
    val loading: Boolean = false,
    val writing: Boolean = false,
    val failedStorage: Boolean = false,
    val connection: String? = null,
    val notice: String? = null,
) {
    val route get() = stack.last()
    val online get() = foreground && host != null
    val writable get() = online && !writing && !loading && !failedStorage
    val canSend get() = writable && host?.active == null && local?.pending == null &&
        local?.draft?.let { it.content.isNotBlank() && !it.needsSelection } == true
    val canRetry get() = writable && local?.pending != null && when (check) {
        PendingState.ABSENT -> host?.active == null
        PendingState.PREPARE_FAILED -> host?.active?.run == receipt?.run
        else -> false
    }
}

// 状态只在主线程归并。页面切换会取消读操作，离开前台还会中断观察和在途写请求。
internal class Client(
    private val scope: CoroutineScope,
    private val store: DeviceStore,
    private val unlocked: () -> Boolean,
    private val io: CoroutineDispatcher = Dispatchers.IO,
    private val connect: (Host, String) -> Transport = ::MobileApi,
) {
    val states = MutableStateFlow(UiState())
    private var ui: UiState
        get() = states.value
        set(value) { states.value = value }
    private var api: Transport? = null
    private var ticker: Job? = null
    private var reader: Job? = null
    private var writer: Job? = null
    private var stream: Job? = null
    private var streamRun: String? = null
    private var draftSave: Job? = null
    private val storage = Mutex()
    private var verifyAgain = false
    private var blocked = false

    fun resume() {
        if (ui.foreground || !unlocked()) return
        ui = ui.copy(foreground = true)
        ticker = scope.launch {
            if (!ui.ready) {
                val saved = try {
                    withContext(io) { store.read() }
                } catch (_: GeneralSecurityException) {
                    return@launch unreadable()
                } catch (_: ProviderException) {
                    return@launch unreadable()
                } catch (_: IOException) {
                    return@launch unreadable()
                } catch (_: JsonParseException) {
                    return@launch unreadable()
                }
                ui = ui.copy(ready = true, local = saved)
            }
            while (isActive) {
                if (!blocked && reader?.isActive != true && !ui.writing) refresh()
                delay(when {
                    ui.local?.active != true -> 2500L
                    ui.host?.active?.phase == "preparing" || !ui.online && ui.local != null -> 4000L
                    else -> 15000L
                })
            }
        }
    }

    private fun unreadable() {
        ui = ui.copy(failedStorage = true, connection = "无法解密本机资料，请清除后重新配对")
    }

    fun pause() {
        if (!ui.foreground) return
        ticker?.cancel()
        reader?.cancel()
        writer?.cancel()
        stopStream()
        api = null
        ui = ui.copy(foreground = false, loading = false, writing = false, host = null, code = null,
            snapshot = null, receipt = null, check = PendingState.CHECK, page = null, unread = 0)
        if (draftSave?.isActive == true) {
            draftSave?.cancel()
            scope.launch(start = CoroutineStart.UNDISPATCHED) { flush() }
        }
    }

    fun networkChanged() {
        if (!ui.foreground || ui.local == null || blocked) return
        reader?.cancel()
        writer?.cancel()
        stopStream()
        api = null
        ui = ui.copy(host = null, page = null, snapshot = null, code = null, receipt = null,
            unread = 0, writing = false, loading = false, check = PendingState.CHECK,
            connection = "网络已变化，正在重新核对")
        refresh()
    }

    private fun stopStream() {
        stream?.cancel()
        stream = null
        streamRun = null
    }

    // 先进入串行区再取最新副本，防止旧草稿晚到覆盖已落盘的未决请求或恢复已清理的凭证。
    private suspend fun flush(): Boolean {
        val ok = withContext(NonCancellable) {
            storage.withLock {
                val data = ui.local
                try {
                    withContext(io) { if (data == null) store.clear() else store.write(data) }
                    true
                } catch (_: IOException) {
                    false
                } catch (_: GeneralSecurityException) {
                    false
                } catch (_: ProviderException) {
                    false
                }
            }
        }
        currentCoroutineContext().ensureActive()
        ui = ui.copy(failedStorage = !ok)
        return ok
    }

    fun saveAgain() {
        if (ui.local == null) return forget()
        scope.launch { if (flush()) refresh() }
    }

    fun forget(reason: String = "本机资料已清除。请同时在电脑上撤销旧设备") {
        reader?.cancel()
        writer?.cancel()
        draftSave?.cancel()
        stopStream()
        api = null
        blocked = false
        verifyAgain = false
        ui = UiState(ready = true, foreground = ui.foreground, writing = true)
        scope.launch(start = CoroutineStart.UNDISPATCHED) {
            val cleared = flush()
            ui = ui.copy(writing = false, notice = if (cleared) reason else null)
            if (ticker?.isActive != true && ui.foreground) {
                ui = ui.copy(foreground = false)
                resume()
            }
        }
    }

    fun edit(draft: Draft) {
        val device = ui.local ?: return
        if (!device.active || !ui.foreground || ui.writing) return
        ui = ui.copy(local = device.copy(draft = draft))
        draftSave?.cancel()
        draftSave = scope.launch { delay(180); flush() }
    }

    fun reference(ref: Reference) {
        if (!ui.online || ui.writing) return
        if (ref.kind == "notification" && (ui.route != Route(Screen.NOTICE, ref.id) ||
            ui.page?.report?.flag("can_reply") != true)) return
        val draft = ui.local!!.draft
        edit(draft.copy(reference = ref, needsSelection = false))
        tab(Screen.CHAT)
    }

    fun dismiss() { ui = ui.copy(notice = null) }
    fun tab(screen: Screen) = navigate(listOf(Route(screen)))
    fun open(screen: Screen, id: String = "") = navigate(ui.stack + Route(screen, id))
    fun back() { if (ui.stack.size > 1) navigate(ui.stack.dropLast(1)) }
    fun more() {
        if (ui.page?.more == true && !ui.loading) {
            navigate(ui.stack.dropLast(1) + ui.route.copy(pages = ui.route.pages + 1), keep = true)
        }
    }

    private fun navigate(stack: List<Route>, keep: Boolean = false) {
        if (ui.writing || !ui.foreground) return
        reader?.cancel()
        ui = ui.copy(stack = stack, page = ui.page.takeIf { keep }, loading = false)
        if (ui.online) refresh()
    }

    private fun transport(): Transport {
        val data = ui.local!!
        return api ?: connect(data.host, data.credential).also { api = it }
    }

    fun pair(invitation: Invitation) {
        if (ui.local != null || ui.writing || ui.failedStorage || !ui.ready) return
        if (invitation.expires <= Instant.now()) {
            ui = ui.copy(notice = "邀请已过期，请重新扫码")
            return
        }
        write {
            val device = LocalData(invitation.host)
            ui = ui.copy(local = device)
            if (!flush() || !unlocked()) return@write
            val result = transport().call("/pair", JsonObject().apply {
                addProperty("invite", invitation.invite)
                addProperty("label", "Android 手机")
                addProperty("credential", device.credential)
            })
            paired(result)
        }
    }

    private suspend fun paired(result: JsonObject) {
        currentCoroutineContext().ensureActive()
        val device = ui.local!!.bind(result)
        val code = if (device.active) null else result.required("code")
        val changed = device != ui.local
        ui = ui.copy(local = device, code = code, connection = null)
        if (changed) flush()
        verifyAgain = false
    }

    fun refresh(manual: Boolean = false) {
        if (!ui.foreground || ui.local == null || ui.writing || !unlocked()) return
        if (manual) blocked = false
        if (blocked) return
        reader?.cancel()
        ui = ui.copy(loading = true)
        reader = scope.launch {
            try {
                val remote = transport()
                if (ui.local?.active != true || verifyAgain) paired(remote.call("/pair/status"))
                if (ui.local?.active == true) sync(remote)
            } catch (e: IOException) {
                if (isActive) failed(e)
            } finally {
                if (isActive) ui = ui.copy(loading = false)
            }
        }
    }

    private suspend fun sync(remote: Transport) {
        val host = remote.state(ui.local!!)
        currentCoroutineContext().ensureActive()
        val pending = ui.local!!.pending
        var check = PendingState.CHECK
        var receipt = ui.receipt?.takeIf { it.ended && pending == null }
        if (pending != null) {
            try {
                val result = remote.call("/receipts/${segment(pending.key)}").receipt()
                if (pending.accepted != null && pending.accepted != result.origin) {
                    throw ProtocolError("回执指向了不同轮次，请在电脑上核对")
                }
                // 忙与同键异文均返回 409。有同键记录时不能把它当成本次输入的结果。
                if (pending.conflict) check = PendingState.CONFLICT else {
                    receipt = result
                    check = if (result.prepareFailed) PendingState.PREPARE_FAILED else PendingState.ACCEPTED
                }
            } catch (e: ResponseError) {
                check = when (e.status) {
                    404 -> when {
                        pending.accepted != null -> PendingState.MISSING
                        pending.rejected -> PendingState.REJECTED
                        else -> PendingState.ABSENT
                    }
                    503 -> PendingState.UNAVAILABLE
                    else -> throw e
                }
            }
        }
        val run = host.active?.takeIf { it.phase == "active" }?.run
        val fresh = run?.let { remote.activity(it) }
        val route = ui.route
        val tasks = readSection { remote.listPage(if (route.screen == Screen.TASKS) route else Route(Screen.TASKS)) }
        val feed = readSection { remote.listPage(if (route.screen == Screen.FEED) route else Route(Screen.FEED)) }
        val page = readSection {
            when (route.screen) {
                Screen.TASKS -> tasks
                Screen.FEED -> feed
                else -> remote.readPage(route, host, fresh, ui.local?.lastResult)
            }
        }
        currentCoroutineContext().ensureActive()
        val ref = ui.local!!.draft.reference
        if (ref?.kind == "notification") {
            val valid = try {
                remote.call("/reports/${segment(ref.id)}").flag("can_reply")
            } catch (e: ResponseError) {
                if (e.status !in setOf(403, 404)) throw e
                false
            }
            currentCoroutineContext().ensureActive()
            if (!valid && ui.local!!.draft.reference == ref) invalidateReference()
        }
        currentCoroutineContext().ensureActive()
        val snapshot = fresh?.let { ui.snapshot?.takeIf { it.run == run }?.merge(it) ?: it }
        val device = ui.local!!
        var local = tasks.first?.let { device.cache(it, host.serverTime) } ?: device.copy(syncedAt = host.serverTime)
        if (pending != null && receipt != null) {
            local = if (receipt.ended) local.copy(pending = null, lastResult = receipt.origin)
                else local.copy(pending = pending.copy(accepted = receipt.origin))
        }
        val visible = if (route.screen == Screen.APPROVAL && snapshot != fresh)
            Page(error = "审批状态已变化，请重新核对") else page
        ui = ui.copy(host = host, page = visible, unread = feed.first?.number("unread_count") ?: 0,
            check = check, receipt = receipt, snapshot = snapshot, connection = null, local = local,
            notice = if (receipt?.ended == true && pending != null) null else ui.notice)
        if (snapshot != null && !snapshot.terminal) observe(remote, snapshot) else stopStream()
        flush()
    }

    private suspend fun readSection(read: suspend () -> Page): Page = try {
        read()
    } catch (e: ResponseError) {
        when (e.status) {
            403, 404, 409 -> Page(error = if (e.code == "desktop_required") "请在电脑上处理此审批" else "内容已变化或无权查看")
            503 -> Page(error = if (e.code == "inconsistent_execution") "执行资料异常，请在电脑核对" else "资料暂时不可用")
            else -> throw e
        }
    }

    private fun invalidateReference() {
        val device = ui.local!!
        ui = ui.copy(local = device.copy(draft = device.draft.copy(reference = null, needsSelection = true)),
            notice = "原引用已失效，请重新选择引用或明确改为普通输入")
    }

    private fun observe(remote: Transport, initial: Snapshot) {
        if (streamRun == initial.run && stream?.isActive == true) return
        stopStream()
        streamRun = initial.run
        stream = scope.launch {
            val observer = currentCoroutineContext()[Job]!!
            val base = "/runs/${segment(initial.run)}"
            var wait = 1000L
            while (isActive) {
                try {
                    remote.call("$base/events", cursor = ui.snapshot?.cursor) { change ->
                        scope.launch update@{
                            if (stream !== observer || observer.isCancelled || ui.snapshot?.run != change.run) return@update
                            val previous = ui.snapshot!!
                            val snap = previous.merge(change)
                            val approvalChanged = ui.route.screen == Screen.APPROVAL &&
                                (snap.control != previous.control || snap.canReview != previous.canReview)
                            ui = ui.copy(snapshot = snap, page = if (approvalChanged) null else ui.page)
                            if (snap.terminal || approvalChanged) refresh()
                        }
                    }
                    return@launch
                } catch (e: IOException) {
                    ensureActive()
                    if (e is ResponseError && e.status != 422 || e is ProtocolError || e.isIdentityFailure()) {
                        failed(e)
                        return@launch
                    }
                    delay(wait)
                    wait = (wait * 2).coerceAtMost(15000L)
                    try {
                        val latest = remote.activity(initial.run)
                        ensureActive()
                        val snap = if (e is ResponseError && e.status == 422) latest else ui.snapshot!!.merge(latest)
                        val checkingApproval = ui.route.screen == Screen.APPROVAL
                        ui = ui.copy(snapshot = snap, page = if (checkingApproval) null else ui.page)
                        if (checkingApproval || snap.terminal) refresh()
                        if (snap.terminal) {
                            return@launch
                        }
                    } catch (retry: IOException) {
                        if (isActive) failed(retry)
                        return@launch
                    }
                }
            }
        }
    }

    private fun failed(e: IOException) {
        if (e is ResponseError && e.status == 401 && e.code == "device_revoked") {
            forget("电脑已撤销这台设备，本机资料已清除")
            return
        }
        if (e is ResponseError && ui.local?.active == false && e.status in setOf(400, 401, 409, 422)) {
            forget(if (e.status == 409) "邀请已被占用，请在电脑上重新生成" else "配对已失效，请重新扫码")
            return
        }
        reader?.cancel()
        stopStream()
        api = null
        val message = when {
            e.isIdentityFailure() -> "电脑证书校验失败，请在电脑上核对地址和身份"
            e is ProtocolError -> e.hint
            e is ResponseError -> when (e.status) {
                401 -> "设备身份未确认，请重新核对绑定"
                403, 404 -> "内容不可访问，请重新同步"
                503 -> "主机资料暂时不可用，请稍后核对"
                else -> "同步未完成，请重新连接"
            }
            else -> "主机不可达"
        }
        verifyAgain = verifyAgain || e is ResponseError && e.status == 401
        blocked = e.isIdentityFailure() || e is ProtocolError || verifyAgain
        ui = ui.copy(connection = message, host = null, snapshot = null, page = null,
            receipt = null, check = PendingState.CHECK, code = null, unread = 0, loading = false)
    }

    private fun write(action: suspend () -> Unit) {
        if (!ui.foreground || !unlocked() || ui.writing) return
        reader?.cancel()
        stopStream()
        ui = ui.copy(writing = true, loading = false, notice = null)
        writer = scope.launch {
            var reload = true
            try {
                action()
            } catch (e: IOException) {
                ensureActive()
                if (e is ResponseError && e.status in setOf(400, 403, 404, 409, 422) && ui.local?.active == true) {
                    ui = ui.copy(notice = when (ui.route.screen) {
                        Screen.TASK -> "事务已变化或当前不可完成，已重新读取，请核对"
                        Screen.NOTICE -> "动态已更新或失效，请查看最新内容"
                        Screen.APPROVAL -> "审批已变化，未重复提交，请核对最新状态"
                        else -> "请求未生效，请核对当前状态"
                    }, page = null)
                } else {
                    reload = false
                    ui = ui.copy(notice = "结果待核对，重连后只查询，不会自动重试")
                    failed(e)
                }
            } finally {
                if (isActive) {
                    ui = ui.copy(writing = false)
                    if (reload && !ui.failedStorage) refresh()
                }
            }
        }
    }

    fun send(retry: Boolean = false) {
        if (if (retry) !ui.canRetry else !ui.canSend) return
        val device = ui.local!!
        val pending = if (retry) device.pending!!.copy(conflict = false) else Pending(device.draft)
        write {
            draftSave?.cancel()
            ui = ui.copy(local = device.copy(pending = pending, draft = if (retry) device.draft else Draft()),
                receipt = null, check = PendingState.CHECK)
            if (!flush() || !unlocked()) return@write
            try {
                val accepted = transport().call("/messages", pending.payload()).receipt()
                currentCoroutineContext().ensureActive()
                if (pending.accepted != null && pending.accepted != accepted.origin) throw ProtocolError()
                ui = ui.copy(receipt = accepted, check = PendingState.ACCEPTED, notice = "主机已接收，等待结果",
                    local = ui.local!!.copy(pending = pending.copy(accepted = accepted.origin)))
                flush()
            } catch (e: ResponseError) {
                currentCoroutineContext().ensureActive()
                when {
                    e.status == 409 && pending.accepted == null -> {
                        ui = ui.copy(local = ui.local!!.copy(pending = pending.copy(conflict = true)),
                            notice = "助理正忙或请求号冲突，原请求已保留")
                        flush()
                    }
                    pending.accepted == null && e.status in setOf(400, 403, 404, 422) -> {
                        val input = if (e.status == 403 || e.status == 404)
                            pending.input.copy(reference = null, needsSelection = true) else pending.input
                        // 第一次发包结果未知时，重试的明确拒绝还需与回执核对。另写的草稿不能被它覆盖。
                        val saved = if (retry) device.copy(pending = pending.copy(input = input, rejected = true))
                            else device.copy(draft = input)
                        ui = ui.copy(local = saved, notice = if (input.needsSelection)
                            "原引用已失效，请重新选择引用或明确改为普通输入" else "输入未被接受，请修改后再发送")
                        flush()
                    }
                    else -> throw e
                }
            }
        }
    }

    fun discardConflict() {
        if (!ui.writable || ui.check != PendingState.CONFLICT) return
        ui = ui.copy(local = ui.local!!.copy(pending = null), check = PendingState.CHECK)
        scope.launch { flush() }
    }

    fun releaseRejected(key: String) {
        val device = ui.local ?: return
        val pending = device.pending ?: return
        if (!ui.writable || pending.key != key || ui.check != PendingState.REJECTED) return
        val draft = if (device.draft == Draft()) pending.input else device.draft
        ui = ui.copy(local = device.copy(pending = null, draft = draft), check = PendingState.CHECK)
        scope.launch { flush() }
    }

    fun cancel(run: String) {
        val snap = ui.snapshot ?: return
        if (!ui.writable || snap.run != run || snap.committing || snap.terminal) return
        write {
            val result = transport().call("/runs/${segment(run)}/cancel", JsonObject().apply { addProperty("reason", "用户在手机上请求停止") })
            currentCoroutineContext().ensureActive()
            ui = ui.copy(notice = if (result.text("disposition") != null) "运行已结束，请核对最终结果" else "已请求停止，等待主机确认")
        }
    }

    fun complete(id: String, version: Long) {
        if (!ui.writable || ui.route.screen != Screen.TASK || ui.route.id != id ||
            ui.page?.detail?.number("version") != version) return
        write {
            val result = transport().call("/tasks/${segment(id)}/status", completeTask(version))
            currentCoroutineContext().ensureActive()
            val changes = result.rows("reminder_changes")
            ui = ui.copy(notice = "事务已完成" + if (changes.isEmpty()) "" else
                " · ${changes.size} 条提醒有变化，请核对下方提醒状态")
        }
    }

    fun read(id: String, revision: String) {
        if (!ui.writable || ui.route.screen != Screen.NOTICE || ui.route.id != id ||
            ui.page?.detail?.text("revision") != revision || ui.page?.detail?.text("read_at") != null) return
        write {
            transport().call("/notifications/${segment(id)}/read", markRead(revision))
            currentCoroutineContext().ensureActive()
            ui = ui.copy(notice = "此版本已读")
        }
    }

    fun decide(card: Approval, approved: Boolean) {
        if (!ui.writable || ui.route.screen != Screen.APPROVAL || ui.page?.approval != card ||
            ui.snapshot?.run != card.run || ui.snapshot?.canReview != true) return
        write {
            transport().call("/runs/${segment(card.run)}/approvals/${segment(card.approvalId)}", card.decision(approved))
            currentCoroutineContext().ensureActive()
            ui = ui.copy(stack = ui.stack.dropLast(1), page = null, notice = "决定已受理，实际结果以业务回执为准")
        }
    }
}
