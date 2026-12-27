package io.dotclaw.mobile

import com.google.gson.GsonBuilder
import com.google.gson.JsonObject
import com.google.gson.Strictness
import java.io.IOException
import java.security.SecureRandom
import java.time.Instant
import java.time.OffsetDateTime
import java.time.format.DateTimeParseException
import java.util.UUID

internal val json = GsonBuilder().setStrictness(Strictness.STRICT).create()

internal class ProtocolError(val hint: String = "主机返回的资料格式不匹配，请检查版本") : IOException()
internal class ResponseError(val status: Int, val code: String?) : IOException()

internal fun JsonObject.text(key: String): String? =
    get(key)?.takeUnless { it.isJsonNull }?.let {
        if (!it.isJsonPrimitive) throw ProtocolError()
        it.asString
    }

internal fun JsonObject.required(key: String) = text(key) ?: throw ProtocolError()
internal fun JsonObject.number(key: String) = required(key).toLongOrNull() ?: throw ProtocolError()
internal fun JsonObject.flag(key: String) = required(key).toBooleanStrictOrNull() ?: throw ProtocolError()
internal fun JsonObject.child(key: String): JsonObject? =
    get(key)?.takeUnless { it.isJsonNull }?.let {
        if (!it.isJsonObject) throw ProtocolError()
        it.asJsonObject
    }

internal fun JsonObject.rows(key: String = "items"): List<JsonObject> {
    val list = get(key)?.takeIf { it.isJsonArray } ?: throw ProtocolError()
    return list.asJsonArray.map { if (it.isJsonObject) it.asJsonObject else throw ProtocolError() }
}

internal fun ByteArray.hex() = joinToString("") { "%02x".format(it) }

internal data class Host(val id: String, val url: String, val pin: String)
internal data class Invitation(val host: Host, val invite: String, val expires: Instant)

internal fun parseInvitation(raw: String, now: Instant = Instant.now()): Invitation {
    val bad = ProtocolError("配对码格式不正确，请扫描电脑设置页上的二维码")
    if (raw.length > 8192) throw bad
    val obj = json.fromJson(raw, JsonObject::class.java) ?: throw bad
    if (obj.number("api_version") != 1L) throw ProtocolError("配对码版本不兼容，请更新应用")
    val url = obj.required("url")
    val match = Regex("""https://([0-9.]+):([1-9][0-9]{0,4})""").matchEntire(url)
        ?: throw ProtocolError("仅支持局域网 HTTPS 地址")
    val ip = match.groupValues[1].split('.').map {
        val part = it.toIntOrNull() ?: throw bad
        if (part !in 0..255 || it != part.toString()) throw bad
        part
    }
    if (ip.size != 4 || match.groupValues[2].toInt() > 65535) throw bad
    if (!(ip[0] == 10 || ip[0] == 127 || ip[0] == 172 && ip[1] in 16..31 ||
            ip[0] == 192 && ip[1] == 168)) throw ProtocolError("仅支持局域网主机")
    val host = Host(obj.required("host_id"), url, obj.required("spki_sha256"))
    val invite = obj.required("invite")
    if (host.id.isBlank() || invite.isBlank() || !host.pin.matches(Regex("[0-9a-f]{64}"))) throw bad
    val expiry = try {
        OffsetDateTime.parse(obj.required("expires_at")).toInstant()
    } catch (_: DateTimeParseException) {
        throw bad
    }
    if (expiry <= now) throw ProtocolError("配对码已过期，请在电脑上重新生成")
    return Invitation(host, invite, expiry)
}

internal data class Reference(val kind: String, val id: String)
internal data class Origin(val episode: String, val turn: String, val run: String)
internal data class Draft(val content: String = "", val reference: Reference? = null, val needsSelection: Boolean = false)
internal data class Pending(
    val input: Draft,
    val key: String = UUID.randomUUID().toString(),
    val conflict: Boolean = false,
    val accepted: Origin? = null,
    val rejected: Boolean = false,
) {
    fun payload() = JsonObject().apply {
        require(input.content.isNotBlank() && !input.needsSelection)
        addProperty("client_request_id", key)
        addProperty("content", input.content)
        input.reference?.let { ref ->
            when (ref.kind) {
                "notification" -> addProperty("reply_to_notification_id", ref.id.toLong())
                "episode", "turn", "topic" -> add("continue_ref", json.toJsonTree(ref))
                else -> error("未知引用类型")
            }
        }
    }
}

internal data class CachedTask(val title: String, val status: String, val deadline: String?)

// 唯一落盘的数据结构。页面模型、通知原文、审批内容和二维码均不进入这里。
internal data class LocalData(
    val host: Host,
    val credential: String = ByteArray(32).also { SecureRandom().nextBytes(it) }.hex(),
    val deviceId: String? = null,
    val active: Boolean = false,
    val draft: Draft = Draft(),
    val pending: Pending? = null,
    val lastResult: Origin? = null,
    val syncedAt: String? = null,
    val cacheAt: String? = null,
    val cacheZone: String? = null,
    val tasks: List<CachedTask> = emptyList(),
) {
    fun verify(obj: JsonObject) {
        if (obj.required("host_id") != host.id ||
            deviceId != null && obj.required("device_id") != deviceId
        ) throw ProtocolError("电脑或设备身份已变化，已停止连接，请在电脑上核对")
    }

    fun bind(obj: JsonObject): LocalData {
        verify(obj)
        val status = obj.required("status")
        if (status !in setOf("active", "pending") || active && status != "active") throw ProtocolError()
        return copy(deviceId = obj.required("device_id"), active = status == "active")
    }
}

internal data class Receipt(
    val episode: String, val turn: String, val run: String, val phase: String,
    val error: String?, val outcome: String?,
) {
    val prepareFailed get() = phase == "preparing" && error == "prepare_failed"
    val ended get() = phase == "ended" && outcome != null
    val origin get() = Origin(episode, turn, run)
}

internal fun JsonObject.receipt(active: Boolean = false) = Receipt(
    required("episode_id"), required(if (active) "id" else "turn_id"), required("run_id"),
    required("phase"), text("error_code"), text("outcome"),
)

internal data class Snapshot(
    val run: String, val status: String, val event: Long, val control: Long,
    val committing: Boolean, val terminal: Boolean, val approvalKind: String?,
) {
    val cursor get() = "e$event-c$control"
    val canReview get() = status == "waiting_approval" && approvalKind == "batch" && !terminal && !committing

    fun merge(newer: Snapshot): Snapshot {
        if (newer.run != run || terminal || newer.event < event || newer.control < control) return this
        return newer
    }
}

internal fun JsonObject.snapshot() = Snapshot(
    required("run_id"), required("status"), number("event_sequence"), number("control_revision"),
    flag("committing"), flag("terminal"), text("approval_kind"),
)

internal data class ProposalItem(
    val target: JsonObject, val before: JsonObject, val after: JsonObject, val command: JsonObject,
)
internal data class Approval(
    val run: String, val approvalId: String, val callId: String, val requestId: String,
    val version: Long, val hash: String, val items: List<ProposalItem>,
) {
    fun decision(approved: Boolean) = JsonObject().apply {
        addProperty("approval_id", approvalId)
        addProperty("call_id", callId)
        addProperty("request_id", requestId)
        addProperty("expected_version", version)
        addProperty("proposal_hash", hash)
        addProperty("approved", approved)
    }
}

internal fun JsonObject.approval(run: String): Approval {
    val items = rows().map {
        val target = it.child("target") ?: throw ProtocolError()
        val command = it.child("command") ?: throw ProtocolError()
        val matched = when (command.required("action")) {
            "update_task", "change_status" -> command.required("task_id") == target.required("id")
            "update_reminder", "change_reminder_status" ->
                command.required("reminder_id") == target.required("id") && command.required("task_id") == target.required("task_id")
            else -> false
        }
        if (!matched) throw ProtocolError("批量操作与预览目标不符，请在电脑上核对")
        ProposalItem(target, it.child("before") ?: throw ProtocolError(), it.child("after") ?: throw ProtocolError(), command)
    }
    if (items.size !in 2..20) throw ProtocolError("批量提案不完整，请回电脑核对")
    return Approval(run, required("approval_id"), required("call_id"), required("request_id"),
        number("expected_version"), required("proposal_hash"), items)
}

internal fun markRead(revision: String) = JsonObject().apply { addProperty("expected_revision", revision) }
internal fun completeTask(version: Long) = JsonObject().apply {
    addProperty("status", "completed")
    addProperty("expected_version", version)
}
