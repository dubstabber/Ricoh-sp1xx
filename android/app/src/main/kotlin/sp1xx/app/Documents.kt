package sp1xx.app

import android.content.Context
import android.graphics.BitmapFactory
import android.media.ExifInterface
import android.net.Uri
import android.provider.OpenableColumns
import sp1xx.app.pdf.PdfBold
import sp1xx.app.pdf.PdfDecryptor
import java.io.File
import java.io.IOException
import java.io.RandomAccessFile
import kotlin.math.roundToInt

/** The per-format settings of the Print panel. */
data class Styles(
    val pdfScale: Scale = Scale.AUTO,
    val pdfOrientation: Orientation = Orientation.AUTO,
    val pdfBold: Int = 0, // an index in [BOLD_STRENGTHS]: 0 is off
    val photo: PhotoStyle = PhotoStyle(),
    val text: TextStyle = TextStyle(),
) {
    companion object {
        /** How much bolder text gets, in em (the stroke round each glyph): off, slightly, bold, extra bold. */
        val BOLD_STRENGTHS = doubleArrayOf(0.0, 0.02, 0.035, 0.055)
    }
}

/** A document shared or opened to print; its files are in [dir]. */
sealed class Document(context: Context, val name: String, val dir: File, val note: String) {
    protected val context = context.applicationContext
    /** Pages with this paper and these settings (lays text out: worker thread). */
    abstract fun pageCount(paper: Paper, styles: Styles): Int

    /** The pages to print; photos are decoded at about [maxImageSide] pixels. */
    abstract fun open(paper: Paper, styles: Styles, maxImageSide: Int = 4000): PageSource

    /** How the settings work out for this document, for the user ("" if nothing to say). */
    open fun remarks(paper: Paper, styles: Styles): String = ""

    /**
     * The document is no longer shown (another replaced it): work being done
     * for it stops (a bold copy being made: the original prints) and no more
     * is started. Not for a document a print job still reads.
     */
    open fun close() {}

    /**
     * [password] opens [file] through Android's renderer; files decrypted by
     * [PdfDecryptor] need none.
     */
    class Pdf(context: Context, name: String, dir: File, note: String, val file: File, val pages: Int, private val password: String?) :
        Document(context, name, dir, note) {
        // guarded by this (held briefly; remarks() and noTextToBold() take it too)
        private val bolded = HashMap<Int, File>()      // bold copies made, by level
        private val boldNotes = HashMap<Int, String>() // what to tell about them (why one failed, say)
        private val noText = HashSet<Int>()            // levels at which there was no text to make bold
        private var closed = false
        private var making: PdfBold.Stop? = null       // stops the copy being made

        /** Held while a bold copy is made: one at a time (they share the decrypted copy). */
        private val maker = Any()

        override fun pageCount(paper: Paper, styles: Styles) = pages

        override fun open(paper: Paper, styles: Styles, maxImageSide: Int): PageSource {
            if (styles.pdfBold > 0) bold(styles.pdfBold)?.let { return PdfSource(it, styles.pdfScale, styles.pdfOrientation, bold = true) }
            return PdfSource(file, styles.pdfScale, styles.pdfOrientation, password)
        }

        override fun remarks(paper: Paper, styles: Styles): String =
            if (styles.pdfBold > 0) synchronized(this) { boldNotes[styles.pdfBold] } ?: "" else ""

        /** Bold text is on and found no text at all to make bold (a scanned PDF, say). */
        fun noTextToBold(styles: Styles): Boolean =
            styles.pdfBold > 0 && synchronized(this) { styles.pdfBold in noText }

        override fun close() {
            synchronized(this) {
                closed = true
                making?.cancel()
            }
        }

        /**
         * The copy with bold text at [level], made once (worker thread; an
         * encrypted file is decrypted first); null if it cannot be made, and
         * then the original prints. It is made without holding the lock that
         * [remarks] and [noTextToBold] take; a thread that wants a copy while
         * one is being made waits for it. [close] stops it.
         */
        private fun bold(level: Int): File? = synchronized(maker) {
            val stop = PdfBold.Stop()
            synchronized(this) {
                if (closed) return null
                bolded[level]?.let { if (it.exists()) return it }
                if (level in boldNotes && level !in bolded) return null // failed already
                making = stop
            }
            val out = File(dir, "bold-$level.pdf")
            val strength = Styles.BOLD_STRENGTHS[level.coerceIn(1, Styles.BOLD_STRENGTHS.size - 1)]
            var made: File? = null
            var note: String? = null
            var none = false // no text at all
            try {
                val stats = try {
                    PdfBold.make(file, strength, out, stop)
                } catch (_: PdfBold.Encrypted) { // opened by Android's renderer: our decryptor gives a plain copy
                    val plain = File(dir, "plain.pdf")
                    if (!plain.exists()) when (val r = PdfDecryptor.decrypt(file, password ?: "", plain)) {
                        PdfDecryptor.Result.Decrypted -> {}
                        PdfDecryptor.Result.WrongPassword -> throw IOException(context.getString(R.string.pdf_encryption_cannot_removed))
                        is PdfDecryptor.Result.Unsupported -> throw IOException(r.reason)
                    }
                    PdfBold.make(plain, strength, out, stop)
                }
                if (stats.shows == 0) { // nothing changed: the original prints
                    out.delete()
                    note = context.getString(if (stats.unreadable > 0)
                        R.string.bold_unreadable_parts else R.string.no_text_to_bold)
                    none = stats.unreadable == 0
                } else {
                    val n = PdfSource(out).use { it.pageCount }
                    if (n != pages) throw IOException(context.getString(R.string.bold_copy_page_count, n, pages))
                    if (stats.unreadable > 0) note = context.getString(R.string.some_text_not_bold)
                    made = out
                }
            } catch (_: PdfBold.Cancelled) { // closed: nothing to tell
                out.delete()
            } catch (_: PdfBold.TooLong) {
                out.delete()
                note = context.getString(R.string.bold_failed, context.getString(R.string.pdf_takes_too_long))
            } catch (e: Exception) {
                out.delete()
                note = context.getString(R.string.bold_failed, e.message ?: e)
            } catch (_: OutOfMemoryError) {
                out.delete()
                note = context.getString(R.string.bold_too_large)
            }
            synchronized(this) {
                making = null
                note?.let { boldNotes[level] = it }
                if (none) noText += level
                made?.let { bolded[level] = it }
            }
            made
        }
    }

    class Photos(context: Context, name: String, dir: File, note: String, val photos: List<Photo>) :
        Document(context, name, dir, note) {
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
                if (noDpi == 1) out += context.getString(R.string.photo_no_dpi)
                big.firstOrNull()?.let {
                    val mm = { px: Int -> (px * 25.4f / it.dpi).roundToInt() }
                    out += context.getString(R.string.photo_actual_size_crop,
                        it.dpi.roundToInt(), mm(it.width), mm(it.height))
                }
            } else {
                if (noDpi > 0) out += context.resources.getQuantityString(
                    R.plurals.photos_no_dpi, noDpi, noDpi)
                if (big.isNotEmpty()) out += context.resources.getQuantityString(
                    R.plurals.photos_too_large, big.size, big.size)
            }
            return out.joinToString("\n")
        }
    }

    class Text(context: Context, name: String, dir: File, note: String, private val text: String) :
        Document(context, name, dir, note) {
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
    /**
     * A PDF copied to [file] that opens only with its password;
     * [platformChecks]: Android's renderer got as far as asking for it (else
     * only our decryptor can tell whether a password is right).
     */
    class Locked(val name: String, val dir: File, val note: String, val file: File, val platformChecks: Boolean = true)

    /** Thrown by [load]: ask for the password and call [unlock]. */
    class PasswordNeeded(val locked: Locked) : IOException("The PDF is protected by a password.")

    /** Thrown by [unlock]; [detail] replaces "Wrong password" when the file may be at fault too. */
    class WrongPassword(val detail: String? = null) : IOException(detail ?: "Wrong password.")

    /** Reads [uris] (worker thread); only the first is used unless they are photos. */
    fun load(context: Context, uris: List<Uri>, hint: String?): Document {
        val dir = newDir(context)
        try {
            return loadInto(context, dir, uris, hint)
        } catch (e: PasswordNeeded) {
            throw e // its file stays for unlock()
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
            throw IOException(context.getString(R.string.shared_text_empty))
        }
        return Document.Text(context, title, dir, "", decoded)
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
        val onlyFirst = if (uris.size > 1) context.getString(R.string.only_first_file) else ""
        if (type == "application/pdf" || name.endsWith(".pdf", ignoreCase = true)) {
            val f = File(dir, "document.pdf")
            copy(first, f)
            return openPdf(context, Locked(name, dir, onlyFirst, f))
        }
        if (type == "text/html" || name.endsWith(".html", true) || name.endsWith(".htm", true))
            throw IOException(context.getString(R.string.web_pages_browser))
        var copied: File? = null // the first file, read once only (a share may be a one-shot stream)
        if (!type.startsWith("image/")) { // text, or a file of a vague type
            val f = File(dir, "first")
            copy(first, f)
            copied = f
            val t = TextFiles.read(f)
            if (t != null) {
                f.delete() // the text is in memory now
                if (t.text.isBlank()) throw IOException(context.getString(R.string.file_empty))
                val notes = listOf(onlyFirst,
                    if (t.charset == "Windows-1252") context.getString(R.string.read_windows_1252) else "")
                return Document.Text(context, name, dir, notes.filter { it.isNotEmpty() }.joinToString("\n"), t.text)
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
            throw IOException(context.getString(if (uris.size == 1) R.string.unsupported_document else R.string.none_are_photos))
        val skipped = uris.size - photos.size
        val note = if (skipped > 0) context.resources.getQuantityString(
            R.plurals.items_not_photos, skipped, skipped) else ""
        val title = if (photos.size == 1) name else context.resources.getQuantityString(
            R.plurals.photo_count, photos.size, photos.size)
        return Document.Photos(context, title, dir, note, photos)
    }

    /** Opens a PDF that may be protected; [PasswordNeeded] if it needs a password. */
    private fun openPdf(context: Context, l: Locked): Document {
        try {
            val n = PdfSource(l.file).use { it.pageCount } // also files with an owner password only
            return Document.Pdf(context, l.name, l.dir, l.note, l.file, n, null)
        } catch (_: SecurityException) { // protected: below
        } catch (e: Exception) {
            return openRefused(context, l, e as? IOException ?: IOException(e.message ?: e.toString(), e))
        }
        // Protected. An empty password still opens it if only its permissions are
        // protected and Android's renderer refused it anyway.
        try {
            return unlock(context, l, "")
        } catch (_: WrongPassword) {
        }
        throw PasswordNeeded(l)
    }

    /**
     * A file Android's renderer cannot read at all ([e]): encryption it does
     * not handle (Acrobat's short keys) is decrypted here, other encryption
     * (certificates) explained, anything else reported as Android saw it.
     */
    private fun openRefused(context: Context, l: Locked, e: IOException): Document {
        val plain = File(l.dir, "decrypted.pdf")
        when (val r = PdfDecryptor.decrypt(l.file, "", plain)) {
            PdfDecryptor.Result.Decrypted -> return openDecrypted(context, l, plain)
            // Android cannot read it even before a password: only our decryptor can check one
            PdfDecryptor.Result.WrongPassword -> throw PasswordNeeded(Locked(l.name, l.dir, l.note, l.file, platformChecks = false))
            is PdfDecryptor.Result.Unsupported -> throw if (r.encrypted) IOException(r.reason, e) else e
        }
    }

    /**
     * Opens [l] with [password] (worker thread): through Android's renderer
     * where it takes passwords, else (or if it refuses the file) through a
     * copy decrypted by [PdfDecryptor]. Throws [WrongPassword].
     */
    fun unlock(context: Context, l: Locked, password: String): Document {
        PdfAccess.forceDecryptor = BuildConfig.DEBUG && // adb: touch files/force-decryptor
            File(context.getExternalFilesDir(null), "force-decryptor").exists()
        val platform = PdfAccess.takesPasswords && l.platformChecks
        var refused: IOException? = null // Android took the password but cannot read the file
        if (platform && password.isNotEmpty()) {
            try {
                val n = PdfSource(l.file, password = password).use { it.pageCount }
                return Document.Pdf(context, l.name, l.dir, l.note, l.file, n, password)
            } catch (_: SecurityException) { // a wrong password, or encryption Android cannot read
            } catch (e: IOException) {
                refused = IOException(context.getString(R.string.pdf_damaged, e.message ?: e), e)
            }
        }
        val plain = File(l.dir, "decrypted.pdf")
        when (val r = PdfDecryptor.decrypt(l.file, password, plain)) {
            PdfDecryptor.Result.Decrypted -> {}
            PdfDecryptor.Result.WrongPassword -> throw refused ?: WrongPassword()
            is PdfDecryptor.Result.Unsupported -> when {
                refused != null -> throw refused
                r.noPasswordHelps -> throw IOException(r.reason)
                // no password tried yet: ask, Android's renderer may open it with one
                platform && password.isEmpty() -> throw WrongPassword()
                // Android refused this password and we cannot check it: wrong, or the file is damaged
                platform && r.encrypted -> throw WrongPassword(context.getString(R.string.wrong_password_or_damaged))
                platform -> throw WrongPassword()
                else -> throw IOException(r.reason)
            }
        }
        return openDecrypted(context, l, plain)
    }

    private fun openDecrypted(context: Context, l: Locked, plain: File): Document {
        try {
            val n = PdfSource(plain).use { it.pageCount }
            return Document.Pdf(context, l.name, l.dir, l.note, plain, n, null)
        } catch (e: Exception) {
            plain.delete()
            throw IOException(context.getString(R.string.decrypted_pdf_cannot_read, e.message ?: e), e)
        }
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
