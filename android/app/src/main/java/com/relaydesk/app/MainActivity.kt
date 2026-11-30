package com.relaydesk.app

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.graphics.Bitmap
import android.graphics.Color
import android.graphics.Typeface
import android.net.Uri
import android.os.Bundle
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.provider.OpenableColumns
import android.provider.Settings
import android.text.SpannableString
import android.text.Spanned
import android.text.style.BackgroundColorSpan
import android.text.style.ForegroundColorSpan
import android.text.style.StyleSpan
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.inputmethod.InputMethodManager
import android.widget.BaseAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ListView
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import com.google.zxing.BarcodeFormat
import com.google.zxing.qrcode.QRCodeWriter
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Thin UI over [RelayService]: the service owns discovery, the channel and
 * notifications, so closing this Activity no longer cuts off receiving.
 */
class MainActivity : Activity() {

    private lateinit var store: Store
    private lateinit var prefs: SharedPreferences
    private lateinit var fingerprint: String
    private lateinit var alias: String

    // list screen
    private lateinit var listScreen: LinearLayout
    private lateinit var deviceList: ListView
    private lateinit var devicesAdapter: DeviceAdapter
    private lateinit var groupsAdapter: GroupAdapter
    private lateinit var tabDevices: TextView
    private lateinit var tabGroups: TextView
    private lateinit var emptyView: LinearLayout
    private lateinit var emptyTitle: TextView
    private lateinit var emptyHint: TextView
    private lateinit var serviceState: TextView
    private var listMode = MODE_DEVICES

    // chat screen
    private lateinit var chatScreen: LinearLayout
    private lateinit var chatTitle: TextView
    private lateinit var chatAvatar: TextView
    private lateinit var chatSubtitle: TextView
    private lateinit var pairButton: Button
    private lateinit var atButton: TextView
    private lateinit var transferState: TextView
    private lateinit var messageList: ListView
    private lateinit var messagesAdapter: MessageAdapter
    private lateinit var inputEdit: EditText
    private lateinit var sendButton: TextView
    private lateinit var attachButton: TextView
    private var currentPeer: JSONObject? = null
    private var currentGroup: JSONObject? = null
    // dual pane (v2E): wide screens keep the list beside the chat
    private var dualPane = false
    private lateinit var paneHint: LinearLayout
    private lateinit var headerMore: TextView
    private lateinit var paneDivider: View

    // settings screen (v2D)
    private lateinit var settingsScreen: LinearLayout
    private lateinit var settingsBody: LinearLayout
    /** 「通道」三行的值视图：打开设置后在后台核实真实监听状态再回填（防冷启动误报）。 */
    private var channelReceiveView: TextView? = null
    private var channelPortView: TextView? = null
    private var channelAddressView: TextView? = null
    /** 回环自证结论：null=还没测出（探测中），true=确认在听，false=多次都没答话。 */
    private var channelProbeListening: Boolean? = null
    private var settingsGen = 0
    // in-conversation search (v2D)
    private lateinit var searchRow: LinearLayout
    private lateinit var searchEdit: EditText
    private lateinit var searchCount: TextView
    private var messageQuery = ""
    // Open 群设置 dialog + the group it edits, so a peer snapshot can rebuild it.
    private var groupDialog: AlertDialog? = null
    private var groupDialogGid: String? = null
    private var pairDialog: AlertDialog? = null

    private val mainHandler = Handler(Looper.getMainLooper())
    /** 网关实时模型列表（短名）；由 /v1/models 填充，供「测试补全」与复制配置用。 */
    private var modelGatewayModels: List<String> = emptyList()
    private val timeFormat = SimpleDateFormat("HH:mm", Locale.getDefault())
    private val dayFormat = SimpleDateFormat("MM-dd HH:mm", Locale.getDefault())
    private val live = HashMap<String, JSONObject>() // resourceId -> file progress
    private val listener: (String, Any?) -> Unit = { event, payload ->
        mainHandler.post { onRuntimeEvent(event, payload) }
    }

    private val ATTACH_REQUEST = 41
    private val SAVE_AS_REQUEST = 43
    private var saveAsMessage: JSONObject? = null

    private companion object {
        const val ONLINE_TTL_MS = 90_000L
        const val MODE_DEVICES = "devices"
        const val MODE_GROUPS = "groups"
        const val QR_SCAN_REQUEST = 42
        /** 设置页回环自证：冷启动竞态下最多试几次、每次间隔多久。 */
        const val CHANNEL_PROBE_TRIES = 4
        const val CHANNEL_PROBE_DELAY_MS = 800L
        val AVATAR_COLORS = intArrayOf(
            0xFF3478F6.toInt(), 0xFF8E6BFF.toInt(), 0xFF2FB59A.toInt(),
            0xFFE0703B.toInt(), 0xFFC94F7C.toInt(), 0xFF3F9AE0.toInt())
    }

    // ---------- theme (v2E) ----------

    /** The user's choice, not the system's: forced into the Resources here. */
    private fun wantsLightTheme(): Boolean =
        getSharedPreferences("relaydesk", MODE_PRIVATE)
            .getString("theme", "dark") == "light"

    override fun attachBaseContext(newBase: Context) {
        val light = newBase.getSharedPreferences("relaydesk", MODE_PRIVATE)
            .getString("theme", "dark") == "light"
        val cfg = Configuration(newBase.resources.configuration)
        cfg.uiMode = (cfg.uiMode and Configuration.UI_MODE_NIGHT_MASK.inv()) or
            (if (light) Configuration.UI_MODE_NIGHT_NO else Configuration.UI_MODE_NIGHT_YES)
        super.attachBaseContext(newBase.createConfigurationContext(cfg))
    }

    /** A theme switch recreates the Activity: land back in the same chat. */
    private fun restoreAfterRecreate() {
        val peer = prefs.getString("restore_peer", "").orEmpty()
        val group = prefs.getString("restore_group", "").orEmpty()
        if (peer.isEmpty() && group.isEmpty()) return
        prefs.edit().remove("restore_peer").remove("restore_group").apply()
        if (group.isNotEmpty()) {
            store.group(group)?.let { openGroupChat(it) }
        } else {
            store.devices().firstOrNull { it.optString("fingerprint") == peer }
                ?.let { openChat(it) }
        }
    }

    private fun switchTheme(light: Boolean) {
        prefs.edit()
            .putString("theme", if (light) "light" else "dark")
            .putString("restore_peer", currentPeer?.optString("fingerprint").orEmpty())
            .putString("restore_group", currentGroup?.optString("id").orEmpty())
            .apply()
        recreate()
    }

    /** Destructive confirms read as dangerous, not as a normal primary action. */
    private fun AlertDialog.danger(): AlertDialog = apply {
        getButton(AlertDialog.BUTTON_POSITIVE)?.setTextColor(getColor(R.color.danger))
    }

    private fun dlgTheme(): Int = if (wantsLightTheme())
        R.style.Theme_RelayDesk_Dialog_Light
    else R.style.Theme_RelayDesk_Dialog

    override fun onCreate(savedInstanceState: Bundle?) {
        setTheme(if (wantsLightTheme()) R.style.Theme_RelayDesk_Light else R.style.Theme_RelayDesk)
        super.onCreate(savedInstanceState)
        prefs = getSharedPreferences("relaydesk", MODE_PRIVATE)
        store = Store(this)
        fingerprint = Identity.fingerprint(this)
        alias = Identity.alias(this)
        installSigning()
        buildUi()
        restoreAfterRecreate()
        RelayService.start(this)
        if (android.os.Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) !=
            PackageManager.PERMISSION_GRANTED) {
            requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 7)
        }
        handleDeepLink(intent)
    }

    /**
     * 装好签名上下文：发给**有共享密钥的 peer** 的请求带 HMAC 头，旧配对不带。
     * RelayService 也会装同一份（服务先起时 Activity 还没 onCreate），幂等。
     */
    private fun installSigning() {
        ChannelClient.signing = object : ChannelClient.Signing {
            override fun myFingerprint(): String = fingerprint
            override fun secretFor(peerFp: String): String? = store.pairSecret(peerFp)
        }
    }

    override fun onStart() {
        super.onStart()
        Runtime.addListener(listener)
        Runtime.foregroundPeer = currentPeer?.optString("fingerprint")
        Runtime.foregroundGroup = currentGroup?.optString("id")
        refreshDevices()
        refreshGroups()
        refreshServiceState()
        mainHandler.postDelayed({ refreshServiceState() }, 600)
    }

    override fun onStop() {
        Runtime.removeListener(listener)
        Runtime.foregroundPeer = null
        Runtime.foregroundGroup = null
        super.onStop()
    }

    override fun onNewIntent(intent: Intent?) {
        super.onNewIntent(intent)
        if (intent != null) {
            setIntent(intent)
            handleDeepLink(intent)
        }
    }

    /** Notification taps arrive as `peer` (or `group`) extras and open that chat. */
    private fun handleDeepLink(intent: Intent?) {
        if (intent == null) return
        // 自动化/排障入口：`am start -e rdProbe gateway`
        // 只读地跑一次「模型网关测试补全」并把结果打进 logcat + toast。
        // 该机 HyperOS 禁止 adb 注入输入事件（INJECT_EVENTS 被拒、无 root），
        // 没有这个入口就无法在 CI/远程验证手机端网络代码。
        val probe = intent.getStringExtra("rdProbe")?.takeIf { it.isNotEmpty() }
        if (probe != null) {
            intent.removeExtra("rdProbe")
            when (probe) {
                "gateway" -> {
                    val base = prefs.getString("model_base", "").orEmpty()
                    val token = prefs.getString("model_token", "").orEmpty()
                    if (base.isEmpty()) {
                        android.util.Log.i("RelayDeskProbe", "gateway: 未配置 model_base")
                        toast("probe: 未配置网关")
                    } else {
                        Thread {
                            val models = fetchGatewayModels(base, token)
                            android.util.Log.i("RelayDeskProbe",
                                "models(${models.size}): ${models.take(6)}")
                            mainHandler.post {
                                toast("probe: 模型 ${models.size} 个")
                                testModelGateway(base, token)
                            }
                        }.start()
                    }
                }
                "models" -> {
                    val base = prefs.getString("model_base", "").orEmpty()
                    val token = prefs.getString("model_token", "").orEmpty()
                    Thread {
                        val models = fetchGatewayModels(base, token)
                        android.util.Log.i("RelayDeskProbe",
                            "models(${models.size}): $models")
                        mainHandler.post { toast("probe: 模型 ${models.size} 个") }
                    }.start()
                }
                // 界面自查入口：这台机器的输入注入经常被 ROM 拒（INJECT_EVENTS），
                // 于是「切到群聊页」「打开二维码」这类纯视觉状态只能靠别的手段到达。
                // 这两个 probe 让截图验证变成一条命令，不需要点屏幕。
                "groups" -> {
                    switchListMode(MODE_GROUPS)
                    android.util.Log.i("RelayDeskProbe", "groups tab")
                }
                "devices" -> {
                    switchListMode(MODE_DEVICES)
                    android.util.Log.i("RelayDeskProbe", "devices tab")
                }
                "qr" -> {
                    showQrDialog()
                    android.util.Log.i("RelayDeskProbe", "qr dialog")
                }
                "settings" -> {
                    openSettings()
                    android.util.Log.i("RelayDeskProbe", "settings: secrets=" +
                        store.pairSecretCount() + " legacy=" + store.legacyPairCount())
                }
                // 扫码配对全链路（不用相机、不用点屏）：把二维码 URI 直接喂进真实
                // 解析函数，省掉 QrScanActivity 与确认对话框。用法：
                //   am start -n com.relaydesk.app.debug/.MainActivity
                //     -e rdProbe pairscan -e uri 'relaydesk://pair?fp=..&ip=..&port=..&code=..&rd_secret=..'
                // URI 里的密钥只进内存/配对报文/db；日志只打形状（Secure.redact）。
                "pairscan" -> {
                    val uri = intent.getStringExtra("uri").orEmpty()
                    intent.removeExtra("uri")
                    if (uri.isEmpty()) {
                        android.util.Log.i("RelayDeskProbe", "pairscan: 缺少 uri")
                    } else {
                        handleScannedCode(uri, autoConfirm = true)
                    }
                }
                // 手机 -> 电脑的真实文件传输：不需要文件选择器，也不需要点屏幕。
                // 用法：am start ... -e rdProbe sendfile -e peer <指纹>
                "sendfile" -> {
                    val wantFp = intent.getStringExtra("peer").orEmpty()
                    intent.removeExtra("peer")
                    val peer = store.devices().firstOrNull {
                        it.optString("fingerprint") == wantFp
                    } ?: store.devices().firstOrNull {
                        it.optString("fingerprint").isNotEmpty() && isOnline(it)
                    }
                    if (peer == null) {
                        android.util.Log.i("RelayDeskProbe", "sendfile: 没有可发设备")
                    } else {
                        Thread {
                            val file = java.io.File(cacheDir,
                                "probe-${System.currentTimeMillis()}.txt")
                            file.writeText("relaydesk probe file\n")
                            sendCachedFileToPeer(file, file.name, "text/plain", peer)
                        }.start()
                    }
                }
                else -> android.util.Log.i("RelayDeskProbe", "未知 probe: $probe")
            }
            return
        }
        val peer = intent.getStringExtra("peer")?.takeIf { it.isNotEmpty() }
        val group = intent.getStringExtra("group")?.takeIf { it.isNotEmpty() }
        if (peer == null && group == null) return
        intent.removeExtra("peer")
        intent.removeExtra("group")
        if (group != null) {
            val g = store.group(group)
            if (g != null) openGroupChat(g) else toast("群聊暂不可用")
            return
        }
        val dev = store.devices().firstOrNull { it.optString("fingerprint") == peer }
        if (dev != null) openChat(dev) else toast("设备暂不可用，请先从列表打开")
    }

    // ---------- UI construction (framework views, dark theme) ----------

    private fun dp(v: Int): Int = (v * resources.displayMetrics.density).toInt()

    /**
     * 对话框里的单行输入框：与输入栏同一套观感（圆角面板、次要色 hint、16/12 内边距）。
     * 以前每个对话框各写一遍 setPadding/颜色，圆角和内边距互不相同。
     */
    private fun dialogField(hintText: String, initial: String = "",
                            enabled: Boolean = true): EditText =
        EditText(this).apply {
            hint = hintText
            setText(initial)
            setTextColor(getColor(R.color.textPrimary))
            setHintTextColor(getColor(R.color.textMuted))
            textSize = Type.BODY
            includeFontPadding = false
            setSingleLine()
            isEnabled = enabled
            background = outlined(getColor(R.color.bgBubbleIn),
                                  getColor(R.color.divider), dp(Radius.FIELD))
            setPadding(dp(Dp.LG), dp(12), dp(Dp.LG), dp(12))
        }

    /** 对话框内容区：统一 24/8 内边距，避免每个对话框各写一套。 */
    private fun dialogBody(vararg children: android.view.View): LinearLayout =
        LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(Dp.XL), dp(Dp.SM), dp(Dp.XL), 0)
            children.forEach { addView(it) }
        }

    private fun buildUi() {
        val wide = resources.configuration.smallestScreenWidthDp >= 600
        // Wide screens lose room to the chat pane, so the header tightens up.
        val iconPad = if (wide) dp(8) else dp(13)
        // 玻璃底：壁纸模糊层在最下面，屏幕/面板改成半透明色叠上去。
        val root = FrameLayout(this)
        Glass.install(this, root)

        // -- device list screen --
        listScreen = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Color.TRANSPARENT)
        }
        val listHeader = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(dp(16), dp(12), dp(12), dp(12))
            setBackgroundColor(getColor(R.color.bgHeader))
            gravity = Gravity.CENTER_VERTICAL
        }
        val brandColumn = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
        }
        brandColumn.addView(TextView(this).apply {
            text = "RelayDesk"
            setTextColor(getColor(R.color.textPrimary))
            textSize = if (wide) 19f else 22f
            setTypeface(typeface, Typeface.BOLD)
            maxLines = 1; ellipsize = android.text.TextUtils.TruncateAt.END
        })
        brandColumn.addView(TextView(this).apply {
            text = if (alias.isNotEmpty()) "本机 · $alias" else "本机"
            setTextColor(getColor(R.color.textMuted)); textSize = 11f
            setPadding(0, dp(2), 0, 0)
            maxLines = 1; ellipsize = android.text.TextUtils.TruncateAt.END
        })
        // Two taps in the header, the rest behind ⋮: five loose glyphs read as
        // clutter on a tablet.
        fun headerButton(glyph: String, size: Float, onClick: () -> Unit) =
            TextView(this).apply {
                text = glyph
                setTextColor(getColor(R.color.textPrimary))
                textSize = size
                gravity = Gravity.CENTER
                background = tappable(getColor(R.color.iconBg), dp(10))
                layoutParams = LinearLayout.LayoutParams(dp(36), dp(36)).apply {
                    leftMargin = dp(6)
                }
                setOnClickListener { onClick() }
            }
        val refresh = headerButton("↻", 19f) { triggerRefresh() }
        refresh.contentDescription = "重新发现设备"
        val add = headerButton("＋", 20f) {
            // 无障碍：字形按钮必须给文字标签，否则读屏只念符号。
            if (listMode == MODE_GROUPS) createGroupDialog() else manualAddDialog()
        }
        val more = headerButton("⋮", 19f) { showHeaderMenu() }
        more.contentDescription = "更多操作"
        headerMore = more
        add.contentDescription = "添加设备或群聊"
        listHeader.addView(brandColumn)
        listHeader.addView(refresh)
        listHeader.addView(add)
        listHeader.addView(more)

        tabDevices = TextView(this).apply {
            gravity = Gravity.CENTER
            setPadding(dp(18), dp(6), dp(18), dp(6))
        }
        tabGroups = TextView(this).apply {
            gravity = Gravity.CENTER
            setPadding(dp(18), dp(6), dp(18), dp(6))
        }
        tabDevices.setOnClickListener { switchListMode(MODE_DEVICES) }
        tabGroups.setOnClickListener { switchListMode(MODE_GROUPS) }
        val tabRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(16), 0, dp(16), dp(10))
            setBackgroundColor(getColor(R.color.bgHeader))
        }
        val segmented = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            background = roundRect(getColor(R.color.chipBg), dp(11))
            setPadding(dp(3), dp(3), dp(3), dp(3))
        }
        segmented.addView(tabDevices)
        segmented.addView(tabGroups)
        tabRow.addView(segmented)

        devicesAdapter = DeviceAdapter()
        groupsAdapter = GroupAdapter()
        deviceList = ListView(this).apply {
            adapter = devicesAdapter
            divider = null
            setPadding(dp(8), dp(2), dp(8), dp(8))
            clipToPadding = false
        }
        deviceList.setOnItemClickListener { _, _, position, _ ->
            if (listMode == MODE_GROUPS) {
                groupsAdapter.item(position)?.let { openGroupChat(it) }
            } else {
                devicesAdapter.item(position)?.let { openChat(it) }
            }
        }
        deviceList.setOnItemLongClickListener { _, _, position, _ ->
            showConversationMenu(position)
            true
        }
        // Pull-to-refresh without an AndroidX dependency: a downward drag at
        // the top of the list re-announces and reloads.
        var pullStartY = -1f
        deviceList.setOnTouchListener { _, e ->
            when (e.actionMasked) {
                android.view.MotionEvent.ACTION_DOWN ->
                    pullStartY = if (deviceList.firstVisiblePosition == 0 &&
                        deviceList.childCount > 0) e.rawY else -1f
                android.view.MotionEvent.ACTION_UP,
                android.view.MotionEvent.ACTION_CANCEL -> {
                    if (pullStartY >= 0 && e.rawY - pullStartY > dp(72)) {
                        triggerRefresh()
                    }
                    pullStartY = -1f
                }
            }
            false
        }
        emptyTitle = TextView(this).apply {
            setTextColor(getColor(R.color.textPrimary))
            textSize = Type.TITLE
            gravity = Gravity.CENTER
            setTypeface(typeface, Typeface.BOLD)
            includeFontPadding = false
        }
        emptyHint = TextView(this).apply {
            setTextColor(getColor(R.color.textMuted))
            textSize = Type.PREVIEW
            gravity = Gravity.CENTER
            setLineSpacing(dp(4).toFloat(), 1f)
            setPadding(dp(Dp.XL), dp(Dp.SM), dp(Dp.XL), 0)
            includeFontPadding = false
        }
        emptyView = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            addView(TextView(this@MainActivity).apply {
                text = "◎"
                setTextColor(getColor(R.color.accent))
                textSize = 28f
                gravity = Gravity.CENTER
                includeFontPadding = false
                // 空心圆环而不是实心块：空状态该轻，不该像一张卡片。
                background = ring(getColor(R.color.iconBg), getColor(R.color.divider), 1)
                layoutParams = LinearLayout.LayoutParams(dp(72), dp(72))
            })
            addView(emptyTitle, LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT).apply { topMargin = dp(Dp.LG) })
            addView(emptyHint)
            visibility = View.GONE
        }
        val listContainer = FrameLayout(this)
        listContainer.addView(deviceList, FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        listContainer.addView(emptyView, FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT,
            Gravity.CENTER))

        serviceState = TextView(this).apply {
            text = "后台服务启动中…"
            setTextColor(getColor(R.color.chipText)); textSize = 11f
            gravity = Gravity.CENTER
            setPadding(dp(12), dp(6), dp(12), dp(6))
            background = roundRect(getColor(R.color.chipBg), dp(9))
        }
        val footer = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER
            setPadding(dp(16), dp(2), dp(16), dp(12))
            addView(serviceState)
        }
        listScreen.addView(listHeader)
        listScreen.addView(tabRow)
        listScreen.addView(listContainer,
            LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f))
        listScreen.addView(footer)

        // -- chat screen --
        chatScreen = LinearLayout(this).apply {
            setBackgroundColor(Color.TRANSPARENT)
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(getColor(R.color.bg))
            visibility = View.GONE
        }
        val chatHeader = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(dp(Dp.SM), dp(10), dp(Dp.MD), dp(10))
            setBackgroundColor(getColor(R.color.bgHeader))
            gravity = Gravity.CENTER_VERTICAL
            minimumHeight = dp(60)
        }
        val back = TextView(this).apply {
            text = "‹"
            setTextColor(getColor(R.color.textPrimary))
            textSize = 26f
            gravity = Gravity.CENTER
            includeFontPadding = false
            background = roundRect(getColor(R.color.iconBg), dp(Radius.CIRCLE))
            layoutParams = LinearLayout.LayoutParams(dp(40), dp(40)).apply {
                rightMargin = dp(Dp.SM)
            }
        }
        back.contentDescription = "返回"
        back.setOnClickListener { closeChat() }
        // 顶栏头像与列表里的头像同源同形，进出会话时视觉是连续的。
        chatAvatar = TextView(this).apply {
            text = "?"
            textSize = 16f
            setTextColor(Color.WHITE)
            setTypeface(typeface, Typeface.BOLD)
            gravity = Gravity.CENTER
            includeFontPadding = false
            background = circle(getColor(R.color.accent))
            layoutParams = LinearLayout.LayoutParams(dp(40), dp(40)).apply {
                rightMargin = dp(10)
            }
        }
        val titles = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
        }
        chatTitle = TextView(this).apply {
            setTextColor(getColor(R.color.textPrimary))
            textSize = 16.5f
            setTypeface(typeface, Typeface.BOLD)
            maxLines = 1
            ellipsize = android.text.TextUtils.TruncateAt.END
            includeFontPadding = false
        }
        chatSubtitle = TextView(this).apply {
            setTextColor(getColor(R.color.textMuted))
            textSize = Type.META + 0.5f
            maxLines = 1
            ellipsize = android.text.TextUtils.TruncateAt.END
            setPadding(0, dp(2), 0, 0)
            includeFontPadding = false
        }
        titles.addView(chatTitle); titles.addView(chatSubtitle)
        // Tapping the title opens group management (rename / members / leave).
        titles.setOnClickListener {
            if (currentGroup != null) groupManageDialog() else toast("单聊没有群设置")
        }
        pairButton = Button(this).apply {
            text = "配对"
            textSize = 12.5f
            setTextColor(getColor(R.color.textOnAccent))
            backgroundTintList = android.content.res.ColorStateList.valueOf(
                getColor(R.color.accent))
            setPadding(dp(14), 0, dp(14), 0)
            minHeight = 0
            minimumHeight = 0
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, dp(32))
        }
        pairButton.setOnClickListener { pairCurrent() }
        val searchToggle = TextView(this).apply {
            text = "⌕"
            setTextColor(getColor(R.color.textPrimary))
            textSize = 19f
            gravity = Gravity.CENTER
            includeFontPadding = false
            background = roundRect(getColor(R.color.iconBg), dp(Radius.CIRCLE))
            layoutParams = LinearLayout.LayoutParams(dp(40), dp(40)).apply {
                leftMargin = dp(Dp.SM)
            }
        }
        searchToggle.contentDescription = "搜索聊天记录"
        searchToggle.setOnClickListener { toggleSearch() }
        chatHeader.addView(back)
        chatHeader.addView(chatAvatar)
        chatHeader.addView(titles)
        chatHeader.addView(searchToggle)
        chatHeader.addView(pairButton)

        transferState = TextView(this).apply {
            setTextColor(getColor(R.color.accent)); textSize = 12f
            setPadding(dp(16), dp(6), dp(16), dp(6))
            setBackgroundColor(getColor(R.color.bgPanel))
            visibility = View.GONE
        }

        messagesAdapter = MessageAdapter()
        messageList = ListView(this).apply {
            adapter = messagesAdapter
            divider = null
            setPadding(dp(10), dp(10), dp(10), dp(6))
            clipToPadding = false
            setStackFromBottom(true)
            transcriptMode = ListView.TRANSCRIPT_MODE_NORMAL
        }
        val composer = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(dp(Dp.SM), dp(Dp.SM), dp(Dp.SM), dp(Dp.MD))
            setBackgroundColor(getColor(R.color.bgPanel))
            gravity = Gravity.BOTTOM or Gravity.CENTER_VERTICAL
        }
        val attach = TextView(this).apply {
            text = "＋"
            setTextColor(getColor(R.color.textMuted))
            textSize = 22f
            gravity = Gravity.CENTER
            includeFontPadding = false
            background = roundRect(getColor(R.color.chipBg), dp(Radius.CIRCLE))
            layoutParams = LinearLayout.LayoutParams(dp(Dp.TOUCH), dp(Dp.TOUCH)).apply {
                rightMargin = dp(Dp.SM)
            }
        }
        attachButton = attach
        attach.contentDescription = "发送文件或图片"
        attach.setOnClickListener { attachFile() }
        inputEdit = EditText(this).apply {
            hint = "输入消息"; setHintTextColor(getColor(R.color.textMuted))
            setTextColor(getColor(R.color.textPrimary))
            background = outlined(getColor(R.color.bgBubbleIn),
                                  getColor(R.color.divider), dp(Radius.FIELD))
            setPadding(dp(Dp.LG), dp(10), dp(Dp.LG), dp(10))
            textSize = Type.BODY
            includeFontPadding = false
            minHeight = dp(Dp.TOUCH)
            maxLines = 5
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
        }
        // 圆形发送键：文字按钮在这个宽度里永远显得笨重，图标键留出更多输入空间。
        sendButton = TextView(this).apply {
            text = "↑"
            textSize = 20f
            setTextColor(getColor(R.color.textOnAccent))
            gravity = Gravity.CENTER
            includeFontPadding = false
            background = circle(getColor(R.color.accent))
            layoutParams = LinearLayout.LayoutParams(dp(Dp.TOUCH), dp(Dp.TOUCH)).apply {
                leftMargin = dp(Dp.SM)
            }
            contentDescription = "发送"
            setOnClickListener { sendText() }
        }
        atButton = TextView(this).apply {
            text = "@"; setTextColor(getColor(R.color.textMuted)); textSize = 18f
            setPadding(dp(10), dp(12), dp(2), dp(12))
            visibility = View.GONE
        }
        atButton.setOnClickListener { showMentionPicker() }
        composer.addView(attach)
        composer.addView(atButton)
        composer.addView(inputEdit)
        composer.addView(sendButton)

        // -- in-conversation search bar (v2D), hidden until ⌕ is tapped --
        searchRow = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(14), dp(4), dp(10), dp(4))
            setBackgroundColor(getColor(R.color.bgPanel))
            visibility = View.GONE
        }
        searchEdit = EditText(this).apply {
            hint = "搜索聊天记录与文件名"
            setHintTextColor(getColor(R.color.textMuted))
            setTextColor(getColor(R.color.textPrimary)); setSingleLine(); textSize = 14f
            background = null
            setPadding(0, dp(8), dp(8), dp(8))
            layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
        }
        searchEdit.addTextChangedListener(object : android.text.TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
            override fun onTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
            override fun afterTextChanged(s: android.text.Editable?) {
                messageQuery = s?.toString().orEmpty()
                refreshMessages()
            }
        })
        searchCount = TextView(this).apply {
            setTextColor(getColor(R.color.textMuted)); textSize = 11f
            setPadding(dp(4), 0, dp(8), 0)
        }
        val searchClose = TextView(this).apply {
            text = "✕"; setTextColor(getColor(R.color.textMuted)); textSize = 16f
            setPadding(dp(14), dp(12), dp(14), dp(12))
        }
        searchClose.setOnClickListener { toggleSearch() }
        searchRow.addView(searchEdit)
        searchRow.addView(searchCount)
        searchRow.addView(searchClose)

        chatScreen.addView(chatHeader)
        chatScreen.addView(View(this).apply {
            setBackgroundColor(getColor(R.color.divider))
        }, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 1))
        chatScreen.addView(transferState)
        chatScreen.addView(searchRow)
        chatScreen.addView(messageList,
            LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f))
        chatScreen.addView(composer)

        // -- settings screen (v2D) --
        settingsScreen = LinearLayout(this).apply {
            setBackgroundColor(Color.TRANSPARENT)
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(getColor(R.color.bg))
            visibility = View.GONE
        }
        val settingsHeader = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(dp(8), dp(12), dp(16), dp(12))
            setBackgroundColor(getColor(R.color.bgHeader))
            gravity = Gravity.CENTER_VERTICAL
        }
        settingsHeader.addView(TextView(this).apply {
            text = "‹"; setTextColor(getColor(R.color.textPrimary)); textSize = 26f
            setPadding(dp(12), dp(2), dp(14), dp(2))
            setOnClickListener { closeSettings() }
        })
        settingsHeader.addView(TextView(this).apply {
            text = "设置"; setTextColor(getColor(R.color.textPrimary)); textSize = 17f
            setTypeface(typeface, Typeface.BOLD)
        })
        settingsBody = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(14), dp(2), dp(14), dp(28))
        }
        settingsScreen.addView(settingsHeader)
        settingsScreen.addView(ScrollView(this).apply {
            isFillViewport = true
            addView(settingsBody)
        }, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f))

        root.addView(listScreen, FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        root.addView(chatScreen, FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        paneHint = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            addView(TextView(this@MainActivity).apply {
                text = "✉"
                setTextColor(getColor(R.color.accent)); textSize = 30f
                gravity = Gravity.CENTER
                background = circle(getColor(R.color.iconBg))
                layoutParams = LinearLayout.LayoutParams(dp(84), dp(84))
            })
            addView(TextView(this@MainActivity).apply {
                text = "选择一个会话开始"
                setTextColor(getColor(R.color.textPrimary)); textSize = 16f
                setTypeface(typeface, Typeface.BOLD)
                gravity = Gravity.CENTER
                setPadding(0, dp(16), 0, 0)
            })
            addView(TextView(this@MainActivity).apply {
                text = "点左侧的设备或群聊即可开始对话\n两台机器连上同一 Wi-Fi 后会自动出现在列表里"
                setTextColor(getColor(R.color.textMuted)); textSize = 12.5f
                gravity = Gravity.CENTER
                setLineSpacing(dp(4).toFloat(), 1f)
                setPadding(dp(24), dp(8), dp(24), 0)
            })
            visibility = View.GONE
        }
        root.addView(paneHint, FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        paneDivider = View(this).apply { setBackgroundColor(getColor(R.color.divider)) }
        root.addView(paneDivider, FrameLayout.LayoutParams(
            dp(1), ViewGroup.LayoutParams.MATCH_PARENT))
        root.addView(settingsScreen, FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        setContentView(root)
        updateTabStyles()
        applyShell()
    }

    /** Overflow for the actions that do not deserve permanent header space. */
    private fun showHeaderMenu() {
        val menu = android.widget.PopupMenu(this, headerMore)
        menu.menu.add(0, 1, 0, "扫码配对")
        menu.menu.add(0, 2, 1, "全部标为已读")
        menu.menu.add(0, 3, 2, "添加设备（手动）")
        menu.menu.add(0, 4, 3, "设置")
        menu.setOnMenuItemClickListener { item ->
            when (item.itemId) {
                1 -> showQrDialog()
                2 -> markAllRead()
                3 -> manualAddDialog()
                4 -> openSettings()
            }
            true
        }
        menu.show()
    }

    /**
     * ≥600dp shows the list and the chat side by side; narrower keeps the
     * one-screen-at-a-time stack. Margins on a FrameLayout keep both screens
     * laid out exactly once, so rotation only re-measures (v2E).
     */
    private fun applyShell() {
        val wide = resources.configuration.smallestScreenWidthDp >= 600
        dualPane = wide
        val width = resources.displayMetrics.widthPixels
        // A 360dp list keeps the header on one line; the chat takes the rest.
        val listWidth = if (wide) minOf(dp(380), (width * 0.46f).toInt()) else 0
        (listScreen.layoutParams as FrameLayout.LayoutParams).rightMargin =
            if (wide) width - listWidth else 0
        (chatScreen.layoutParams as FrameLayout.LayoutParams).leftMargin = listWidth
        (paneHint.layoutParams as FrameLayout.LayoutParams).leftMargin = listWidth
        (paneDivider.layoutParams as FrameLayout.LayoutParams).leftMargin = listWidth
        paneDivider.visibility = if (wide) View.VISIBLE else View.GONE
        listScreen.visibility = View.VISIBLE
        val hasChat = hasChatTarget()
        if (wide) {
            chatScreen.visibility = if (hasChat) View.VISIBLE else View.GONE
            paneHint.visibility = if (hasChat) View.GONE else View.VISIBLE
        } else {
            paneHint.visibility = View.GONE
        }
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        applyShell()
    }

    private fun roundRect(color: Int, radiusPx: Int): android.graphics.drawable.GradientDrawable =
        android.graphics.drawable.GradientDrawable().apply {
            setColor(color); cornerRadius = radiusPx.toFloat()
        }

    private fun circle(color: Int): android.graphics.drawable.GradientDrawable =
        android.graphics.drawable.GradientDrawable().apply {
            shape = android.graphics.drawable.GradientDrawable.OVAL
            setColor(color)
        }

    /** Rounded fill that reacts to touches; used for every tappable chip. */
    private fun tappable(fill: Int, radiusPx: Int): android.graphics.drawable.Drawable =
        android.graphics.drawable.RippleDrawable(
            android.content.res.ColorStateList.valueOf(rippleColor()),
            roundRect(fill, radiusPx), null)

    /** Rounded fill with a hairline outline — cards, chips, the composer. */
    private fun outlined(fill: Int, stroke: Int, radiusPx: Int, widthPx: Int = dp(1)):
        android.graphics.drawable.GradientDrawable =
        android.graphics.drawable.GradientDrawable().apply {
            setColor(fill)
            cornerRadius = radiusPx.toFloat()
            setStroke(widthPx, stroke)
        }

    private fun rippleColor(): Int =
        if (wantsLightTheme()) 0x1A000000 else 0x24FFFFFF

    private fun toast(text: String) =
        Toast.makeText(this, text, Toast.LENGTH_SHORT).show()

    // ---------- runtime events ----------

    private fun onRuntimeEvent(event: String, payload: Any?) {
        when (event) {
            // 服务刚绑定好端口（或重启）：设置页若开着，立刻按最新状态重画，
            // 不用等下一次轮询——冷启动时服务比设置页晚一步是常态。
            "service" -> {
                refreshServiceState()
                if (::settingsScreen.isInitialized &&
                    settingsScreen.visibility == View.VISIBLE) {
                    renderChannelRows()
                    if (!channelIsListening() && channelProbeListening == null) {
                        verifyChannelState()
                    }
                }
            }
            "devices" -> {
                remapCurrentPeer()
                refreshDevices()
                refreshServiceState()
                syncChatHeader()
            }
            "groups" -> {
                refreshGroups()
                refreshServiceState()
                syncChatHeader()
            }
            "groupSync" -> {
                // Name / member list changed on a peer: re-read before redrawing.
                refreshGroups()
                syncChatHeader()
                refreshMessages()
                syncEmptyState()
                refreshGroupDialogIfOpen()
            }
            "messages" -> {
                val key = payload as? String
                if (key != null && currentGroup?.optString("id") == key) {
                    markGroupRead(key)
                    refreshMessages()
                    refreshGroups()
                } else if (key != null && currentPeer?.optString("fingerprint") == key) {
                    markRead(key)
                    refreshMessages()
                    refreshDevices()
                }
            }
            "fileProgress" -> {
                val p = payload as? JSONObject ?: return
                val rid = p.optString("rid")
                live[rid] = p
                if (p.optString("from") == currentPeer?.optString("fingerprint")) {
                    showTransfer(p)
                    refreshMessages()
                } else if (!p.optBoolean("done")) {
                    showTransfer(p)
                }
                if (p.optBoolean("done")) {
                    mainHandler.postDelayed({ hideTransfer(rid) }, 1500)
                }
            }
            "filePending" -> {
                val name = (payload as? JSONObject)?.optString("name") ?: "文件"
                toast("正在接收 $name")
            }
            "pairRequest" -> showPairDialog(payload as? Runtime.PairPrompt)
            "pairTimeout" -> {
                pairDialog?.dismiss()
                pairDialog = null
                toast("配对请求已超时，请对方重新发起")
            }
            "error" -> toast(payload as? String ?: "设备通道异常")
        }
    }

    private fun triggerRefresh() {
        Runtime.service?.announceNow()
        refreshDevices()
        toast("正在重新发现附近设备")
    }

    /** 列表页状态条：同样分开说「服务在」「端口在听」。 */
    private fun refreshServiceState() {
        serviceState.text = when {
            Runtime.channelListening && Runtime.servicePort > 0 ->
                "后台接收已开启 · 端口 ${Runtime.servicePort} · 退出界面仍可收消息"
            Runtime.channelListening ->
                "后台接收已开启 · 退出界面仍可收消息"
            Runtime.serviceRunning ->
                "后台接收已开启，但端口未监听 — 进设置点「监听端口」重试"
            else -> "后台服务启动中…"
        }
    }

    // ---------- device list ----------

    private fun refreshDevices() {
        val items = dedupeDevices(store.devices())
        devicesAdapter.reload(items)
        if (listMode == MODE_DEVICES) {
            deviceList.adapter = devicesAdapter
            emptyTitle.text = "还没有发现设备"
            emptyHint.text = "让两台机器连上同一个 Wi-Fi，\n点右上角 ↻ 重新发现，或用 ＋ 手动添加地址"
            emptyView.visibility = if (items.isEmpty()) View.VISIBLE else View.GONE
            deviceList.visibility = if (items.isEmpty()) View.GONE else View.VISIBLE
        }
        updateTabStyles()
    }

    private fun refreshGroups() {
        val items = store.groups()
        groupsAdapter.reload(items)
        if (listMode == MODE_GROUPS) {
            deviceList.adapter = groupsAdapter
            emptyTitle.text = "还没有群聊"
            emptyHint.text = "点右上角 ＋ 选择已配对的设备建群，\n群名与成员会自动同步到每台成员设备"
            emptyView.visibility = if (items.isEmpty()) View.VISIBLE else View.GONE
            deviceList.visibility = if (items.isEmpty()) View.GONE else View.VISIBLE
        }
        updateTabStyles()
    }

    private fun switchListMode(mode: String) {
        listMode = mode
        updateTabStyles()
        if (mode == MODE_GROUPS) refreshGroups() else refreshDevices()
        syncEmptyState()
    }

    private fun updateTabStyles() {
        val active = getColor(R.color.textPrimary)
        val idle = getColor(R.color.textMuted)
        val devOn = listMode == MODE_DEVICES
        val devCount = devicesAdapter.getCount()
        val grpCount = groupsAdapter.getCount()
        tabDevices.text = if (devCount > 0) "设备 $devCount" else "设备"
        tabGroups.text = if (grpCount > 0) "群聊 $grpCount" else "群聊"
        tabDevices.setTextColor(if (devOn) active else idle)
        tabGroups.setTextColor(if (devOn) idle else active)
        tabDevices.setTypeface(Typeface.DEFAULT,
            if (devOn) Typeface.BOLD else Typeface.NORMAL)
        tabGroups.setTypeface(Typeface.DEFAULT,
            if (devOn) Typeface.NORMAL else Typeface.BOLD)
        tabDevices.textSize = 13.5f
        tabGroups.textSize = 13.5f
        tabDevices.background =
            if (devOn) tappable(getColor(R.color.bgElevated), dp(9)) else null
        tabGroups.background =
            if (devOn) null else tappable(getColor(R.color.bgElevated), dp(9))
    }

    /** The active adapter decides whether the empty hint shows. */
    private fun syncEmptyState() {
        val count = if (listMode == MODE_GROUPS) groupsAdapter.getCount()
                    else devicesAdapter.getCount()
        emptyView.visibility = if (count == 0) View.VISIBLE else View.GONE
        deviceList.visibility = if (count == 0) View.GONE else View.VISIBLE
    }

    /**
     * The desktop keeps its fingerprint in prefs; a reset state dir mints a new
     * uuid with the same alias and IP. Show one row per real machine: online
     * first, then paired, then freshest seenAt.
     */
    private fun dedupeDevices(all: List<JSONObject>): List<JSONObject> {
        val best = LinkedHashMap<String, JSONObject>()
        val loose = mutableListOf<JSONObject>()
        for (dev in all) {
            val ip = dev.optString("ip")
            val alias = dev.optString("alias").lowercase()
            if (ip.isEmpty() || alias.isEmpty()) { loose += dev; continue }
            // 端口必须进 key。同一台机器上官方 Flix 占 8891、RelayDesk 占 18991，
            // 两者的默认别名都是机器名；只按 alias|ip 去重会把它们合成一条，
            // 用户点那条发消息就发给了另一个产品，RelayDesk 永远收不到。
            val key = "$alias|$ip|${dev.optInt("port")}"
            val cur = best[key]
            best[key] = if (cur == null || preferred(dev, cur)) dev else cur
        }
        // A pin belongs to the machine, not to the fingerprint it had when it
        // was set: after an identity reset the surviving row is the *other*
        // uuid, and the pin would otherwise vanish from the list (v2D).
        for (dev in best.values + loose) {
            val pinned = machineRows(dev, all).any { isPinnedPeer(it.optString("fingerprint")) }
            dev.put("pinned", if (pinned) 1 else 0)
        }
        // 同一地址若有一台设备在线，其它同地址的**离线**行都是被取代的旧身份
        // （换过 state 目录、历史测试数据）。留着它们，界面上就是一串同名设备，
        // 点到离线那条只会发送失败。与桌面端 config.visible_devices() 同一规则。
        var shown = best.values + loose
        val onlineIps = shown.filter { isOnline(it) }
            .map { it.optString("ip") }.filter { it.isNotEmpty() }.toSet()
        if (onlineIps.isNotEmpty()) {
            shown = shown.filter { isOnline(it) || it.optString("ip") !in onlineIps }
        }
        return shown.sortedWith(
            compareBy<JSONObject> { !(it.optInt("pinned") > 0) }
                .thenBy { it.optString("alias").lowercase() })
    }

    /** Same machine, possibly under several fingerprints (alias + IP). */
    private fun machineRows(dev: JSONObject, all: List<JSONObject>): List<JSONObject> {
        val ip = dev.optString("ip")
        val alias = dev.optString("alias").lowercase()
        val fp = dev.optString("fingerprint")
        if (ip.isEmpty() || alias.isEmpty())
            return all.filter { it.optString("fingerprint") == fp }
        return all.filter {
            it.optString("fingerprint") == fp ||
                (it.optString("ip") == ip && it.optString("alias").lowercase() == alias)
        }
    }

    private fun preferred(a: JSONObject, b: JSONObject): Boolean {
        val oa = isOnline(a); val ob = isOnline(b)
        if (oa != ob) return oa
        val pa = store.isPaired(a.optString("fingerprint"))
        val pb = store.isPaired(b.optString("fingerprint"))
        if (pa != pb) return pa
        return a.optLong("seenAt") > b.optLong("seenAt")
    }

    private fun isOnline(dev: JSONObject): Boolean {
        val seen = dev.optLong("seenAt", 0L)
        return seen > 0 && System.currentTimeMillis() - seen in 0..ONLINE_TTL_MS
    }

    private fun seenText(dev: JSONObject): String {
        val seen = dev.optLong("seenAt", 0L)
        if (seen <= 0) return "未在线"
        val d = System.currentTimeMillis() - seen
        return when {
            d < 60_000 -> "刚刚在线"
            d < 3_600_000 -> "${d / 60_000} 分钟前"
            d < 86_400_000 -> "${d / 3_600_000} 小时前"
            else -> dayFormat.format(Date(seen))
        }
    }

    private fun avatarColor(fp: String): Int =
        AVATAR_COLORS[(fp.hashCode().toLong() and 0x7FFFFFFF).toInt() % AVATAR_COLORS.size]

    private inner class DeviceAdapter : BaseAdapter() {
        private var items: List<JSONObject> = emptyList()
        fun reload(list: List<JSONObject>) { items = list; notifyDataSetChanged() }
        fun item(position: Int): JSONObject? = items.getOrNull(position)
        override fun getCount() = items.size
        override fun getItem(position: Int) = items[position]
        override fun getItemId(position: Int) = position.toLong()

        override fun getView(position: Int, convertView: View?, parent: ViewGroup): View {
            val dev = items[position]
            val fp = dev.optString("fingerprint")
            val name = dev.optString("alias").ifEmpty { fp.take(8) }

            val selected = dualPane && currentPeer?.optString("fingerprint") == fp
            val row = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                background = if (selected)
                    outlined(getColor(R.color.selectedBg), getColor(R.color.accent),
                             dp(Radius.CARD), dp(2))
                else
                    roundRect(getColor(R.color.bgPanel), dp(Radius.CARD))
                setPadding(dp(Dp.MD), dp(Dp.MD), dp(Dp.MD), dp(Dp.MD))
                gravity = Gravity.CENTER_VERTICAL
                minimumHeight = dp(Dp.ROW_MIN)
                layoutParams = AbsParams(ViewGroup.LayoutParams.WRAP_CONTENT, dp(Dp.SM))
            }
            val online = isOnline(dev)
            // 头像：在线时加一圈强调色，离线时压暗，比多一行文字更快读出来。
            val avatar = label(name.take(1).uppercase(), 17f, Color.WHITE, bold = true,
                               gravity = Gravity.CENTER).apply {
                background = if (online)
                    ring(avatarColor(fp), getColor(R.color.online))
                else
                    circle(avatarColor(fp))
                alpha = if (online) 1f else 0.55f
                layoutParams = LinearLayout.LayoutParams(dp(44), dp(44))
            }
            row.addView(avatar)

            val textColumn = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.VERTICAL
                setPadding(dp(Dp.MD), 0, dp(Dp.SM), 0)
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
            }
            val titleRow = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
            }
            titleRow.addView(label(name, Type.TITLE, getColor(R.color.textPrimary),
                                   bold = true).apply {
                // 长别名要给端口 chip 让位，否则 chip 被挤出屏幕。
                maxWidth = dp(150)
            })
            // 同一台机器常见两行（Flix / RelayDesk），端口是唯一可靠的区分，必须露出来。
            val ownPorts = store.devices()
                .filter { it.optString("ip") == dev.optString("ip") }
                .map { it.optInt("port") }.filter { it > 0 }.distinct()
            if (ownPorts.size > 1 && dev.optInt("port") > 0) {
                titleRow.addView(View(this@MainActivity).apply {
                    layoutParams = LinearLayout.LayoutParams(dp(6), 1)
                })
                titleRow.addView(chip(":${dev.optInt("port")}",
                                      getColor(R.color.chipText), getColor(R.color.chipBg)))
            }
            if (dev.optInt("pinned") > 0) {
                titleRow.addView(View(this@MainActivity).apply {
                    layoutParams = LinearLayout.LayoutParams(dp(6), 1)
                })
                titleRow.addView(chip("置顶", getColor(R.color.accent),
                                      getColor(R.color.selectedBg)))
            }
            // 未配对才是需要提醒的状态；「已配对」是常态，不该占视觉位置。
            if (!store.isPaired(fp)) {
                titleRow.addView(View(this@MainActivity).apply {
                    layoutParams = LinearLayout.LayoutParams(dp(6), 1)
                })
                titleRow.addView(chip("未配对", getColor(R.color.danger),
                                      getColor(R.color.chipBg)))
            }
            textColumn.addView(titleRow)

            val last = store.lastMessage(fp)
            textColumn.addView(label(previewText(last), Type.PREVIEW,
                                     getColor(R.color.chipText)).apply {
                setPadding(0, dp(Dp.XS), 0, 0)
            })
            // 一行说清「在不在线 · 什么系统 · 哪个端口」，端口在有歧义时才有意义。
            val metaBits = mutableListOf(statusTextAt(dev))
            dev.optString("os").takeIf { it.isNotEmpty() }?.let {
                metaBits += if (it == "windows") "Windows" else if (it == "android") "Android" else it
            }
            dev.optString("ip").takeIf { it.isNotEmpty() }?.let { ip ->
                val port = dev.optInt("port")
                metaBits += if (port > 0) "$ip:$port" else ip
            }
            textColumn.addView(label(metaBits.joinToString(" · "), Type.META,
                                     getColor(R.color.textMuted)).apply {
                setPadding(0, dp(3), 0, 0)
            })
            row.addView(textColumn)

            val rightColumn = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.VERTICAL
                gravity = Gravity.END
                minimumWidth = dp(48)
            }
            val lastTime = last?.optLong("time", 0L) ?: 0L
            // 时间不能被 ellipsize 掉：右列被标题+chip 挤窄时会变成「13…」。
            // 单行不省略 + 给列一个最小宽度，短时间字符串就总能完整显示。
            rightColumn.addView(TextView(this@MainActivity).apply {
                text = if (lastTime > 0) shortTime(lastTime) else seenText(dev)
                textSize = Type.META
                setTextColor(getColor(R.color.textMuted))
                gravity = Gravity.END
                maxLines = 1
                ellipsize = null
                includeFontPadding = false
            })
            val lastRead = prefs.getLong("lastread_$fp", 0L)
            val unread = store.unreadCount(fp, lastRead)
            if (unread > 0) {
                rightColumn.addView(label(
                    if (unread > 99) "99+" else unread.toString(),
                    Type.MICRO, getColor(R.color.textOnAccent), bold = true,
                    gravity = Gravity.CENTER).apply {
                    background = roundRect(getColor(R.color.accent), dp(Radius.CIRCLE))
                    minWidth = dp(20); minHeight = dp(20)
                    setPadding(dp(6), dp(2), dp(6), dp(2))
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT).apply {
                        topMargin = dp(Dp.XS); gravity = Gravity.END
                    }
                })
            }
            row.addView(rightColumn)
            return row
        }

        private fun statusTextAt(dev: JSONObject): String =
            statusText(isOnline(dev), dev.optLong("seenAt", 0L))
    }

    private inner class GroupAdapter : BaseAdapter() {
        private var items: List<JSONObject> = emptyList()
        fun reload(list: List<JSONObject>) {
            items = list
            notifyDataSetChanged()
        }

        fun item(position: Int): JSONObject? = items.getOrNull(position)
        override fun getCount() = items.size
        override fun getItem(position: Int) = items[position]
        override fun getItemId(position: Int) = position.toLong()

        override fun getView(position: Int, convertView: View?, parent: ViewGroup): View {
            val group = items[position]
            val gid = group.optString("id")
            val name = group.optString("name").ifEmpty { "群聊" }
            val row = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                background = if (dualPane && currentGroup?.optString("id") == gid)
                    outlined(getColor(R.color.selectedBg), getColor(R.color.accent),
                             dp(Radius.CARD), dp(2))
                else
                    roundRect(getColor(R.color.bgPanel), dp(Radius.CARD))
                setPadding(dp(Dp.MD), dp(Dp.MD), dp(Dp.MD), dp(Dp.MD))
                gravity = Gravity.CENTER_VERTICAL
                minimumHeight = dp(Dp.ROW_MIN)
                layoutParams = AbsParams(ViewGroup.LayoutParams.WRAP_CONTENT, dp(Dp.SM))
            }
            row.addView(label("群", 15f, Color.WHITE, bold = true,
                               gravity = Gravity.CENTER).apply {
                background = circle(avatarColor(gid))
                layoutParams = LinearLayout.LayoutParams(dp(44), dp(44))
            })
            val textColumn = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.VERTICAL
                setPadding(dp(Dp.MD), 0, dp(Dp.SM), 0)
                layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
            }
            val titleRow = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
            }
            titleRow.addView(label(name, Type.TITLE, getColor(R.color.textPrimary),
                                   bold = true).apply { maxWidth = dp(150) })
            if (group.optInt("pinned") > 0) {
                titleRow.addView(View(this@MainActivity).apply {
                    layoutParams = LinearLayout.LayoutParams(dp(6), 1)
                })
                titleRow.addView(chip("置顶", getColor(R.color.accent),
                                      getColor(R.color.selectedBg)))
            }
            titleRow.addView(View(this@MainActivity).apply {
                layoutParams = LinearLayout.LayoutParams(dp(6), 1)
            })
            val leftGroup = group.optLong("leftAt", 0L) > 0
            titleRow.addView(chip(
                if (leftGroup) "已退出" else "${group.optInt("memberCount")} 人",
                if (leftGroup) getColor(R.color.danger) else getColor(R.color.chipText),
                getColor(R.color.chipBg)))
            textColumn.addView(titleRow)
            textColumn.addView(label(groupPreview(gid), Type.PREVIEW,
                                     getColor(R.color.chipText)).apply {
                setPadding(0, dp(Dp.XS), 0, 0)
            })
            row.addView(textColumn)

            val rightColumn = LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.VERTICAL
                gravity = Gravity.END
                minimumWidth = dp(48)
            }
            val last = store.groupLastMessage(gid)
            val lastTime = last?.optLong("time", 0L) ?: 0L
            rightColumn.addView(TextView(this@MainActivity).apply {
                text = if (lastTime > 0) shortTime(lastTime) else ""
                textSize = Type.META
                setTextColor(getColor(R.color.textMuted))
                gravity = Gravity.END
                maxLines = 1
                ellipsize = null
                includeFontPadding = false
            })
            val unread = if (leftGroup) 0 else store.groupUnread(gid,
                fingerprint, prefs.getLong("lastread_group_$gid", 0L))
            if (unread > 0) {
                rightColumn.addView(label(
                    if (unread > 99) "99+" else unread.toString(),
                    Type.MICRO, getColor(R.color.textOnAccent), bold = true,
                    gravity = Gravity.CENTER).apply {
                    background = roundRect(getColor(R.color.accent), dp(Radius.CIRCLE))
                    minWidth = dp(20); minHeight = dp(20)
                    setPadding(dp(6), dp(2), dp(6), dp(2))
                    layoutParams = LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.WRAP_CONTENT,
                        ViewGroup.LayoutParams.WRAP_CONTENT).apply {
                        topMargin = dp(Dp.XS); gravity = Gravity.END
                    }
                })
            }
            row.addView(rightColumn)
            return row
        }
    }

    private fun groupPreview(gid: String): String {
        val last = store.groupLastMessage(gid) ?: return "点按进入群聊"
        val body = if (last.optInt("type") == Wire.TYPE_FILE)
            "▤ ${last.optString("fileName")}" else last.optString("text")
        if (last.optString("from") == fingerprint) return "我: $body"
        val sender = store.device(last.optString("from"))?.optString("alias")
            ?.takeIf { it.isNotEmpty() } ?: last.optString("from").take(6)
        return "$sender: $body"
    }

    private fun previewText(last: JSONObject?): String {
        if (last == null) return "点按开始对话"
        val body = if (last.optInt("type") == Wire.TYPE_FILE)
            "▤ ${last.optString("fileName")}" else last.optString("text")
        val prefix = if (last.optString("from") == fingerprint) "我: " else ""
        return prefix + body
    }

    private fun AbsParams(height: Int, margins: Int): LinearLayout.LayoutParams {
        val p = LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, height)
        p.setMargins(margins, margins, margins, margins)
        return p
    }

    private fun shortTime(ms: Long): String {
        val now = System.currentTimeMillis()
        return if (now - ms < 86_400_000) timeFormat.format(Date(ms))
        else SimpleDateFormat("MM-dd", Locale.getDefault()).format(Date(ms))
    }

    private fun manualAddDialog() {
        val input = EditText(this).apply {
            hint = "192.168.1.20:8891"
            setHintTextColor(getColor(R.color.textMuted))
            setTextColor(getColor(R.color.textPrimary))
            textSize = Type.BODY
            includeFontPadding = false
            background = outlined(getColor(R.color.bgBubbleIn),
                                  getColor(R.color.divider), dp(Radius.FIELD))
            setPadding(dp(Dp.LG), dp(12), dp(Dp.LG), dp(12))
            setSingleLine()
        }
        val body = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(Dp.XL), dp(Dp.SM), dp(Dp.XL), 0)
            addView(input)
            addView(label("留空端口则用 8891；不确定就带上端口。",
                          Type.META, getColor(R.color.textMuted)).apply {
                setPadding(dp(Dp.XS), dp(Dp.SM), 0, 0)
            })
        }
        AlertDialog.Builder(this, dlgTheme())
            .setTitle("手动添加设备")
            .setView(body)
            .setPositiveButton("添加") { _, _ ->
                val raw = input.text.toString().trim().ifEmpty { return@setPositiveButton }
                val (ip, port) = if (raw.contains(":")) {
                    raw.substringBeforeLast(":") to raw.substringAfterLast(":").toIntOrNull()
                } else raw to null
                if (ip.isEmpty()) return@setPositiveButton
                Thread {
                    try {
                        val modal = ChannelClient.pingV2(ip, port ?: Wire.DEVICE_PORT,
                            fingerprint, alias, ownPort())
                        mainHandler.post {
                            store.upsertDevice(modal.optString("fingerprint"),
                                modal.optString("alias"), modal.optString("deviceModel"),
                                modal.optInt("port", Wire.DEVICE_PORT),
                                modal.optInt("version"), ip, modal.optString("os"))
                            refreshDevices(); toast("已添加 ${modal.optString("alias")}")
                        }
                    } catch (e: Exception) {
                        mainHandler.post { toast("添加失败：${e.message}") }
                    }
                }.start()
            }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun ownPort(): Int =
        Runtime.servicePort.takeIf { it > 0 } ?: Wire.DEVICE_PORT

    // ---------- groups ----------

    private fun createGroupDialog() {
        val paired = dedupeDevices(store.devices())
            .filter { store.isPaired(it.optString("fingerprint")) }
        if (paired.isEmpty()) {
            toast("先在「设备」里配对至少一台设备")
            return
        }
        val nameInput = dialogField("群聊名称")
        AlertDialog.Builder(this, dlgTheme())
            .setTitle("新建群聊")
            .setView(nameInput)
            .setPositiveButton("下一步") { _, _ ->
                pickGroupMembers(nameInput.text.toString().trim(), paired)
            }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun pickGroupMembers(name: String, paired: List<JSONObject>) {
        val titles = paired.map { dev ->
            dev.optString("alias").ifEmpty { dev.optString("fingerprint").take(8) }
        }.toTypedArray()
        val checked = BooleanArray(paired.size)
        AlertDialog.Builder(this, dlgTheme())
            .setTitle("选择成员")
            .setMultiChoiceItems(titles, checked) { _, which, isChecked ->
                checked[which] = isChecked
            }
            .setPositiveButton("创建") { _, _ ->
                val members = paired.filterIndexed { i, _ -> checked[i] }
                if (members.isEmpty()) {
                    toast("至少选择一位成员")
                    return@setPositiveButton
                }
                val gid = Wire.newId()
                val groupName = name.ifEmpty { "群聊 ${members.size + 1} 人" }
                store.upsertGroup(gid, groupName, rev = System.currentTimeMillis())
                for (dev in members) store.addGroupMember(gid, dev.optString("fingerprint"))
                store.addGroupMember(gid, fingerprint)
                pushGroupSync(gid)
                switchListMode(MODE_GROUPS)
                refreshGroups()
                store.group(gid)?.let { openGroupChat(it) }
            }
            .setNegativeButton("取消", null)
            .show()
    }

    // ---------- group management (v2C) ----------

    private fun sectionLabel(label: String): TextView = TextView(this).apply {
        text = label
        setTextColor(getColor(R.color.textMuted))
        textSize = 11f
        setPadding(0, dp(12), 0, dp(4))
    }

    /**
     * Snapshot fan-out only. A peer that answers 500 (official client / older
     * build) is ignored: our local change stands and the next change re-pushes
     * the newer rev.
     */
    private fun sendGroupSnapshot(gid: String, name: String, members: List<String>, rev: Long) {
        val targets = mutableListOf<Triple<String, String, Int>>()
        for (fp in members) {
            if (fp == fingerprint) continue
            val dev = store.device(fp) ?: continue
            val ip = dev.optString("ip")
            val port = dev.optInt("port", 0)
            if (ip.isEmpty() || port <= 0) continue
            targets.add(Triple(fp, ip, port))
        }
        if (targets.isEmpty()) return
        val intent = Wire.groupSyncIntent(fingerprint, gid, name, members, rev)
        Thread {
            var failed = 0
            for ((fpTarget, ip, port) in targets) {
                try {
                    ChannelClient.postIntent(ip, port, intent, timeoutMs = 5000,
                        peerFp = fpTarget)
                } catch (_: Exception) {
                    // Offline, unpaired (400) or an official client answering
                    // 500. The local snapshot stands and the next change ships
                    // a bigger rev, but the user must not be left believing the
                    // change reached everyone.
                    failed++
                }
            }
            if (failed > 0) mainHandler.post {
                toast("群设置已保存 · $failed 台设备未同步")
            }
        }.start()
    }

    /**
     * A device that just paired was not trusted when earlier snapshots went
     * out, so every group it belongs to is silently out of date on its side.
     * Re-push those snapshots now that the trust gate will let them through.
     */
    private fun resyncGroupsTo(peerFp: String) {
        if (peerFp.isEmpty()) return
        val gids = store.groups().map { it.optString("id") }
            .filter { store.groupMembers(it).contains(peerFp) }
        if (gids.isEmpty()) return
        gids.forEach { pushGroupSync(it) }
        toast("已向新配对设备补推 ${gids.size} 个群")
    }

    /** Write the local snapshot (self included) then broadcast it to members. */
    private fun pushGroupSync(gid: String, newName: String? = null) {
        if (store.isGroupLeft(gid)) return
        val name = newName ?: store.group(gid)?.optString("name").orEmpty()
        if (name.isEmpty()) return
        val members = LinkedHashSet(store.groupMembers(gid))
        members.add(fingerprint)
        val rev = System.currentTimeMillis()
        store.writeGroup(gid, name, members.toList(), rev)
        sendGroupSnapshot(gid, name, members.toList(), rev)
    }

    /** Rename / add / remove / leave — every path writes locally, then syncs. */
    private fun groupManageDialog() {
        val group = currentGroup ?: return
        val gid = group.optString("id")
        val left = store.isGroupLeft(gid)
        var dialogRef: AlertDialog? = null
        fun reopen() {
            dialogRef?.dismiss()
            groupManageDialog()
        }

        val column = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(4), dp(20), dp(4))
        }
        column.addView(sectionLabel(if (left) "群名称 · 已退出，只读" else "群名称"))
        val nameInput = dialogField("群聊名称",
            store.group(gid)?.optString("name") ?: "", enabled = !left)
        column.addView(nameInput)
        val saveName = Button(this).apply {
            text = "保存名称"; isEnabled = !left
        }
        saveName.setOnClickListener {
            val name = nameInput.text.toString().trim()
            if (name.isEmpty()) {
                toast("群名不能为空")
            } else {
                pushGroupSync(gid, name)
                syncChatHeader(); refreshGroups(); reopen()
                toast("群名已更新")
            }
        }
        column.addView(saveName)

        val members = store.groupMembers(gid)
        column.addView(sectionLabel("成员 ${members.size} 人"))
        if (members.isEmpty()) {
            column.addView(TextView(this).apply {
                text = "还没有成员"; setTextColor(getColor(R.color.textMuted)); textSize = 13f
            })
        }
        for (fp in members) {
            val row = LinearLayout(this).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(0, dp(6), 0, dp(6))
            }
            val dev = store.device(fp)
            val who = if (fp == fingerprint) "我"
                      else dev?.optString("alias")?.takeIf { it.isNotEmpty() } ?: fp.take(8)
            val online = if (dev != null && isOnline(dev)) " · 在线" else ""
            row.addView(TextView(this).apply {
                text = who + online
                setTextColor(getColor(R.color.textPrimary)); textSize = 14f
                layoutParams = LinearLayout.LayoutParams(
                    0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
            })
            if (!left && fp != fingerprint) {
                row.addView(TextView(this).apply {
                    text = "移出"; setTextColor(getColor(R.color.accent)); textSize = 13f
                    setPadding(dp(14), dp(8), dp(4), dp(8))
                    setOnClickListener {
                        store.removeGroupMember(gid, fp)
                        pushGroupSync(gid)
                        refreshGroups(); syncChatHeader(); reopen()
                        toast("已移出 $who")
                    }
                })
            }
            column.addView(row)
        }

        if (!left) {
            val addMember = Button(this).apply { text = "添加成员" }
            addMember.setOnClickListener {
                val candidates = dedupeDevices(store.devices())
                    .filter { store.isPaired(it.optString("fingerprint")) }
                    .filter { !members.contains(it.optString("fingerprint")) }
                if (candidates.isEmpty()) {
                    toast("没有可添加的已配对设备")
                    return@setOnClickListener
                }
                val titles = candidates.map {
                    it.optString("alias").ifEmpty { it.optString("fingerprint").take(8) }
                }.toTypedArray()
                val checked = BooleanArray(candidates.size)
                AlertDialog.Builder(this, dlgTheme())
                    .setTitle("添加成员")
                    .setMultiChoiceItems(titles, checked) { _, which, isChecked ->
                        checked[which] = isChecked
                    }
                    .setPositiveButton("添加") { _, _ ->
                        val picked = candidates.filterIndexed { i, _ -> checked[i] }
                        if (picked.isEmpty()) return@setPositiveButton
                        for (dev in picked) {
                            store.addGroupMember(gid, dev.optString("fingerprint"))
                        }
                        pushGroupSync(gid)
                        refreshGroups(); syncChatHeader(); reopen()
                        toast("已添加 ${picked.size} 位成员")
                    }
                    .setNegativeButton("取消", null)
                    .show()
            }
            column.addView(addMember)

            val leave = Button(this).apply {
                text = "退出群聊"
                setTextColor(getColor(R.color.danger))
            }
            leave.setOnClickListener {
                val others = members.filter { it != fingerprint }
                val name = store.group(gid)?.optString("name").orEmpty()
                val rev = System.currentTimeMillis()
                sendGroupSnapshot(gid, name, others, rev)
                store.markGroupLeft(gid, rev)
                refreshGroups(); syncChatHeader(); refreshMessages()
                dialogRef?.dismiss()
                toast("已退出群聊，历史保留")
            }
            column.addView(leave)
        }

        val dlg = AlertDialog.Builder(this, dlgTheme())
            .setTitle("群设置")
            .setView(ScrollView(this).apply { addView(column) })
            .setNegativeButton("关闭", null)
            .create()
        dialogRef = dlg
        groupDialog = dlg
        groupDialogGid = gid
        dlg.setOnDismissListener {
            if (groupDialogGid == gid) {
                groupDialogGid = null
                groupDialog = null
            }
        }
        dlg.show()
    }

    /** Rebuild 群设置 after a peer snapshot, so a stale name/member list never
     *  survives — and a group we were just removed from flips to read-only. */
    private fun refreshGroupDialogIfOpen() {
        val gid = groupDialogGid ?: return
        if (currentGroup?.optString("id") != gid) {
            groupDialogGid = null
            groupDialog = null
            return
        }
        groupDialogGid = null
        groupDialog?.dismiss()
        groupDialog = null
        groupManageDialog()
    }

    // ---------- QR pairing ----------

    private fun localIpv4(): String {
        return try {
            java.net.NetworkInterface.getNetworkInterfaces().toList()
                .flatMap { it.inetAddresses.toList() }
                .firstOrNull {
                    !it.isLoopbackAddress && it is java.net.Inet4Address &&
                        it.isSiteLocalAddress
                }?.hostAddress ?: ""
        } catch (_: Exception) {
            ""
        }
    }

    private fun showQrDialog() {
        val payload = buildString {
            append("relaydesk://pair?fp=").append(fingerprint)
            append("&ip=").append(localIpv4())
            append("&port=").append(ownPort())
            append("&code=").append(store.ownPairKey(prefs))
        }
        val size = dp(220)
        val bitmap: Bitmap? = try {
            val hints = java.util.HashMap<com.google.zxing.EncodeHintType, Any>()
            hints[com.google.zxing.EncodeHintType.MARGIN] = 1
            val matrix = QRCodeWriter().encode(payload, BarcodeFormat.QR_CODE, size, size, hints)
            Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888).apply {
                for (x in 0 until size) for (y in 0 until size) {
                    setPixel(x, y, if (matrix.get(x, y)) Color.BLACK else Color.WHITE)
                }
            }
        } catch (_: Exception) {
            null
        }
        val column = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(dp(Dp.XL), dp(Dp.LG), dp(Dp.XL), dp(Dp.SM))
        }
        if (bitmap != null) {
            // 二维码用白色圆角底板托住：深色主题里直接贴黑底会糊成一块。
            column.addView(ImageView(this).apply {
                setImageBitmap(bitmap)
                background = roundRect(Color.WHITE, dp(Radius.CARD))
                setPadding(dp(Dp.SM), dp(Dp.SM), dp(Dp.SM), dp(Dp.SM))
                layoutParams = LinearLayout.LayoutParams(
                    dp(236), dp(236)).apply { bottomMargin = dp(Dp.MD) }
            })
        }
        column.addView(TextView(this).apply {
            text = "让另一台设备扫描此码即可配对"
            setTextColor(getColor(R.color.textMuted))
            textSize = Type.PREVIEW
            gravity = Gravity.CENTER
            includeFontPadding = false
        })
        column.addView(TextView(this).apply {
            text = "${localIpv4()} · 端口 ${ownPort()}"
            setTextColor(getColor(R.color.chipText))
            textSize = Type.META
            gravity = Gravity.CENTER
            setPadding(0, dp(3), 0, dp(Dp.XS))
            includeFontPadding = false
        })
        // Readable counterpart of the code inside the QR: the desktop shows
        // the same 4 digits when it asks its operator to approve a pair.
        column.addView(TextView(this).apply {
            text = "配对码：${store.ownPairKey(prefs)}"
            setTextColor(getColor(R.color.textPrimary)); textSize = 18f
            setTypeface(typeface, Typeface.BOLD)
            gravity = Gravity.CENTER; setPadding(0, dp(4), 0, 0)
        })
        AlertDialog.Builder(this, dlgTheme())
            .setTitle("我的配对二维码")
            .setView(column)
            .setPositiveButton("扫码添加设备") { _, _ -> startQrScan() }
            .setNegativeButton("手动输入 IP") { _, _ -> manualAddDialog() }
            .setNeutralButton("关闭", null)
            .show()
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>,
                                            grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == 8 && grantResults.firstOrNull() ==
            PackageManager.PERMISSION_GRANTED) {
            startQrScan()
        }
    }

    private fun startQrScan() {
        if (checkSelfPermission(Manifest.permission.CAMERA) !=
            PackageManager.PERMISSION_GRANTED) {
            requestPermissions(arrayOf(Manifest.permission.CAMERA), 8)
            toast("授权相机后再扫码")
            return
        }
        startActivityForResult(Intent(this, QrScanActivity::class.java), QR_SCAN_REQUEST)
    }

    /**
     * 二维码解析 → 配对。
     *
     * `autoConfirm` 只给自动化入口用（HyperOS 禁输入注入，见 handleDeepLink 的
     * `rdProbe pairscan`）；普通扫码永远走「发现设备」确认对话框。
     */
    private fun handleScannedCode(raw: String, autoConfirm: Boolean = false) {
        val uri = runCatching { Uri.parse(raw) }.getOrNull() ?: return
        if (uri.scheme != "relaydesk" || uri.host != "pair") {
            toast("这不是 RelayDesk 配对码")
            return
        }
        val fp = uri.getQueryParameter("fp").orEmpty()
        val ip = uri.getQueryParameter("ip").orEmpty()
        val port = uri.getQueryParameter("port")?.toIntOrNull() ?: Wire.DEVICE_PORT
        val code = uri.getQueryParameter("code").orEmpty()
        // Same code can carry the LAN model gateway, so one scan pairs and
        // configures model sharing instead of typing a base URL and token.
        val modelBase = uri.getQueryParameter("model_base").orEmpty()
        val modelToken = uri.getQueryParameter("model_token").orEmpty()
        // 带外共享密钥：桌面 `flix qrcode --link` 把 256-bit 密钥直接印在二维码里
        // （`rd_secret=<64 hex>`，屏幕是唯一的带外信道）。形状不对就**忽略并继续
        // legacy 配对** —— 一个坏参数不能让整次配对失败。密钥只进内存 / 配对报文 /
        // db，绝不进日志、toast、异常文案（日志只打 [Secure.redact] 的形状）。
        val qrSecret = uri.getQueryParameter("rd_secret")
            ?.trim()
            ?.lowercase(java.util.Locale.US)
            ?.takeIf { Secure.isSecret(it) }
        android.util.Log.i("RD", "qr scan fp=${fp.take(8)} ip=$ip port=$port " +
            "rd_secret=${Secure.redact(uri.getQueryParameter("rd_secret"))}")
        if (fp.isEmpty() || ip.isEmpty()) {
            toast("配对码不完整")
            return
        }
        if (fp == fingerprint) {
            toast("这是本机的二维码")
            return
        }
        Thread {
            val modal = runCatching {
                ChannelClient.pingV2(ip, port, fingerprint, alias, ownPort(), timeoutMs = 4000)
            }.getOrNull()
            if (modal == null) {
                mainHandler.post { toast("二维码对应的设备不在线，请确认连在同一 Wi-Fi") }
                return@Thread
            }
            val realFp = modal.optString("fingerprint").takeIf { it.isNotEmpty() } ?: fp
            if (realFp != fp) {
                mainHandler.post { toast("二维码与设备身份不一致，已拒绝") }
                return@Thread
            }
            mainHandler.post {
                val name = modal?.optString("alias")?.takeIf { it.isNotEmpty() } ?: realFp.take(8)
                if (autoConfirm) {
                    pairScanned(realFp, ip, port, name, modal, code,
                                modelBase, modelToken, qrSecret)
                    return@post
                }
                AlertDialog.Builder(this, dlgTheme())
                    .setTitle("发现设备")
                    .setMessage("「$name」（$ip:$port）\n配对码：${code.ifEmpty { "—" }}\n" +
                        (if (modelBase.isNotEmpty()) "模型网关：$modelBase\n" else "") +
                        "请与对方屏幕核对后确认。")
                    .setPositiveButton("配对") { _, _ ->
                        pairScanned(realFp, ip, port, name, modal, code,
                                    modelBase, modelToken, qrSecret)
                    }
                    .setNegativeButton("取消", null)
                    .show()
            }
        }.start()
    }

    private fun pairScanned(fp: String, ip: String, port: Int, name: String,
                            modal: JSONObject?, peerCode: String = "",
                            modelBase: String = "", modelToken: String = "",
                            qrSecret: String? = null) {
        val myKey = store.ownPairKey(prefs)
        // The peer verifies the 4-digit code *it* printed in its own QR, so the
        // scanned code must be sent back; sending our own key was rejected
        // with `302 verifyCode mismatch`.
        val verifyCode = peerCode.ifEmpty { myKey }
        store.upsertDevice(fp, name,
            modal?.optString("deviceModel").orEmpty(), port,
            modal?.optInt("version") ?: 0, ip, modal?.optString("os").orEmpty())
        refreshDevices()
        Thread {
            try {
                // 二维码密钥随配对报文送给对端：`extra.secret`，键名与桌面
                // `secure_channel.PAIR_EXTRA_SECRET`（"secret"）逐字一致。新桌面
                // 只落库、**不在响应里回显**（「谁生成谁保存」）；旧桌面忽略未知键，
                // 配对照旧成功（只是没有密钥）。
                android.util.Log.i("RD", "pair ask fp=${fp.take(8)} " +
                    "extra.secret=${Secure.redact(qrSecret)}")
                val reply = ChannelClient.postIntent(ip, port,
                    Wire.pairIntent(fingerprint, fp, verifyCode, requestSecret = true,
                                    secret = qrSecret),
                    peerFp = fp)
                mainHandler.post {
                    if (reply.code == 0) {
                        store.addPair(fp, myKey)
                        // 新桌面不回显密钥：二维码里那份就是双方持有的同一份，
                        // 由扫描方自己落库就升级成强来源。旧桌面（v2.7.1）仍会把
                        // 自生成的密钥回显在响应体里 —— 那条兼容路径照旧走。
                        val hasSecret = if (qrSecret != null) {
                            store.setPairSecret(fp, qrSecret)
                            android.util.Log.i("RD", "pair secret stored " +
                                "fp=${fp.take(8)} origin=qr")
                            store.hasPairSecret(fp)
                        } else rememberPairSecret(fp, reply.raw)
                        if (modelBase.isNotEmpty()) {
                            prefs.edit()
                                .putString("model_base", modelBase)
                                .putString("model_token", modelToken)
                                .putString("model_peer", fp)
                                .apply()
                            toast("已配对并写入模型网关：$modelBase")
                        } else if (hasSecret) {
                            toast(if (qrSecret != null) "已配对 · 已建立共享密钥（二维码）"
                                  else "已配对 · 已建立共享密钥")
                        } else toast("已配对（旧设备，未建立密钥）")
                        refreshDevices()
                        refreshSettings()
                        resyncGroupsTo(fp)
                        store.devices().firstOrNull { it.optString("fingerprint") == fp }
                            ?.let { openChat(it) }
                    } else toast("配对被拒：${reply.message}")
                }
            } catch (e: Exception) {
                mainHandler.post { toast("配对失败：${e.message}") }
            }
        }.start()
    }

    // ---------- chat ----------

    private fun openChat(dev: JSONObject) {
        currentPeer = dev
        currentGroup = null
        resetSearch()
        Runtime.foregroundPeer = dev.optString("fingerprint")
        Runtime.foregroundGroup = null
        atButton.visibility = View.GONE
        pairButton.visibility = if (store.isPaired(dev.optString("fingerprint")))
            View.GONE else View.VISIBLE
        if (!dualPane) listScreen.visibility = View.GONE
        chatScreen.visibility = View.VISIBLE
        paneHint.visibility = View.GONE
        markRead(dev.optString("fingerprint"))
        syncChatHeader()
        refreshMessages()
        refreshDevices()
    }

    private fun openGroupChat(group: JSONObject) {
        currentGroup = group
        currentPeer = null
        resetSearch()
        Runtime.foregroundGroup = group.optString("id")
        Runtime.foregroundPeer = null
        atButton.visibility = View.VISIBLE
        pairButton.visibility = View.GONE
        if (!dualPane) listScreen.visibility = View.GONE
        chatScreen.visibility = View.VISIBLE
        paneHint.visibility = View.GONE
        if (!store.isGroupLeft(group.optString("id"))) markGroupRead(group.optString("id"))
        syncChatHeader()
        refreshMessages()
        refreshGroups()
    }

    private fun closeChat() {
        currentPeer = null
        currentGroup = null
        Runtime.foregroundPeer = null
        Runtime.foregroundGroup = null
        chatScreen.visibility = View.GONE
        listScreen.visibility = View.VISIBLE
        if (dualPane) paneHint.visibility = View.VISIBLE
        refreshDevices()
        refreshGroups()
        syncEmptyState()
    }

    private fun syncChatHeader() {
        val group = currentGroup
        if (group != null) {
            val fresh = store.group(group.optString("id")) ?: group
            currentGroup = fresh
            chatTitle.text = fresh.optString("name").ifEmpty { "群聊" }
            chatAvatar.text = "群"
            chatAvatar.background = circle(getColor(R.color.accent))
            val members = store.groupMembers(fresh.optString("id"))
            if (fresh.optLong("leftAt", 0L) > 0) {
                chatSubtitle.text = "已退出群聊 · 历史只读"
            } else {
                val online = members.count { fp ->
                    store.device(fp)?.let { isOnline(it) } == true
                }
                chatSubtitle.text = "${members.size} 位成员 · 在线 $online · 点标题管理"
            }
            chatSubtitle.setTextColor(getColor(R.color.textMuted))
            pairButton.visibility = View.GONE
            syncComposerState()
            return
        }
        val peer = currentPeer ?: return
        val fp = peer.optString("fingerprint")
        val fresh = store.devices().firstOrNull { it.optString("fingerprint") == fp } ?: peer
        currentPeer = fresh
        chatTitle.text = fresh.optString("alias").ifEmpty { fp.take(8) }
        chatAvatar.text = (fresh.optString("alias").ifEmpty { fp }).take(1).uppercase()
        // 顶栏头像跟着列表走：同一个指纹同一个色，同一个在线状态同一个环。
        chatAvatar.background = if (isOnline(fresh))
            ring(avatarColor(fp), getColor(R.color.online))
        else
            circle(avatarColor(fp))
        chatAvatar.alpha = if (isOnline(fresh)) 1f else 0.6f
        val online = if (isOnline(fresh)) "在线" else seenText(fresh)
        chatSubtitle.text = "$online · ${fresh.optString("ip")}"
        chatSubtitle.setTextColor(if (isOnline(fresh)) getColor(R.color.online)
                                  else getColor(R.color.textMuted))
        pairButton.visibility = if (store.isPaired(fp)) View.GONE else View.VISIBLE
        syncComposerState()
    }

    /** A left group keeps its history but the composer goes read-only. */
    private fun syncComposerState() {
        val left = currentGroup?.let { store.isGroupLeft(it.optString("id")) } == true
        val enabled = !left
        inputEdit.isEnabled = enabled
        sendButton.isEnabled = enabled
        attachButton.isEnabled = enabled
        atButton.isEnabled = enabled
        inputEdit.hint = if (left) "已退出该群，不能发送" else "输入消息"
        sendButton.alpha = if (enabled) 1f else 0.4f
        attachButton.alpha = if (enabled) 1f else 0.35f
        if (left) atButton.visibility = View.GONE
    }

    private fun refreshMessages() {
        val query = messageQuery.trim()
        val group = currentGroup
        val items = if (group != null) {
            val gid = group.optString("id")
            if (query.isEmpty()) store.groupConversation(gid)
            else store.searchGroupConversation(gid, query)
        } else {
            val peer = currentPeer ?: return
            val fp = peer.optString("fingerprint")
            if (query.isEmpty()) store.conversation(fp)
            else store.searchConversation(fp, query)
        }
        messagesAdapter.reload(items)
        if (::searchRow.isInitialized && searchRow.visibility == View.VISIBLE) {
            searchCount.text = when {
                query.isEmpty() -> ""
                items.isEmpty() -> "无结果"
                else -> "${items.size} 条"
            }
        }
    }

    /** ⌕ toggles an inline search bar; closing it restores the full history. */
    private fun toggleSearch() {
        val opening = searchRow.visibility != View.VISIBLE
        searchRow.visibility = if (opening) View.VISIBLE else View.GONE
        if (opening) {
            searchEdit.requestFocus()
            getSystemService(InputMethodManager::class.java)
                .showSoftInput(searchEdit, InputMethodManager.SHOW_IMPLICIT)
        } else {
            searchEdit.setText("")
            messageQuery = ""
            getSystemService(InputMethodManager::class.java)
                .hideSoftInputFromWindow(searchEdit.windowToken, 0)
            refreshMessages()
        }
    }

    /** Switching conversations starts from a clean, unfiltered history. */
    private fun resetSearch() {
        messageQuery = ""
        if (::searchRow.isInitialized) {
            searchRow.visibility = View.GONE
            searchEdit.setText("")
        }
    }

    private fun markRead(peer: String) {
        prefs.edit().putLong("lastread_$peer", System.currentTimeMillis()).apply()
        Runtime.service?.clearPeerNotifications(peer)
    }

    private fun markGroupRead(gid: String) {
        prefs.edit().putLong("lastread_group_$gid", System.currentTimeMillis()).apply()
        Runtime.service?.clearGroupNotifications(gid)
    }

    private fun showTransfer(p: JSONObject) {
        val total = p.optLong("total", 0L)
        val got = p.optLong("got", 0L)
        val pct = if (total > 0) (got * 100 / total).toInt() else 0
        transferState.text = if (p.optBoolean("done"))
            "✓ ${p.optString("name")} 已完成" else
            "接收 ${p.optString("name")} · $pct% (${formatSize(got)} / ${formatSize(total)})"
        transferState.visibility = View.VISIBLE
    }

    private fun hideTransfer(rid: String) {
        val p = live[rid] ?: return
        if (p.optBoolean("done")) transferState.visibility = View.GONE
    }

    /** One decoded thumbnail per message; the list is small, so 24 MB is plenty. */
    private val thumbs = android.util.LruCache<String, Bitmap>(24 * 1024 * 1024)
    private val thumbLoading = HashSet<String>()

    private fun bindImageBubble(wrap: FrameLayout, msg: JSONObject, outgoing: Boolean) {
        val id = msg.optString("id")
        val holder = FrameLayout(this).apply {
            background = roundRect(getColor(R.color.bgBubbleIn), dp(10))
            clipToOutline = true
            setOnClickListener { openImagePreview(msg) }
            setOnLongClickListener { showMessageMenu(msg); true }
        }
        holder.addView(ImageView(this).apply {
            scaleType = ImageView.ScaleType.FIT_CENTER
            tag = id
            layoutParams = FrameLayout.LayoutParams(dp(180), dp(120))
        })
        holder.addView(TextView(this).apply {
            text = timeFormat.format(Date(msg.optLong("time")))
            setTextColor(0xFFFFFFFF.toInt()); textSize = 10f
            setPadding(dp(6), dp(2), dp(6), dp(2))
            background = roundRect(0x66000000, dp(6))
            layoutParams = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
                Gravity.END or Gravity.BOTTOM).apply { setMargins(0, 0, dp(4), dp(4)) }
        })
        val params = FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT,
            if (outgoing) Gravity.END else Gravity.START)
        params.setMargins(dp(24), dp(3), dp(24), dp(3))
        wrap.addView(holder, params)
        val picture = holder.getChildAt(0) as ImageView
        val cached = thumbs.get(id)
        if (cached != null) showThumb(picture, cached) else loadThumbnail(msg, picture)
    }

    /** Thumbnails follow the picture's aspect instead of a square crop. */
    private fun showThumb(target: ImageView, bmp: Bitmap) {
        target.setImageBitmap(bmp)
        val width = dp(180)
        val height = (width * bmp.height.toFloat() / bmp.width)
            .toInt().coerceIn(dp(80), dp(260))
        target.layoutParams = FrameLayout.LayoutParams(width, height)
    }

    private fun loadThumbnail(msg: JSONObject, target: ImageView) {
        val id = msg.optString("id")
        val source = Media.thumbSource(this, msg) ?: return
        if (!thumbLoading.add(id)) return
        Thread {
            val bmp = Media.loadBitmap(this, source, 480)
            mainHandler.post {
                thumbLoading.remove(id)
                if (bmp == null) return@post
                thumbs.put(id, bmp)
                if (target.tag == id) showThumb(target, bmp)
            }
        }.start()
    }

    private inner class MessageAdapter : BaseAdapter() {
        private var items: List<JSONObject> = emptyList()
        fun reload(list: List<JSONObject>) { items = list; notifyDataSetChanged() }
        fun snapshot(): List<JSONObject> = items
        override fun getCount() = items.size
        override fun getItem(position: Int) = items[position]
        override fun getItemId(position: Int) = position.toLong()

        override fun getView(position: Int, convertView: View?, parent: ViewGroup): View {
            val msg = items[position]
            val outgoing = msg.optString("from") == fingerprint
            // 外层竖排：上面气泡/图片，下面时间小字。时间从气泡里拿出来后，
            // 正文宽度不再被时间占掉，同一句话不会因为时间换行。
            val outer = convertView as? LinearLayout ?: LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.VERTICAL
            }
            outer.removeAllViews()
            val wrap = FrameLayout(this@MainActivity)
            val failed = msg.optInt("status") == 2
            if (msg.optInt("type") != Wire.TYPE_TEXT &&
                Media.isImage(msg.optString("fileName")) &&
                msg.optString("filePath").isNotEmpty()) {
                bindImageBubble(wrap, msg, outgoing)
                outer.addView(wrap)
                outer.addView(timeLine(msg, outgoing))
                return outer
            }
            val bubble = TextView(this@MainActivity).apply {
                textSize = Type.BODY
                setTextColor(if (outgoing) getColor(R.color.textOnAccent) else getColor(R.color.textPrimary))
                setPadding(dp(Dp.MD), dp(9), dp(Dp.MD), dp(9))
                // 气泡用不对称圆角（靠发送方一侧收窄）代替尖角，方向一眼可辨，
                // 也不需要额外的三角形 View。
                background = bubble(
                    if (outgoing) getColor(R.color.accent) else getColor(R.color.bgBubbleIn),
                    tailOnRight = outgoing)
                text = bubbleDisplayText(msg, outgoing)
                maxWidth = dp(288)
                includeFontPadding = false
            }
            if (failed) bubble.setTextColor(getColor(R.color.bubbleTextFailed))
            val params = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT,
                if (outgoing) Gravity.END else Gravity.START)
            params.setMargins(dp(24), dp(3), dp(24), dp(3))
            bubble.layoutParams = params
            bubble.setOnClickListener {
                when {
                    msg.optInt("type") == Wire.TYPE_FILE &&
                        msg.optString("filePath").isNotEmpty() ->
                        openFile(msg.optString("filePath"))
                    outgoing && failed && msg.optInt("type") == Wire.TYPE_TEXT ->
                        retryText(msg)
                }
            }
            bubble.setOnLongClickListener {
                showMessageMenu(msg)
                true
            }
            wrap.addView(bubble)
            outer.addView(wrap)
            outer.addView(timeLine(msg, outgoing))
            return outer
        }

        /** 时间放在气泡下方：正文不被时间挤，读起来也更像聊天软件。 */
        private fun timeLine(msg: JSONObject, outgoing: Boolean): TextView {
            val stamp = timeFormat.format(Date(msg.optLong("time")))
            val status = msg.optInt("status")
            // 别对失败的消息也说「已送达」：状态是 1/2 时必须如实写。
            val suffix = when {
                !outgoing -> ""
                status == 1 -> " · 发送中"
                status == 2 -> " · 发送失败"
                else -> " · 已送达"
            }
            return TextView(this@MainActivity).apply {
                text = stamp + suffix
                textSize = Type.MICRO
                setTextColor(if (outgoing && status == 2)
                    getColor(R.color.bubbleTextFailed)
                else getColor(R.color.textMuted))
                gravity = if (outgoing) Gravity.END else Gravity.START
                maxLines = 1
                ellipsize = null
                includeFontPadding = false
                setPadding(dp(28), dp(1), dp(28), dp(6))
            }
        }
    }

    /**
     * Group bubbles carry the sender on the first line; `@alias` mentions are
     * painted in amber so the addressee is visible at a glance.
     */
    private fun bubbleDisplayText(msg: JSONObject, outgoing: Boolean): CharSequence {
        val body = bubbleText(msg, outgoing)
        val sender = if (currentGroup == null || outgoing) {
            null
        } else {
            val alias = store.device(msg.optString("from"))?.optString("alias")
            alias?.takeIf { it.isNotEmpty() } ?: msg.optString("from").take(6)
        }
        val shown = if (sender.isNullOrEmpty()) body else "$sender\n$body"
        val spannable = SpannableString(shown)
        if (!sender.isNullOrEmpty()) {
            spannable.setSpan(StyleSpan(Typeface.BOLD), 0, sender.length,
                Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            spannable.setSpan(ForegroundColorSpan(getColor(R.color.senderName)), 0, sender.length,
                Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
        }
        if (msg.optInt("type") == Wire.TYPE_TEXT) {
            val mention = Regex("@[\\w\\u4e00-\\u9fa5.\\-]+")
            for (m in mention.findAll(shown)) {
                spannable.setSpan(ForegroundColorSpan(getColor(R.color.mention)),
                    m.range.first, m.range.last + 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                spannable.setSpan(StyleSpan(Typeface.BOLD),
                    m.range.first, m.range.last + 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            }
        }
        highlightMatches(spannable, shown)
        return spannable
    }

    /** Paints every occurrence of the active search term (v2D). */
    private fun highlightMatches(spannable: SpannableString, text: String) {
        val query = messageQuery.trim()
        if (query.isEmpty()) return
        var from = 0
        while (true) {
            val at = text.indexOf(query, from, ignoreCase = true)
            if (at < 0) return
            spannable.setSpan(BackgroundColorSpan(getColor(R.color.searchHighlight)), at, at + query.length,
                Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            from = at + query.length
        }
    }

    private fun bubbleText(msg: JSONObject, outgoing: Boolean): String {
        val type = msg.optInt("type")
        val status = msg.optInt("status")
        val time = timeFormat.format(Date(msg.optLong("time")))
        return if (type == Wire.TYPE_FILE) {
            val prog = live[msg.optString("id")]
            val pct = prog?.let {
                val total = it.optLong("total", 0L)
                if (total > 0) (it.optLong("got", 0L) * 100 / total).toInt() else 0
            } ?: 0
            val state = when {
                status == 1 -> " · 发送中 $pct%"
                status == 2 -> " · 发送失败"
                outgoing -> " · 已发送"
                msg.optString("filePath").isNotEmpty() -> " · 已保存，点按打开"
                else -> " · 已接收"
            }
            "▤  ${msg.optString("fileName")}\n${formatSize(msg.optLong("fileSize"))}$state"
        } else {
            // 「发送失败」由气泡下方的时间行承担；正文只留可操作的动作，不说两遍。
            msg.optString("text") +
                (if (failed(outgoing, status)) "\n⚠ 点按重试" else "")
        }
    }

    private fun failed(outgoing: Boolean, status: Int) = outgoing && status == 2

    /** Every image of this conversation, so the viewer can swipe between them. */
    private fun openImagePreview(tapped: JSONObject) {
        val images = messagesAdapter.snapshot().filter {
            it.optInt("type") != Wire.TYPE_TEXT &&
                Media.isImage(it.optString("fileName")) &&
                it.optString("filePath").isNotEmpty()
        }
        if (images.isEmpty()) return
        val sources = ArrayList<String>()
        val names = ArrayList<String>()
        for (m in images) {
            sources += m.optString("filePath")
            names += m.optString("fileName")
        }
        val at = images.indexOfFirst { it.optString("id") == tapped.optString("id") }
            .coerceAtLeast(0)
        startActivity(Intent(this, ImagePreviewActivity::class.java)
            .putStringArrayListExtra(ImagePreviewActivity.EXTRA_SOURCES, sources)
            .putStringArrayListExtra(ImagePreviewActivity.EXTRA_NAMES, names)
            .putExtra(ImagePreviewActivity.EXTRA_INDEX, at))
    }

    private fun saveImageToDownloads(msg: JSONObject) {
        val path = msg.optString("filePath")
        val name = msg.optString("fileName").ifEmpty { "relaydesk.jpg" }
        Thread {
            val saved = Media.saveToDownloads(this, path, name)
            mainHandler.post {
                toast(if (saved != null) "已保存到 Download/RelayDesk/$saved" else "保存失败")
            }
        }.start()
    }

    /** SAF "save as": the user picks the destination, we stream the bytes. */
    private fun saveAsDialog(msg: JSONObject) {
        saveAsMessage = msg
        val intent = Intent(Intent.ACTION_CREATE_DOCUMENT).apply {
            addCategory(Intent.CATEGORY_OPENABLE)
            type = contentResolver.getType(Uri.parse(msg.optString("filePath"))) ?: "*/*"
            putExtra(Intent.EXTRA_TITLE, msg.optString("fileName").ifEmpty { "file" })
        }
        startActivityForResult(intent, SAVE_AS_REQUEST)
    }

    private fun copyToUri(msg: JSONObject, target: Uri) {
        val source = msg.optString("filePath")
        Thread {
            val ok = runCatching {
                Media.open(this, source)?.use { input ->
                    contentResolver.openOutputStream(target)?.use { out -> input.copyTo(out) }
                } ?: throw IllegalStateException("source unreadable")
            }.isSuccess
            mainHandler.post { toast(if (ok) "已另存" else "另存失败") }
        }.start()
    }

    private fun openFile(path: String) {
        try {
            val uri = Uri.parse(path)
            val intent = Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(uri, contentResolver.getType(uri) ?: "*/*")
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
            }
            startActivity(intent)
        } catch (_: Exception) {
            toast("没有可打开该文件的应用")
        }
    }

    private fun formatSize(bytes: Long): String {
        val units = listOf("B", "KB", "MB", "GB")
        var v = bytes.toDouble()
        for (u in units) {
            if (v < 1024 || u == "GB") {
                return if (u == "B") "${v.toInt()} $u" else "%.1f $u".format(v)
            }
            v /= 1024
        }
        return "$bytes B"
    }

    private fun requirePeer(): JSONObject? {
        val peer = currentPeer
        if (peer == null) toast("未选择设备")
        return peer
    }

    /** True when the composer has a conversation target (peer or group). */
    private fun hasChatTarget(): Boolean {
        if (currentGroup != null || currentPeer != null) return true
        toast("未选择会话")
        return false
    }

    private fun resolve(peer: JSONObject): Pair<String, Int>? {
        val ip = store.deviceIp(peer.optString("fingerprint"))
            ?: peer.optString("ip").takeIf { it.isNotEmpty() }
            ?: return null
        return ip to (peer.optInt("port", 0).takeIf { it > 0 } ?: Wire.DEVICE_PORT)
    }

    /** Reachable members of a group: (fingerprint, ip, port), self excluded. */
    private fun groupTargets(gid: String): List<Triple<String, String, Int>> =
        store.groupMembers(gid).mapNotNull { fp ->
            if (fp == fingerprint) return@mapNotNull null
            val dev = store.device(fp) ?: return@mapNotNull null
            val ip = dev.optString("ip").takeIf { it.isNotEmpty() } ?: return@mapNotNull null
            val port = dev.optInt("port", 0).takeIf { it > 0 } ?: Wire.DEVICE_PORT
            if (!isOnline(dev)) return@mapNotNull null
            Triple(fp, ip, port)
        }

    private fun showMentionPicker() {
        val group = currentGroup ?: return
        val members = store.groupMembers(group.optString("id")).mapNotNull { fp ->
            val alias = store.device(fp)?.optString("alias")?.takeIf { it.isNotEmpty() }
            if (fp == fingerprint) null else alias?.let { it to fp }
        }.distinctBy { it.first }
        if (members.isEmpty()) {
            toast("群里还没有其他成员")
            return
        }
        val names = members.map { it.first }.toTypedArray()
        AlertDialog.Builder(this, dlgTheme())
            .setTitle("选择提醒谁")
            .setItems(names) { _, which ->
                insertMention(members[which].first)
            }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun insertMention(alias: String) {
        val start = inputEdit.selectionStart.coerceAtLeast(0)
        inputEdit.text.insert(start, "@$alias ")
        inputEdit.setSelection(start + alias.length + 2)
    }

    private fun showPairDialog(prompt: Runtime.PairPrompt?) {
        if (prompt == null || isFinishing) return
        val name = store.device(prompt.peer)?.optString("alias")
            ?.takeIf { it.isNotEmpty() } ?: prompt.peer.take(8)
        var answered = false
        fun answer(ok: Boolean) {
            if (answered) return
            answered = true
            Runtime.answerPair(ok)
        }
        AlertDialog.Builder(this, dlgTheme())
            .setTitle("配对请求")
            .setMessage("「$name」请求与这台设备配对。\n验证码：${prompt.code.ifEmpty { "—" }}\n" +
                "请与对方核对后再接受。")
            .setPositiveButton("接受") { _, _ -> answer(true) }
            .setNegativeButton("拒绝") { _, _ -> answer(false) }
            .setOnCancelListener { answer(false) }
            .create()
            .apply {
                setOnDismissListener {
                    answer(false)
                    if (pairDialog === this) pairDialog = null
                }
                pairDialog = this
            }
            .show()
    }

    /**
     * 配对回执里可能带共享密钥（协议 v1：`{0: success, secret: <64hex>}`）。
     * 存下来 = 这台设备以后必须签名；拿不到 = 旧设备，继续走兼容路径。
     * 这是**旧桌面回显**兼容路径（来源走过明文 HTTP，按弱来源看待）；新桌面
     * 「谁生成谁保存」不回显，密钥来自二维码时由 [pairScanned] 直接落库。
     * 密钥绝不进 toast / logcat 明文，只记「已建立/未建立」/ fp 前缀。
     */
    private fun rememberPairSecret(peerFp: String, replyText: String): Boolean {
        val secret = Secure.extractSecret(replyText) ?: return false
        store.setPairSecret(peerFp, secret)
        android.util.Log.i("RD", "pair secret stored fp=${peerFp.take(8)} origin=http-echo")
        return true
    }

    private fun pairCurrent() {
        val peer = requirePeer() ?: return
        val target = resolve(peer) ?: run { toast("对端无地址"); return }
        val myKey = store.ownPairKey(prefs)
        val peerFp = peer.optString("fingerprint")
        Thread {
            try {
                val reply = ChannelClient.postIntent(target.first, target.second,
                    Wire.pairIntent(fingerprint, peerFp, myKey, requestSecret = true),
                    peerFp = peerFp)
                mainHandler.post {
                    if (reply.code == 0) {
                        store.addPair(peerFp, myKey)
                        pairButton.visibility = View.GONE
                        if (rememberPairSecret(peerFp, reply.raw)) {
                            toast("已配对 · 已建立共享密钥")
                        } else {
                            toast("已配对（旧设备，未建立密钥）")
                        }
                        resyncGroupsTo(peerFp)
                    } else if (reply.code == 301) {
                        // The desktop asks its operator; confirmation arrives
                        // later as confirmPairDevice, not in this reply.
                        toast("已请求配对，等待对方确认")
                    } else toast("配对被拒：${reply.message}")
                }
            } catch (e: Exception) {
                mainHandler.post { toast("配对失败：${e.message}") }
            }
        }.start()
    }

    private fun sendText() {
        val text = inputEdit.text.toString().trim()
        if (text.isEmpty()) return
        val group = currentGroup
        if (group != null) {
            sendGroupText(group.optString("id"), text)
            return
        }
        val peer = requirePeer() ?: return
        val peerFp = peer.optString("fingerprint")
        val target = resolve(peer) ?: run { toast("对端无地址"); return }
        val fp = peer.optString("fingerprint")
        val bubble = Wire.textBubble(fingerprint, fp, text)
        val id = bubble.optString("id")
        inputEdit.setText("")
        store.addMessage(id, fingerprint, fp, Wire.TYPE_TEXT,
            bubble.optLong("time"), "", text = text, status = 1)
        refreshMessages()
        Thread {
            val ok = postTextWithRetry(target.first, target.second, bubble, peerFp)
            store.setMessageStatus(id, if (ok) 0 else 2)
            mainHandler.post {
                refreshMessages()
                refreshDevices()
                if (!ok) toast("发送失败，点按红色气泡可重试")
            }
        }.start()
    }

    /** One bubble id fanned out to every online member (they dedupe by id). */
    private fun sendGroupText(gid: String, text: String) {
        if (store.isGroupLeft(gid)) {
            toast("已退出该群，不能再发送")
            return
        }
        val id = Wire.newId()
        val time = System.currentTimeMillis()
        inputEdit.setText("")
        store.addMessage(id, fingerprint, "", Wire.TYPE_TEXT, time, gid,
            text = text, status = 1)
        refreshMessages()
        val targets = groupTargets(gid)
        if (targets.isEmpty()) {
            store.setMessageStatus(id, 2)
            refreshMessages()
            toast("没有在线成员，点按红色气泡可重试")
            return
        }
        Thread {
            var delivered = 0
            for ((fp, ip, port) in targets) {
                val bubble = Wire.textBubble(fingerprint, fp, text, gid, id = id, time = time)
                if (postTextWithRetry(ip, port, bubble)) delivered++
            }
            val ok = delivered > 0
            store.setMessageStatus(id, if (ok) 0 else 2)
            mainHandler.post {
                refreshMessages()
                refreshGroups()
                if (!ok) toast("发送失败，点按红色气泡可重试")
                else if (delivered < targets.size) toast("已送达 $delivered/${targets.size} 位成员")
            }
        }.start()
    }

    /** Initial attempt plus 3 retries at 0.5s/1.5s/4s backoff (v2A brief §3-7). */
    private fun postTextWithRetry(ip: String, port: Int, bubble: JSONObject,
                                  peerFp: String = ""): Boolean {
        var targetIp = ip
        var targetPort = port
        val backoffs = longArrayOf(0, 500, 1500, 4000)
        for ((attempt, delay) in backoffs.withIndex()) {
            if (delay > 0) Thread.sleep(delay)
            try {
                ChannelClient.postBubble(targetIp, targetPort, bubble,
                    timeoutMs = if (attempt == 0) 8000 else 5000)
                return true
            } catch (_: Exception) {
                // 第一轮失败后先核实一次身份：同机可能同时跑 Flix 与 RelayDesk，
                // 缓存里的端口被另一个产品占了就会一直打到错的地方。桌面端
                // routing.deliver_with_repair() 是同一策略（缓存优先、失败才修）。
                if (attempt == 1 && peerFp.isNotEmpty()) {
                    val live = reprobePeer(targetIp, targetPort, peerFp).target
                    if (live != null) {
                        targetIp = live.first
                        targetPort = live.second
                    }
                }
            }
        }
        return false
    }

    /** 重探结果：target 非空 = 已用密钥证明的入口；note 是失败时的可诊断原因。 */
    private class PeerProbe(val target: Pair<String, Int>?, val note: String)

    /**
     * 向候选入口核实「这台机器确实是持有该 peer 共享密钥的那台」。
     *
     * 旧实现靠 `/ping_v2` 自报 fingerprint 判定，那是**自报身份**：fingerprint
     * 在 announce 上公开，同网段谁都能答出目标指纹。现在只有拿得出共享密钥的
     * 对端才算证明：POST `/rd/v1/challenge`（空 body + 签名头），200 且返回的
     * `fingerprint == wantFp` 才算命中，才写回设备表。
     *
     * 旧配对（无 secret）无法在网络层证明身份 —— 不做「凭自报指纹换地址」的
     * 盲修，直接返回需要重新配对的原因。
     */
    private fun reprobePeer(ip: String, port: Int, wantFp: String,
                            alsoLoopback: Boolean = false): PeerProbe {
        if (store.pairSecret(wantFp) == null) {
            return PeerProbe(null,
                "旧配对没有共享密钥，无法重新证明身份；请重新配对以升级到签名身份")
        }
        val sibling = if (port == Wire.DEVICE_PORT) 18991 else Wire.DEVICE_PORT
        val ports = listOf(port, sibling).filter { it in 1..65535 }.distinct()
        val ips = if (alsoLoopback) listOf(ip, "127.0.0.1").distinct() else listOf(ip)
        var lastError = "没有候选入口答话"
        for (candidateIp in ips) {
            for (candidatePort in ports) {
                try {
                    val reply = ChannelClient.challenge(candidateIp, candidatePort,
                        wantFp, timeoutMs = 1500)
                    val answered = reply.optString("fingerprint")
                    if (answered != wantFp) {
                        lastError = "$candidateIp:$candidatePort 答的是 $answered"
                        continue
                    }
                    // 以「答话的端口」为准：经 adb 转发时对端自报的端口可能
                    // 转发不到，实际连通的入口才是这台手机能用的入口。
                    val row = store.device(wantFp)
                    store.upsertDevice(wantFp,
                        row?.optString("alias").orEmpty(),
                        row?.optString("deviceModel").orEmpty(), candidatePort,
                        row?.optInt("version") ?: 0, candidateIp,
                        row?.optString("os").orEmpty())
                    android.util.Log.i("RD", "reprobe(challenge): $ip:$port ->" +
                        " $candidateIp:$candidatePort fp=${wantFp.take(8)}")
                    return PeerProbe(candidateIp to candidatePort, "")
                } catch (e: Exception) {
                    lastError = "$candidateIp:$candidatePort" +
                        " ${e.javaClass.simpleName}: ${e.message}"
                    // 这个候选没答话/没通过 challenge，试下一个
                }
            }
        }
        android.util.Log.e("RD", "reprobe(challenge) FAILED fp=${wantFp.take(8)}" +
            " from $ip:$port: $lastError")
        return PeerProbe(null, "签名核实未命中（$lastError）")
    }

    private fun retryText(msg: JSONObject) {
        val id = msg.optString("id")
        val text = msg.optString("text")
        val group = currentGroup
        if (group != null) {
            val gid = group.optString("id")
            if (store.isGroupLeft(gid)) {
                toast("已退出该群，不能再发送")
                return
            }
            val targets = groupTargets(gid)
            store.setMessageStatus(id, 1)
            refreshMessages()
            if (targets.isEmpty()) {
                store.setMessageStatus(id, 2)
                refreshMessages()
                toast("仍没有在线成员")
                return
            }
            Thread {
                var delivered = 0
                for ((fp, ip, port) in targets) {
                    val bubble = Wire.textBubble(fingerprint, fp, text, gid,
                        id = id, time = msg.optLong("time"))
                    if (postTextWithRetry(ip, port, bubble)) delivered++
                }
                store.setMessageStatus(id, if (delivered > 0) 0 else 2)
                mainHandler.post { refreshMessages(); refreshGroups() }
            }.start()
            return
        }
        val peer = requirePeer() ?: return
        val peerFp = peer.optString("fingerprint")
        val target = resolve(peer) ?: run { toast("对端无地址"); return }
        val bubble = Wire.textBubble(fingerprint, peer.optString("fingerprint"), text,
            id = id, time = msg.optLong("time"))
        store.setMessageStatus(id, 1)
        refreshMessages()
        Thread {
            val ok = postTextWithRetry(target.first, target.second, bubble, peerFp)
            store.setMessageStatus(id, if (ok) 0 else 2)
            mainHandler.post { refreshMessages(); refreshDevices() }
        }.start()
    }

    // ---------- message & conversation operations (v2D) ----------

    /** Long-press menu on a bubble: copy / open / resend / delete one. */
    private fun showMessageMenu(msg: JSONObject) {
        val outgoing = msg.optString("from") == fingerprint
        val isText = msg.optInt("type") == Wire.TYPE_TEXT
        val hasPath = msg.optString("filePath").isNotEmpty()
        val imageMsg = !isText && Media.isImage(msg.optString("fileName"))
        val labels = mutableListOf<String>()
        val actions = mutableListOf<() -> Unit>()
        if (isText) {
            labels += "复制文字"
            actions += { copyText(msg.optString("text")) }
        } else if (imageMsg && hasPath) {
            labels += "查看大图"
            actions += { openImagePreview(msg) }
            labels += "保存到相册"
            actions += { saveImageToDownloads(msg) }
        } else if (hasPath) {
            labels += "打开文件"
            actions += { openFile(msg.optString("filePath")) }
            labels += "另存为…"
            actions += { saveAsDialog(msg) }
        }
        if (outgoing && failed(outgoing, msg.optInt("status"))) {
            labels += "重新发送"
            actions += { retryText(msg) }
        }
        labels += "删除这条"
        actions += { confirmDeleteMessage(msg) }
        AlertDialog.Builder(this, dlgTheme())
            .setTitle(if (isText) "消息" else msg.optString("fileName"))
            .setItems(labels.toTypedArray()) { _, which -> actions[which]() }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun confirmDeleteMessage(msg: JSONObject) {
        AlertDialog.Builder(this, dlgTheme())
            .setTitle("删除这条消息？")
            .setMessage("只删除本机记录，对方不会受影响，且不可恢复。")
            .setPositiveButton("删除") { _, _ ->
                store.deleteMessage(msg.optString("id"))
                refreshMessages()
                refreshDevices()
                refreshGroups()
                toast("已删除")
            }
            .setNegativeButton("取消", null)
            .show()
            .danger()
    }

    /** Long-press on a conversation row: pin / mark read / delete. */
    private fun showConversationMenu(position: Int) {
        if (listMode == MODE_GROUPS) {
            val group = groupsAdapter.item(position) ?: return
            val gid = group.optString("id")
            val pinned = group.optInt("pinned") > 0
            val labels = arrayOf(if (pinned) "取消置顶" else "置顶", "标为已读", "删除会话")
            AlertDialog.Builder(this, dlgTheme())
                .setTitle(group.optString("name").ifEmpty { "群聊" })
                .setItems(labels) { _, which ->
                    when (which) {
                        0 -> {
                            store.setGroupPinned(gid, !pinned)
                            refreshGroups()
                            toast(if (pinned) "已取消置顶" else "已置顶")
                        }
                        1 -> {
                            markGroupRead(gid)
                            refreshGroups()
                            toast("已标为已读")
                        }
                        else -> confirmDeleteGroup(group)
                    }
                }
                .setNegativeButton("取消", null)
                .show()
            return
        }
        val dev = devicesAdapter.item(position) ?: return
        val fp = dev.optString("fingerprint")
        val pinned = dev.optInt("pinned") > 0
        val labels = arrayOf(if (pinned) "取消置顶" else "置顶", "标为已读", "删除聊天记录")
        AlertDialog.Builder(this, dlgTheme())
            .setTitle(dev.optString("alias").ifEmpty { fp.take(8) })
            .setItems(labels) { _, which ->
                when (which) {
                    0 -> {
                        setPinnedForMachine(dev, !pinned)
                        refreshDevices()
                        toast(if (pinned) "已取消置顶" else "已置顶")
                    }
                    1 -> {
                        markRead(fp)
                        refreshDevices()
                        toast("已标为已读")
                    }
                    else -> confirmDeletePeer(dev)
                }
            }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun confirmDeletePeer(dev: JSONObject) {
        val fp = dev.optString("fingerprint")
        // One machine may hold history under several fingerprints; drop them all
        // so the conversation cannot reappear under a stale identity.
        val machines = machineRows(dev, store.devices()).map { it.optString("fingerprint") }
        AlertDialog.Builder(this, dlgTheme())
            .setTitle("删除聊天记录？")
            .setMessage("只删除本机记录，对端不受影响，且不可恢复。")
            .setPositiveButton("删除") { _, _ ->
                val edit = prefs.edit()
                for (peer in machines.ifEmpty { listOf(fp) }) {
                    store.deleteConversation(peer)
                    edit.remove("lastread_$peer")
                }
                edit.apply()
                refreshDevices()
                syncEmptyState()
                toast("已删除")
            }
            .setNegativeButton("取消", null)
            .show()
            .danger()
    }

    private fun confirmDeleteGroup(group: JSONObject) {
        val gid = group.optString("id")
        AlertDialog.Builder(this, dlgTheme())
            .setTitle("删除群会话？")
            .setMessage("本机记录会全部删除，并从本机移除这个群；其他成员不受影响。")
            .setPositiveButton("删除") { _, _ ->
                store.deleteGroup(gid)
                prefs.edit().remove("lastread_group_$gid").apply()
                if (currentGroup?.optString("id") == gid) closeChat()
                refreshGroups()
                syncEmptyState()
                toast("已删除")
            }
            .setNegativeButton("取消", null)
            .show()
            .danger()
    }

    /** After an identity merge the open chat has to follow the new fingerprint. */
    private fun remapCurrentPeer() {
        val peer = currentPeer ?: return
        val fp = peer.optString("fingerprint")
        val all = store.devices()
        if (all.any { it.optString("fingerprint") == fp }) return
        val moved = all.firstOrNull {
            it.optString("alias") == peer.optString("alias") &&
                it.optString("ip") == peer.optString("ip")
        } ?: return
        currentPeer = moved
        Runtime.foregroundPeer = moved.optString("fingerprint")
        refreshMessages()
    }

    /** ✓ in the list header: every conversation becomes read at once. */
    private fun markAllRead() {
        val all = store.devices()
        // Old fingerprints of a re-created identity carry history too.
        val rows = dedupeDevices(all).flatMap { machineRows(it, all) }
            .map { it.optString("fingerprint") }.toSet()
        for (fp in rows) markRead(fp)
        for (g in store.groups()) markGroupRead(g.optString("id"))
        refreshDevices()
        refreshGroups()
        toast("已全部标为已读")
    }

    private fun isPinnedPeer(fp: String): Boolean = prefs.getBoolean("pinned_$fp", false)

    /** Pin/unpin every fingerprint row of the same machine (alias + IP). */
    private fun setPinnedForMachine(dev: JSONObject, pinned: Boolean) {
        val edit = prefs.edit()
        for (member in machineRows(dev, store.devices())) {
            edit.putBoolean("pinned_${member.optString("fingerprint")}", pinned)
        }
        edit.apply()
    }

    private fun copyText(text: String) {
        getSystemService(ClipboardManager::class.java)
            .setPrimaryClip(ClipData.newPlainText("relaydesk", text))
        toast("已复制")
    }

    // ---------- settings (v2D) ----------

    private fun openSettings() {
        // 冷启动时 Activity 先 buildUi、后 startForegroundService，服务还没 onCreate，
        // 此刻读 Runtime 一定是「未运行」——真机上「在听却写未运行」就是这么来的。
        // 所以先按快照画，再在后台核实真实监听状态回填（不信任单一标志）。
        channelProbeListening = null
        refreshSettings()
        settingsScreen.visibility = View.VISIBLE
        listScreen.visibility = View.GONE
        verifyChannelState()
    }

    private fun closeSettings() {
        settingsScreen.visibility = View.GONE
        listScreen.visibility = View.VISIBLE
        refreshServiceState()
    }

    private fun addSection(title: String) {
        settingsBody.addView(TextView(this).apply {
            text = title
            setTextColor(getColor(R.color.textMuted)); textSize = 11f
            setPadding(dp(6), dp(16), dp(6), dp(6))
        })
    }

    private fun addRow(title: String, value: String, enabled: Boolean = true,
                       valueColor: Int = getColor(R.color.textMuted),
                       onClick: (() -> Unit)? = null): TextView {
        val row = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = roundRect(getColor(R.color.bgPanel), dp(12))
            setPadding(dp(14), dp(14), dp(14), dp(14))
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
                .apply { bottomMargin = dp(8) }
        }
        row.addView(TextView(this).apply {
            text = title
            setTextColor(if (enabled) getColor(R.color.textPrimary) else getColor(R.color.textMuted))
            textSize = 14f
            layoutParams = LinearLayout.LayoutParams(
                0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
        })
        val valueView = TextView(this).apply {
            text = value
            setTextColor(if (enabled) valueColor else getColor(R.color.textMuted))
            textSize = 12f; gravity = Gravity.END
            maxWidth = dp(200); maxLines = 1
            ellipsize = android.text.TextUtils.TruncateAt.END
        }
        row.addView(valueView)
        if (onClick != null && enabled) {
            row.isClickable = true
            row.setOnClickListener { onClick() }
        }
        settingsBody.addView(row)
        return valueView
    }

    /**
     * Shows the model gateway handed over by the desktop pairing QR.
     *
     * The model names used to be a hardcoded list (`glm-5.3-flash / step-5-preview
     * / …`) which drifts from what the workstation actually serves — on this
     * network those names resolve to nothing. They now come from the gateway's
     * own `/v1/models`, so the dialog shows exactly what this phone can pick.
     */
    private fun showModelGatewayDialog() {
        val base = prefs.getString("model_base", "").orEmpty()
        val token = prefs.getString("model_token", "").orEmpty()
        if (base.isEmpty()) {
            AlertDialog.Builder(this, dlgTheme())
                .setTitle("模型网关")
                .setMessage("还没有配置。\n\n电脑 RelayDesk「显示连接二维码…」扫码可自动配置；" +
                    "也可以手动填写地址与令牌（在电脑设置页「复制手机配置」里能看到）。")
                .setPositiveButton("手动填写") { _, _ -> editModelGateway() }
                .setNegativeButton("关闭", null)
                .show()
            return
        }
        val masked = if (token.length > 12) token.take(6) + "…" + token.takeLast(4) else token
        val dialog = AlertDialog.Builder(this, dlgTheme())
            .setTitle("模型网关")
            .setMessage("地址：$base\n令牌：$masked\n\n正在读取模型列表…")
            .setPositiveButton("测试补全") { _, _ -> testModelGateway(base, token) }
            .setNeutralButton("复制配置") { _, _ ->
                copyText("Base URL: $base\nAPI Key: $token\nModel: " +
                    (modelGatewayModels.firstOrNull() ?: "glm-5.3-flash"))
            }
            .setNegativeButton("关闭", null)
            .create()
        dialog.show()
        // 列表来自网关实时目录；拿不到就退回提示手填，不阻塞弹窗。
        Thread {
            val models = fetchGatewayModels(base, token)
            mainHandler.post {
                val body = if (models.isEmpty()) {
                    "地址：$base\n令牌：$masked\n\n未能读取模型列表（网关不可达？）\n可手动填模型名。"
                } else {
                    val shown = models.take(6).joinToString(" / ")
                    val more = if (models.size > 6) " 等 ${models.size} 个" else ""
                    "地址：$base\n令牌：$masked\n\n模型：$shown$more"
                }
                dialog.setMessage(body)
            }
        }.start()
    }

    /** 拉网关的实时模型目录；只取短名（`ccs-claude-<route>--<model>` 的后半段）。 */
    private fun fetchGatewayModels(base: String, token: String): List<String> {
        modelGatewayModels = emptyList()
        val result = runCatching {
            val conn = java.net.URL(base.trimEnd('/') + "/v1/models")
                .openConnection() as java.net.HttpURLConnection
            conn.connectTimeout = 5000
            conn.readTimeout = 10000
            conn.setRequestProperty("x-api-key", token)
            conn.setRequestProperty("anthropic-version", "2023-06-01")
            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() }.orEmpty()
            conn.disconnect()
            if (code !in 200..299) return@runCatching emptyList<String>()
            val arr = org.json.JSONObject(text).optJSONArray("data") ?: return@runCatching emptyList<String>()
            val out = LinkedHashSet<String>()
            for (i in 0 until arr.length()) {
                val id = arr.optJSONObject(i)?.optString("id").orEmpty()
                if (id.isEmpty()) continue
                out.add(if (id.contains("--")) id.substringAfterLast("--") else id)
            }
            out.toList()
        }.getOrElse { emptyList() }
        modelGatewayModels = result
        return result
    }

    private fun editModelGateway() {
        val column = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(8), dp(20), dp(0))
        }
        val baseEdit = dialogField("http://192.168.1.10:18993",
            prefs.getString("model_base", "").orEmpty())
        val tokenEdit = dialogField("rd-…",
            prefs.getString("model_token", "").orEmpty())
        column.addView(baseEdit)
        column.addView(tokenEdit)
        AlertDialog.Builder(this, dlgTheme())
            .setTitle("模型网关")
            .setView(column)
            .setPositiveButton("保存") { _, _ ->
                val base = baseEdit.text.toString().trim().trimEnd('/')
                if (base.isEmpty()) {
                    toast("地址不能为空")
                } else {
                    prefs.edit().putString("model_base", base)
                        .putString("model_token", tokenEdit.text.toString().trim())
                        .apply()
                    toast("已保存模型网关")
                    refreshSettings()
                }
            }
            .setNegativeButton("取消", null)
            .show()
    }

    /**
     * 「测试补全」：真的发一次 `/v1/messages`。
     *
     * 原来只打 `/health`，那只证明「端口有人听」——网关在但上游全挂时也会绿。
     * 现在走真实补全，并显示用的是哪个模型、耗时多少、回的是哪几个字。
     */
    private fun testModelGateway(base: String, token: String) {
        Thread {
            val model = modelGatewayModels.firstOrNull() ?: "glm-5.3-flash"
            val result = runCatching {
                val payload = org.json.JSONObject()
                    .put("model", model)
                    .put("max_tokens", 200)
                    .put("messages", org.json.JSONArray().put(
                        org.json.JSONObject()
                            .put("role", "user")
                            .put("content", "只回答两个字：通了")))
                    .toString()
                val began = System.currentTimeMillis()
                val conn = java.net.URL(base.trimEnd('/') + "/v1/messages")
                    .openConnection() as java.net.HttpURLConnection
                conn.requestMethod = "POST"
                conn.doOutput = true
                conn.connectTimeout = 5000
                conn.readTimeout = 180000
                conn.setRequestProperty("content-type", "application/json")
                conn.setRequestProperty("x-api-key", token)
                conn.setRequestProperty("anthropic-version", "2023-06-01")
                conn.outputStream.use { it.write(payload.toByteArray(Charsets.UTF_8)) }
                val code = conn.responseCode
                val stream = if (code in 200..299) conn.inputStream else conn.errorStream
                val text = stream?.bufferedReader()?.use { it.readText() }.orEmpty()
                conn.disconnect()
                val ms = System.currentTimeMillis() - began
                if (code !in 200..299) {
                    "补全失败 HTTP $code\n${text.take(200)}"
                } else {
                    val json = org.json.JSONObject(text)
                    val content = json.optJSONArray("content")
                    val answer = StringBuilder()
                    val thinking = StringBuilder()
                    if (content != null) {
                        for (i in 0 until content.length()) {
                            val block = content.optJSONObject(i) ?: continue
                            when (block.optString("type")) {
                                "text" -> answer.append(block.optString("text"))
                                "thinking" -> thinking.append(block.optString("thinking"))
                            }
                        }
                    }
                    val used = json.optString("model").ifEmpty { model }
                    val stop = json.optString("stop_reason")
                    val textOut = answer.toString().trim()
                    // 区分两件事：
                    //  - 链路断：拿不到 200 / 解析失败 -> 上面分支已覆盖；
                    //  - 预算耗尽：200 但正文空、只有思考、stop_reason=max_tokens。
                    //    推理模型在 max_tokens 小时常这样，**不是故障**，所以算通过，
                    //    但要把「只回了思考」说清楚，避免误判成网关坏了。
                    when {
                        textOut.isNotEmpty() ->
                            "补全成功\n模型 $used · ${ms}ms\n「${textOut.take(60)}」"
                        thinking.isNotEmpty() ->
                            "补全成功（模型只回思考，未产出正文）\n" +
                                "模型 $used · ${ms}ms · stop=$stop · " +
                                "思考 ${thinking.length} 字\n" +
                                "「${thinking.toString().trim().take(60)}」"
                        else ->
                            "补全返回空正文\n模型 $used · ${ms}ms · stop=$stop"
                    }
                }
            }.getOrElse { "连接失败：${it.message ?: it.javaClass.simpleName}" }
            // 同时写 logcat：远程/CI 没有界面时也能自证（HyperOS 禁输入注入）。
            android.util.Log.i("RelayDeskProbe", "completion: " +
                result.replace("\n", " | "))
            mainHandler.post { toast(result) }
        }.start()
    }

    /** Rebuilt on every open so port / IME / alias are never stale. */
    private fun refreshSettings() {
        settingsGen++
        settingsBody.removeAllViews()

        addSection("本机")
        addRow("名称", alias) { editAliasDialog() }
        addRow("设备号", fingerprint.take(8)) { copyText(fingerprint) }
        addRow("配对二维码", "查看 ›") { showQrDialog() }
        // 身份层诊断：有密钥的配对必须签名，旧配对（无密钥）走兼容路径。
        addRow("共享密钥", secretSummaryLabel(),
            valueColor = if (store.legacyPairCount() > 0) getColor(R.color.textMuted)
                         else getColor(R.color.accent)) { showSecretSummaryDialog() }

        addSection("模型网关")
        val gatewayBase = prefs.getString("model_base", "").orEmpty()
        addRow("网关地址", gatewayBase.ifEmpty { "未配置" }) { showModelGatewayDialog() }

        addSection("通道")
        // 状态以「端口真的在听吗」为准；serviceRunning 只说明服务对象在。
        channelReceiveView = addRow("后台接收", channelReceiveLabel(),
            valueColor = channelStateColor()) { onChannelRowTap() }
        channelPortView = addRow("监听端口", channelPortLabel(),
            valueColor = channelStateColor()) { onChannelRowTap() }
        channelAddressView = addRow("本机地址", channelAddressLabel())

        addSection("文件")
        addRow("保存目录", "Download/RelayDesk") { copyText(fileSaveDir().absolutePath) }

        addSection("提醒")
        val notifyOn = prefs.getBoolean("notify_enabled", true)
        addRow("消息通知", if (notifyOn) "已开启" else "已关闭",
            valueColor = if (notifyOn) getColor(R.color.accent)
                         else getColor(R.color.textMuted)) {
            prefs.edit().putBoolean("notify_enabled", !notifyOn).apply()
            refreshSettings()
            toast(if (notifyOn) "通知已关闭" else "通知已开启")
        }

        addSection("输入法与显示")
        addRow("当前输入法", imeLabel())
        addRow("实体键盘", if (hasHardwareKeyboard()) "已连接" else "未连接")
        addRow("切换输入法", "系统设置 ›") { openImeSettings() }
        val lightTheme = wantsLightTheme()
        addRow("主题", if (lightTheme) "浅色" else "深色") { switchTheme(!lightTheme) }

        addSection("关于")
        addRow("版本", versionName())
        addRow("连接方式", "局域网直连 · 无需账号")
    }

    // ---------- channel state (settings) ----------

    /** 设置页「共享密钥」一行：已建密钥的配对 / 仍是旧协议的配对。 */
    private fun secretSummaryLabel(): String {
        val withKey = store.pairSecretCount()
        val legacy = store.legacyPairCount()
        if (withKey == 0 && legacy == 0) return "尚无配对"
        return "已建密钥 $withKey · 旧配对 $legacy"
    }

    /**
     * 身份层诊断：有 secret 的 peer 签名请求才被信任；旧配对没有 secret，
     * 只保留「来源地址与记录一致」的普通调用，地址一变就必须重新配对。
     * 这里列出哪些设备还是旧配对，方便一台一台重新配对升级。
     */
    private fun showSecretSummaryDialog() {
        val withKey = store.pairSecretCount()
        val legacy = store.legacyPairCount()
        val legacyNames = store.devices()
            .filter { it.optString("fingerprint").isNotEmpty() }
            .filter { store.isPaired(it.optString("fingerprint")) }
            .filter { !store.hasPairSecret(it.optString("fingerprint")) }
            .map { it.optString("alias").ifEmpty { it.optString("fingerprint").take(8) } }
            .distinct()
        val body = buildString {
            append("已建立共享密钥：$withKey 台\n")
            append("旧配对（无密钥）：$legacy 台\n\n")
            append("有密钥的设备：所有请求带 HMAC 签名，来源不可伪造；")
            append("地址漂移直接按签名写回，不再相信自报的 fingerprint。\n")
            if (legacyNames.isNotEmpty()) {
                append("\n旧配对设备：").append(legacyNames.joinToString("、"))
                append("\n与它们重新配对一次即可升级到签名身份。")
            }
        }
        AlertDialog.Builder(this, dlgTheme())
            .setTitle("共享密钥")
            .setMessage(body)
            .setPositiveButton("关闭", null)
            .show()
    }

    /**
     * 通道四态文案。顺序照桌面设置页的教训：先看服务在不在，再看端口在不在听，
     * 否则「已开启但端口被占」会被写成「运行中」（tests/test_gui_model_gateway.py
     * 里同一条规则）。探测未完成时写「检测中…」，不写「未开启」。
     *
     * 判定优先级：**服务自己报的绑定状态可信**（`Runtime.channelListening` 只在
     * `startChannel()` 成功后置 true），回环自证只用来「补真」——冷启动时 Activity
     * 先画设置页、服务稍后才绑定，那一瞬间探测落空不代表没在听，绝不能反向把
     * 服务报的 true 改成 false（旧实现在这里把「在听」写成了「未监听」）。
     */
    private fun channelIsListening(): Boolean =
        Runtime.channelListening || channelProbeListening == true

    private fun channelReceiveLabel(): String = when {
        channelIsListening() -> "在听"
        channelProbeListening == false && !Runtime.serviceRunning -> "未开启"
        Runtime.serviceRunning -> "已开启 · 未监听"
        else -> "检测中…"
    }

    private fun channelPortLabel(): String = when {
        channelIsListening() && Runtime.servicePort > 0 -> Runtime.servicePort.toString()
        channelIsListening() -> "在听"
        Runtime.serviceRunning -> "— · 点此重试"
        else -> "—"
    }

    /** 没有局域网地址不等于收不到：USB/adb 转发走回环，通道照样在听。 */
    private fun channelAddressLabel(): String {
        val ip = localIpv4()
        if (ip.isNotEmpty()) return ip
        return if (channelIsListening()) "未连 Wi-Fi · USB/adb 可收"
               else "未连接 Wi-Fi"
    }

    private fun channelStateColor(): Int = when {
        channelIsListening() -> getColor(R.color.accent)
        Runtime.serviceRunning -> getColor(R.color.danger)
        else -> getColor(R.color.textMuted)
    }

    private fun renderChannelRows() {
        val color = channelStateColor()
        channelReceiveView?.apply { text = channelReceiveLabel(); setTextColor(color) }
        channelPortView?.apply { text = channelPortLabel(); setTextColor(color) }
        channelAddressView?.text = channelAddressLabel()
    }

    /** 回环 ping 自己的设备通道，返回真实监听端口；null = 这次没答话。 */
    private fun liveChannelPort(): Int? {
        val candidates = (listOf(Runtime.servicePort) + listOf(Wire.DEVICE_PORT, 18991))
            .filter { it in 1..65535 }.distinct()
        for (port in candidates) {
            try {
                val modal = ChannelClient.pingV2("127.0.0.1", port, fingerprint, alias,
                    Runtime.servicePort.takeIf { it > 0 } ?: port, timeoutMs = 900)
                val gotFp = modal.optString("fingerprint")
                val gotPort = modal.optInt("port", 0)
                if (gotFp == fingerprint) {
                    android.util.Log.i("RD", "channel probe: 127.0.0.1:$port answered" +
                        " fingerprint=${gotFp.take(8)} port=$gotPort -> ours, listening")
                    return port
                }
                android.util.Log.i("RD", "channel probe: 127.0.0.1:$port answered" +
                    " fingerprint=${gotFp.take(8)} -> not ours")
            } catch (e: Exception) {
                android.util.Log.i("RD", "channel probe: 127.0.0.1:$port" +
                    " ${e.javaClass.simpleName}: ${e.message}")
            }
        }
        return null
    }

    /**
     * 后台核实真实监听状态，回填「通道」三行；不阻塞主线程。
     *
     * 冷启动时 Activity 先画设置页、RelayService 稍后才绑定端口，第一次探测落空
     * 是正常竞态，所以隔 800ms 再自证（未监听时 connect 被拒是毫秒级），最多
     * [CHANNEL_PROBE_TRIES] 次。**探测失败不清 `Runtime.channelListening`**：
     * 那个标志由服务在绑定成功后置 true，是更权威的证据。
     */
    private fun verifyChannelState(attempt: Int = 0) {
        val gen = settingsGen
        Thread {
            val livePort = liveChannelPort()
            mainHandler.post {
                if (gen != settingsGen || isFinishing) return@post
                if (livePort != null) {
                    Runtime.channelListening = true
                    Runtime.servicePort = livePort
                    Runtime.serviceRunning = true
                    channelProbeListening = true
                    renderChannelRows()
                    refreshServiceState()
                    return@post
                }
                if (attempt < CHANNEL_PROBE_TRIES - 1) {
                    mainHandler.postDelayed({
                        if (gen == settingsGen) verifyChannelState(attempt + 1)
                    }, CHANNEL_PROBE_DELAY_MS)
                    return@post
                }
                android.util.Log.e("RD", "channel probe: no answer after" +
                    " $CHANNEL_PROBE_TRIES tries" +
                    " (serviceRunning=${Runtime.serviceRunning}" +
                    " flagListening=${Runtime.channelListening})")
                channelProbeListening = false
                renderChannelRows()
                refreshServiceState()
            }
        }.start()
    }

    private fun onChannelRowTap() {
        when {
            channelIsListening() ->
                toast("设备通道正在监听 :${Runtime.servicePort}")
            Runtime.serviceRunning -> retryChannelNow()
            else -> {
                RelayService.start(this)
                toast("正在启动后台接收…")
                mainHandler.postDelayed({ verifyChannelState() }, 1200)
            }
        }
    }

    /** 「已开启 · 未监听」的可操作出口：重新绑定 8891/18991。 */
    private fun retryChannelNow() {
        val svc = Runtime.service
        if (svc == null) {
            RelayService.start(this)
            toast("正在启动后台接收…")
            mainHandler.postDelayed({ verifyChannelState() }, 1200)
            return
        }
        toast("正在重试 8891/18991…")
        Thread {
            val port = svc.retryChannel()
            mainHandler.post {
                refreshSettings()
                refreshServiceState()
                toast(if (port != null) "后台接收已开启 :$port"
                      else "8891/18991 仍被占用，请关闭占用程序后重试")
                verifyChannelState()
            }
        }.start()
    }

    private fun editAliasDialog() {
        val input = dialogField("本机名称", alias)
        AlertDialog.Builder(this, dlgTheme())
            .setTitle("修改本机名称")
            .setView(input)
            .setPositiveButton("保存") { _, _ ->
                val name = input.text.toString().trim()
                if (name.isEmpty()) {
                    toast("名称不能为空")
                } else {
                    Identity.setAlias(this, name)
                    alias = name
                    Runtime.service?.announceNow()
                    refreshSettings()
                    refreshServiceState()
                    toast("已更新，对端重新发现后显示新名称")
                }
            }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun fileSaveDir(): java.io.File = java.io.File(
        Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS),
        "RelayDesk")

    private fun versionName(): String = try {
        packageManager.getPackageInfo(packageName, 0).versionName ?: "—"
    } catch (_: Exception) {
        "—"
    }

    private fun imeLabel(): String {
        val id = Settings.Secure.getString(contentResolver,
            Settings.Secure.DEFAULT_INPUT_METHOD).orEmpty()
        if (id.isEmpty()) return "—"
        // The system's own list is authoritative and needs no <queries>.
        val fromSystem = getSystemService(InputMethodManager::class.java)
            ?.enabledInputMethodList?.firstOrNull { it.id == id }
        val label = runCatching { fromSystem?.loadLabel(packageManager)?.toString() }
            .getOrNull()
        if (!label.isNullOrEmpty()) return label
        return runCatching {
            packageManager.getApplicationLabel(
                packageManager.getApplicationInfo(id.substringBefore('/'), 0)).toString()
        }.getOrNull() ?: id.substringBefore('/')
    }

    /** The magnetic keyboard reports as a hardware keyboard — worth showing. */
    private fun hasHardwareKeyboard(): Boolean =
        resources.configuration.keyboard != Configuration.KEYBOARD_NOKEYS

    private fun openImeSettings() {
        val opened = runCatching {
            startActivity(Intent(Settings.ACTION_INPUT_METHOD_SETTINGS))
            true
        }.getOrDefault(false)
        if (!opened) {
            runCatching { startActivity(Intent(Settings.ACTION_SETTINGS)) }
        }
    }

    @Deprecated("Deprecated in Java")
    override fun onBackPressed() {
        when {
            ::settingsScreen.isInitialized && settingsScreen.visibility == View.VISIBLE ->
                closeSettings()
            chatScreen.visibility == View.VISIBLE -> closeChat()
            else -> super.onBackPressed()
        }
    }

    /**
     * 把已落到本机缓存的文件发给某台设备。
     *
     * 抽出来是为了让自动化入口（`-e rdProbe sendfile -e peer <fp>`）能跑一次真实的
     * 「手机 → 电脑」文件传输：这台机器的文件选择器没法用脚本驱动，而文件收发是
     * 用户最常报障的那条链路。
     *
     * 与界面发文件共用 [deliverFileWithRepair]：失败后核实对端身份再重试一次，
     * 不再「连不上就结束」。群聊文件发送仍在 onActivityResult 里内联（那条路径
     * 本机无法回归验证，不动它）。
     */
    private fun sendCachedFileToPeer(file: java.io.File, sendName: String,
                                     mime: String, peer: JSONObject): Boolean {
        val fp = peer.optString("fingerprint")
        val target = resolve(peer)
        if (target == null) {
            android.util.Log.e("RelayDeskProbe",
                "sendfile failed: 对端 ${fp.take(8)} 没有可用地址" +
                "（重新发现或手动添加地址后重试）")
            return false
        }
        val rid = Wire.newId()
        store.addMessage(rid, fingerprint, fp, Wire.TYPE_FILE,
            System.currentTimeMillis(), "", fileName = sendName, fileSize = file.length(),
            filePath = file.absolutePath, status = 1)
        mainHandler.post { refreshMessages() }
        val outcome = deliverFileWithRepair(fp, target.first, target.second, rid,
            sendName, mime, file) { sent ->
            live[rid] = JSONObject().put("rid", rid)
                .put("got", sent).put("total", file.length())
                .put("done", sent >= file.length())
            mainHandler.post { refreshMessages() }
        }
        store.setMessageStatus(rid, if (outcome.ok) 0 else 2)
        mainHandler.post { refreshMessages(); refreshDevices() }
        if (outcome.ok) {
            android.util.Log.i("RelayDeskProbe",
                "sendfile ok -> $sendName ${file.length()}B to ${fp.take(8)}" +
                " via ${outcome.detail}")
        } else {
            android.util.Log.e("RelayDeskProbe", "sendfile failed: ${outcome.detail}")
        }
        return outcome.ok
    }

    /** 文件投递结果：detail 成功时是落点，失败时是「试过哪些地址 + 最后错误」。 */
    private data class FileSendOutcome(val ok: Boolean, val detail: String)

    /**
     * 文件投递（手机→对端）：先投文件气泡，再上传文件体。
     *
     * 与文本发送同一套策略（[postTextWithRetry]：缓存优先、失败才修，对齐桌面
     * routing.deliver_with_repair）：第一轮用设备表里的地址；失败后向该地址、
     * 兄弟端口和回环 127.0.0.1 逐个做 `/rd/v1/challenge`（空 body + 共享密钥
     * 签名），**只有验签通过且返回 fingerprint == 目标 peer** 才算命中，命中
     * 就把真实入口写回设备表并重试一次。旧配对（无密钥）证明不了身份 —— 不做
     * 自报指纹的盲修，直接报「需要重新配对」。仍失败时把试过的入口和最后错误
     * 一起带回，而不是只留一句「Failed to connect to …」。
     */
    private fun deliverFileWithRepair(peerFp: String, ip0: String, port0: Int,
                                      rid: String, sendName: String, mime: String,
                                      file: java.io.File, groupId: String = "",
                                      onProgress: ((Long) -> Unit)? = null): FileSendOutcome {
        val size = file.length()
        var ip = ip0
        var port = port0
        val tried = mutableListOf("$ip0:$port0")
        var verifyNote = ""
        var lastError = "未知错误"
        var attempt = 0
        while (attempt < 2) {
            attempt++
            try {
                ChannelClient.postBubble(ip, port,
                    Wire.fileBubble(fingerprint, peerFp, rid, sendName, mime, size, groupId),
                    timeoutMs = if (attempt == 1) 8000 else 5000)
                java.io.FileInputStream(file).use { input ->
                    ChannelClient.uploadFile(ip, port, rid, sendName, size, input,
                        peerFp = peerFp, onProgress = onProgress)
                }
                android.util.Log.i("RD", "file delivered $rid -> $ip:$port" +
                    " (attempt=$attempt)")
                return FileSendOutcome(true, "$ip:$port")
            } catch (e: Exception) {
                lastError = "${e.javaClass.simpleName}: ${e.message}"
                android.util.Log.e("RD", "file send attempt=$attempt" +
                    " to $ip:$port failed: $lastError")
                if (attempt == 1 && peerFp.isNotEmpty()) {
                    // 只修一次：必须用共享密钥证明过对端才值得再试；证明不了
                    // 就带着原因失败（不再凭 ping_v2 自报的 fingerprint 换地址）。
                    val probe = reprobePeer(ip, port, peerFp, alsoLoopback = true)
                    val live = probe.target
                    if (live == null) {
                        verifyNote = probe.note
                        break
                    } else if (live.first == ip && live.second == port) {
                        verifyNote = "签名核实命中但入口未变（可能是瞬时故障）"
                    } else {
                        ip = live.first
                        port = live.second
                        tried.add("$ip:$port")
                        verifyNote = "签名核实后改投 $ip:$port（设备表已更新）"
                    }
                }
            }
        }
        val detail = buildString {
            append("试过 ").append(tried.joinToString("、"))
            if (verifyNote.isNotEmpty()) append("；").append(verifyNote)
            append("；最后错误：").append(lastError)
        }
        return FileSendOutcome(false, detail)
    }

    private fun attachFile() {
        if (!hasChatTarget()) return
        val intent = Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
            addCategory(Intent.CATEGORY_OPENABLE)
            type = "*/*"
        }
        startActivityForResult(Intent.createChooser(intent, "选择要发送的文件"), ATTACH_REQUEST)
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode == QR_SCAN_REQUEST) {
            val payload = data?.getStringExtra(QrScanActivity.EXTRA_RESULT)
            if (resultCode == RESULT_OK && !payload.isNullOrEmpty()) handleScannedCode(payload)
            return
        }
        if (requestCode == SAVE_AS_REQUEST) {
            val target = data?.data
            val msg = saveAsMessage
            saveAsMessage = null
            if (resultCode == RESULT_OK && target != null && msg != null) copyToUri(msg, target)
            return
        }
        if (requestCode != ATTACH_REQUEST || resultCode != RESULT_OK ||
            data?.data == null) return
        val group = currentGroup
        if (group != null && store.isGroupLeft(group.optString("id"))) {
            toast("已退出该群，不能再发送")
            return
        }
        val peer = if (group == null) requirePeer() ?: return else null
        val uri = data.data!!
        Thread {
            var name = "file"
            var size = 0L
            var rid: String? = null
            try {
                contentResolver.query(uri, null, null, null, null)?.use { c ->
                    val nameIdx = c.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                    val sizeIdx = c.getColumnIndex(OpenableColumns.SIZE)
                    if (c.moveToFirst()) {
                        if (nameIdx >= 0) name = c.getString(nameIdx) ?: name
                        if (sizeIdx >= 0) size = c.getLong(sizeIdx)
                    }
                }
                if (size <= 0) {
                    contentResolver.openInputStream(uri)!!.use { s ->
                        var n = 0L
                        val buf = ByteArray(1 shl 20)
                        while (true) { val r = s.read(buf); if (r < 0) break; n += r }
                        size = n
                    }
                }
                val newRid = Wire.newId()
                rid = newRid
                val mime = contentResolver.getType(uri) ?: "application/octet-stream"
                // v2E: photos are compressed and thumbnailed before upload, and
                // every outgoing file gets a cache copy so a retry does not depend
                // on how long the picker's URI grant lasts.
                val prepared = if (mime.startsWith("image/"))
                    Media.prepareImage(this@MainActivity, uri, newRid, name, size) else null
                val localFile = prepared?.file
                    ?: Media.copyToCache(this@MainActivity, uri, newRid, name)
                val sendName = prepared?.name ?: name
                val sendSize = localFile.length()
                if (sendSize <= 0) throw IllegalStateException("文件为空")
                if (group != null) {
                    val gid = group.optString("id")
                    store.addMessage(newRid, fingerprint, "", Wire.TYPE_FILE,
                        System.currentTimeMillis(), gid, fileName = sendName,
                        fileSize = sendSize, status = 1,
                        filePath = localFile.absolutePath)
                    mainHandler.post { refreshMessages() }
                    // 群聊文件与单聊共用同一条 repair 链：原地址 → 兄弟端口
                    // (8891/18991) → 127.0.0.1 回环，每一步都要求对端用共享
                    // 密钥通过 /rd/v1/challenge 验签、且返回的 fingerprint ==
                    // 目标成员指纹，才写回并重试一次；旧配对无密钥则要求重新配对。
                    val targets = groupTargets(gid)
                    var delivered = 0
                    val failures = mutableListOf<String>()
                    for ((fp, ip, port) in targets) {
                        val outcome = deliverFileWithRepair(fp, ip, port, newRid,
                            sendName, mime, localFile, groupId = gid) { sent ->
                            live[newRid] = JSONObject().put("rid", newRid)
                                .put("got", sent).put("total", sendSize)
                                .put("done", sent >= sendSize)
                            mainHandler.post { refreshMessages() }
                        }
                        if (outcome.ok) {
                            delivered++
                        } else {
                            // 一位成员不可达不影响其余成员；失败原因要带回去。
                            failures.add("${fp.take(8)}: ${outcome.detail}")
                            android.util.Log.e("RD", "group file -> ${fp.take(8)}" +
                                " failed: ${outcome.detail}")
                        }
                    }
                    val ok = delivered > 0
                    store.setMessageStatus(newRid, if (ok) 0 else 2)
                    mainHandler.post {
                        refreshMessages(); refreshGroups()
                        toast(when {
                            targets.isEmpty() -> "没有在线成员，文件未送达"
                            !ok -> "文件未送达（${failures.first()}）"
                            failures.isNotEmpty() -> "文件已发送给 $delivered/${targets.size}" +
                                " 位成员；未送达：${failures.first()}"
                            else -> "文件已发送给 $delivered 位成员"
                        })
                    }
                    return@Thread
                }
                val target = resolve(peer!!) ?: throw IllegalStateException("对端无地址")
                val fp = peer.optString("fingerprint")
                store.addMessage(newRid, fingerprint, fp, Wire.TYPE_FILE,
                    System.currentTimeMillis(), "", fileName = sendName,
                    fileSize = sendSize, filePath = localFile.absolutePath, status = 1)
                mainHandler.post { refreshMessages() }
                // 与 rdProbe sendfile 同一条投递路径：失败后核实身份再重试一次。
                val outcome = deliverFileWithRepair(fp, target.first, target.second,
                    newRid, sendName, mime, localFile) { sent ->
                    live[newRid] = JSONObject().put("rid", newRid)
                        .put("got", sent).put("total", sendSize)
                        .put("done", sent >= sendSize)
                    mainHandler.post { refreshMessages() }
                }
                if (!outcome.ok) throw IllegalStateException(outcome.detail)
                store.setMessageStatus(newRid, 0)
                mainHandler.post {
                    refreshMessages(); refreshDevices(); toast("文件已发送")
                }
            } catch (e: Exception) {
                android.util.Log.e("RD", "file send failed", e)
                rid?.let { store.setMessageStatus(it, 2) }
                mainHandler.post {
                    refreshMessages()
                    toast("文件发送失败：${e.message}")
                }
            }
        }.start()
    }
}
