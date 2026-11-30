package com.relaydesk.app

import org.json.JSONObject
import java.io.IOException
import java.io.OutputStream
import java.net.HttpURLConnection
import java.net.URL

/** HTTP client side of the device channel (flixcli channel.py semantics). */
object ChannelClient {

    class PeerError(val kind: String, detail: String) : IOException("$kind: $detail")

    /**
     * 签名所需的本机身份与「对某个 fingerprint 的共享密钥」。
     *
     * 由 RelayService / MainActivity 在启动时安装；没安装、或该 peer 还是旧配对
     * （没有 secret）时不带签名头 —— 旧桌面只忽略未知头，不影响兼容。
     */
    interface Signing {
        fun myFingerprint(): String
        fun secretFor(peerFp: String): String?
    }

    @Volatile var signing: Signing? = null

    /** /intent 回执：仍然是 (code, message) 可解构，另带原始 body 供取 secret。 */
    data class IntentReply(val code: Int, val message: String, val raw: String)

    private fun open(url: String, timeoutMs: Int, method: String = "POST"): HttpURLConnection =
        (URL(url).openConnection() as HttpURLConnection).apply {
            connectTimeout = timeoutMs
            readTimeout = timeoutMs
            requestMethod = method
            doOutput = method == "POST"
        }

    /**
     * 有 secret 就按协议 v1 签名；签名失败/缺 secret 时静默降级为无头请求。
     * `path` 不含 query（与桌面端 `request.path` 对齐）。
     */
    private fun signInto(conn: HttpURLConnection, method: String, path: String,
                         bodySha256Hex: String, peerFp: String) {
        if (peerFp.isEmpty()) return
        val provider = signing ?: return
        val secret = runCatching { provider.secretFor(peerFp) }.getOrNull() ?: return
        if (!Secure.isSecret(secret)) return
        val myFp = runCatching { provider.myFingerprint() }.getOrNull().orEmpty()
        if (myFp.isEmpty()) return
        runCatching {
            Secure.signHeaders(method, path, bodySha256Hex, myFp, secret)
        }.getOrNull()?.forEach { (k, v) -> conn.setRequestProperty(k, v) }
    }

    fun postBubble(ip: String, port: Int, bubble: JSONObject,
                   timeoutMs: Int = 8000): String {
        val body = bubble.toString().toByteArray(Charsets.UTF_8)
        // 对端 fingerprint 从气泡的 to 取（群聊时每个成员各一个气泡）。
        val peerFp = bubble.optString("to")
        val conn = open("http://$ip:$port/bubble", timeoutMs)
        try {
            conn.setRequestProperty("Content-Type", "application/json")
            signInto(conn, "POST", "/bubble", Secure.sha256Hex(body), peerFp)
            conn.outputStream.use { it.write(body) }
            val text = conn.inputStream.bufferedReader().readText().trim()
            if (conn.responseCode != 200) throw PeerError("rejected", "HTTP ${conn.responseCode} $text")
            return text
        } catch (e: PeerError) {
            throw e
        } catch (e: java.net.SocketTimeoutException) {
            throw PeerError("timeout", "bubble POST timed out")
        } finally {
            conn.disconnect()
        }
    }

    /**
     * @param signForFp 已知对端 fingerprint 时传入（重探/发现），能签名就签名；
     *   不知道是谁（普通 /ping_v2 探测）就不带 —— 服务端对 /ping_v2 永不强制验签。
     */
    fun pingV2(ip: String, port: Int, myFp: String, alias: String, myPort: Int,
               timeoutMs: Int = 6000, signForFp: String = ""): JSONObject {
        val body = JSONObject().put(
            "deviceModal", Wire.deviceModal(myFp, alias, myPort, from = "manual"))
            .toString().toByteArray(Charsets.UTF_8)
        val conn = open("http://$ip:$port/ping_v2", timeoutMs)
        try {
            conn.setRequestProperty("Content-Type", "application/json; charset=UTF-8")
            signInto(conn, "POST", "/ping_v2", Secure.sha256Hex(body), signForFp)
            conn.outputStream.use { it.write(body) }
            val code = conn.responseCode
            val text = (if (code == 200) conn.inputStream else conn.errorStream)
                ?.bufferedReader()?.readText()?.trim() ?: ""
            if (code == 400) throw PeerError("bad_request", text)
            if (code != 200) throw PeerError("rejected", "HTTP $code $text")
            return Wire.doubleDecode(text)
        } finally {
            conn.disconnect()
        }
    }

    /**
     * @param peerFp 目标设备 fingerprint；有共享密钥时按协议签名。
     */
    fun postIntent(ip: String, port: Int, intent: JSONObject,
                   timeoutMs: Int = 8000, peerFp: String = ""): IntentReply {
        val body = intent.toString().toByteArray(Charsets.UTF_8)
        val conn = open("http://$ip:$port/intent", timeoutMs)
        try {
            conn.setRequestProperty("Content-Type", "application/json")
            signInto(conn, "POST", "/intent", Secure.sha256Hex(body), peerFp)
            conn.outputStream.use { it.write(body) }
            val code = conn.responseCode
            val text = (if (code == 200) conn.inputStream else conn.errorStream)
                ?.bufferedReader()?.readText() ?: ""
            if (code != 200) throw PeerError("rejected", "HTTP $code ${text.trim()}")
            val (replyCode, message) = Wire.parseIntentReply(text)
            return IntentReply(replyCode, message, text.trim())
        } finally {
            conn.disconnect()
        }
    }

    /** POST /rd/v1/challenge：空 body + 签名头，验签通过返回对端自报 identity。 */
    fun challenge(ip: String, port: Int, wantFp: String, timeoutMs: Int = 2000): JSONObject {
        val conn = open("http://$ip:$port/rd/v1/challenge", timeoutMs)
        try {
            signInto(conn, "POST", "/rd/v1/challenge", Secure.EMPTY_BODY_SHA256, wantFp)
            conn.setFixedLengthStreamingMode(0)
            conn.outputStream.use { }
            val code = conn.responseCode
            val text = (if (code == 200) conn.inputStream else conn.errorStream)
                ?.bufferedReader()?.readText()?.trim() ?: ""
            if (code != 200) throw PeerError("rejected", "HTTP $code $text")
            return JSONObject(text)
        } finally {
            conn.disconnect()
        }
    }

    fun uploadFile(ip: String, port: Int, resourceId: String, name: String,
                   size: Long, content: java.io.InputStream,
                   peerFp: String = "",
                   timeoutMs: Int = 600_000,
                   onProgress: ((Long) -> Unit)? = null) {
        val conn = open(
            "http://$ip:$port/file?share_id=$resourceId&file_name=" +
            java.net.URLEncoder.encode(name, "UTF-8"), timeoutMs)
        try {
            conn.setRequestProperty("Content-Type", "application/octet-stream")
            // 流式 body 无法先算摘要：协议约定 /file 的 body 摘要用空串的 sha256。
            signInto(conn, "POST", "/file", Secure.EMPTY_BODY_SHA256, peerFp)
            conn.setFixedLengthStreamingMode(size)
            content.use { input ->
                val out: OutputStream = conn.outputStream
                val buf = ByteArray(256 * 1024)
                var sent = 0L
                var lastTick = 0L
                while (true) {
                    val n = input.read(buf)
                    if (n < 0) break
                    out.write(buf, 0, n)
                    sent += n
                    if (onProgress != null && (sent - lastTick >= 1_048_576 || sent == size)) {
                        lastTick = sent
                        onProgress(sent)
                    }
                }
                out.flush()
            }
            val code = conn.responseCode
            val text = (if (code == 200) conn.inputStream else conn.errorStream)
                ?.bufferedReader()?.readText()?.trim() ?: ""
            if (code != 200) throw PeerError("upload-failed", "HTTP $code $text")
        } finally {
            conn.disconnect()
        }
    }
}
