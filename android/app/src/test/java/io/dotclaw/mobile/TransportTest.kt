package io.dotclaw.mobile

import kotlinx.coroutines.runBlocking
import okhttp3.Protocol
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.tls.HandshakeCertificates
import okhttp3.tls.HeldCertificate
import org.junit.Assert.*
import org.junit.Test
import java.net.InetAddress
import java.security.MessageDigest
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLException

// 仅监听本机随机端口，用本次测试生成的短期证书检测真实握手和 HTTP 行为。
class TransportTest {
    private fun withEndpoint(san: String = "127.0.0.1", block: (Host, MockWebServer) -> Unit) {
        val leaf = HeldCertificate.Builder().addSubjectAlternativeName(san).build()
        val certificates = HandshakeCertificates.Builder().heldCertificate(leaf).build()
        MockWebServer().use { server ->
            server.protocols = listOf(Protocol.HTTP_1_1)
            server.useHttps(certificates.sslSocketFactory(), false)
            server.start(InetAddress.getByName("127.0.0.1"), 0)
            val pin = MessageDigest.getInstance("SHA-256").digest(leaf.certificate.publicKey.encoded).hex()
            block(Host("local", "https://127.0.0.1:${server.port}", pin), server)
        }
    }

    @Test fun wrongPinAndWrongIpCannotReceiveHttpCredentials() {
        for (san in listOf("127.0.0.1", "10.0.0.3")) {
            withEndpoint(san) { host, server ->
                server.enqueue(MockResponse().setBody("{}"))
                val target = if (san == "127.0.0.1") host.copy(pin = "0".repeat(64)) else host
                assertThrows(SSLException::class.java) {
                    runBlocking { MobileApi(target, "unused").call("/state") }
                }
                val handshake = server.takeRequest(150, TimeUnit.MILLISECONDS)
                assertTrue(handshake?.requestLine.isNullOrEmpty())
                assertNull(handshake?.getHeader("Authorization"))
            }
        }
    }

    @Test fun pinnedEndpointReceivesOnlyExplicitRequestsWithoutReplayOrRedirect() {
        withEndpoint { host, server ->
            server.enqueue(MockResponse().setBody("""{"host_id":"local"}"""))
            server.enqueue(MockResponse().setBody("{}"))
            server.enqueue(MockResponse().setResponseCode(307).addHeader("Location", "/mobile/v1/state"))
            server.enqueue(MockResponse().setResponseCode(503).addHeader("Retry-After", "0").setBody("{}"))
            server.enqueue(MockResponse().setBody("{}"))
            val api = MobileApi(host, "test-only")
            runBlocking {
                assertEquals("local", api.call("/pair", obj("{}")).required("host_id"))
                api.call("/state")
            }
            assertThrows(ProtocolError::class.java) { runBlocking { api.call("/redirect") } }
            assertEquals(503, assertThrows(ResponseError::class.java) {
                runBlocking { api.call("/retry", obj("{}")) }
            }.status)
            assertEquals(4, server.requestCount)
            val requests = List(4) {
                val request = server.takeRequest(1, TimeUnit.SECONDS)!!
                "${request.method} ${request.path} ${request.getHeader("Authorization")}"
            }
            assertEquals(listOf("POST /mobile/v1/pair null", "GET /mobile/v1/state Bearer test-only",
                "GET /mobile/v1/redirect Bearer test-only", "POST /mobile/v1/retry Bearer test-only"), requests)
        }
    }

    @Test fun loopbackSseReadsOnlyAcceptanceAndSendsBothCursorsOnObservation() {
        withEndpoint { host, server ->
            val ack = """{"turn_id":"t","episode_id":"e","run_id":"r","phase":"active"}"""
            val result = """{"run_id":"r","status":"completed","event_sequence":8,"control_revision":2,"terminal":true,"committing":false}"""
            server.enqueue(MockResponse().setBody("event: run.accepted\ndata: $ack\n\nevent: stream.error\ndata: {}\n\n"))
            server.enqueue(MockResponse().setBody("id: e8-c2\nevent: run.snapshot\ndata: $result\n\n"))
            val api = MobileApi(host, "test-only")
            val payload = Pending(Draft("保留原文  ", Reference("notification", "5"))).payload()
            val events = mutableListOf<Snapshot>()
            runBlocking {
                assertEquals("r", api.call("/messages", payload).receipt().run)
                api.call("/runs/r/events", cursor = "e7-c2") { events.add(it) }
            }
            val sent = server.takeRequest(1, TimeUnit.SECONDS)!!
            assertEquals("/mobile/v1/messages", sent.path)
            assertEquals(payload, obj(sent.body.readUtf8()))
            assertEquals("text/event-stream", sent.getHeader("Accept"))
            assertEquals("e7-c2", server.takeRequest(1, TimeUnit.SECONDS)!!.getHeader("Last-Event-ID"))
            assertEquals("e8-c2", events.single().cursor)
        }
    }
}
