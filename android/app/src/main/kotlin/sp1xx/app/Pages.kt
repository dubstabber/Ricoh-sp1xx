package sp1xx.app

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Matrix
import android.graphics.Paint
import android.graphics.RectF
import android.graphics.Typeface
import android.graphics.pdf.PdfRenderer
import android.media.ExifInterface
import android.os.Build
import android.os.ParcelFileDescriptor
import java.io.Closeable
import java.io.File
import java.text.DateFormat
import java.util.Date
import kotlin.math.max
import kotlin.math.min

private const val MM = 72.0 / 25.4

/** Paper sizes offered (as in the desktop PPDs), in points (1/72 inch). */
enum class Paper(val label: String, val widthPt: Double, val heightPt: Double) {
    A4("A4", 210 * MM, 297 * MM),
    LETTER("Letter", 8.5 * 72, 11.0 * 72),
    LEGAL("Legal", 8.5 * 72, 14.0 * 72),
    A5("A5", 148 * MM, 210 * MM),
    B5("B5 (JIS)", 182 * MM, 257 * MM),
    EXECUTIVE("Executive", 7.25 * 72, 10.5 * 72),
    A6("A6", 105 * MM, 148 * MM),
}

/** The printer cannot print the outer 4.62 mm of a sheet. */
const val HARDWARE_MARGIN_PT = 4.62 * MM

/**
 * Pages to print. [render] draws page [index] into a white strip of the
 * sheet: 1 pt of the sheet is (sx, sy) pixels and the strip starts [top]
 * pixels below the top edge. Called on the print thread.
 */
abstract class PageSource : Closeable {
    abstract val pageCount: Int
    abstract fun render(index: Int, strip: Bitmap, top: Int, sx: Float, sy: Float, paper: Paper)
    override fun close() {}

    companion object {
        /**
         * Places a w x h (pt) item on the sheet: 1:1 if it is the sheet's
         * size, else scaled to fit the printable area, centred; turned to
         * portrait when that fits better.
         */
        fun placement(w: Float, h: Float, paper: Paper, oneToOne: Boolean): Matrix {
            val pw = paper.widthPt.toFloat()
            val ph = paper.heightPt.toFloat()
            val rotate = w > h && pw < ph
            val iw = if (rotate) h else w
            val ih = if (rotate) w else h
            val m = Matrix()
            if (rotate) { // counter-clockwise like the desktop chain: top edge -> left edge
                m.postRotate(-90f)
                m.postTranslate(0f, w)
            }
            val sameSize = oneToOne && kotlin.math.abs(iw - pw) < pw * 0.02f &&
                kotlin.math.abs(ih - ph) < ph * 0.02f
            if (sameSize) {
                m.postScale(pw / iw, ph / ih)
            } else {
                val margin = HARDWARE_MARGIN_PT.toFloat()
                val s = min((pw - 2 * margin) / iw, (ph - 2 * margin) / ih)
                m.postScale(s, s)
                m.postTranslate((pw - iw * s) / 2, (ph - ih * s) / 2)
            }
            return m
        }
    }
}

/** Sources drawn with a Canvas in sheet points. */
abstract class CanvasSource : PageSource() {
    abstract fun draw(index: Int, canvas: Canvas, paper: Paper)

    override fun render(index: Int, strip: Bitmap, top: Int, sx: Float, sy: Float, paper: Paper) {
        val canvas = Canvas(strip)
        canvas.translate(0f, -top.toFloat())
        canvas.scale(sx, sy)
        draw(index, canvas, paper)
    }
}

/** A built-in test page: frames, text sizes, a grey ramp, fine lines. */
class TestPage(private val device: String) : CanvasSource() {
    override val pageCount = 1

    override fun draw(index: Int, canvas: Canvas, paper: Paper) {
        val mm = MM.toFloat()
        val pw = paper.widthPt.toFloat()
        val ph = paper.heightPt.toFloat()
        // the two frames at true size; the A4 layout scaled to fit smaller paper
        val frame = Paint(Paint.ANTI_ALIAS_FLAG).apply { style = Paint.Style.STROKE; strokeWidth = 0.5f }
        val hm0 = HARDWARE_MARGIN_PT.toFloat()
        canvas.drawRect(hm0, hm0, pw - hm0, ph - hm0, frame)
        canvas.drawRect(10 * mm, 10 * mm, pw - 10 * mm, ph - 10 * mm, frame)
        val w = Paper.A4.widthPt.toFloat()
        val h = Paper.A4.heightPt.toFloat()
        val k = minOf(1f, (pw - 20 * mm) / (w - 20 * mm), (ph - 20 * mm) / (h - 20 * mm))
        canvas.save()
        canvas.translate((pw - w * k) / 2, 10 * mm * (1 - k))
        canvas.scale(k, k)
        drawLayout(canvas, w, h, mm)
        canvas.restore()
    }

    private fun drawLayout(canvas: Canvas, w: Float, h: Float, mm: Float) {
        val p = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = Color.BLACK }
        fun text(s: String, x: Float, y: Float, size: Float, bold: Boolean = false) {
            p.style = Paint.Style.FILL
            p.textSize = size
            p.typeface = if (bold) Typeface.DEFAULT_BOLD else Typeface.DEFAULT
            canvas.drawText(s, x, y, p)
        }
        // arrow
        p.style = Paint.Style.FILL
        val path = android.graphics.Path().apply {
            moveTo(w / 2, 16 * mm); lineTo(w / 2 - 9 * mm, 24 * mm); lineTo(w / 2 + 9 * mm, 24 * mm); close()
        }
        canvas.drawPath(path, p)
        text("TOP OF PAGE", w / 2 - 15 * mm, 30 * mm, 9f, bold = true)

        text("SP 1xx Printer – Android test page", 15 * mm, 42 * mm, 18f, bold = true)
        text("Printed from $device on " + DateFormat.getDateTimeInstance().format(Date()),
            15 * mm, 49 * mm, 9f)
        var y = 60 * mm
        for (size in listOf(4f, 5f, 6f, 8f, 10f, 12f)) {
            text("${size.toInt()} pt: The quick brown fox jumps over the lazy dog 0123456789",
                15 * mm, y, size)
            y += 6 * mm
        }
        // grey ramp 0..100 %
        val rampTop = y + 6 * mm
        for (i in 0..10) {
            val g = 255 - (255 * i + 5) / 10
            p.color = Color.rgb(g, g, g)
            p.style = Paint.Style.FILL
            val x = 15 * mm + i * 16.5f * mm
            canvas.drawRect(x, rampTop, x + 15 * mm, rampTop + 20 * mm, p)
            p.color = Color.BLACK
            text("${i * 10}%", x, rampTop + 24 * mm, 8f)
        }
        // fine lines: 1, 2 and 4 pixels at 600 dpi
        p.color = Color.BLACK
        p.style = Paint.Style.STROKE
        var ly = rampTop + 34 * mm
        for (px in listOf(1, 2, 4)) {
            p.strokeWidth = px * 72f / 600f
            canvas.drawLine(15 * mm, ly, 135 * mm, ly, p)
            ly += 8 * mm
        }
        // circles: aspect check
        p.strokeWidth = 0.5f
        val cy = ly + 30 * mm
        canvas.drawCircle(w / 2, cy, 25 * mm, p)
        canvas.drawRect(w / 2 - 25 * mm, cy - 25 * mm, w / 2 + 25 * mm, cy + 25 * mm, p)
        text("50 mm square and circle", w / 2 - 20 * mm, cy + 30 * mm, 8f)
        text("Outer frame = 4.62 mm hardware margin, inner frame = 10 mm", 12 * mm, h - 12 * mm, 8f)
    }
}

/** Photos, one per page, fitted to the printable area. */
class ImagesSource(private val files: List<File>) : CanvasSource() {
    override val pageCount get() = files.size
    private var cached = -1
    private var bitmap: Bitmap? = null
    private var orientation = Matrix()

    private fun load(index: Int): Bitmap? {
        if (index == cached) return bitmap
        bitmap?.recycle()
        bitmap = null
        cached = index
        val file = files[index]
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeFile(file.path, bounds)
        // A4 at 600 dpi is about 5000 x 7000 pixels: no need for more.
        var sample = 1
        while (max(bounds.outWidth, bounds.outHeight) / (sample * 2) >= 4000) sample *= 2
        bitmap = BitmapFactory.decodeFile(file.path, BitmapFactory.Options().apply {
            inSampleSize = sample
            inPreferredConfig = Bitmap.Config.ARGB_8888
        })
        orientation = Matrix()
        val b = bitmap ?: return null
        val exif = runCatching { ExifInterface(file.path) }.getOrNull()
        when (exif?.getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL)) {
            ExifInterface.ORIENTATION_FLIP_HORIZONTAL -> orientation.setScale(-1f, 1f)
            ExifInterface.ORIENTATION_ROTATE_180 -> orientation.setRotate(180f)
            ExifInterface.ORIENTATION_FLIP_VERTICAL -> { orientation.setRotate(180f); orientation.postScale(-1f, 1f) }
            ExifInterface.ORIENTATION_TRANSPOSE -> { orientation.setRotate(90f); orientation.postScale(-1f, 1f) }
            ExifInterface.ORIENTATION_ROTATE_90 -> orientation.setRotate(90f)
            ExifInterface.ORIENTATION_TRANSVERSE -> { orientation.setRotate(-90f); orientation.postScale(-1f, 1f) }
            ExifInterface.ORIENTATION_ROTATE_270 -> orientation.setRotate(-90f)
        }
        if (!orientation.isIdentity) {
            val r = RectF(0f, 0f, b.width.toFloat(), b.height.toFloat())
            orientation.mapRect(r)
            orientation.postTranslate(-r.left, -r.top)
        }
        return b
    }

    override fun draw(index: Int, canvas: Canvas, paper: Paper) {
        val b = load(index) ?: throw IllegalStateException("Cannot read image ${files[index].name}")
        val r = RectF(0f, 0f, b.width.toFloat(), b.height.toFloat())
        orientation.mapRect(r)
        val m = Matrix(orientation)
        m.postConcat(placement(r.width(), r.height(), paper, oneToOne = false))
        canvas.drawBitmap(b, m, Paint(Paint.FILTER_BITMAP_FLAG or Paint.ANTI_ALIAS_FLAG))
    }

    override fun close() {
        bitmap?.recycle()
        bitmap = null
    }
}

/** A PDF document, rendered by Android's PdfRenderer one strip at a time. */
class PdfSource(file: File) : PageSource() {
    private val fd = ParcelFileDescriptor.open(file, ParcelFileDescriptor.MODE_READ_ONLY)
    private val renderer = try { PdfRenderer(fd) } catch (e: Exception) { fd.close(); throw e }
    private var page: PdfRenderer.Page? = null
    override val pageCount get() = renderer.pageCount

    override fun render(index: Int, strip: Bitmap, top: Int, sx: Float, sy: Float, paper: Paper) {
        val p = page?.takeIf { it.index == index } ?: run {
            page?.close()
            page = null
            renderer.openPage(index).also { page = it }
        }
        val m = placement(p.width.toFloat(), p.height.toFloat(), paper, oneToOne = true)
        m.postScale(sx, sy)
        m.postTranslate(0f, -top.toFloat())
        // only the page box: nothing outside it prints into the margins
        val box = RectF(0f, 0f, p.width.toFloat(), p.height.toFloat())
        m.mapRect(box)
        val clip = android.graphics.Rect(kotlin.math.floor(box.left).toInt(), kotlin.math.floor(box.top).toInt(),
            kotlin.math.ceil(box.right).toInt(), kotlin.math.ceil(box.bottom).toInt())
        if (!clip.intersect(0, 0, strip.width, strip.height)) return
        if (Build.VERSION.SDK_INT >= 35) Annotations.render(p, strip, clip, m)
        else p.render(strip, clip, m, PdfRenderer.Page.RENDER_MODE_FOR_PRINT)
    }

    override fun close() {
        try {
            page?.close()
        } catch (_: IllegalStateException) {
        } finally {
            page = null
            try {
                renderer.close()
            } finally {
                fd.close()
            }
        }
    }

    /** Android 15+: also print text and highlight annotations. */
    @android.annotation.TargetApi(35)
    private object Annotations {
        private val params = android.graphics.pdf.RenderParams.Builder(
            android.graphics.pdf.RenderParams.RENDER_MODE_FOR_PRINT)
            .setRenderFlags(android.graphics.pdf.RenderParams.FLAG_RENDER_TEXT_ANNOTATIONS or
                android.graphics.pdf.RenderParams.FLAG_RENDER_HIGHLIGHT_ANNOTATIONS)
            .build()

        fun render(p: PdfRenderer.Page, strip: Bitmap, clip: android.graphics.Rect, m: Matrix) =
            p.render(strip, clip, m, params)
    }
}

/**
 * One page being printed: the native code calls [fillBand] for each strip
 * (keep the name: it is looked up from C).
 */
class Strip(
    private val source: PageSource,
    private val index: Int,
    private val paper: Paper,
    width: Int,
    height: Int,
) {
    private val sx = (width / paper.widthPt).toFloat()
    private val sy = (height / paper.heightPt).toFloat()
    private val rows = max(32, min(height, (16 shl 20) / (width * 4)))
    private val band: Bitmap = Bitmap.createBitmap(width, rows, Bitmap.Config.ARGB_8888)

    @Suppress("unused") // called from print_jni.c
    fun fillBand(top: Int): Bitmap {
        band.eraseColor(Color.WHITE)
        source.render(index, band, top, sx, sy, paper)
        return band
    }

    fun recycle() = band.recycle()

    companion object {
        val deviceName: String get() = "${Build.MANUFACTURER} ${Build.MODEL}"
    }
}
