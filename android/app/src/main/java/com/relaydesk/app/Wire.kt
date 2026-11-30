package com.relaydesk.app

import org.json.JSONObject
import org.json.JSONTokener
import java.util.UUID

/**
 * Wire formats ported 1:1 from flixcli (src/flixcli/model.py, discovery.py).
 * Any deviation breaks interop with the Windows end and official clients.
 */
object Wire {
    const val MULTICAST_GROUP = "224.0.0.168"
    const val DEVICE_PORT = 8891
    const val ANNOUNCE_BURST = 11
    const val TYPE_TEXT = 0
    const val TYPE_FILE = 3
    const val MAX_RECEIVE_BYTES = 4L * 1024 * 1024 * 1024
    const val APP_VERSION = 1
    const val ACTION_GROUP_SYNC = "rdGroupSync"

    fun newId(): String = UUID.randomUUID().toString()

    fun deviceModal(fingerprint: String, alias: String, port: Int, from: String = ""): JSONObject =
        JSONObject().apply {
            put("alias", alias)
            put("deviceModel", "Android")
            put("deviceType", "tablet")
            put("fingerprint", fingerprint)
            put("port", port)
            put("version", APP_VERSION)
            put("ip", "")
            put("host", "")
            put("from", from)
            put("os", "android")
        }

    /** json.dumps(json.dumps(x)) equivalent: a JSON string containing JSON. */
    fun doubleEncode(o: JSONObject): String = JSONObject.quote(o.toString())

    /** Inverse of doubleEncode; also accepts plain JSON objects. */
    fun doubleDecode(text: String): JSONObject {
        val once = JSONTokener(text).nextValue()
        return when (once) {
            is String -> JSONObject(once)
            is JSONObject -> once
            else -> throw IllegalArgumentException("unexpected announce shape")
        }
    }

    fun buildAnnounce(fingerprint: String, alias: String, port: Int): String =
        doubleEncode(JSONObject().put("deviceModal", deviceModal(fingerprint, alias, port)))

    /** Receiver takes the peer IP from the datagram source; ip/host stay empty on the wire. */
    fun parseAnnounce(data: ByteArray, srcIp: String): JSONObject? {
        return try {
            val outer = doubleDecode(String(data, Charsets.UTF_8))
            val modal = outer.optJSONObject("deviceModal")
            if (modal == null || modal.optString("fingerprint").isEmpty()) {
                null
            } else {
                if (modal.optString("ip").isEmpty()) modal.put("ip", srcIp)
                modal.put("source", srcIp)
                modal
            }
        } catch (_: Exception) {
            null
        }
    }

    fun textBubble(from: String, to: String, content: String, groupId: String = "",
                   id: String = newId(),
                   time: Long = System.currentTimeMillis()): JSONObject =
        JSONObject().apply {
            put("id", id); put("from", from); put("to", to)
            put("type", TYPE_TEXT); put("content", content)
            put("time", time); put("groupId", groupId)
        }

    fun fileBubble(from: String, to: String, resourceId: String, name: String,
                   mime: String, size: Long, groupId: String = ""): JSONObject =
        JSONObject().apply {
            put("id", resourceId); put("from", from); put("to", to)
            put("type", TYPE_FILE)
            put("content", JSONObject().apply {
                put("state", 2); put("progress", 0.0); put("speed", 0); put("receiveBytes", 0)
                put("meta", JSONObject().apply {
                    put("name", name); put("mimeType", mime); put("nameWithSuffix", name)
                    put("androidContentUri", ""); put("size", size)
                    put("width", 0); put("height", 0); put("resourceId", resourceId)
                })
                put("waitingForAccept", true)
            })
            put("time", System.currentTimeMillis()); put("groupId", groupId)
        }

    /**
     * 配对走 /intent。`requestSecret` = 本端懂协议 v1，请接受方在成功响应体里
     * 带上 `secret`（桌面端只在看到 `extra.rdSecret=true` 时才追加，旧客户端
     * 回执保持逐字 `{0: success}`）；`secret` = 接受方在 confirmPairDevice 里
     * 补发密钥（延迟接受路径）。
     */
    fun pairIntent(myFp: String, peerFp: String, code: String,
                   action: String = "askPairDevice", accept: Boolean = true,
                   requestSecret: Boolean = false,
                   secret: String? = null): JSONObject =
        JSONObject().apply {
            put("deviceId", myFp); put("bubbleId", ""); put("action", action)
            put("extra", JSONObject().apply {
                put("verifyDevice", peerFp); put("verifyCode", code)
                if (action == "confirmPairDevice") put("accept", accept)
                if (requestSecret) put("rdSecret", true)
                if (!secret.isNullOrEmpty()) put("secret", secret)
            })
        }

    fun confirmReceiveIntent(myFp: String, bubbleId: String): JSONObject =
        JSONObject().apply {
            put("deviceId", myFp); put("bubbleId", bubbleId)
            put("action", "confirmReceive"); put("extra", JSONObject())
        }

    /**
     * Group metadata snapshot (v2C). `rd` prefix keeps it clear of the official
     * TransAction names: an official peer answers 500 and the sender degrades
     * silently, so group chat itself is never blocked by this.
     */
    fun groupSyncIntent(myFp: String, groupId: String, name: String,
                        members: List<String>, rev: Long): JSONObject =
        JSONObject().apply {
            put("deviceId", myFp); put("bubbleId", ""); put("action", ACTION_GROUP_SYNC)
            put("extra", JSONObject().apply {
                put("groupId", groupId)
                put("name", name)
                put("members", org.json.JSONArray(members))
                put("rev", rev)
            })
        }

    /** Official /intent replies are Dart map toString: `{0: success}` / `{301: ...}`. */
    fun parseIntentReply(text: String): Pair<Int, String> {
        val t = text.trim()
        if (t.startsWith("{") && t.endsWith("}")) {
            val body = t.substring(1, t.length - 1)
            val idx = body.indexOf(": ")
            return if (idx > 0) {
                val code = body.substring(0, idx).trim().toIntOrNull() ?: -1
                code to body.substring(idx + 2).trim()
            } else -1 to t
        }
        return -1 to t
    }
}
