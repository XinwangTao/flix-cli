package com.relaydesk.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.wifi.WifiManager
import android.os.IBinder
import org.json.JSONObject
import java.io.IOException
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit

/**
 * Always-on host for discovery, the device channel and presence probes.
 * The Activity can be destroyed without losing incoming messages; Android
 * keeps this alive as a dataSync foreground service (with the required
 * ongoing notification).
 */
class RelayService : Service() {

    companion object {
        const val CH_SERVICE = "relaydesk_service"
        const val CH_MESSAGES = "relaydesk_messages"
        const val CH_PAIR = "relaydesk_pair"
        const val ACTION_REFRESH = "com.relaydesk.app.REFRESH"
        const val ACTION_PAIR_ACCEPT = "com.relaydesk.app.PAIR_ACCEPT"
        const val ACTION_PAIR_REJECT = "com.relaydesk.app.PAIR_REJECT"
        private const val NOTIF_SERVICE = 1
        private const val NOTIF_SUMMARY = 1000
        private const val FALLBACK_PORT = 18991
        /** An identity that has not refreshed its row for this long is gone. */
        private const val STALE_MS = 120_000L

        fun start(context: Context) {
            val intent = Intent(context, RelayService::class.java)
            context.startForegroundService(intent)
        }
    }

    private lateinit var store: Store
    private lateinit var fingerprint: String
    private lateinit var alias: String
    private var server: ChannelServer? = null
    private var discovery: Discovery? = null
    private var multicastLock: WifiManager.MulticastLock? = null
    private var worker: ScheduledExecutorService? = null
    @Volatile private var pairPrompt: Runtime.PairPrompt? = null

    override fun onCreate() {
        super.onCreate()
        store = Store(this)
        fingerprint = Identity.fingerprint(this)
        alias = Identity.alias(this)
        // 身份层：发给有共享密钥的 peer 的请求由 ChannelClient 自动签名。
        ChannelClient.signing = object : ChannelClient.Signing {
            override fun myFingerprint(): String = fingerprint
            override fun secretFor(peerFp: String): String? = store.pairSecret(peerFp)
        }
        createChannels()
        // Must be foreground within 5s of startForegroundService.
        startForeground(NOTIF_SERVICE, serviceNotification("正在启动…"),
            ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        Runtime.service = this
        // Pairing must not depend on the Activity being on screen: with the app
        // backgrounded (or the phone in a pocket) the request becomes a
        // notification with accept/reject instead of a silent rejection.
        Runtime.backgroundPairPrompter = ::promptPairInNotification

        val wifi = applicationContext.getSystemService(WifiManager::class.java)
        multicastLock = wifi.createMulticastLock("relaydesk").apply {
            setReferenceCounted(false)
            acquire()
        }

        val port = startChannel()
        Runtime.servicePort = port ?: 0
        Runtime.channelListening = port != null
        Runtime.serviceRunning = true
        if (port == null) {
            updateServiceNotification("设备通道不可用：8891/18991 均被占用")
            Runtime.emit("error", "设备通道端口被占用")
        } else {
            startDiscovery(port)
            updateServiceNotification("设备通道 :$port · 后台接收已开启")
        }
        // 让已经打开的界面知道「绑定时机」变了：设置页据此立刻重画，
        // 而不是继续显示启动前的快照（冷启动时 Activity 早于服务 onCreate）。
        Runtime.emit("service")

        worker = Executors.newSingleThreadScheduledExecutor { r ->
            Thread(r, "relaydesk-probe").apply { isDaemon = true }
        }
        worker?.scheduleWithFixedDelay({ probeDevices() }, 10, 60, TimeUnit.SECONDS)
        worker?.scheduleWithFixedDelay({ discovery?.announce(times = 2) },
            30, 30, TimeUnit.SECONDS)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_REFRESH -> discovery?.announce()
            ACTION_PAIR_ACCEPT -> answerPair(true)
            ACTION_PAIR_REJECT -> answerPair(false)
        }
        return START_STICKY
    }

    private fun answerPair(ok: Boolean) {
        Runtime.answerPair(ok)
        hidePairNotification()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        worker?.shutdownNow()
        discovery?.stop()
        runCatching { server?.stop() }
        multicastLock?.takeIf { it.isHeld }?.release()
        Runtime.backgroundPairPrompter = null
        Runtime.serviceRunning = false
        Runtime.channelListening = false
        Runtime.servicePort = 0
        Runtime.service = null
        super.onDestroy()
    }

    fun announceNow() {
        discovery?.announce()
    }

    /**
     * 设置页「点此重试」：8891/18991 都被占用、通道没起来时重新绑定一次。
     * 返回实际监听的端口；null 表示两个候选端口仍被占用。
     * 由设置页在后台线程调用（绑定本身最多阻塞 10 秒）。
     */
    fun retryChannel(): Int? {
        if (server != null) {
            // 已经有服务器对象（绑定成功过）：以它为准，别在已监听时再 bind 一次，
            // 那会撞上自己占用的端口、或把旧 server 泄漏掉。
            Runtime.channelListening = true
            return Runtime.servicePort.takeIf { it > 0 }
        }
        val port = startChannel()
        Runtime.servicePort = port ?: 0
        Runtime.channelListening = port != null
        if (port != null) {
            if (discovery == null) startDiscovery(port)
            updateServiceNotification("设备通道 :$port · 后台接收已开启")
        } else {
            updateServiceNotification("设备通道不可用：8891/18991 均被占用")
        }
        Runtime.emit("service")
        return port
    }

    // ---------- channel / discovery ----------

    private fun startChannel(): Int? {
        for (candidate in intArrayOf(Wire.DEVICE_PORT, FALLBACK_PORT)) {
            val candidateServer = ChannelServer(this, store, fingerprint, alias,
                candidate, ::onServerEvent, ::onFileProgress, ::requestPair)
            try {
                candidateServer.start(5000)
                server = candidateServer
                return candidate
            } catch (_: IOException) {
                candidateServer.stop()
            }
        }
        return null
    }

    private fun startDiscovery(port: Int) {
        val d = Discovery(fingerprint, alias, port) { dev ->
            runCatching {
                store.upsertDevice(dev.optString("fingerprint"),
                    dev.optString("alias"), dev.optString("deviceModel"),
                    dev.optInt("port", Wire.DEVICE_PORT),
                    dev.optInt("version"), dev.optString("source"),
                    dev.optString("os"))
            }
            Runtime.emit("devices")
        }
        if (!d.start()) {
            Runtime.emit("error", "UDP ${Wire.DEVICE_PORT} 绑定失败，只能用手动 IP 添加")
        } else {
            discovery = d
            d.announce()
        }
    }

    // ---------- presence ----------

    private fun probeDevices() {
        for (dev in store.devices()) {
            val fp = dev.optString("fingerprint")
            val ip = dev.optString("ip")
            val port = dev.optInt("port", 0)
            if (fp.isEmpty() || fp == fingerprint || ip.isEmpty() || port <= 0) continue
            val modal = try {
                // 已知目标指纹：有共享密钥就签名（协议 v1；旧 peer 忽略未知头）。
                ChannelClient.pingV2(ip, port, fingerprint, alias,
                    Runtime.servicePort, timeoutMs = 3000, signForFp = fp)
            } catch (_: Exception) {
                continue // stale seenAt -> UI shows offline
            }
            runCatching {
                // The peer may have re-created its identity behind this address;
                // record the fingerprint that actually answered, never the stale one.
                val realFp = modal.optString("fingerprint").ifEmpty { fp }
                if (realFp != fp) adoptIdentity(dev, realFp, modal)
                store.upsertDevice(realFp,
                    modal.optString("alias", dev.optString("alias")),
                    modal.optString("deviceModel", dev.optString("deviceModel")),
                    modal.optInt("port", port),
                    modal.optInt("version", dev.optInt("version")),
                    ip, modal.optString("os", dev.optString("os")))
            }
        }
        Runtime.emit("devices")
    }

    /**
     * Same alias, same address, new fingerprint, and nothing else claims it:
     * that is one machine that reset its identity, so its history moves over
     * (v2G). Anything uncertain is left alone and only logged.
     */
    private fun adoptIdentity(dev: JSONObject, newFp: String, modal: JSONObject) {
        val oldFp = dev.optString("fingerprint")
        val sameAlias = dev.optString("alias") == modal.optString("alias")
        // The old row has stopped answering as itself; that is what makes it
        // stale rather than a second live machine behind the same address.
        val stale = System.currentTimeMillis() - dev.optLong("seenAt") > STALE_MS
        if (!sameAlias || !stale || !store.hasHistory(oldFp)) {
            android.util.Log.e("RD", "identity $oldFp -> $newFp kept apart" +
                " alias=$sameAlias stale=$stale")
            return
        }
        store.mergeIdentity(oldFp, newFp)
        migratePrefs(oldFp, newFp)
        android.util.Log.e("RD", "identity merged $oldFp -> $newFp")
    }

    /** Read markers and pins follow the machine, not the old uuid. */
    private fun migratePrefs(oldFp: String, newFp: String) {
        val prefs = getSharedPreferences("relaydesk", MODE_PRIVATE)
        val edit = prefs.edit()
        val oldRead = prefs.getLong("lastread_$oldFp", 0L)
        if (oldRead > 0L) {
            val newRead = prefs.getLong("lastread_$newFp", 0L)
            edit.putLong("lastread_$newFp", maxOf(oldRead, newRead))
        }
        edit.remove("lastread_$oldFp")
        if (prefs.getBoolean("pinned_$oldFp", false) ||
            prefs.getBoolean("pinned_$newFp", false)) {
            edit.putBoolean("pinned_$newFp", true)
        }
        edit.remove("pinned_$oldFp")
        edit.apply()
    }

    // ---------- server events ----------

    private fun requestPair(peer: String, code: String): Boolean =
        Runtime.requestPair(peer, code)

    private fun onFileProgress(payload: JSONObject) {
        Runtime.emit("fileProgress", payload)
    }

    private fun onServerEvent(event: String, payload: JSONObject) {
        val from = payload.optString("from")
        val groupId = payload.optString("groupId")
        when (event) {
            "message" -> {
                if (groupId.isNotEmpty()) {
                    notifyGroup(groupId, from, payload.optString("preview"),
                        payload.optString("kind"))
                    Runtime.emit("groups")
                    if (Runtime.foregroundGroup == groupId) Runtime.emit("messages", groupId)
                } else {
                    notifyPeer(from, payload.optString("preview"), payload.optString("kind"))
                    Runtime.emit("devices")
                    if (Runtime.foregroundPeer == from) Runtime.emit("messages", from)
                }
            }
            "filePending" -> Runtime.emit("filePending", payload)
            "groupSync" -> Runtime.emit("groupSync", payload.optString("groupId"))
        }
    }

    // ---------- notifications ----------

    private fun createChannels() {
        val nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(NotificationChannel(CH_SERVICE, "后台服务",
            NotificationManager.IMPORTANCE_LOW).apply {
            description = "RelayDesk 常驻接收通道"
            setShowBadge(false)
        })
        nm.createNotificationChannel(NotificationChannel(CH_MESSAGES, "消息与文件",
            NotificationManager.IMPORTANCE_HIGH).apply {
            description = "收到文本、文件与配对提示"
        })
        nm.createNotificationChannel(NotificationChannel(CH_PAIR, "配对请求",
            NotificationManager.IMPORTANCE_HIGH).apply {
            description = "有设备请求配对时弹出接受/拒绝"
            setShowBadge(true)
        })
    }

    private fun openIntent(peer: String? = null, group: String? = null): PendingIntent {
        val intent = Intent(this, MainActivity::class.java).apply {
            addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP)
            if (!peer.isNullOrEmpty()) putExtra("peer", peer)
            if (!group.isNullOrEmpty()) putExtra("group", group)
        }
        val key = (peer ?: "") + (group ?: "")
        return PendingIntent.getActivity(this, key.hashCode(), intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
    }

    private fun serviceNotification(text: String): Notification =
        Notification.Builder(this, CH_SERVICE)
            .setSmallIcon(android.R.drawable.stat_notify_sync)
            .setContentTitle("RelayDesk 正在运行")
            .setContentText(text)
            .setContentIntent(openIntent())
            .setOngoing(true)
            .setShowWhen(false)
            .apply {
                if (android.os.Build.VERSION.SDK_INT >= 31) {
                    setForegroundServiceBehavior(Notification.FOREGROUND_SERVICE_IMMEDIATE)
                }
            }
            .build()

    private fun updateServiceNotification(text: String) {
        getSystemService(NotificationManager::class.java)
            .notify(NOTIF_SERVICE, serviceNotification(text))
    }

    private fun notifyPeer(peer: String, preview: String, kind: String) {
        if (peer.isEmpty() || Runtime.foregroundPeer == peer) return
        if (!notificationsAllowed()) return
        val nm = getSystemService(NotificationManager::class.java)
        if (!nm.areNotificationsEnabled()) return
        val name = store.device(peer)?.optString("alias")
            ?.takeIf { it.isNotEmpty() } ?: peer.take(8)
        val lastRead = getSharedPreferences("relaydesk", MODE_PRIVATE)
            .getLong("lastread_$peer", 0L)
        val unread = store.unreadCount(peer, lastRead).coerceAtLeast(1)
        val title = if (kind == "pair") "已与 $name 配对" else name
        val body = preview.ifEmpty {
            if (kind == "file") "收到文件" else "收到新消息"
        }
        val notification = Notification.Builder(this, CH_MESSAGES)
            .setSmallIcon(android.R.drawable.stat_notify_chat)
            .setContentTitle(title)
            .setContentText(body)
            .setNumber(unread)
            .setWhen(System.currentTimeMillis())
            .setAutoCancel(true)
            .setGroup("relaydesk_messages")
            .setContentIntent(openIntent(peer))
            .build()
        nm.notify(peerId(peer), notification)

        val summary = Notification.Builder(this, CH_MESSAGES)
            .setSmallIcon(android.R.drawable.stat_notify_chat)
            .setContentTitle("RelayDesk")
            .setContentText("有未读消息")
            .setGroup("relaydesk_messages")
            .setGroupSummary(true)
            .setAutoCancel(true)
            .setContentIntent(openIntent())
            .build()
        nm.notify(NOTIF_SUMMARY, summary)
    }

    /**
     * Pairing prompt for a request that arrives while the Activity is not
     * visible: blocks the HTTP handler (its own thread) until the user taps
     * accept/reject, then clears the notification.
     */
    private fun promptPairInNotification(peer: String, code: String,
                                         timeoutMs: Long): Boolean {
        if (!notificationsAllowed()) return false
        val accepted = Runtime.awaitBackgroundPair(peer, code, timeoutMs) { prompt ->
            pairPrompt = prompt
            showPairNotification(prompt)
        }
        hidePairNotification()
        return accepted
    }

    private fun pairAction(accept: Boolean, id: Int): PendingIntent {
        val intent = Intent(this, RelayService::class.java).apply {
            action = if (accept) ACTION_PAIR_ACCEPT else ACTION_PAIR_REJECT
        }
        return PendingIntent.getService(this, id + if (accept) 0 else 1, intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
    }

    private fun showPairNotification(prompt: Runtime.PairPrompt) {
        if (!notificationsAllowed()) return
        val nm = getSystemService(NotificationManager::class.java)
        if (!nm.areNotificationsEnabled()) return
        val name = store.device(prompt.peer)?.optString("alias")
            ?.takeIf { it.isNotEmpty() } ?: prompt.peer.take(8)
        val code = prompt.code.ifEmpty { "—" }
        val id = pairId(prompt.peer)
        val text = "「$name」请求与这台设备配对。\n验证码：$code\n" +
            "请与对方核对后再接受（${Runtime.PAIR_BACKGROUND_TIMEOUT_MS / 1000} 秒内有效）"
        val notification = Notification.Builder(this, CH_PAIR)
            .setSmallIcon(android.R.drawable.stat_notify_chat)
            .setContentTitle("配对请求")
            .setContentText("「$name」请求配对，验证码 $code")
            .setStyle(Notification.BigTextStyle().bigText(text))
            .setPriority(Notification.PRIORITY_HIGH)
            .setCategory(Notification.CATEGORY_MESSAGE)
            .setOngoing(true)
            .setAutoCancel(false)
            .setContentIntent(openIntent(prompt.peer))
            .addAction(Notification.Action(0, "拒绝", pairAction(false, id)))
            .addAction(Notification.Action(0, "接受", pairAction(true, id)))
            .build()
        runCatching { nm.notify(id, notification) }
    }

    private fun hidePairNotification() {
        val prompt = pairPrompt
        pairPrompt = null
        if (prompt == null) return
        runCatching {
            getSystemService(NotificationManager::class.java)
                .cancel(pairId(prompt.peer))
        }
    }

    private fun pairId(peer: String): Int = 300 + (peer.hashCode() and 0x0FFFFFFF)

    private fun peerId(peer: String): Int = 100 + (peer.hashCode() and 0x0FFFFFFF)

    private fun groupId(gid: String): Int = 200 + (gid.hashCode() and 0x0FFFFFFF)

    private fun notifyGroup(gid: String, from: String, preview: String, kind: String) {
        if (gid.isEmpty() || Runtime.foregroundGroup == gid) return
        if (!notificationsAllowed()) return
        val nm = getSystemService(NotificationManager::class.java)
        if (!nm.areNotificationsEnabled()) return
        val group = store.group(gid)
        val name = group?.optString("name")?.takeIf { it.isNotEmpty() } ?: "群聊"
        val sender = store.device(from)?.optString("alias")
            ?.takeIf { it.isNotEmpty() } ?: from.take(8)
        val prefs = getSharedPreferences("relaydesk", MODE_PRIVATE)
        val unread = store.groupUnread(gid, fingerprint,
            prefs.getLong("lastread_group_$gid", 0L)).coerceAtLeast(1)
        val body = preview.ifEmpty { if (kind == "file") "收到文件" else "收到新消息" }
        val notification = Notification.Builder(this, CH_MESSAGES)
            .setSmallIcon(android.R.drawable.stat_notify_chat)
            .setContentTitle("$name · $sender")
            .setContentText(body)
            .setNumber(unread)
            .setWhen(System.currentTimeMillis())
            .setAutoCancel(true)
            .setGroup("relaydesk_messages")
            .setContentIntent(openIntent(group = gid))
            .build()
        nm.notify(groupId(gid), notification)

        val summary = Notification.Builder(this, CH_MESSAGES)
            .setSmallIcon(android.R.drawable.stat_notify_chat)
            .setContentTitle("RelayDesk")
            .setContentText("有未读消息")
            .setGroup("relaydesk_messages")
            .setGroupSummary(true)
            .setAutoCancel(true)
            .setContentIntent(openIntent())
            .build()
        nm.notify(NOTIF_SUMMARY, summary)
    }

    /** Settings toggle (v2D): the master switch lives in prefs, read live. */
    private fun notificationsAllowed(): Boolean =
        getSharedPreferences("relaydesk", MODE_PRIVATE)
            .getBoolean("notify_enabled", true)

    private fun hasUnreadAnywhere(): Boolean {
        val prefs = getSharedPreferences("relaydesk", MODE_PRIVATE)
        val peerUnread = store.devices().any { dev ->
            val fp = dev.optString("fingerprint")
            store.unreadCount(fp, prefs.getLong("lastread_$fp", 0L)) > 0
        }
        if (peerUnread) return true
        return store.groups().any { g ->
            val gid = g.optString("id")
            store.groupUnread(gid, fingerprint,
                prefs.getLong("lastread_group_$gid", 0L)) > 0
        }
    }

    /** Called when the user opens a conversation: drop its notification. */
    fun clearPeerNotifications(peer: String) {
        val nm = getSystemService(NotificationManager::class.java)
        nm.cancel(peerId(peer))
        if (!hasUnreadAnywhere()) nm.cancel(NOTIF_SUMMARY)
    }

    fun clearGroupNotifications(gid: String) {
        val nm = getSystemService(NotificationManager::class.java)
        nm.cancel(groupId(gid))
        if (!hasUnreadAnywhere()) nm.cancel(NOTIF_SUMMARY)
    }
}
