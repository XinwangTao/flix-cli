package com.relaydesk.app

import java.security.MessageDigest
import java.security.SecureRandom
import java.util.Locale
import javax.crypto.Mac
import javax.crypto.spec.SecretKeySpec

/**
 * 共享密钥 + 请求签名（协议 v1，与桌面端 `src/flixcli/secure_channel.py` 逐字节一致）。
 *
 * 背景：以前「来源 IP ≠ 记录」时回调来源主机 `/ping_v2`，只要对方**自报**的
 * fingerprint 匹配就改写地址并放行。fingerprint 在 announce/`/ping_v2` 上是
 * 公开的，同网段知道它的人就能冒充 —— 自报身份不是鉴权。现在只有拿得出配对
 * 时交换的 64 hex 共享密钥、按下面规范串算出正确 HMAC 的请求，才能让来源被信任。
 *
 * 规范串（`\n` 分隔，末尾无换行）：
 * ```
 * ts + "\n" + nonce + "\n" + METHOD + "\n" + path + "\n" + sha256_hex(body) + "\n" + fp
 * ```
 * - METHOD 大写（`POST`）；
 * - path **不含 query**（`/bubble`、`/file`、`/intent`、`/rd/v1/challenge`）；
 * - `/file` 是流式上传，无法在读 body 前算摘要，客户端与服务端统一用**空 body**
 *   的 sha256（见 [EMPTY_BODY_SHA256]），文件完整性仍由声明大小 + 409 兜底；
 * - `sig = lowercase_hex(hmac_sha256(secret_ascii, canonical))`，**密钥就是那 64 个
 *   ASCII hex 字符本身**（不 hex-decode；桌面端 secure_channel 同此约定）。
 *
 * 服务端校验：头齐全 → `|now-ts| <= 300` → `X-Rd-Fp` 等于请求体 sender →
 * sig 正确 → nonce 未被用过（进程内 LRU，10000 条）。
 */
object Secure {
    const val HDR_FP = "X-Rd-Fp"
    const val HDR_TS = "X-Rd-Ts"
    const val HDR_NONCE = "X-Rd-Nonce"
    const val HDR_SIG = "X-Rd-Sig"

    /** sha256("") —— /file 这类流式上传的 body 摘要约定。 */
    const val EMPTY_BODY_SHA256 =
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

    /** 时间窗：与桌面端一致的 300s。 */
    const val MAX_SKEW_SECONDS = 300L

    /** 进程内防重放：按 fp 分桶的 LRU（全局上限 10000 条，覆盖 ≥10000 个 nonce）。 */
    private const val NONCE_CAPACITY = 10_000
    private val nonceSeen = object :
        LinkedHashMap<String, Boolean>(1024, 0.75f, true) {
        override fun removeEldestEntry(
            eldest: MutableMap.MutableEntry<String, Boolean>?
        ): Boolean = size > NONCE_CAPACITY
    }

    private val random = SecureRandom()
    private val SECRET_RE = Regex("^[0-9a-fA-F]{64}$")
    private val NONCE_RE = Regex("^[0-9a-fA-F]{16,128}$")
    private val SIG_RE = Regex("^[0-9a-fA-F]{64}$")

    /** 新共享密钥：`secrets.token_hex(32)` 同义（32 字节 → 64 hex）。 */
    fun newSecretHex(): String = randomBytesHex(32)

    /** 新 nonce：16 字节 → 32 hex。 */
    fun newNonceHex(): String = randomBytesHex(16)

    private fun randomBytesHex(n: Int): String {
        val b = ByteArray(n)
        random.nextBytes(b)
        return hex(b)
    }

    fun hex(bytes: ByteArray): String {
        val out = StringBuilder(bytes.size * 2)
        for (b in bytes) {
            val v = b.toInt() and 0xFF
            out.append(HEX[v ushr 4]).append(HEX[v and 0x0F])
        }
        return out.toString()
    }

    private const val HEX = "0123456789abcdef"

    fun sha256Hex(bytes: ByteArray): String =
        hex(MessageDigest.getInstance("SHA-256").digest(bytes))

    fun canonical(ts: String, nonce: String, method: String, path: String,
                  bodySha256Hex: String, fingerprint: String): String =
        "$ts\n$nonce\n${method.uppercase(Locale.US)}\n$path\n$bodySha256Hex\n$fingerprint"

    /** lowercase hex HMAC-SHA256；密钥是 64 个 ASCII hex 字符。 */
    fun hmacHex(secretHex: String, message: String): String {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(secretHex.toByteArray(Charsets.UTF_8), "HmacSHA256"))
        return hex(mac.doFinal(message.toByteArray(Charsets.UTF_8)))
    }

    fun isSecret(candidate: String?): Boolean =
        candidate != null && SECRET_RE.matches(candidate)

    /**
     * 日志/提示里描述密钥的**唯一**合法写法：只说形状，一个密钥字符都不带。
     *
     * 二维码 `rd_secret`、配对报文 `extra.secret`、`pair_secrets` 里的值只允许出现在
     * 内存与 prefs/db 的密文字段；`Log.*`、toast、异常文案一律打这个函数的结果
     * （或只打 fp 前缀）。连 4 位前缀也不打：64 hex 里每一位都是有效熵。
     */
    fun redact(secret: String?): String = when {
        secret == null -> "secret:none"
        isSecret(secret) -> "secret:64hex"
        else -> "secret:invalid"
    }

    /** 客户端签名头。签名密钥缺失/非法时返回空 map（调用方按无签名处理）。 */
    fun signHeaders(method: String, path: String, bodySha256Hex: String,
                    fingerprint: String, secretHex: String,
                    nowSeconds: Long = System.currentTimeMillis() / 1000): Map<String, String> {
        if (!isSecret(secretHex) || fingerprint.isEmpty()) return emptyMap()
        val ts = nowSeconds.toString()
        val nonce = newNonceHex()
        val sig = hmacHex(secretHex,
            canonical(ts, nonce, method, path, bodySha256Hex, fingerprint))
        return linkedMapOf(
            HDR_FP to fingerprint,
            HDR_TS to ts,
            HDR_NONCE to nonce,
            HDR_SIG to sig)
    }

    /**
     * 服务端校验（**仅在调用方确认该 peer 有 secret 时调用**）。
     *
     * 返回 null = 通过；否则返回可诊断的 detail：
     * `missing-signature` / `expired-timestamp` / `fingerprint-mismatch` /
     * `bad-signature` / `replayed-nonce`。
     */
    fun verify(fp: String?, ts: String?, nonce: String?, sig: String?,
               method: String, path: String, bodySha256Hex: String,
               senderFp: String, secretHex: String,
               nowSeconds: Long = System.currentTimeMillis() / 1000): String? {
        if (fp.isNullOrEmpty() || ts.isNullOrEmpty() || nonce.isNullOrEmpty() ||
            sig.isNullOrEmpty()) return "missing-signature"
        val tsNum = ts.toLongOrNull() ?: return "expired-timestamp"
        if (kotlin.math.abs(nowSeconds - tsNum) > MAX_SKEW_SECONDS) {
            return "expired-timestamp"
        }
        if (fp != senderFp) return "fingerprint-mismatch"
        if (!NONCE_RE.matches(nonce) || !SIG_RE.matches(sig)) return "bad-signature"
        val expected = hmacHex(secretHex,
            canonical(ts, nonce, method, path, bodySha256Hex, fp))
        // 定长比较，别用 String.equals 泄露前缀信息。
        if (!MessageDigest.isEqual(expected.toByteArray(Charsets.UTF_8),
                sig.lowercase(Locale.US).toByteArray(Charsets.UTF_8))) {
            return "bad-signature"
        }
        if (!claimNonce(fp, nonce)) return "replayed-nonce"
        return null
    }

    /** true = 首次出现；false = 重放。 */
    private fun claimNonce(fp: String, nonce: String): Boolean = synchronized(nonceSeen) {
        val key = "$fp|$nonce"
        if (nonceSeen.containsKey(key)) {
            false
        } else {
            nonceSeen[key] = true
            true
        }
    }

    /**
     * 从配对成功响应体里取共享密钥。
     *
     * 桌面端形状是 Dart map toString 追加键：`{0: success, secret: <64hex>}`
     * （旧客户端 `parse_intent_reply` 仍得 code=0）。这里同时兼容带引号的
     * JSON 形状，取第一个 64 hex 即可 —— 没有 secret 就是旧配对，返回 null。
     */
    fun extractSecret(text: String): String? {
        val m = Regex("secret\"?\\s*[:=]\\s*\"?([0-9a-fA-F]{64})").find(text)
            ?: return null
        return m.groupValues[1].lowercase(Locale.US)
    }
}
