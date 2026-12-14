package sp1xx.app

import android.animation.ValueAnimator
import android.app.Activity
import android.app.Dialog
import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Matrix
import android.graphics.Paint
import android.graphics.drawable.ColorDrawable
import android.graphics.drawable.GradientDrawable
import android.os.Build
import android.text.TextUtils
import android.util.TypedValue
import android.view.GestureDetector
import android.view.Gravity
import android.view.KeyEvent
import android.view.MotionEvent
import android.view.ScaleGestureDetector
import android.view.View
import android.view.ViewGroup
import android.view.WindowInsets
import android.view.WindowManager
import android.view.animation.DecelerateInterpolator
import android.widget.Button
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.OverScroller
import android.widget.ProgressBar
import android.widget.TextView
import kotlin.math.max
import kotlin.math.min
import kotlin.math.pow
import kotlin.math.roundToInt

/**
 * The zoom of a picture [contentW] x [contentH] pixels big (the content)
 * in a view: content pixel (x, y) shows at view pixel (offsetX + x * scale,
 * offsetY + y * scale). At [fit] all of it shows, [margin] view pixels from
 * the view's edges; it zooms from there up to [maxPixels] view pixels a
 * content pixel (or 4 x fit if that is more). Along an axis where it is
 * smaller than the view it is centred; where it is larger it cannot be
 * moved so far that a gap opens at an edge. Plain Kotlin (no android.*):
 * unit-tested on the JVM.
 */
class ZoomState(
    val contentW: Float,
    val contentH: Float,
    private val margin: Float = 0f,
    private val maxPixels: Float = 2f,
) {
    var viewW = 0f
        private set
    var viewH = 0f
        private set
    var scale = 1f
        private set
    var offsetX = 0f
        private set
    var offsetY = 0f
        private set
    private var sized = false // a view size is known

    /** The scale at which the whole content shows (1 until the view has a size). */
    val fit: Float
        get() {
            if (viewW <= 0f || viewH <= 0f || contentW <= 0f || contentH <= 0f) return 1f
            return max(min((viewW - 2 * margin) / contentW, (viewH - 2 * margin) / contentH), MIN_FIT)
        }

    val minScale: Float get() = fit
    val maxScale: Float get() = max(MAX_FITS * fit, maxPixels)

    /** At fit, or so near it that it looks the same. */
    val atFit: Boolean get() = scale <= fit * (1 + NEAR_FIT)

    /**
     * The view is now [w] x [h] pixels: at fit it stays at fit; else the
     * scale stays (within the new limits) and so does the content at the
     * view's centre.
     */
    fun resize(w: Float, h: Float) {
        val fitted = !sized || atFit
        val cx = (viewW / 2 - offsetX) / scale
        val cy = (viewH / 2 - offsetY) / scale
        viewW = w
        viewH = h
        sized = w > 0f && h > 0f
        if (fitted) {
            reset()
            return
        }
        scale = scale.coerceIn(minScale, maxScale)
        offsetX = w / 2 - cx * scale
        offsetY = h / 2 - cy * scale
        clamp()
    }

    /** Back to fit, centred. */
    fun reset() {
        scale = fit
        clamp()
    }

    /** Keeps the same part of the sheet under a pinch whose focus moved by (dx, dy). */
    fun zoomAt(factor: Float, fx: Float, fy: Float, dx: Float = 0f, dy: Float = 0f) =
        zoomTo(scale * factor, fx, fy, dx, dy)

    /** Zooms to [target] about the new focus ([fx], [fy]), within the limits. */
    fun zoomTo(target: Float, fx: Float, fy: Float, dx: Float = 0f, dy: Float = 0f) {
        val cx = (fx - dx - offsetX) / scale
        val cy = (fy - dy - offsetY) / scale
        scale = target.coerceIn(minScale, maxScale)
        moveTo(fx - cx * scale, fy - cy * scale)
    }

    /** Moves the content by ([dx], [dy]) view pixels, as far as it may go. */
    fun panBy(dx: Float, dy: Float) = moveTo(offsetX + dx, offsetY + dy)

    /** Puts the content's top left corner at view point ([x], [y]), as near as it may go. */
    fun moveTo(x: Float, y: Float) {
        offsetX = x
        offsetY = y
        clamp()
    }

    /** Where a double tap zooms to: from (about) fit to [DOUBLE_TAP_FITS] x fit, else back to fit. */
    fun doubleTapTarget(): Float = if (atFit) min(DOUBLE_TAP_FITS * fit, maxScale) else fit

    /** The offsets the content may have at this scale: {min x, max x, min y, max y} (min = max where centred). */
    fun offsetRange(): FloatArray {
        val w = contentW * scale
        val h = contentH * scale
        val x0 = if (w <= viewW) (viewW - w) / 2 else viewW - w
        val y0 = if (h <= viewH) (viewH - h) / 2 else viewH - h
        return floatArrayOf(x0, if (w <= viewW) x0 else 0f, y0, if (h <= viewH) y0 else 0f)
    }

    /** Brings the offsets within [offsetRange]. */
    fun clamp() {
        val r = offsetRange()
        offsetX = offsetX.coerceIn(r[0], r[1])
        offsetY = offsetY.coerceIn(r[2], r[3])
    }

    companion object {
        const val MAX_FITS = 4f        // zooms in to at least 4 x fit
        const val DOUBLE_TAP_FITS = 2.5f
        const val NEAR_FIT = 0.02f     // within 2 %: at fit
        private const val MIN_FIT = 1e-4f
    }
}

/**
 * A sheet [contentW] x [contentH] pixels big, white with a thin grey frame,
 * that a pinch zooms (about its focus), a drag or fling moves and a double
 * tap zooms in or back to fit ([ZoomState]). The picture shown ([show])
 * may be smaller than the sheet (the small preview): it is drawn over all
 * of it, so a larger one replaces it without moving anything.
 */
@android.annotation.SuppressLint("ClickableViewAccessibility", "ViewConstructor") // nothing to click; made in code only
class ZoomView(context: Context, contentW: Int, contentH: Int) : View(context) {
    private val density = resources.displayMetrics.density
    private val zoom = ZoomState(contentW.toFloat(), contentH.toFloat(), margin = 8 * density, maxPixels = 2f)
    private var bitmap: Bitmap? = null
    private val matrix = Matrix()
    private val picture = Paint(Paint.FILTER_BITMAP_FLAG) // with the large one's mipmaps: smooth when smaller
    private val sheet = Paint().apply { color = Color.WHITE }
    private val frame = Paint().apply { color = Color.rgb(0x9e, 0x9e, 0x9e) }
    private val scroller = OverScroller(context)
    private var animator: ValueAnimator? = null
    private var tapX = 0f
    private var tapY = 0f
    private var tapScaled = false // the second tap of a double tap was held and dragged (quick scale)
    private var lastFocusX = 0f
    private var lastFocusY = 0f
    var onZoomChanged: ((canZoomOut: Boolean, canZoomIn: Boolean) -> Unit)? = null

    private val scaling = ScaleGestureDetector(context, object : ScaleGestureDetector.SimpleOnScaleGestureListener() {
        override fun onScaleBegin(detector: ScaleGestureDetector): Boolean {
            stopMoving()
            tapScaled = true
            lastFocusX = detector.focusX
            lastFocusY = detector.focusY
            return true
        }

        override fun onScale(detector: ScaleGestureDetector): Boolean {
            val x = detector.focusX
            val y = detector.focusY
            zoom.zoomAt(detector.scaleFactor, x, y, x - lastFocusX, y - lastFocusY)
            lastFocusX = x
            lastFocusY = y
            zoomChanged()
            return true
        }
    })

    private val gestures = GestureDetector(context, object : GestureDetector.SimpleOnGestureListener() {
        override fun onDown(e: MotionEvent) = true

        override fun onScroll(e1: MotionEvent?, e2: MotionEvent, distanceX: Float, distanceY: Float): Boolean {
            if (scaling.isInProgress) return true // onScale already moved the page
            zoom.panBy(-distanceX, -distanceY)
            postInvalidateOnAnimation()
            return true
        }

        override fun onFling(e1: MotionEvent?, e2: MotionEvent, velocityX: Float, velocityY: Float): Boolean {
            if (scaling.isInProgress) return false
            val r = zoom.offsetRange()
            scroller.fling(zoom.offsetX.roundToInt(), zoom.offsetY.roundToInt(),
                velocityX.roundToInt(), velocityY.roundToInt(),
                r[0].roundToInt(), r[1].roundToInt(), r[2].roundToInt(), r[3].roundToInt())
            postInvalidateOnAnimation()
            return true
        }

        override fun onDoubleTap(e: MotionEvent) = true

        // zooms when the second tap ends, unless it was held to zoom by dragging
        override fun onDoubleTapEvent(e: MotionEvent): Boolean {
            when (e.actionMasked) {
                MotionEvent.ACTION_DOWN -> {
                    tapX = e.x
                    tapY = e.y
                    tapScaled = false
                }
                MotionEvent.ACTION_UP -> if (!tapScaled) animateTo(zoom.doubleTapTarget(), tapX, tapY)
            }
            return true
        }
    })

    init {
        gestures.setIsLongpressEnabled(false) // a drag after holding still moves the page
        contentDescription = context.getString(R.string.preview_enlarged)
    }

    /** Shows [b] over the whole sheet; null: the white sheet. The one shown before is left to the GC. */
    fun show(b: Bitmap?) {
        bitmap = b
        invalidate()
    }

    override fun onSizeChanged(w: Int, h: Int, oldw: Int, oldh: Int) {
        stopMoving()
        zoom.resize(w.toFloat(), h.toFloat())
        zoomChanged()
    }

    fun zoomBy(factor: Float) {
        stopMoving()
        zoom.zoomAt(factor, width / 2f, height / 2f)
        zoomChanged()
    }

    fun fit() {
        stopMoving()
        zoom.reset()
        zoomChanged()
    }

    private fun zoomChanged() {
        onZoomChanged?.invoke(zoom.scale > zoom.minScale, zoom.scale < zoom.maxScale)
        postInvalidateOnAnimation()
    }

    override fun onDraw(canvas: Canvas) {
        val s = zoom.scale
        val left = zoom.offsetX
        val top = zoom.offsetY
        val right = left + zoom.contentW * s
        val bottom = top + zoom.contentH * s
        canvas.drawRect(left - density, top - density, right + density, bottom + density, frame)
        canvas.drawRect(left, top, right, bottom, sheet)
        val b = bitmap ?: return
        matrix.setScale(zoom.contentW * s / b.width, zoom.contentH * s / b.height)
        matrix.postTranslate(left, top)
        canvas.drawBitmap(b, matrix, picture)
    }

    override fun onTouchEvent(event: MotionEvent): Boolean {
        if (event.actionMasked == MotionEvent.ACTION_DOWN) stopMoving()
        scaling.onTouchEvent(event)
        gestures.onTouchEvent(event)
        return true
    }

    override fun computeScroll() {
        if (scroller.computeScrollOffset()) {
            zoom.moveTo(scroller.currX.toFloat(), scroller.currY.toFloat())
            postInvalidateOnAnimation()
        }
    }

    override fun onDetachedFromWindow() {
        stopMoving()
        super.onDetachedFromWindow()
    }

    /** Zooms to [target] about ([fx], [fy]) in about 200 ms. */
    private fun animateTo(target: Float, fx: Float, fy: Float) {
        stopMoving()
        val from = zoom.scale
        animator = ValueAnimator.ofFloat(0f, 1f).apply {
            duration = 200
            interpolator = DecelerateInterpolator()
            addUpdateListener {
                val t = it.animatedValue as Float
                zoom.zoomTo(if (t == 1f) target else from * (target / from).pow(t), fx, fy)
                zoomChanged()
            }
            start()
        }
    }

    private fun stopMoving() {
        scroller.forceFinished(true)
        animator?.cancel()
        animator = null
    }
}

/**
 * The preview made larger: the [count] pages to print, one at a time in
 * print order, on sheets [width] x [height] pixels big that zoom and move
 * ([ZoomView]), full screen over the Print panel, which cannot change under
 * it. [label] names page i of them (the title); [first] (the small preview
 * of page 0) shows until its larger picture is drawn, other pages are white
 * until then. [draw] draws page i off the main thread and gives the result
 * to its callback on the main thread; its stop function turns true once
 * the page is no longer wanted (another page shows, or the viewer closed).
 */
class PreviewViewer(
    activity: Activity,
    width: Int,
    height: Int,
    private val count: Int,
    private val label: (Int) -> String,
    private val first: Bitmap,
    private val draw: (index: Int, stop: () -> Boolean, done: (Drawn) -> Unit) -> Unit,
) {
    /** A page drawn larger, or null if it could not be ([note] says why); [note] may also go with one. */
    class Drawn(val bitmap: Bitmap?, val note: String)

    /** Called once the viewer has closed (Back, Close, [close]). */
    var onClosed: (() -> Unit)? = null

    private val dialog = Dialog(activity, android.R.style.Theme_DeviceDefault_NoActionBar_Fullscreen)
    private val context = dialog.context // the dialog's dark theme
    private val page = ZoomView(context, width, height)
    private val title = text(17f).apply {
        isSingleLine = true
        ellipsize = TextUtils.TruncateAt.END
        accessibilityLiveRegion = View.ACCESSIBILITY_LIVE_REGION_POLITE // the page shown, for TalkBack
    }
    private val busy: LinearLayout
    private val note = text(14f).apply {
        gravity = Gravity.CENTER
        accessibilityLiveRegion = View.ACCESSIBILITY_LIVE_REGION_POLITE
    }
    private val previous = symbol("‹", R.string.previous_page) { go(index - 1) }
    private val next = symbol("›", R.string.next_page) { go(index + 1) }

    private var index = 0
    private var closed = false
    @Volatile private var drawGen = 0 // bumped by every page shown and the close: older draws stop

    init {
        val top = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(16), 0, dp(4), 0)
            addView(title, LinearLayout.LayoutParams(0, -2, 1f))
            addView(button(context.getString(R.string.close)) { close() })
        }
        busy = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = bubble()
            setPadding(dp(12), dp(6), dp(16), dp(6))
            addView(ProgressBar(context, null, android.R.attr.progressBarStyleSmall).apply {
                isIndeterminate = true
                indeterminateTintList = ColorStateList.valueOf(Color.WHITE)
            })
            addView(text(14f).apply {
                text = context.getString(R.string.drawing_page)
                setPadding(dp(8), 0, 0, 0)
            })
        }
        note.background = bubble()
        note.setPadding(dp(16), dp(6), dp(16), dp(6))
        val messages = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            addView(busy, LinearLayout.LayoutParams(-2, -2))
            addView(note, LinearLayout.LayoutParams(-2, -2).apply { topMargin = dp(6) })
        }
        val middle = FrameLayout(context).apply {
            setBackgroundColor(BACKDROP)
            addView(page, FrameLayout.LayoutParams(-1, -1))
            addView(messages, FrameLayout.LayoutParams(-2, -2, Gravity.BOTTOM or Gravity.CENTER_HORIZONTAL).apply {
                setMargins(dp(16), 0, dp(16), dp(12))
            })
        }
        val zoomOut = symbol("−", R.string.zoom_out) { page.zoomBy(1 / ZOOM_STEP) }
        val zoomIn = symbol("+", R.string.zoom_in) { page.zoomBy(ZOOM_STEP) }
        val fit = button(context.getString(R.string.fit_page)) { page.fit() }
        page.onZoomChanged = { canZoomOut, canZoomIn ->
            zoomOut.isEnabled = canZoomOut
            fit.isEnabled = canZoomOut
            zoomIn.isEnabled = canZoomIn
        }
        val bottom = LinearLayout(context).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(4), 0, dp(4), 0)
            if (count > 1) addView(previous)
            addView(View(context), LinearLayout.LayoutParams(0, 0, 1f))
            addView(zoomOut)
            addView(fit)
            addView(zoomIn)
            addView(View(context), LinearLayout.LayoutParams(0, 0, 1f))
            if (count > 1) addView(next)
        }
        val root = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(BAR)
            addView(top, LinearLayout.LayoutParams(-1, -2))
            addView(middle, LinearLayout.LayoutParams(-1, 0, 1f))
            addView(bottom, LinearLayout.LayoutParams(-1, -2))
        }
        if (Build.VERSION.SDK_INT >= 30) { // edge to edge (targetSdk 36): keep the bars clear of the system's
            root.setOnApplyWindowInsetsListener { v, insets ->
                val bars = insets.getInsets(WindowInsets.Type.systemBars() or WindowInsets.Type.displayCutout())
                v.setPadding(bars.left, bars.top, bars.right, bars.bottom)
                insets
            }
        }
        dialog.setContentView(root)
        dialog.window?.apply {
            setLayout(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
            setBackgroundDrawable(ColorDrawable(BAR))
            setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_HIDDEN) // tapped while typing a range
        }
        dialog.setOnDismissListener { finish() } // Back, or close()
        dialog.setOnKeyListener { _, code, e ->
            if (e.action != KeyEvent.ACTION_DOWN) return@setOnKeyListener false
            when (code) {
                KeyEvent.KEYCODE_PAGE_UP -> go(index - 1)
                KeyEvent.KEYCODE_PAGE_DOWN -> go(index + 1)
                KeyEvent.KEYCODE_PLUS, KeyEvent.KEYCODE_EQUALS, KeyEvent.KEYCODE_NUMPAD_ADD -> page.zoomBy(ZOOM_STEP)
                KeyEvent.KEYCODE_MINUS, KeyEvent.KEYCODE_NUMPAD_SUBTRACT -> page.zoomBy(1 / ZOOM_STEP)
                KeyEvent.KEYCODE_0, KeyEvent.KEYCODE_NUMPAD_0 -> page.fit()
                else -> return@setOnKeyListener false
            }
            true
        }
    }

    fun show() {
        dialog.show()
        showPage(0)
    }

    /** Closes the viewer; the draw in flight stops. */
    fun close() {
        finish()
        dialog.dismiss()
    }

    private fun finish() {
        if (closed) return
        closed = true
        drawGen++
        page.show(null)
        onClosed?.invoke()
    }

    private fun go(i: Int) {
        if (!closed && i in 0 until count && i != index) showPage(i)
    }

    /** Shows page [i]: the small preview or a white sheet until it is drawn; the zoom stays. */
    private fun showPage(i: Int) {
        index = i
        val gen = ++drawGen
        title.text = label(i)
        dialog.setTitle(title.text)
        previous.isEnabled = i > 0
        next.isEnabled = i < count - 1
        page.show(if (i == 0) first else null)
        note.visibility = View.GONE
        busy.visibility = View.VISIBLE
        draw(i, { drawGen != gen }) { r ->
            if (gen != drawGen) return@draw // another page, or closed, meanwhile
            busy.visibility = View.GONE
            r.bitmap?.let { page.show(it) }
            note.text = r.note
            note.visibility = if (r.note.isEmpty()) View.GONE else View.VISIBLE
        }
    }

    // ---------------------------------------------------------------- views

    private fun text(sp: Float) = TextView(context).apply {
        setTextSize(TypedValue.COMPLEX_UNIT_SP, sp)
        setTextColor(Color.WHITE)
    }

    private fun button(s: String, onClick: () -> Unit) =
        Button(context, null, android.R.attr.borderlessButtonStyle).apply {
            text = s
            isAllCaps = false
            setTextColor(ColorStateList(arrayOf(intArrayOf(-android.R.attr.state_enabled), intArrayOf()),
                intArrayOf(Color.argb(0x61, 0xff, 0xff, 0xff), Color.WHITE)))
            minHeight = dp(48)
            minimumHeight = dp(48)
            setOnClickListener { onClick() }
        }

    private fun symbol(s: String, label: Int, onClick: () -> Unit) = button(s, onClick).apply {
        contentDescription = context.getString(label)
        tooltipText = contentDescription
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 24f)
        setPadding(0, 0, 0, 0)
        layoutParams = LinearLayout.LayoutParams(dp(48), dp(48))
    }

    /** The rounded dark background of the messages over the page. */
    private fun bubble() = GradientDrawable().apply {
        setColor(Color.argb(0xe0, 0x21, 0x21, 0x21))
        cornerRadius = dp(16).toFloat()
    }

    private fun dp(v: Int) = (v * context.resources.displayMetrics.density + 0.5f).toInt()

    private companion object {
        const val ZOOM_STEP = 1.25f
        val BACKDROP = Color.rgb(0x30, 0x30, 0x30) // round the sheet
        val BAR = Color.rgb(0x21, 0x21, 0x21)      // the title and page buttons
    }
}
