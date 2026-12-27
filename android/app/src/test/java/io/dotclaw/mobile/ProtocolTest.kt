package io.dotclaw.mobile

import com.google.gson.JsonObject
import okio.Buffer
import org.junit.Assert.*
import org.junit.Test
import java.io.EOFException
import java.security.GeneralSecurityException
import java.time.Instant
import javax.crypto.KeyGenerator

internal fun obj(value: String): JsonObject = json.fromJson(value, JsonObject::class.java)
internal val testHost = Host("host", "https://127.0.0.1:4848", "a".repeat(64))

class ProtocolTest {
    private val now = Instant.parse("2026-01-01T00:00:00Z")

    @Test fun businessReceiptsDistinguishPreviewsNoChangeDenialAndAppliedChanges() {
        assertEquals("需要处理", label("needs_attention"))
        assertEquals("未更改", label("unchanged"))
        assertEquals("失败", label("failed"))
        assertEquals("已完成", label("succeeded"))
    }

    private fun qr(url: String) = """{
        "api_version":1,"host_id":"host","url":"$url","spki_sha256":"${"a".repeat(64)}",
        "invite":"${"X".repeat(43)}","expires_at":"2026-01-01T08:05:00+08:00"
    }"""

    @Test fun invitationRejectsUntrustedDestinationsExpiryAndChangedPin() {
        listOf("10.0.2.2", "192.168.0.1", "172.16.0.1", "172.31.255.1", "127.0.0.1").forEach {
            assertEquals("https://$it:443", parseInvitation(qr("https://$it:443"), now).host.url)
        }
        listOf("http://10.0.0.2:80", "https://host:42", "https://192.168.1.3:0", "https://10.0.1.2:443/",
            "https://127.1:443", "https://172.32.0.1:443", "https://10.0.0.3:443@1.2.3.4:443",
            "https://127.0.0.1:443?next=1", "https://192.168.256.2:443", "https://010.0.0.1:443",
            "https://0.0.0.0:443", "https://8.8.8.8:443", "https://10.0.0.1:65536").forEach {
            assertThrows(ProtocolError::class.java) { parseInvitation(qr(it), now) }
        }
        val code = qr(testHost.url)
        assertThrows(ProtocolError::class.java) { parseInvitation(code, now.plusSeconds(300)) }
        assertThrows(ProtocolError::class.java) { parseInvitation(code.replace("a".repeat(64), "A".repeat(64)), now) }
        assertThrows(ProtocolError::class.java) { parseInvitation(code.replace("version\":1", "version\":2"), now) }
    }

    @Test fun bindingChecksBothIdsAndNeverDowngrades() {
        val local = LocalData(testHost)
        assertTrue(local.credential.matches(Regex("[0-9a-f]{64}")))
        assertNotEquals(local.credential, LocalData(testHost).credential)
        val pair = obj("""{"host_id":"host","device_id":"one","status":"active"}""")
        val bound = local.bind(pair)
        val changed = pair.deepCopy().apply { addProperty("device_id", "two") }
        assertThrows(ProtocolError::class.java) { bound.bind(changed) }
        assertThrows(ProtocolError::class.java) { bound.bind(pair.deepCopy().apply { addProperty("status", "pending") }) }
        assertThrows(ProtocolError::class.java) { bound.verify(pair.deepCopy().apply { addProperty("host_id", "other") }) }
    }

    @Test fun sealedRecordSurvivesRestartAndRejectsTamperingOrNewKey() {
        val keys = KeyGenerator.getInstance("AES").apply { init(256) }
        val key = keys.generateKey()
        val device = LocalData(testHost, draft = Draft("次条草稿"), pending = Pending(Draft("未决内容", Reference("notification", "23"))))
        val bytes = seal(device, key)
        assertFalse(bytes.toString(Charsets.UTF_8).contains(device.credential))
        assertFalse(bytes.toString(Charsets.UTF_8).contains("未决内容"))
        assertFalse(bytes.contentEquals(seal(device, key)))
        assertEquals(device, unseal(bytes, key))
        assertThrows(GeneralSecurityException::class.java) { unseal(bytes, keys.generateKey()) }
        bytes[bytes.lastIndex] = (bytes.last().toInt() xor 1).toByte()
        assertThrows(GeneralSecurityException::class.java) { unseal(bytes, key) }
    }

    @Test fun messageKeepsWhitespaceAndOnlyTheChosenReference() {
        val plain = Pending(Draft("  好的\n"))
        assertEquals(setOf("content", "client_request_id"), plain.payload().keySet())
        assertEquals("  好的\n", plain.payload().get("content").asString)
        val reply = Pending(Draft("追问", Reference("notification", "17"))).payload()
        assertTrue(reply.get("reply_to_notification_id").asJsonPrimitive.isNumber)
        assertFalse(reply.has("continue_ref"))
        val history = Pending(Draft("继续", Reference("turn", "7"))).payload()
        assertEquals("7", history.child("continue_ref")!!.required("id"))
        assertFalse(history.has("reply_to_notification_id"))
        assertThrows(IllegalArgumentException::class.java) { Pending(Draft("草稿", needsSelection = true)).payload() }
    }

    @Test fun eventParsingSupportsCrlfCommentsMultilineAndIncompleteReceipt() {
        val source = Buffer().writeUtf8(":ping\r\n\r\nevent: run.accepted\r\ndata: {\"run_id\":\"r\",\r\ndata: \"phase\":\"active\"}\r\n\r\n")
        assertEquals("r", readEvents(source, null).required("run_id"))
        assertThrows(EOFException::class.java) { readEvents(Buffer().writeUtf8("event: run.accepted\ndata: {}"), null) }
        val snapshots = mutableListOf<Snapshot>()
        val sample = Snapshot("r", "completed", 5, 8, committing = false, terminal = true, approvalKind = null)
        val stream = Buffer().writeUtf8("id: e5-c8\nevent: run.snapshot\ndata: " +
            """{"run_id":"r","status":"completed","event_sequence":5,"control_revision":8,"terminal":true,"committing":false}""" + "\n\n")
        readEvents(stream) { snapshots.add(it) }
        assertEquals(listOf(sample), snapshots)
    }

    @Test fun streamDoesNotRegressEitherCursorTerminalOrRun() {
        val base = Snapshot("r", "running", 9, 4, false, false, null)
        assertEquals("e9-c4", base.cursor)
        listOf(base.copy(event = 8, control = 6), base.copy(event = 10, control = 3), base.copy(run = "other")).forEach {
            assertEquals(base, base.merge(it))
        }
        val ended = base.copy(event = 10, terminal = true, status = "completed")
        assertEquals(ended, base.merge(ended).merge(base.copy(event = 12)))
        val batch = base.copy(status = "waiting_approval", approvalKind = "batch")
        assertTrue(batch.canReview)
        assertFalse(batch.copy(committing = true).canReview)
        assertFalse(batch.copy(approvalKind = "desktop").canReview)
    }

    @Test fun taskCacheIsLimitedAndNeverCopiesDetailsOrIds() {
        val task = """{"id":"private-id","title":"标题","status":"pending","description":"secret","deadline":{"kind":"date","value":"2026-02-22"}}"""
        val page = obj("""{"items":[${List(55) { task }.joinToString()}],"as_of":"2026-01-01T00:00:00Z","timezone":"Asia/Shanghai"}""")
        val cached = LocalData(testHost).cache(page, "now")
        assertEquals(50, cached.tasks.size)
        assertFalse(json.toJson(cached).contains("private-id"))
        assertFalse(json.toJson(cached).contains("secret"))
        assertEquals("2026-02-22", stamp(cached.tasks.first().deadline, "America/New_York"))
        assertEquals("2026-01-01 08:00", stamp(cached.cacheAt, cached.cacheZone))
    }

    @Test fun workNavigationUsesOnlyTypedLinksAndExactIds() {
        assertEquals(Route(Screen.TASK, "task-1"), workRoute("personal_task", "task-1", null))
        assertEquals(Route(Screen.TASK, "task-2"), workRoute("task", "task-2", null))
        assertEquals(Route(Screen.TASK, "task-3"), workRoute("reminder", "reminder-1", "task-3"))
        assertNull(workRoute("reminder", "not-a-task", null))
        assertEquals(Route(Screen.JOB, "job"), workRoute("background_job", "job", null))
        assertEquals(Route(Screen.EXECUTION, "execution"), workRoute("background_execution", "execution", null))
        assertNull(workRoute("artifact", "private", null))
        assertNull(workRoute("background_control", "execution", null))
        assertThrows(ProtocolError::class.java) { segment("..") }
        assertEquals("x%2Fy%3Fz%3D1", segment("x/y?z=1"))
    }
}
