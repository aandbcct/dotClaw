package io.dotclaw.mobile

import com.google.gson.JsonObject
import com.google.gson.JsonParseException
import kotlinx.coroutines.suspendCancellableCoroutine
import okhttp3.Call
import okhttp3.Callback
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.Response
import okio.BufferedSink
import okio.BufferedSource
import java.io.EOFException
import java.io.IOException
import java.net.Proxy
import java.net.URLEncoder
import java.security.MessageDigest
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLContext
import javax.net.ssl.X509TrustManager
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

internal fun segment(value: String): String {
    if (value.isBlank() || value == "." || value == "..") throw ProtocolError()
    return URLEncoder.encode(value, "UTF-8").replace("+", "%20")
}

// 仅信任扫码指定的叶证书公钥，主机名仍由 OkHttp 按 IP SAN 校验。
private class PinnedTrust(private val host: Host) : X509TrustManager {
    override fun getAcceptedIssuers() = emptyArray<X509Certificate>()

    override fun checkClientTrusted(chain: Array<out X509Certificate>, authType: String) {
        throw CertificateException()
    }

    override fun checkServerTrusted(chain: Array<out X509Certificate>, authType: String) {
        val leaf = chain.firstOrNull() ?: throw CertificateException()
        leaf.checkValidity()
        val actual = MessageDigest.getInstance("SHA-256").digest(leaf.publicKey.encoded).hex()
        if (actual != host.pin) throw CertificateException()
    }
}

private class SinglePost(private val bytes: ByteArray) : RequestBody() {
    override fun contentType() = "application/json; charset=utf-8".toMediaType()
    override fun contentLength() = bytes.size.toLong()
    override fun isOneShot() = true
    override fun writeTo(sink: BufferedSink) { sink.write(bytes) }
}

internal interface Transport {
    suspend fun call(
        path: String, body: JsonObject? = null, cursor: String? = null,
        onSnapshot: ((Snapshot) -> Unit)? = null,
    ): JsonObject
}

internal class MobileApi(private val host: Host, private val credential: String) : Transport {
    private val client: OkHttpClient

    init {
        val trust = PinnedTrust(host)
        val context = SSLContext.getInstance("TLS").apply { init(null, arrayOf(trust), null) }
        client = OkHttpClient.Builder()
            .sslSocketFactory(context.socketFactory, trust)
            .protocols(listOf(Protocol.HTTP_1_1))
            .proxy(Proxy.NO_PROXY)
            .followRedirects(false)
            .followSslRedirects(false)
            .retryOnConnectionFailure(false)
            .connectTimeout(5, TimeUnit.SECONDS)
            .readTimeout(35, TimeUnit.SECONDS)
            .build()
    }

    override suspend fun call(
        path: String, body: JsonObject?, cursor: String?, onSnapshot: ((Snapshot) -> Unit)?,
    ): JsonObject = suspendCancellableCoroutine { cont ->
        val streaming = onSnapshot != null || path == "/messages"
        val request = Request.Builder().url("${host.url}/mobile/v1$path")
            .header("Accept", if (streaming) "text/event-stream" else "application/json")
            .apply {
                if (path != "/pair") header("Authorization", "Bearer $credential")
                if (cursor != null) header("Last-Event-ID", cursor)
                if (body != null) post(SinglePost(body.toString().toByteArray()))
            }.build()
        val call = client.newCall(request)
        if (onSnapshot == null) call.timeout().timeout(20, TimeUnit.SECONDS)
        cont.invokeOnCancellation { call.cancel() }
        call.enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) { cont.resumeWithException(e) }

            override fun onResponse(call: Call, response: Response) {
                try {
                    val result = response.use {
                        if (it.isRedirect) throw ProtocolError("主机要求跳转，已停止连接")
                        val source = it.body?.source() ?: throw ProtocolError()
                        if (!it.isSuccessful) {
                            val error = try {
                                json.fromJson(source.readUtf8(), JsonObject::class.java)?.child("error")?.text("code")
                            } catch (_: JsonParseException) {
                                throw ResponseError(it.code, null)
                            }
                            throw ResponseError(it.code, error)
                        }
                        when {
                            streaming -> readEvents(source, onSnapshot)
                            it.code == 202 || it.code == 204 -> JsonObject()
                            else -> json.fromJson(source.readUtf8(), JsonObject::class.java) ?: throw ProtocolError()
                        }
                    }
                    cont.resume(result)
                } catch (e: IOException) {
                    cont.resumeWithException(e)
                } catch (_: JsonParseException) {
                    cont.resumeWithException(ProtocolError())
                }
            }
        })
    }
}

internal fun readEvents(source: BufferedSource, onSnapshot: ((Snapshot) -> Unit)?): JsonObject {
    var event = ""
    val lines = mutableListOf<String>()
    while (true) {
        val line = source.readUtf8Line() ?: throw EOFException()
        when {
            line.startsWith("event:") -> event = line.substringAfter(':').trim()
            line.startsWith("data:") -> lines.add(line.substringAfter(':').removePrefix(" "))
            line.isEmpty() -> {
                if (lines.isNotEmpty()) {
                    if (event == "stream.error") throw IOException()
                    val data = json.fromJson(lines.joinToString("\n"), JsonObject::class.java) ?: throw ProtocolError()
                    if (onSnapshot == null && event == "run.accepted") return data
                    if (onSnapshot != null && event == "run.snapshot") {
                        val snap = data.snapshot()
                        onSnapshot(snap)
                        if (snap.terminal) return data
                    }
                }
                event = ""
                lines.clear()
            }
        }
    }
}
