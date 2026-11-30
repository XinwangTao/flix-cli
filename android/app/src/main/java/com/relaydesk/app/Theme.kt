package com.relaydesk.app

import android.content.Context
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.text.TextUtils
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.LinearLayout
import android.widget.TextView

/**
 * Design tokens and small view builders for the phone UI.
 *
 * The colours already lived in res/values{,night}/colors.xml and mirror the
 * desktop palette; what was missing was a **scale** — paddings, radii and type
 * sizes were picked per call site, so rows drifted apart and the list read as a
 * wall of similar-sized text. Everything visual should come from here now, so a
 * single change retunes the whole app.
 *
 * Rules of thumb baked into the numbers:
 *   - 8dp grid (4dp only for optical nudges like chip padding)
 *   - one accent, one danger; status is a dot or a word, never a third colour
 *   - tap targets >= 44dp, list rows >= 68dp
 *   - text: 21 header / 15.5 title / 14 body / 12.5 preview / 11 meta
 */
/** dp -> px, the one conversion every builder here needs. */
fun Context.dp(v: Int): Int = (v * resources.displayMetrics.density).toInt()

object Dp {
    const val XS = 4
    const val SM = 8
    const val MD = 12
    const val LG = 16
    const val XL = 24

    const val TOUCH = 44
    const val ROW_MIN = 68
}

object Radius {
    const val CHIP = 8
    const val CARD = 16
    const val BUBBLE = 20
    const val BUBBLE_TAIL = 6
    const val FIELD = 22
    const val CIRCLE = 999
}

object Type {
    const val HEADER = 21f
    const val TITLE = 15.5f
    const val BODY = 14f
    const val PREVIEW = 12.5f
    const val META = 11f
    const val MICRO = 10f
}

object Palette {
    fun bg(ctx: Context) = color(ctx, R.color.bg)
    fun panel(ctx: Context) = color(ctx, R.color.bgPanel)
    fun header(ctx: Context) = color(ctx, R.color.bgHeader)
    fun primary(ctx: Context) = color(ctx, R.color.textPrimary)
    fun muted(ctx: Context) = color(ctx, R.color.textMuted)
    fun accent(ctx: Context) = color(ctx, R.color.accent)
    fun onAccent(ctx: Context) = color(ctx, R.color.textOnAccent)
    fun divider(ctx: Context) = color(ctx, R.color.divider)
    fun online(ctx: Context) = color(ctx, R.color.online)
    fun danger(ctx: Context) = color(ctx, R.color.danger)
    fun chipBg(ctx: Context) = color(ctx, R.color.chipBg)
    fun chipText(ctx: Context) = color(ctx, R.color.chipText)
    fun bubbleIn(ctx: Context) = color(ctx, R.color.bgBubbleIn)
    fun selected(ctx: Context) = color(ctx, R.color.selectedBg)

    private fun color(ctx: Context, id: Int): Int = ctx.getColor(id)
}

/** Round rect with an optional hairline outline; radius in dp. */
fun Context.roundRect(fill: Int, radiusDp: Int, stroke: Int? = null,
                      strokeDp: Int = 1): GradientDrawable =
    GradientDrawable().apply {
        shape = GradientDrawable.RECTANGLE
        cornerRadius = dp(radiusDp).toFloat()
        setColor(fill)
        if (stroke != null) setStroke(dp(strokeDp), stroke)
    }

/** Round rect with one squared corner — chat bubbles. */
fun Context.bubble(fill: Int, tailOnRight: Boolean): GradientDrawable =
    GradientDrawable().apply {
        shape = GradientDrawable.RECTANGLE
        cornerRadii = floatArrayOf(
            dp(Radius.BUBBLE).toFloat(), dp(Radius.BUBBLE).toFloat(),
            dp(Radius.BUBBLE).toFloat(), dp(Radius.BUBBLE).toFloat(),
            dp(Radius.BUBBLE).toFloat(), dp(Radius.BUBBLE).toFloat(),
            dp(Radius.BUBBLE).toFloat(), dp(Radius.BUBBLE).toFloat()
        )
        val tail = dp(Radius.BUBBLE_TAIL).toFloat()
        val big = dp(Radius.BUBBLE).toFloat()
        if (tailOnRight) {
            cornerRadii = floatArrayOf(big, big, big, big, big, big, tail, tail)
        } else {
            cornerRadii = floatArrayOf(big, big, big, big, tail, tail, big, big)
        }
        setColor(fill)
    }

fun Context.circle(fill: Int): GradientDrawable =
    GradientDrawable().apply {
        shape = GradientDrawable.OVAL
        setColor(fill)
    }

fun Context.ring(fill: Int, ring: Int, ringDp: Int = 2): GradientDrawable =
    GradientDrawable().apply {
        shape = GradientDrawable.OVAL
        setColor(fill)
        setStroke(dp(ringDp), ring)
    }

/** Text with the app's type scale; one place to change weight or colour rules. */
fun Context.label(
    text: CharSequence,
    size: Float,
    color: Int,
    bold: Boolean = false,
    maxLines: Int = 1,
    gravity: Int = Gravity.START,
): TextView = TextView(this).apply {
    this.text = text
    textSize = size
    setTextColor(color)
    if (bold) setTypeface(typeface, Typeface.BOLD)
    this.gravity = gravity
    this.maxLines = maxLines
    ellipsize = TextUtils.TruncateAt.END
    includeFontPadding = false
}

/** Small capsule used for port / state / pin markers. */
fun Context.chip(text: String, textColor: Int, fill: Int): TextView =
    TextView(this).apply {
        this.text = text
        textSize = Type.MICRO
        setTextColor(textColor)
        setPadding(dp(6), dp(2), dp(6), dp(2))
        background = roundRect(fill, Radius.CHIP)
        includeFontPadding = false
        gravity = Gravity.CENTER
    }

/** Square icon button sized for touch, with a soft fill. */
fun Context.iconButton(glyph: String, size: Float, fill: Int, fg: Int,
                       onClick: () -> Unit): TextView =
    TextView(this).apply {
        text = glyph
        textSize = size
        setTextColor(fg)
        gravity = Gravity.CENTER
        background = roundRect(fill, Radius.CHIP)
        layoutParams = LinearLayout.LayoutParams(dp(Dp.TOUCH), dp(Dp.TOUCH))
        minimumWidth = dp(Dp.TOUCH)
        minimumHeight = dp(Dp.TOUCH)
        setOnClickListener { onClick() }
        includeFontPadding = false
    }

/** Horizontal divider that reads as structure, not as a border. */
fun Context.hairline(): View = View(this).apply {
    setBackgroundColor(Palette.divider(this@hairline))
    layoutParams = LinearLayout.LayoutParams(
        ViewGroup.LayoutParams.MATCH_PARENT, dp(1)
    ).apply { topMargin = dp(Dp.SM); bottomMargin = dp(Dp.SM) }
}

/** Status word for a device: online reads as a state, offline as a fact. */
fun Context.statusText(online: Boolean, lastSeenMs: Long): String {
    if (online) return "在线"
    if (lastSeenMs <= 0L) return "未见"
    val d = System.currentTimeMillis() - lastSeenMs
    return when {
        d < 60_000 -> "刚刚在线"
        d < 3_600_000 -> "${d / 60_000} 分钟前"
        d < 86_400_000 -> "${d / 3_600_000} 小时前"
        else -> "${d / 86_400_000} 天前"
    }
}
