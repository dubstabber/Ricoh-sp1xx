package sp1xx.app

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Matrix
import android.graphics.Paint
import android.graphics.Rect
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
import java.util.concurrent.CancellationException
import kotlin.math.ceil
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
    /** Its strips are drawn with some of the page around them ([Overlap]). */
    open val overlaps: Boolean get() = false
    override fun close() {}
}

/**
 * Draws strips of a page with [margin] rows of the page above and below
 * them and copies the strip out. Android's renderer leaves out text lying
 * just outside the area it draws even where the text's outline reaches
 * into it (it culls by the letters' boxes, without their stroke): bold
 * text would lose a sliver at the strips' edges.
 */
class Overlap(width: Int, private val rows: Int, private val margin: Int) {
    private val tall = Bitmap.createBitmap(width, rows + 2 * margin, Bitmap.Config.ARGB_8888)
    private val src = Rect(0, margin, width, margin + rows)
    private val dst = Rect(0, 0, width, rows)

    /** Draws the strip of page [index] starting [top] rows down into [band] (all of it). */
    fun render(source: PageSource, index: Int, band: Bitmap, top: Int, sx: Float, sy: Float, paper: Paper) {
        tall.eraseColor(Color.WHITE)
        source.render(index, tall, top - margin, sx, sy, paper)
        Canvas(band).drawBitmap(tall, src, dst, null)
    }

    fun recycle() = tall.recycle()

    companion object {
        /** 1/16 inch at [sy] pixels per point: enough for text of 160 pt at the widest stroke. */
        fun margin(sy: Float) = ceil(sy * 72f / 16f).toInt()
    }
}

/** The large preview (the preview made larger) is drawn at this resolution: half the print's. */
const val LARGE_DPI = 300

/** Its longer side at most, in pixels: what every phone's GPU draws as one picture (Legal: about 292 dpi). */
const val LARGE_MAX_SIDE = 4096

/** A bold PDF's preview is drawn at most this many times larger ([boldSupersample]). */
const val BOLD_PREVIEW_SUPERSAMPLE = 8

/**
 * The pixel size {width, height} of the large preview of a sheet of
 * [paper]: [LARGE_DPI], less if the longer side would be over
 * [LARGE_MAX_SIDE]; the height rounded as [preview] rounds it.
 */
fun largeSize(paper: Paper): IntArray {
    val dpi = min(LARGE_DPI.toDouble(), LARGE_MAX_SIDE * 72.0 / max(paper.widthPt, paper.heightPt))
    var width = Math.round(paper.widthPt / 72 * dpi).toInt()
    while (true) {
        val height = Math.round(width * paper.heightPt / paper.widthPt).toInt()
        if (max(width, height) <= LARGE_MAX_SIDE || width <= 1) return intArrayOf(width, height)
        width-- // rounded up past the limit
    }
}

/**
 * The supersample of the preview of a bold PDF [width] pixels wide: the
 * least power of two that draws it at least as finely as the 600-dpi print
 * (width + 1: [width] was rounded, maybe down), at most
 * [BOLD_PREVIEW_SUPERSAMPLE]: 8 at 480 pixels for every paper, 2 at 300 dpi.
 */
fun boldSupersample(paper: Paper, width: Int): Int {
    val print = Math.round(paper.widthPt / 72 * 600)
    var ss = 1
    while (ss < BOLD_PREVIEW_SUPERSAMPLE && (width + 1L) * ss < print) ss *= 2
    return ss
}

/**
 * A picture of page [index] as it lands on the sheet (a preview), [width]
 * pixels wide. [supersample] (a power of two): drawn that many times larger in
 * bands and averaged down, for lines thinner than a preview pixel (which
 * Android draws a whole pixel wide) to look as they print, [rows] rows of
 * the picture per band. [stop] (polled between bands) abandons it with a
 * [CancellationException].
 */
fun PageSource.preview(
    index: Int, paper: Paper, width: Int, supersample: Int = 1, rows: Int = 32, stop: () -> Boolean = { false },
): Bitmap {
    val height = Math.round(width * paper.heightPt / paper.widthPt).toInt()
    val bmp = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
    bmp.eraseColor(Color.WHITE)
    val sx = (width / paper.widthPt).toFloat()
    val sy = (height / paper.heightPt).toFloat()
    try {
        if (supersample <= 1) {
            if (stop()) throw CancellationException()
            render(index, bmp, 0, sx, sy, paper)
        } else {
            val band = Bitmap.createBitmap(width * supersample, rows * supersample, Bitmap.Config.ARGB_8888)
            val overlap = if (overlaps) Overlap(band.width, band.height, Overlap.margin(sy * supersample)) else null
            try {
                val canvas = Canvas(bmp)
                var top = 0
                while (top < height) {
                    if (stop()) throw CancellationException()
                    if (overlap != null) {
                        overlap.render(this, index, band, top * supersample, sx * supersample, sy * supersample, paper)
                    } else {
                        band.eraseColor(Color.WHITE)
                        render(index, band, top * supersample, sx * supersample, sy * supersample, paper)
                    }
                    var small = band
                    var f = supersample
                    while (f > 1) { // halving with filtering averages 2 x 2 pixels exactly
                        val half = Bitmap.createScaledBitmap(small, small.width / 2, small.height / 2, true)
                        if (small !== band) small.recycle()
                        small = half
                        f /= 2
                    }
                    canvas.drawBitmap(small, 0f, top.toFloat(), null)
                    if (small !== band) small.recycle()
                    top += rows
                }
            } finally {
                band.recycle()
                overlap?.recycle()
            }
        }
    } catch (e: Throwable) {
        bmp.recycle()
        throw e
    }
    return bmp
}

/**
 * Like [preview], with Scanned text at [level] (1..3): page [index] is drawn
 * at 600 dpi as it prints, processed by the native code as the print
 * pipeline does (src/scantext.c) and averaged down to [width] pixels, so it
 * shows what will print. Null if that cannot be done (memory: A4 needs well
 * over 100 MB of native memory for a moment). [stop] (polled between strips)
 * abandons it with a [CancellationException].
 */
fun PageSource.scanPreview(index: Int, paper: Paper, width: Int, level: Int, stop: () -> Boolean): Bitmap? {
    val height = Math.round(width * paper.heightPt / paper.widthPt).toInt()
    val bmp = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
    val made = try {
        val (w, h) = Native.pageGeometry(paper.widthPt, paper.heightPt, 600).let { it[0] to it[1] }
        val strip = Strip(this, index, paper, w, h, stop)
        try {
            Native.scanPreview(strip, w, h, level, bmp)
        } finally {
            strip.recycle()
        }
    } catch (e: CancellationException) {
        bmp.recycle()
        throw e
    } catch (_: Exception) {
        false
    } catch (_: OutOfMemoryError) {
        false
    }
    if (made) return bmp
    bmp.recycle()
    return null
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

/**
 * A photo to print: [width] x [height] pixels the right way up (after its
 * EXIF orientation) and its resolution in dpi (0: the file has none).
 */
class Photo(val file: File, val dpi: Float, val width: Int, val height: Int)

/** How photos are put on the sheet ([size] is FIT, FILL or ACTUAL). */
data class PhotoStyle(
    val size: Scale = Scale.FIT,
    val orientation: Orientation = Orientation.AUTO,
    val marginPt: Float = HARDWARE_MARGIN_PT.toFloat(),
) {
    /** ACTUAL needs the photo's resolution: without one it is fitted. */
    fun scaleFor(photo: Photo) = if (size == Scale.ACTUAL && photo.dpi <= 0f) Scale.FIT else size
}

/** Photos, one per page; decoded at most about [maxSide] pixels (more for big photos). */
class ImagesSource(
    private val photos: List<Photo>,
    private val style: PhotoStyle = PhotoStyle(),
    private val maxSide: Int = 4000,
) : CanvasSource() {
    override val pageCount get() = photos.size
    private var cached = -1
    private var bitmap: Bitmap? = null
    private var scaleDown = 1f // pixels of the file per decoded pixel
    private var orientation = Matrix()

    private fun load(index: Int): Bitmap? {
        if (index == cached) return bitmap
        bitmap?.recycle()
        bitmap = null
        cached = index
        val file = photos[index].file
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeFile(file.path, bounds)
        // A4 at 600 dpi is about 5000 x 7000 pixels: no need for more.
        var sample = 1
        while (max(bounds.outWidth, bounds.outHeight) / (sample * 2) >= maxSide) sample *= 2
        bitmap = BitmapFactory.decodeFile(file.path, BitmapFactory.Options().apply {
            inSampleSize = sample
            inPreferredConfig = Bitmap.Config.ARGB_8888
        })
        orientation = Matrix()
        val b = bitmap ?: return null
        scaleDown = bounds.outWidth.toFloat() / b.width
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
        val photo = photos[index]
        val b = load(index) ?: throw IllegalStateException("Cannot read image ${photo.file.name}")
        val r = RectF(0f, 0f, b.width.toFloat(), b.height.toFloat())
        orientation.mapRect(r)
        val scale = style.scaleFor(photo)
        // in points for ACTUAL; any unit will do for the others
        val unit = if (scale == Scale.ACTUAL) scaleDown * 72f / photo.dpi else 1f
        val m = Matrix(orientation)
        m.postScale(unit, unit)
        val p = Placement.of(r.width() * unit, r.height() * unit, paper, scale, style.orientation, style.marginPt)
        m.postConcat(p.matrix)
        canvas.save()
        canvas.clipRect(p.clip)
        canvas.drawBitmap(b, m, Paint(Paint.FILTER_BITMAP_FLAG or Paint.ANTI_ALIAS_FLAG))
        canvas.restore()
    }

    override fun close() {
        bitmap?.recycle()
        bitmap = null
    }
}

/**
 * A PDF document, rendered by Android's PdfRenderer one strip at a time.
 * The defaults are those of Android's Print menu. [password] opens a
 * protected file where Android's renderer takes one ([PdfAccess]). [bold]:
 * a copy with bold text ([sp1xx.app.pdf.PdfBold]), drawn with [Overlap].
 */
class PdfSource(
    file: File,
    private val scale: Scale = Scale.AUTO,
    private val orientation: Orientation = Orientation.AUTO,
    password: String? = null,
    private val bold: Boolean = false,
) : PageSource() {
    override val overlaps get() = bold
    private val fd = ParcelFileDescriptor.open(file, ParcelFileDescriptor.MODE_READ_ONLY)
    private val renderer = try { PdfAccess.open(fd, password) } catch (e: Throwable) { fd.close(); throw e }
    private var page: PdfAccess.Page? = null
    override val pageCount get() = renderer.pageCount

    override fun render(index: Int, strip: Bitmap, top: Int, sx: Float, sy: Float, paper: Paper) {
        val p = page?.takeIf { it.index == index } ?: run {
            page?.close()
            page = null
            renderer.openPage(index).also { page = it }
        }
        val pl = Placement.of(p.width.toFloat(), p.height.toFloat(), paper, scale, orientation)
        val m = Matrix(pl.matrix)
        m.postScale(sx, sy)
        m.postTranslate(0f, -top.toFloat())
        // only the page box: nothing outside it prints into the margins
        val box = RectF(0f, 0f, p.width.toFloat(), p.height.toFloat())
        m.mapRect(box)
        val area = RectF(pl.clip.left * sx, pl.clip.top * sy - top, pl.clip.right * sx, pl.clip.bottom * sy - top)
        if (!box.intersect(area)) return
        val clip = Rect(kotlin.math.floor(box.left).toInt(), kotlin.math.floor(box.top).toInt(),
            kotlin.math.ceil(box.right).toInt(), kotlin.math.ceil(box.bottom).toInt())
        if (!clip.intersect(0, 0, strip.width, strip.height)) return
        p.render(strip, clip, m)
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
}

/**
 * One page being printed: the native code calls [fillBand] for each strip
 * (keep the name: it is looked up from C). Once [stop] is true, [fillBand]
 * throws a [CancellationException] (a preview no longer wanted).
 */
class Strip(
    private val source: PageSource,
    private val index: Int,
    private val paper: Paper,
    width: Int,
    height: Int,
    private val stop: () -> Boolean = { false },
) {
    private val sx = (width / paper.widthPt).toFloat()
    private val sy = (height / paper.heightPt).toFloat()
    private val rows = max(32, min(height, (16 shl 20) / (width * 4)))
    private val band: Bitmap = Bitmap.createBitmap(width, rows, Bitmap.Config.ARGB_8888)
    private val overlap = if (source.overlaps) Overlap(width, rows, Overlap.margin(sy)) else null

    @Suppress("unused") // called from print_jni.c
    fun fillBand(top: Int): Bitmap {
        if (stop()) throw CancellationException()
        if (overlap != null) {
            overlap.render(source, index, band, top, sx, sy, paper)
        } else {
            band.eraseColor(Color.WHITE)
            source.render(index, band, top, sx, sy, paper)
        }
        return band
    }

    fun recycle() {
        band.recycle()
        overlap?.recycle()
    }

    companion object {
        val deviceName: String get() = "${Build.MANUFACTURER} ${Build.MODEL}"
    }
}
