package sp1xx.app

import android.graphics.Matrix
import android.graphics.RectF
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min

/** How a page or photo is sized on the sheet. */
enum class Scale {
    AUTO,   // 1:1 when it is the sheet's size, else FIT
    FIT,    // as large as fits the printable area
    FILL,   // covers the printable area; the overflow is cut
    ACTUAL, // its own size, centred; what does not fit is cut
}

/** Which way up an item goes on the (portrait) sheet. */
enum class Orientation(val label: String) {
    AUTO("Auto"),           // landscape items are turned
    PORTRAIT("Portrait"),   // never turned
    LANDSCAPE("Landscape"), // always turned: the item's top at the sheet's left edge
}

/**
 * Where a w x h (pt) item lands on the sheet: [matrix] maps item points to
 * sheet points, and nothing may print outside [clip] (sheet points).
 */
class Placement(val matrix: Matrix, val clip: RectF) {
    companion object {
        /**
         * Places the item on [paper] with [margin] (pt, at least the hardware
         * margin) around the area it is fitted into, centred.
         */
        fun of(
            w: Float, h: Float, paper: Paper, scale: Scale,
            orientation: Orientation = Orientation.AUTO,
            margin: Float = HARDWARE_MARGIN_PT.toFloat(),
        ): Placement {
            val pw = paper.widthPt.toFloat()
            val ph = paper.heightPt.toFloat()
            val rotate = when (orientation) {
                Orientation.AUTO -> w > h && pw < ph
                Orientation.PORTRAIT -> false
                Orientation.LANDSCAPE -> true
            }
            val iw = if (rotate) h else w
            val ih = if (rotate) w else h
            val m = Matrix()
            if (rotate) { // counter-clockwise like the desktop chain: top edge -> left edge
                m.postRotate(-90f)
                m.postTranslate(0f, w)
            }
            val sameSize = abs(iw - pw) < pw * 0.02f && abs(ih - ph) < ph * 0.02f
            if (scale == Scale.AUTO && sameSize) { // the sheet's own layout, edge to edge
                m.postScale(pw / iw, ph / ih)
                return Placement(m, RectF(0f, 0f, pw, ph))
            }
            val e = max(margin, HARDWARE_MARGIN_PT.toFloat())
            val box = RectF(e, e, pw - e, ph - e)
            val s = when (scale) {
                Scale.ACTUAL -> 1f
                Scale.FILL -> max(box.width() / iw, box.height() / ih)
                Scale.AUTO, Scale.FIT -> min(box.width() / iw, box.height() / ih)
            }
            m.postScale(s, s)
            m.postTranslate(box.centerX() - iw * s / 2, box.centerY() - ih * s / 2)
            return Placement(m, box)
        }
    }
}

/** Some pages of [source], in the order of [pages] (0-based). */
class SelectedPages(private val source: PageSource, private val pages: IntArray) : PageSource() {
    override val pageCount get() = pages.size
    override fun render(index: Int, strip: android.graphics.Bitmap, top: Int, sx: Float, sy: Float, paper: Paper) =
        source.render(pages[index], strip, top, sx, sy, paper)
    override val overlaps get() = source.overlaps
    override fun close() = source.close()
}

/** Page ranges typed by the user, such as "1-3, 5, 8-". */
object PageRanges {
    class Error(message: String) : Exception(message)

    /**
     * The chosen pages of a [count]-page document as 0-based indexes, in
     * ascending order without repeats; blank or "all" means every page.
     */
    fun parse(text: String, count: Int, context: android.content.Context? = null): IntArray {
        val t = text.trim().replace(Regex("\\s*[-–]\\s*"), "-")
        val all = context?.getString(R.string.all_pages_keyword) ?: "all"
        if (t.isEmpty() || t.equals(all, ignoreCase = true)) return IntArray(count) { it }
        val chosen = sortedSetOf<Int>()
        for (part in t.split(Regex("[,;\\s]+"))) {
            if (part.isEmpty()) continue
            val m = Regex("^(\\d*)(-?)(\\d*)$").matchEntire(part)
                ?: throw Error(context?.getString(R.string.page_range_invalid, part)
                    ?: "“$part” is not a page or a range such as 2-5.")
            val (a, dash, b) = m.destructured
            if (a.isEmpty() && b.isEmpty() && dash.isEmpty()) continue
            val from = if (a.isEmpty()) 1 else a.toIntOrNull() ?: Int.MAX_VALUE
            val to = when {
                dash.isEmpty() -> from
                b.isEmpty() -> count
                else -> b.toIntOrNull() ?: Int.MAX_VALUE
            }
            if (from < 1 || to < 1) throw Error(context?.getString(R.string.pages_numbered_from_one)
                ?: "Pages are numbered from 1.")
            if (from > count || to > count) {
                val pages = context?.resources?.getQuantityString(R.plurals.page_count, count, count)
                    ?: "$count page${if (count == 1) "" else "s"}"
                throw Error(context?.getString(R.string.document_page_limit, pages)
                    ?: "This document has $pages.")
            }
            if (from > to) throw Error(context?.getString(R.string.page_range_order, part)
                ?: "“$part”: put the lower page number first.")
            for (p in from..to) chosen += p - 1
        }
        if (chosen.isEmpty()) throw Error(context?.getString(R.string.no_pages_chosen) ?: "No pages chosen.")
        return chosen.toIntArray()
    }

    /** "1–3, 5" for 0-based [pages] in ascending order. */
    fun describe(pages: IntArray): String {
        val out = StringBuilder()
        var i = 0
        while (i < pages.size) {
            var j = i
            while (j + 1 < pages.size && pages[j + 1] == pages[j] + 1) j++
            if (out.isNotEmpty()) out.append(", ")
            out.append(pages[i] + 1)
            if (j > i) out.append('–').append(pages[j] + 1)
            i = j + 1
        }
        return out.toString()
    }
}

/** True when a w x h (pt) item at its own size fits the area inside [margin]. */
internal fun fits(w: Float, h: Float, paper: Paper, margin: Float, orientation: Orientation): Boolean {
    val p = Placement.of(w, h, paper, Scale.ACTUAL, orientation, margin)
    val r = RectF(0f, 0f, w, h)
    p.matrix.mapRect(r)
    val slack = 0.5f
    return r.left >= p.clip.left - slack && r.top >= p.clip.top - slack &&
        r.right <= p.clip.right + slack && r.bottom <= p.clip.bottom + slack
}
