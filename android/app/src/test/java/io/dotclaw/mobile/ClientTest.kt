package io.dotclaw.mobile

import com.google.gson.JsonObject
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.delay
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.withContext
import org.junit.Assert.*
import org.junit.Test
import java.io.IOException
import java.time.Instant
import javax.net.ssl.SSLPeerUnverifiedException
import javax.net.ssl.SSLProtocolException

private val bound = LocalData(testHost, deviceId = "phone", active = true)
private const val accepted = """{"turn_id":"t","episode_id":"e","run_id":"r","phase":"active"}"""
private const val terminal = """{"turn_id":"t","episode_id":"e","run_id":"r","phase":"ended","outcome":"completed"}"""
private const val preparing = """{"turn_id":"t","episode_id":"e","run_id":"r","phase":"preparing","error_code":"prepare_failed"}"""
private const val waiting = """{"run_id":"r","status":"waiting_approval","approval_kind":"batch","event_sequence":4,"control_revision":1,"terminal":false,"committing":false}"""
private const val item = """{"target":{"id":"a"},"before":{"status":"pending"},"after":{"status":"completed"},"command":{"action":"change_status","task_id":"a"}}"""
private const val approval = """{"approval_id":"a","request_id":"req","call_id":"c","expected_version":2,"proposal_hash":"hash","items":[$item,$item]}"""

private class MemoryStore(var data: LocalData?) : DeviceStore {
    var full = false
    override fun read() = data
    override fun write(data: LocalData) {
        if (full) throw IOException()
        this.data = data
    }
    override fun clear() { data = null }
}

private class TestTransport : Transport {
    var state = """{"api_version":1,"host_id":"host","device_id":"phone","server_time":"2026-01-01T00:00:00Z","scheduler_enabled":false,"push_enabled":false}"""
    val requests = mutableListOf<String>()
    val posts = mutableListOf<JsonObject>()
    val cursors = mutableListOf<String?>()
    var reply: suspend (String) -> JsonObject? = { null }
    var stream: ((Snapshot) -> Unit)? = null

    override suspend fun call(path: String, body: JsonObject?, cursor: String?, onSnapshot: ((Snapshot) -> Unit)?): JsonObject {
        requests.add(path)
        if (body != null) posts.add(body)
        if (onSnapshot != null) {
            cursors.add(cursor)
            stream = onSnapshot
        }
        reply(path)?.let { return it }
        return when {
            path == "/state" -> obj(state)
            path.startsWith("/tasks?") -> obj("""{"items":[],"as_of":"2026-01-01T00:00:00Z","timezone":"Asia/Shanghai","total":0,"offset":0,"has_more":false}""")
            path.startsWith("/notifications?") -> obj("""{"items":[],"unread_count":3}""")
            path.startsWith("/receipts/") -> throw ResponseError(404, "not_found")
            path == "/runs/r/activity" -> obj(waiting)
            path == "/runs/r/approval" -> obj(approval)
            path == "/runs/r/events" -> awaitCancellation()
            else -> error("未预期的请求 $path")
        }
    }

    fun active(turn: String) {
        state = obj(state).apply { add("active_turn", obj(turn.replace("turn_id", "id"))) }.toString()
    }
}

@OptIn(ExperimentalCoroutinesApi::class)
class ClientTest {
    private val remote = TestTransport()
    private val store = MemoryStore(bound)
    private var unlocked = true

    private fun TestScope.client(): Client {
        val client = Client(backgroundScope, store, { unlocked }, StandardTestDispatcher(testScheduler)) { _, _ -> remote }
        client.resume()
        runCurrent()
        return client
    }

    @Test fun pairPersistsBeforePostAndRecoversLostResponseWithOriginalKey() = runTest {
        store.data = null
        val client = client()
        remote.reply = { path ->
            when (path) {
                "/pair" -> {
                    assertEquals(store.data!!.credential, remote.posts.single().required("credential"))
                    throw IOException()
                }
                "/pair/status" -> obj("""{"host_id":"host","device_id":"phone","status":"pending","code":"001234"}""")
                else -> null
            }
        }
        client.pair(Invitation(testHost, "short-lived", Instant.now().plusSeconds(60)))
        runCurrent()
        val original = store.data!!.credential
        client.pause()
        val restored = client()
        assertEquals("001234", restored.states.value.code)
        assertEquals(listOf("/pair", "/pair/status"), remote.requests)
        remote.reply = { if (it == "/pair/status") obj("""{"host_id":"host","device_id":"phone","status":"active"}""") else null }
        restored.refresh()
        runCurrent()
        assertTrue(restored.states.value.online)
        assertEquals(original, store.data!!.credential)
        assertEquals(1, remote.posts.size)
    }

    @Test fun saveFailureBlocksNetworkAndOfflineDraftNeverAutoSends() = runTest {
        val client = client()
        store.full = true
        client.edit(Draft("不能发出"))
        client.send()
        runCurrent()
        assertTrue(client.states.value.failedStorage)
        assertTrue(remote.posts.isEmpty())
        store.full = false
        client.saveAgain()
        runCurrent()
        assertEquals(PendingState.ABSENT, client.states.value.check)
        assertTrue(remote.posts.isEmpty())
        remote.reply = { throw IOException() }
        client.refresh()
        runCurrent()
        assertFalse(client.states.value.online)
        client.edit(Draft("离线草稿"))
        client.pause()
        runCurrent()
        remote.reply = { null }
        val restored = client()
        assertEquals("离线草稿", restored.states.value.local!!.draft.content)
        assertTrue(remote.posts.isEmpty())
    }

    @Test fun restartOnlyChecksAndRetryUsesExactOriginalPayloadUntilEnded() = runTest {
        val client = client()
        client.edit(Draft("  第一条\n", Reference("turn", "abc")))
        remote.reply = { path ->
            if (path == "/messages") {
                assertEquals(store.data!!.pending!!.payload(), remote.posts.single())
                throw IOException()
            }
            null
        }
        client.send()
        client.send()
        runCurrent()
        val key = store.data!!.pending!!.key
        client.edit(Draft("下一条"))
        client.pause()
        runCurrent()
        remote.requests.clear()
        val restored = client()
        assertEquals(listOf("/state", "/receipts/$key"), remote.requests.take(2))
        assertEquals(PendingState.ABSENT, restored.states.value.check)
        assertEquals(1, remote.posts.size)
        remote.reply = { if (it.startsWith("/receipts/")) throw ResponseError(503, "unavailable") else null }
        restored.refresh()
        runCurrent()
        assertFalse(restored.states.value.canRetry)
        assertEquals(PendingState.UNAVAILABLE, restored.states.value.check)
        remote.reply = { if (it == "/messages") obj(accepted) else null }
        restored.refresh()
        runCurrent()
        restored.send(retry = true)
        runCurrent()
        assertEquals(remote.posts[0], remote.posts[1])
        remote.reply = { if (it.startsWith("/receipts/")) obj(terminal) else null }
        restored.refresh()
        runCurrent()
        assertNull(store.data!!.pending)
        assertEquals("下一条", store.data!!.draft.content)
        assertTrue(restored.states.value.canSend)
    }

    @Test fun prepareFailureRequiresExplicitSameKeyRetry() = runTest {
        store.data = bound.copy(pending = Pending(Draft("原请求")))
        val body = store.data!!.pending!!.payload()
        remote.active(preparing)
        remote.reply = { when {
            it.startsWith("/receipts/") -> obj(preparing)
            it == "/messages" -> obj(accepted)
            else -> null
        } }
        val client = client()
        assertEquals(PendingState.PREPARE_FAILED, client.states.value.check)
        assertTrue(remote.posts.isEmpty())
        client.send(retry = true)
        runCurrent()
        assertEquals(listOf(body), remote.posts)
    }

    @Test fun busyIsRetryableButSameKeyConflictCannotAttachOldResult() = runTest {
        val client = client()
        remote.reply = { if (it == "/messages") throw ResponseError(409, "conflict") else null }
        client.edit(Draft("原请求"))
        client.send()
        runCurrent()
        assertTrue(client.states.value.canRetry)
        remote.reply = { if (it.startsWith("/receipts/")) obj(terminal) else null }
        client.refresh()
        runCurrent()
        assertEquals(PendingState.CONFLICT, client.states.value.check)
        assertNull(client.states.value.receipt)
        assertNotNull(store.data!!.pending)
        assertFalse(client.states.value.canRetry)
    }

    @Test fun rejectedReferenceCannotTurnIntoAnImplicitPlainMessage() = runTest {
        store.data = bound.copy(draft = Draft("为什么", Reference("notification", "7")))
        remote.reply = { if (it == "/reports/7") obj("""{"can_reply":true}""") else null }
        val client = client()
        remote.reply = { if (it == "/messages") throw ResponseError(403, "forbidden") else null }
        client.send()
        runCurrent()
        assertEquals("为什么", store.data!!.draft.content)
        assertNull(store.data!!.draft.reference)
        assertFalse(client.states.value.canSend)
        assertNull(store.data!!.pending)
    }

    @Test fun rejectedRetryChecksOriginalBeforeReleasingAndNeverOverwritesDraft() = runTest {
        val pending = Pending(Draft("这封邮件呢？", Reference("notification", "7")))
        val other = Draft("明日开会")
        store.data = bound.copy(pending = pending, draft = other)
        val client = client()
        assertTrue(client.states.value.canRetry)
        remote.reply = { path ->
            when {
                path == "/messages" -> throw ResponseError(403, "forbidden")
                path.startsWith("/receipts/") -> throw ResponseError(503, "unavailable")
                else -> null
            }
        }
        client.send(retry = true)
        runCurrent()
        assertEquals(PendingState.UNAVAILABLE, client.states.value.check)
        client.releaseRejected(pending.key)
        assertEquals(pending.key, store.data!!.pending!!.key)
        assertNull(store.data!!.pending!!.input.reference)
        remote.reply = { null }
        client.refresh()
        runCurrent()
        assertEquals(PendingState.REJECTED, client.states.value.check)
        assertFalse(client.states.value.canRetry)
        client.releaseRejected("different")
        assertNotNull(client.states.value.local!!.pending)
        client.releaseRejected(pending.key)
        runCurrent()
        assertNull(store.data!!.pending)
        assertEquals(other, store.data!!.draft)
        assertEquals(1, remote.posts.size)
    }

    @Test fun rejectedRetryWithEmptyDraftKeepsTextAndRequiresChoosingAnotherReference() = runTest {
        val pending = Pending(Draft("这封邮件呢？", Reference("notification", "7")))
        store.data = bound.copy(pending = pending)
        val client = client()
        remote.reply = { if (it == "/messages") throw ResponseError(404, "not_found") else null }
        client.send(retry = true)
        runCurrent()
        assertEquals(PendingState.REJECTED, client.states.value.check)
        client.releaseRejected(pending.key)
        runCurrent()
        assertEquals(Draft(pending.input.content, needsSelection = true), store.data!!.draft)
        assertFalse(client.states.value.canSend)
        assertEquals(1, remote.posts.size)
    }

    @Test fun latePageDoesNotOverwriteNewNavigationAndPausePurgesSensitiveViews() = runTest {
        remote.reply = { path ->
            when (path) {
                "/notifications/1" -> {
                    delay(400)
                    obj("""{"id":1,"kind":"reminder","body":"旧内容"}""")
                }
                "/notifications/2" -> obj("""{"id":2,"kind":"reminder","body":"当时原文"}""")
                else -> null
            }
        }
        val client = client()
        client.open(Screen.NOTICE, "1")
        runCurrent()
        client.open(Screen.NOTICE, "2")
        runCurrent()
        advanceTimeBy(500)
        assertEquals("2", client.states.value.page!!.detail!!.required("id"))
        assertFalse(json.toJson(store.data).contains("当时原文"))
        client.pause()
        assertNull(client.states.value.page)
        assertNull(client.states.value.host)
        assertEquals(0L, client.states.value.unread)
        assertTrue(remote.posts.isEmpty())
    }

    @Test fun revocationClearsPendingDraftAndCacheWhileUnknown401OnlyStopsAccess() = runTest {
        store.data = bound.copy(draft = Draft("原文"), pending = Pending(Draft("待核对")))
        val client = client()
        remote.reply = { throw ResponseError(401, "invalid_credential") }
        client.refresh()
        runCurrent()
        assertFalse(client.states.value.online)
        assertNotNull(store.data)
        remote.reply = { throw ResponseError(401, "device_revoked") }
        client.refresh(true)
        runCurrent()
        assertEquals("/pair/status", remote.requests.last())
        assertNull(store.data)
        assertNull(client.states.value.local)
        assertNull(client.states.value.page)
    }

    @Test fun inFlightRevocationClearsEverythingWithoutClickingOrResuming() = runTest {
        store.data = bound.copy(draft = Draft("草稿"), pending = Pending(Draft("待核对")),
            tasks = listOf(CachedTask("不能保留的标题", "pending", null)))
        remote.reply = { path ->
            if (path.startsWith("/tasks?")) {
                delay(500)
                throw ResponseError(401, "device_revoked")
            }
            null
        }
        val client = client()
        assertTrue(client.states.value.loading)
        assertNotNull(store.data)
        advanceTimeBy(501)
        assertNull(store.data)
        assertNull(client.states.value.local)
        assertNull(client.states.value.page)
        assertTrue(client.states.value.notice!!.contains("撤销"))
        val count = remote.requests.size
        advanceTimeBy(16000)
        assertEquals(count, remote.requests.size)
        assertTrue(remote.posts.isEmpty())
    }

    @Test fun disabledHostKeepsBindingAndRechecksWithoutWritingAfterRestart() = runTest {
        val saved = bound.copy(draft = Draft("草稿"), pending = Pending(Draft("待核对")),
            tasks = listOf(CachedTask("离线标题", "pending", null)))
        store.data = saved
        remote.reply = { path ->
            if (path == "/state") {
                delay(500)
                throw ResponseError(503, "unavailable")
            }
            null
        }
        val client = client()
        advanceTimeBy(501)
        assertFalse(client.states.value.online)
        assertEquals(saved, store.data)
        remote.reply = { null }
        advanceTimeBy(4500)
        assertTrue(client.states.value.online)
        assertEquals(saved.credential, store.data!!.credential)
        assertEquals(saved.draft, store.data!!.draft)
        assertEquals(saved.pending, store.data!!.pending)
        assertTrue(remote.requests.any { it.startsWith("/receipts/") })
        assertTrue(remote.posts.isEmpty())
    }

    @Test fun conditionalMarkReadUsesSeenRevisionAndConflictDoesNotReplay() = runTest {
        var revision = "v1"
        remote.reply = { when (it) {
            "/notifications/1" -> obj("""{"id":1,"kind":"background","revision":"$revision"}""")
            "/notifications/1/read" -> {
                revision = "v2"
                throw ResponseError(409, "conflict")
            }
            else -> null
        } }
        val client = client()
        client.open(Screen.NOTICE, "1")
        runCurrent()
        assertTrue(remote.posts.isEmpty())
        client.read("1", "v1")
        runCurrent()
        client.read("1", "v1")
        runCurrent()
        assertEquals("v2", client.states.value.page!!.detail!!.required("revision"))
        assertEquals(listOf(obj("""{"expected_revision":"v1"}""")), remote.posts)
    }

    @Test fun taskCompletionIsLockedVersionedAndOnlyReadsAfterTimeout() = runTest {
        remote.reply = {
            when (it) {
                "/tasks/abc" -> obj("""{"id":"abc","version":3}""")
                "/tasks/abc/status" -> throw IOException()
                else -> null
            }
        }
        val client = client()
        client.open(Screen.TASK, "abc")
        runCurrent()
        unlocked = false
        client.complete("abc", 3)
        unlocked = true
        client.complete("other", 3)
        client.complete("abc", 2)
        assertTrue(remote.posts.isEmpty())
        client.complete("abc", 3)
        runCurrent()
        client.refresh()
        runCurrent()
        assertEquals(listOf(obj("""{"expected_version":3,"status":"completed"}""")), remote.posts)
        assertEquals("/tasks/abc", remote.requests.last())
    }

    @Test fun onlyCurrentForegroundBatchCanBeDecidedOnce() = runTest {
        remote.active(accepted)
        val client = client()
        client.open(Screen.APPROVAL, "r")
        runCurrent()
        val card = client.states.value.page!!.approval!!
        client.decide(card.copy(hash = "unknown"), true)
        assertTrue(remote.posts.isEmpty())
        remote.reply = { if (it == "/runs/r/approvals/a") throw IOException() else null }
        client.decide(card, false)
        client.decide(card, true)
        runCurrent()
        client.refresh()
        runCurrent()
        assertEquals(listOf(obj("""{"approval_id":"a","call_id":"c","request_id":"req","expected_version":2,"proposal_hash":"hash","approved":false}""")), remote.posts)
        remote.reply = { if (it == "/runs/r/activity") obj(waiting.replace("batch", "desktop").replace("sequence\":4", "sequence\":5")) else null }
        client.refresh()
        runCurrent()
        assertNull(client.states.value.page!!.approval)
        client.decide(card, true)
        assertEquals(1, remote.posts.size)
    }

    @Test fun invalidCursorRebasesAndStaleObserverCannotOverwriteReconnectedState() = runTest {
        remote.active(accepted)
        var seq = 4
        remote.reply = { when (it) {
            "/runs/r/activity" -> obj(waiting.replace("sequence\":4", "sequence\":$seq"))
            "/runs/r/events" -> if (remote.cursors.size == 1) { seq = 2; throw ResponseError(422, "invalid_cursor") } else null
            else -> null
        } }
        val client = client()
        advanceTimeBy(1100)
        runCurrent()
        assertEquals(listOf("e4-c1", "e2-c1"), remote.cursors)
        val old = remote.stream!!
        client.pause()
        client.resume()
        runCurrent()
        old(obj(waiting).snapshot().copy(terminal = true))
        runCurrent()
        assertEquals(2L, client.states.value.snapshot!!.event)
        assertFalse(client.states.value.snapshot!!.terminal)
    }

    @Test fun pagesAreMergedByIdAndExecutionNavigationNeverSelectsLatestImplicitly() = runTest {
        remote.reply = { when (it) {
            "/tasks/x/jobs?limit=20" -> obj("""{"items":[{"id":"a"},{"id":"b"}],"next_before_id":"b"}""")
            "/tasks/x/jobs?limit=20&before_id=b" -> obj("""{"items":[{"id":"b"},{"id":"c"}]}""")
            "/jobs/c/executions?limit=20" -> obj("""{"job":{"id":"c"},"items":[]}""")
            "/jobs/b/executions?limit=20" -> obj("""{"job":{"id":"b"},"items":[{"id":"e2"}],"next_before_id":"e2"}""")
            "/jobs/b/executions?limit=20&before_id=e2" -> obj("""{"job":{"id":"b"},"items":[{"id":"e1"}]}""")
            "/executions/e1" -> obj("""{"id":"e1","state":"queued"}""")
            else -> null
        } }
        val jobs = remote.listPage(Route(Screen.JOBS, "x", 2))
        assertEquals(listOf("a", "b", "c"), jobs.items.map { it.required("id") })
        assertFalse(jobs.more)
        assertTrue(remote.listPage(Route(Screen.JOB, "c")).items.isEmpty())
        assertEquals(2, remote.listPage(Route(Screen.JOB, "b", 2)).items.size)
        assertFalse(remote.requests.any { it.startsWith("/executions/") })
        assertEquals("queued", remote.detail("executions", "e1").required("state"))
    }

    @Test fun confirmedMessageNeverFallsBackToNotSentOnLaterMissingReceipt() = runTest {
        val client = client()
        remote.reply = { if (it == "/messages") obj(accepted) else null }
        client.edit(Draft("已接收"))
        client.send()
        runCurrent()
        assertEquals(PendingState.MISSING, client.states.value.check)
        assertFalse(client.states.value.canRetry)
        client.pause()
        val restored = client()
        assertEquals(Origin("e", "t", "r"), restored.states.value.local!!.pending!!.accepted)
        assertEquals(PendingState.MISSING, restored.states.value.check)
        restored.send(retry = true)
        runCurrent()
        assertEquals(1, remote.posts.size)
    }

    @Test fun terminalAcrossEpisodesKeepsOnlyIdsAndFindsExactOlderTurnAfterRestart() = runTest {
        store.data = bound.copy(pending = Pending(Draft("已结束的旧输入")))
        remote.state = obj(remote.state).apply { add("current_episode", obj("""{"id":"new"}""")) }.toString()
        remote.reply = { path -> when {
            path.startsWith("/receipts/") -> obj(terminal)
            path == "/episodes/new/turns?limit=20" -> obj("""{"items":[{"id":"new-turn"}]}""")
            path == "/episodes/e/turns?limit=50" -> obj("""{"items":[{"id":"another"}],"next_cursor":7}""")
            path == "/episodes/e/turns?limit=50&before_seq=7" -> obj("""{"items":[{"id":"t","episode_id":"e","run_id":"r","user_text":"当时原文"}]}""")
            else -> null
        } }
        val client = client()
        assertEquals(Origin("e", "t", "r"), store.data!!.lastResult)
        assertNull(store.data!!.pending)
        assertFalse(json.toJson(store.data).contains("已结束的旧输入"))
        client.pause()
        val restored = client()
        restored.open(Screen.ORIGINAL, "t")
        runCurrent()
        assertEquals("当时原文", restored.states.value.page!!.detail!!.required("user_text"))
        assertFalse(json.toJson(store.data).contains("当时原文"))
        remote.reply = { if (it.startsWith("/episodes/e/")) throw ResponseError(403, "forbidden") else null }
        restored.refresh()
        runCurrent()
        assertNull(restored.states.value.page!!.detail)
        assertNotNull(restored.states.value.page!!.error)
    }

    @Test fun unlockedRotationRevalidatesBeforeRedisplayingAndIgnoresUncooperativeOldResponse() = runTest {
        var old = true
        remote.reply = { path ->
            if (path == "/notifications/1") {
                if (old) withContext(NonCancellable) {
                    delay(2000)
                    obj("""{"id":1,"kind":"reminder","body":"旋转前"}""")
                } else obj("""{"id":1,"kind":"reminder","body":"旋转后"}""")
            } else null
        }
        val client = client()
        client.edit(Draft("旋转时的内容"))
        client.open(Screen.NOTICE, "1")
        runCurrent()
        client.pause()
        old = false
        unlocked = false
        client.resume()
        runCurrent()
        assertFalse(client.states.value.foreground)
        assertNull(client.states.value.page)
        unlocked = true
        client.resume()
        runCurrent()
        assertEquals("旋转后", client.states.value.page!!.detail!!.required("body"))
        advanceTimeBy(2500)
        runCurrent()
        assertEquals("旋转后", client.states.value.page!!.detail!!.required("body"))
        assertEquals("旋转时的内容", store.data!!.draft.content)
        assertTrue(remote.posts.isEmpty())
    }

    @Test fun stale401CannotEraseAReplacementBinding() = runTest {
        val client = client()
        remote.reply = { path ->
            if (path == "/notifications/1") withContext(NonCancellable) {
                delay(500)
                throw ResponseError(401, "device_revoked")
            }
            null
        }
        client.open(Screen.NOTICE, "1")
        runCurrent()
        client.forget()
        runCurrent()
        remote.reply = { path -> if (path == "/pair" || path == "/pair/status")
            obj("""{"host_id":"host","device_id":"second","status":"pending","code":"003702"}""") else null }
        client.pair(Invitation(testHost, "temp", Instant.now().plusSeconds(60)))
        runCurrent()
        advanceTimeBy(600)
        runCurrent()
        assertEquals("second", store.data!!.deviceId)
        assertEquals("003702", client.states.value.code)
        assertNotEquals(bound.credential, store.data!!.credential)
    }

    @Test fun networkChangeCancelsPostAndRecoversByReadOnlyQuery() = runTest {
        val client = client()
        remote.reply = { path -> when {
            path == "/messages" -> awaitCancellation()
            path.startsWith("/receipts/") -> obj(terminal)
            else -> null
        } }
        client.edit(Draft("切网前"))
        client.send()
        runCurrent()
        assertTrue(client.states.value.writing)
        val key = store.data!!.pending!!.key
        remote.requests.clear()
        client.networkChanged()
        assertFalse(client.states.value.online)
        assertNull(client.states.value.page)
        runCurrent()
        assertEquals(listOf("/state", "/receipts/$key"), remote.requests.take(2))
        assertEquals(1, remote.posts.size)
        assertNull(store.data!!.pending)
    }

    @Test fun connectionDropDoesNotRevokeDeviceAndWrongIdentityStopsAutomaticRetries() = runTest {
        val client = client()
        remote.reply = { throw SSLProtocolException("连接中断") }
        client.refresh()
        runCurrent()
        assertEquals("主机不可达", client.states.value.connection)
        assertNotNull(store.data)
        remote.reply = { null }
        client.networkChanged()
        runCurrent()
        assertTrue(client.states.value.online)
        remote.reply = { throw SSLPeerUnverifiedException("证书不匹配") }
        client.refresh()
        runCurrent()
        assertFalse(client.states.value.online)
        remote.requests.clear()
        advanceTimeBy(20000)
        runCurrent()
        assertTrue(remote.requests.isEmpty())
        assertNotNull(store.data)
    }

    @Test fun failedExecutionProjectionCannotExposePreviousDataOrMarkHostOffline() = runTest {
        val client = client()
        remote.reply = { if (it == "/executions/x") obj("""{"id":"x","title":"以前可见"}""") else null }
        client.open(Screen.EXECUTION, "x")
        runCurrent()
        remote.reply = { if (it == "/executions/x") throw ResponseError(503, "inconsistent_execution") else null }
        client.refresh()
        runCurrent()
        assertTrue(client.states.value.online)
        assertNull(client.states.value.page!!.detail)
        assertTrue(client.states.value.page!!.error!!.contains("执行资料异常"))
    }

    @Test fun substitutedOrUnknownBatchCommandsAndOldCardsCannotBeApproved() = runTest {
        assertThrows(ProtocolError::class.java) { obj(approval.replace("change_status", "other")).approval("r") }
        assertThrows(ProtocolError::class.java) { obj(approval.replace("task_id\":\"a", "task_id\":\"x")).approval("r") }
        remote.active(accepted)
        val client = client()
        client.open(Screen.APPROVAL, "r")
        runCurrent()
        val first = client.states.value.page!!.approval!!
        remote.reply = { if (it == "/runs/r/approval") obj(approval.replace("hash\":\"hash", "hash\":\"new")) else null }
        remote.stream!!(obj(waiting).snapshot().copy(control = 2))
        runCurrent()
        client.decide(first, true)
        runCurrent()
        assertTrue(remote.posts.isEmpty())
    }

    @Test fun correctedReportRepliesToOriginalNumberAndLosesReferenceOnRevocation() = runTest {
        remote.reply = { when (it) {
            "/notifications/7" -> obj("""{"id":7,"kind":"followup","title":"当时","body":"原文"}""")
            "/reports/7" -> obj("""{"can_reply":true,"superseded_by_id":8,"current":{"relation_kind":"correction","summary":"更新"}}""")
            else -> null
        } }
        val client = client()
        client.open(Screen.NOTICE, "7")
        runCurrent()
        assertEquals("8", client.states.value.page!!.report!!.required("superseded_by_id"))
        client.reference(Reference("notification", "7"))
        runCurrent()
        val draft = client.states.value.local!!.draft.copy(content = "当时为什么这样说？")
        client.edit(draft)
        assertEquals(7L, Pending(draft).payload().number("reply_to_notification_id"))
        remote.reply = { if (it == "/reports/7") throw ResponseError(403, "forbidden") else null }
        client.refresh()
        runCurrent()
        assertNull(store.data!!.draft.reference)
        assertTrue(store.data!!.draft.needsSelection)
        assertFalse(client.states.value.canSend)
        assertTrue(remote.posts.isEmpty())
    }

    @Test fun historyUsesBothCursorTypesAndRetainsFirstOccurrenceOfEachTurn() = runTest {
        remote.reply = { when (it) {
            "/episodes?limit=20" -> obj("""{"items":[{"id":"e2"}],"next_cursor":"e2"}""")
            "/episodes?limit=20&before=e2" -> obj("""{"items":[{"id":"e1"}]}""")
            "/episodes/e2/turns?limit=20" -> obj("""{"items":[{"id":"b","outcome":"completed"},{"id":"c"}],"next_cursor":2}""")
            "/episodes/e2/turns?limit=20&before_seq=2" -> obj("""{"items":[{"id":"a"},{"id":"b","outcome":null}]}""")
            else -> null
        } }
        val episodes = remote.listPage(Route(Screen.HISTORY, pages = 2))
        assertEquals(listOf("e2", "e1"), episodes.items.map { it.required("id") })
        val turns = remote.listPage(Route(Screen.EPISODE, "e2", 2))
        assertEquals(listOf("c", "b", "a"), turns.items.map { it.required("id") })
        assertEquals("completed", turns.items[1].text("outcome"))
        assertTrue(remote.posts.isEmpty())
    }

    @Test fun hiddenOrUpdatedNoticeOnOlderPageIsRevalidatedWithoutAnotherRead() = runTest {
        var changed = false
        remote.reply = { when (it) {
            "/notifications?limit=20" -> obj("""{"items":[{"id":10}],"next_before_id":10,"unread_count":2}""")
            "/notifications?limit=20&before_id=10" -> if (changed)
                obj("""{"items":[{"id":9,"revision":"updated"}]}""") else
                obj("""{"items":[{"id":9,"revision":"old"},{"id":8}]}""")
            else -> null
        } }
        val client = client()
        client.tab(Screen.FEED)
        runCurrent()
        client.more()
        runCurrent()
        assertEquals(3, client.states.value.page!!.items.size)
        changed = true
        advanceTimeBy(16000)
        runCurrent()
        val feed = client.states.value.page!!.items
        assertEquals(2, feed.size)
        assertEquals("updated", feed.last().text("revision"))
        assertTrue(remote.posts.isEmpty())
    }

    @Test fun summaryMembershipDoesNotBecomeAReplyOrSelectASameTitleTask() = runTest {
        remote.reply = { path -> when (path) {
            "/notifications/11" -> obj("""{"id":11,"kind":"recovery_summary","task_ids":["a","b"]}""")
            "/tasks/a" -> obj("""{"id":"a","title":"同名","status":"completed"}""")
            "/tasks/b" -> obj("""{"id":"b","title":"同名","status":"pending"}""")
            else -> null
        } }
        val client = client()
        client.open(Screen.NOTICE, "11")
        runCurrent()
        assertEquals(listOf("a", "b"), client.states.value.page!!.items.map { it.required("id") })
        client.reference(Reference("notification", "11"))
        assertNull(client.states.value.local!!.draft.reference)
        client.open(Screen.TASK, "b")
        runCurrent()
        assertEquals("pending", client.states.value.page!!.detail!!.text("status"))
        assertTrue(remote.posts.isEmpty())
    }

    @Test fun mismatchedIdentityStopsBeforeBusinessReadsAndNeverSends() = runTest {
        store.data = bound.copy(draft = Draft("不应发出"))
        remote.state = obj(remote.state).apply { addProperty("device_id", "wrong") }.toString()
        val client = client()
        assertFalse(client.states.value.online)
        client.send()
        advanceTimeBy(20000)
        runCurrent()
        assertEquals(listOf("/state"), remote.requests)
        assertEquals("不应发出", store.data!!.draft.content)
        assertTrue(remote.posts.isEmpty())
    }

    @Test fun cancellationNeverRacesCommittingOrTreatsAcceptedAsCancelled() = runTest {
        remote.active(accepted)
        var committing = true
        remote.reply = { when (it) {
            "/runs/r/activity" -> obj(waiting).apply { addProperty("committing", committing) }
            "/runs/r/cancel" -> obj("{}")
            else -> null
        } }
        val client = client()
        client.cancel("r")
        runCurrent()
        assertTrue(remote.posts.isEmpty())
        committing = false
        client.refresh()
        runCurrent()
        client.cancel("r")
        runCurrent()
        assertEquals(1, remote.posts.size)
        assertTrue(client.states.value.notice!!.contains("已请求停止"))
        assertFalse(client.states.value.snapshot!!.terminal)
    }
}
