package sp1xx.app

import android.content.Context
import android.graphics.BitmapFactory
import android.media.ExifInterface
import android.net.Uri
import android.provider.OpenableColumns
import java.io.File
import java.io.IOException
import java.io.RandomAccessFile
import kotlin.math.roundToInt

/** The per-format settings of the Print panel. */
data class Styles(
    val pdfScale: Scale = Scale.AUTO,
    val pdfOrientation: Orientation = Orientation.AUTO,
    val photo: PhotoStyle = PhotoStyle(),
    val text: TextStyle = TextStyle(),
)

/** A document shared or opened to print; its files are in [dir]. */
sealed class Document(val name: String, val dir: File, val note: String) {
    /** Pages with this paper and these settings (lays text out: worker thread). */
    abstract fun pageCount(paper: Paper, styles: Styles): Int

    /** The pages to print; photos are decoded at about [maxImageSide] pixels. */
    abstract fun open(paper: Paper, styles: Styles, maxImageSide: Int = 4000): PageSource

    /** How the settings work out for this document, for the user ("" if nothing to say). */
    open fun remarks(paper: Paper, styles: Styles): String = ""

    class Pdf(name: String, dir: File, note: String, val file: File, val pages: Int) :
        Document(name, dir, note) {
        override fun pageCount(paper: Paper, styles: Styles) = pages
        override fun open(paper: Paper, styles: Styles, maxImageSide: Int): PageSource =
            PdfSource(file, styles.pdfScale, styles.pdfOrientation)
    }

    class Photos(name: String, dir: File, note: String, val photos: List<Photo>) :
        Document(name, dir, note) {
        override fun pageCount(paper: Paper, styles: Styles) = photos.size
        override fun open(paper: Paper, styles: Styles, maxImageSide: Int): PageSource =
            ImagesSource(photos, styles.photo, maxImageSide)

        override fun remarks(paper: Paper, styles: Styles): String {
            val st = styles.photo
            if (st.size != Scale.ACTUAL) return ""
            val noDpi = photos.count { it.dpi <= 0f }
            val big = photos.filter {
                it.dpi > 0f && !fits(it.width * 72f / it.dpi, it.height * 72f / it.dpi, paper, st.marginPt, st.orientation)
            }
            val out = ArrayList<String>()
            if (photos.size == 1) {
                if (noDpi == 1) out += "The file does not say its resolution, so the photo is fitted to the page."
                big.firstOrNull()?.let {
                    val mm = { px: Int -> (px * 25.4f / it.dpi).roundToInt() }
                    out += "At ${it.dpi.roundToInt()} dpi the photo is ${mm(it.width)} × ${mm(it.height)} mm, " +
                        "larger than the printable area: its edges are cut."
                }
            } else {
                if (noDpi > 0) out += "$noDpi of the photos ${if (noDpi == 1) "does" else "do"} not say " +
                    "${if (noDpi == 1) "its" else "their"} resolution and ${if (noDpi == 1) "is" else "are"} fitted to the page."
                if (big.isNotEmpty()) out += "${big.size} of the photos ${if (big.size == 1) "is" else "are"} " +
                    "larger than the printable area at ${if (big.size == 1) "its" else "their"} own resolution: " +
                    "the edges are cut."
            }
            return out.joinToString("\n")
        }
    }

    class Text(name: String, dir: File, note: String, private val text: String) : Document(name, dir, note) {
        private var laidOut: TextPages? = null

        /** The text in pages, kept for the last paper and style used. */
        @Synchronized
        fun pages(paper: Paper, style: TextStyle): TextPages =
            laidOut?.takeIf { it.paper == paper && it.style == style }
                ?: TextPages(text, name, paper, style).also { laidOut = it }

        override fun pageCount(paper: Paper, styles: Styles) = pages(paper, styles.text).pageCount
        override fun open(paper: Paper, styles: Styles, maxImageSide: Int): PageSource =
            TextSource(pages(paper, styles.text))
    }
}

/** Copies shared files into the app's cache and works out what they are. */
object Documents {
    /** Reads [uris] (worker thread); only the first is used unless they are photos. */
    fun load(context: Context, uris: List<Uri>, hint: String?): Document {
        val dir = newDir(context)
        try {
            return loadInto(context, dir, uris, hint)
        } catch (e: Throwable) {
            dir.deleteRecursively()
            throw e
        }
    }

    /** A piece of text shared by another app (not a file). */
    fun fromText(context: Context, text: String, title: String): Document {
        val dir = newDir(context)
        val decoded = TextFiles.decodeString(text)
        if (decoded.isBlank()) {
            dir.deleteRecursively()
            throw IOException("The shared text is empty.")
        }
        return Document.Text(title, dir, "", decoded)
    }

    /** A new folder for one document; older ones go, except what a running job reads. */
    private fun newDir(context: Context): File {
        val docs = File(context.cacheDir, "docs")
        val dir = File(docs, System.nanoTime().toString())
        dir.mkdirs()
        docs.listFiles()?.forEach { if (it != dir && it != Session.activeDocDir) it.deleteRecursively() }
        return dir
    }

    private fun loadInto(context: Context, dir: File, uris: List<Uri>, hint: String?): Document {
        val resolver = context.contentResolver
        fun copy(uri: Uri, file: File) {
            resolver.openInputStream(uri).use { input ->
                requireNotNull(input) { "no data" }
                file.outputStream().use { input.copyTo(it) }
            }
        }
        val first = uris.first()
        val type = (resolver.getType(first) ?: hint ?: "").lowercase()
        val name = displayName(context, first)
        val onlyFirst = if (uris.size > 1) "Only the first file is printed." else ""
        if (type == "application/pdf" || name.endsWith(".pdf", ignoreCase = true)) {
            val f = File(dir, "document.pdf")
            copy(first, f)
            val n = PdfSource(f).use { it.pageCount }
            return Document.Pdf(name, dir, onlyFirst, f, n)
        }
        if (type == "text/html" || name.endsWith(".html", true) || name.endsWith(".htm", true))
            throw IOException("Web pages print from the browser's own Print menu.")
        var copied: File? = null // the first file, read once only (a share may be a one-shot stream)
        if (!type.startsWith("image/")) { // text, or a file of a vague type
            val f = File(dir, "first")
            copy(first, f)
            copied = f
            val t = TextFiles.read(f)
            if (t != null) {
                f.delete() // the text is in memory now
                if (t.text.isBlank()) throw IOException("The file is empty.")
                val notes = listOf(onlyFirst,
                    if (t.charset == "Windows-1252") "Read as Windows-1252 text (it is not UTF-8)." else "")
                return Document.Text(name, dir, notes.filter { it.isNotEmpty() }.joinToString("\n"), t.text)
            }
        }
        val photos = ArrayList<Photo>()
        for ((i, uri) in uris.withIndex()) {
            val f = File(dir, "image-$i")
            if (i == 0 && copied != null) copied.renameTo(f) else copy(uri, f)
            val o = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            BitmapFactory.decodeFile(f.path, o)
            if (o.outWidth <= 0 || o.outHeight <= 0) { // not an image
                f.delete()
                continue
            }
            val turned = runCatching {
                ExifInterface(f.path).getAttributeInt(ExifInterface.TAG_ORIENTATION, 1) in 5..8
            }.getOrDefault(false)
            photos += Photo(f, ImageDpi.read(f),
                if (turned) o.outHeight else o.outWidth, if (turned) o.outWidth else o.outHeight)
        }
        if (photos.isEmpty())
            throw IOException(if (uris.size == 1) "This is not a PDF, a photo or a text file." else "None of these is a photo.")
        val skipped = uris.size - photos.size
        val note = if (skipped > 0) "$skipped item${if (skipped == 1) " is" else "s are"} not a photo and will be skipped." else ""
        return Document.Photos(if (photos.size == 1) name else "${photos.size} photos", dir, note, photos)
    }

    private fun displayName(context: Context, uri: Uri): String {
        runCatching {
            context.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)
                ?.use { c -> if (c.moveToFirst()) return c.getString(0) ?: "document" }
        }
        return uri.lastPathSegment?.substringAfterLast('/') ?: "document"
    }
}

/** The resolution an image file records: PNG pHYs, JPEG JFIF or EXIF. */
object ImageDpi {
    /** In dots per inch; 0 if the file has none (or an implausible one). */
    fun read(file: File): Float {
        val own = runCatching { RandomAccessFile(file, "r").use { header(it) } }.getOrDefault(0f)
        val dpi = if (own > 0f) own else runCatching { exif(file) }.getOrDefault(0f)
        return if (dpi in 20f..20000f) dpi else 0f
    }

    private fun header(f: RandomAccessFile): Float {
        val sig = ByteArray(8)
        f.readFully(sig)
        if (sig[0] == 0x89.toByte() && sig[1] == 'P'.code.toByte() && sig[2] == 'N'.code.toByte() &&
            sig[3] == 'G'.code.toByte()) {
            var pos = 8L
            while (pos + 8 <= f.length()) {
                f.seek(pos)
                val len = f.readInt().toLong() and 0xffffffffL
                val type = ByteArray(4).also { f.readFully(it) }.toString(Charsets.US_ASCII)
                if (type == "pHYs" && len >= 9) {
                    val x = f.readInt().toLong() and 0xffffffffL
                    f.readInt()
                    return if (f.readUnsignedByte() == 1) (x * 0.0254).toFloat() else 0f // per metre
                }
                if (type == "IDAT" || type == "IEND") return 0f
                pos += 12 + len
            }
            return 0f
        }
        if (sig[0] == 0xFF.toByte() && sig[1] == 0xD8.toByte()) {
            var pos = 2L
            while (pos + 4 <= f.length()) {
                f.seek(pos)
                if (f.readUnsignedByte() != 0xFF) return 0f
                var marker = f.readUnsignedByte()
                while (marker == 0xFF) marker = f.readUnsignedByte() // fill bytes
                pos = f.filePointer
                if (marker == 0x01 || marker in 0xD0..0xD8) continue // no length
                if (marker == 0xDA || marker == 0xD9) return 0f      // image data: no more headers
                val len = f.readUnsignedShort()
                if (marker == 0xE0 && len >= 16) {
                    val id = ByteArray(5).also { f.readFully(it) }
                    if (id.contentEquals("JFIF\u0000".toByteArray(Charsets.US_ASCII))) {
                        f.skipBytes(2) // version
                        val units = f.readUnsignedByte()
                        val x = f.readUnsignedShort()
                        return when (units) {
                            1 -> x.toFloat()   // per inch
                            2 -> x * 2.54f     // per cm
                            else -> 0f         // an aspect ratio only
                        }
                    }
                }
                pos += len
            }
        }
        return 0f
    }

    private fun exif(file: File): Float {
        val e = ExifInterface(file.path)
        val x = e.getAttributeDouble(ExifInterface.TAG_X_RESOLUTION, 0.0)
        if (x <= 0.0) return 0f
        return when (e.getAttributeInt(ExifInterface.TAG_RESOLUTION_UNIT, 2)) {
            2 -> x.toFloat()
            3 -> (x * 2.54).toFloat()
            else -> 0f
        }
    }
}
