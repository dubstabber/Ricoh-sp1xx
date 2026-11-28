package sp1xx.app

import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Typeface
import android.text.Layout
import android.text.StaticLayout
import android.text.TextPaint
import android.text.TextUtils
import java.io.File
import java.io.IOException
import java.nio.ByteBuffer
import java.nio.charset.CharacterCodingException
import java.nio.charset.Charset
import java.nio.charset.CodingErrorAction
import kotlin.math.max

private const val MM_PT = 72f / 25.4f

/** Fonts offered for text. */
enum class TextFont(val label: String, val typeface: Typeface) {
    MONO("Monospace", Typeface.MONOSPACE),
    SANS("Sans serif", Typeface.SANS_SERIF),
    SERIF("Serif", Typeface.SERIF),
}

/** How plain text is set on the page. */
data class TextStyle(
    val font: TextFont = TextFont.MONO,
    val sizePt: Float = 10f,
    val marginPt: Float = 15 * MM_PT,
    val header: Boolean = true, // file name and page numbers at the top
)

/** Reading plain-text files. */
object TextFiles {
    const val MAX_BYTES = 5 shl 20

    /** [text] has tabs expanded and line ends made "\n"; [charset] as read. */
    class Decoded(val text: String, val charset: String)

    /** The file's text, or null if it does not look like text. */
    fun read(file: File): Decoded? {
        val head = ByteArray(minOf(file.length(), 65536L).toInt())
        file.inputStream().use { input ->
            var n = 0
            while (n < head.size) {
                val k = input.read(head, n, head.size - n)
                if (k < 0) break
                n += k
            }
        }
        if (looksBinary(head)) return null
        if (file.length() > MAX_BYTES)
            throw IOException("Text files over ${MAX_BYTES shr 20} MB are not printed.")
        val bytes = file.readBytes()
        val bom = bom(bytes)
        val text: String
        val charset: String
        if (bom != null) {
            text = String(bytes, bom.second, bytes.size - bom.second, bom.first)
            charset = bom.first.name()
        } else {
            val utf8 = try {
                Charsets.UTF_8.newDecoder()
                    .onMalformedInput(CodingErrorAction.REPORT)
                    .onUnmappableCharacter(CodingErrorAction.REPORT)
                    .decode(ByteBuffer.wrap(bytes)).toString()
            } catch (_: CharacterCodingException) {
                null
            }
            text = utf8 ?: String(bytes, Charset.forName("windows-1252"))
            charset = if (utf8 != null) "UTF-8" else "Windows-1252"
        }
        if (text.indexOf('\u0000') >= 0) return null
        return Decoded(normalize(text), charset)
    }

    private fun bom(b: ByteArray): Pair<Charset, Int>? = when {
        b.size >= 3 && b[0] == 0xEF.toByte() && b[1] == 0xBB.toByte() && b[2] == 0xBF.toByte() ->
            Charsets.UTF_8 to 3
        b.size >= 2 && b[0] == 0xFF.toByte() && b[1] == 0xFE.toByte() -> Charsets.UTF_16LE to 2
        b.size >= 2 && b[0] == 0xFE.toByte() && b[1] == 0xFF.toByte() -> Charsets.UTF_16BE to 2
        else -> null
    }

    /** NUL bytes or many control characters (UTF-16 text is told by its BOM). */
    private fun looksBinary(head: ByteArray): Boolean {
        if (bom(head)?.first.let { it == Charsets.UTF_16LE || it == Charsets.UTF_16BE }) return false
        var control = 0
        for (b in head) {
            val c = b.toInt() and 0xff
            if (c == 0) return true
            if (c < 0x20 && c != 9 && c != 10 && c != 12 && c != 13 && c != 27) control++
        }
        return control > head.size / 20
    }

    /** Text shared as a string, made ready like a file's. */
    fun decodeString(s: String): String = normalize(s)

    /** "\n" line ends, tabs to 8-column stops, form feeds kept, other controls dropped. */
    private fun normalize(s: String): String {
        val out = StringBuilder(s.length + s.length / 16)
        var col = 0
        var i = if (s.startsWith('\uFEFF')) 1 else 0
        while (i < s.length) {
            val c = s[i]
            when {
                c == '\r' -> if (i + 1 >= s.length || s[i + 1] != '\n') { out.append('\n'); col = 0 }
                c == '\n' || c == '\u000c' -> { out.append(c); col = 0 }
                c == '\t' -> {
                    val n = 8 - col % 8
                    repeat(n) { out.append(' ') }
                    col += n
                }
                c < ' ' || c == '\u007f' -> {}
                else -> { out.append(c); col++ }
            }
            i++
        }
        return out.toString()
    }
}

/**
 * [text] set in pages for one paper size and style: lines wrap at the
 * margins and a form feed starts a new page. Laying out a long text takes a
 * while: build it on a worker thread.
 */
class TextPages(text: String, private val title: String, val paper: Paper, val style: TextStyle) {
    /** Lines [from, to) of one layout. */
    private class Segment(val layout: StaticLayout, val from: Int, val to: Int)

    private val pages = ArrayList<List<Segment>>()
    val pageCount get() = pages.size

    // laid out K times larger than points: whole layout units are fine enough
    private val paint = TextPaint(Paint.ANTI_ALIAS_FLAG or Paint.SUBPIXEL_TEXT_FLAG or Paint.LINEAR_TEXT_FLAG).apply {
        color = Color.BLACK
        typeface = this@TextPages.style.font.typeface // (Paint has a style of its own)
        textSize = this@TextPages.style.sizePt * K
    }
    private val headPaint = TextPaint(Paint.ANTI_ALIAS_FLAG or Paint.SUBPIXEL_TEXT_FLAG).apply {
        color = Color.BLACK
        typeface = Typeface.SANS_SERIF
        textSize = HEADER_PT
    }
    private val margin = max(style.marginPt, HARDWARE_MARGIN_PT.toFloat())
    private val headerHeight = if (style.header) HEADER_PT * 1.3f + HEADER_GAP else 0f
    private val width = ((paper.widthPt - 2 * margin) * K).toInt()
    private val height = ((paper.heightPt - 2 * margin - headerHeight) * K).toInt()

    init {
        if (width < paint.textSize * 8 || height < paint.textSize * 3)
            throw IOException("The margins leave no room for text on ${paper.label} paper.")
        val sections = text.split('\u000c')
        for ((i, raw) in sections.withIndex()) {
            val section = raw.removeSuffix("\n")
            if (i == sections.lastIndex && i > 0 && section.isEmpty()) break // a final page break
            addSection(section)
        }
    }

    /** One section between page breaks, laid out in pieces that end before a newline. */
    private fun addSection(s: String) {
        var page = ArrayList<Segment>()
        var used = 0
        var start = 0
        while (true) {
            val end = if (s.length - start <= CHUNK) s.length else {
                val nl = s.lastIndexOf('\n', start + CHUNK)
                if (nl > start) nl else s.indexOf('\n', start + CHUNK).let { if (it < 0) s.length else it }
            }
            val layout = StaticLayout.Builder.obtain(s, start, end, paint, width)
                .setIncludePad(false)
                .setBreakStrategy(android.graphics.text.LineBreaker.BREAK_STRATEGY_SIMPLE)
                .setHyphenationFrequency(Layout.HYPHENATION_FREQUENCY_NONE)
                .build()
            var from = 0
            for (line in 0 until layout.lineCount) {
                val h = layout.getLineBottom(line) - layout.getLineTop(line)
                if (used > 0 && used + h > height) { // the page is full
                    if (line > from) page.add(Segment(layout, from, line))
                    pages.add(page)
                    page = ArrayList()
                    used = 0
                    from = line
                }
                used += h
            }
            if (layout.lineCount > from) page.add(Segment(layout, from, layout.lineCount))
            if (end >= s.length) break
            start = end + 1 // past the newline
        }
        pages.add(page)
    }

    /** Draws page [index] in sheet points. */
    @Synchronized
    fun draw(index: Int, canvas: Canvas) {
        canvas.save()
        canvas.translate(margin, margin + headerHeight)
        canvas.scale(1f / K, 1f / K)
        var y = 0
        for (seg in pages[index]) {
            val shift = y - seg.layout.getLineTop(seg.from)
            val text = seg.layout.text
            for (line in seg.from until seg.to) {
                val start = seg.layout.getLineStart(line)
                val end = seg.layout.getLineVisibleEnd(line)
                if (end > start) canvas.drawText(text, start, end, seg.layout.getLineLeft(line),
                    (seg.layout.getLineBaseline(line) + shift).toFloat(), paint)
            }
            y += seg.layout.getLineTop(seg.to) - seg.layout.getLineTop(seg.from)
        }
        canvas.restore()
        if (style.header) drawHeader(index, canvas)
    }

    private fun drawHeader(index: Int, canvas: Canvas) {
        val right = "Page ${index + 1} of $pageCount"
        val pw = paper.widthPt.toFloat()
        val rightWidth = headPaint.measureText(right)
        val room = pw - 2 * margin - rightWidth - 6 * MM_PT
        val name = TextUtils.ellipsize(title, headPaint, room, TextUtils.TruncateAt.MIDDLE)
        val baseline = margin + HEADER_PT
        canvas.drawText(name, 0, name.length, margin, baseline, headPaint)
        canvas.drawText(right, pw - margin - rightWidth, baseline, headPaint)
        val rule = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = Color.BLACK; strokeWidth = 0.4f }
        val ry = margin + HEADER_PT * 1.3f
        canvas.drawLine(margin, ry, pw - margin, ry, rule)
    }

    private companion object {
        const val K = 8f            // layout units per point
        const val CHUNK = 32 * 1024 // characters per StaticLayout
        const val HEADER_PT = 8f
        const val HEADER_GAP = 4 * MM_PT
    }
}

/** A [TextPages] for printing; it may be shared with the preview. */
class TextSource(private val pages: TextPages) : CanvasSource() {
    override val pageCount get() = pages.pageCount
    override fun draw(index: Int, canvas: Canvas, paper: Paper) = pages.draw(index, canvas)
}
