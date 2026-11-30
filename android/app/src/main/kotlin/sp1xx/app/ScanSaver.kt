package sp1xx.app

import android.content.ContentValues
import android.content.Context
import android.net.Uri
import android.provider.MediaStore
import java.io.IOException
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/** Saves scans to Pictures/ or Documents/SP 1xx Printer through MediaStore. */
object ScanSaver {
    enum class Format(val ext: String, val mime: String) {
        PNG("png", "image/png"),
        JPEG("jpg", "image/jpeg"),
        PDF("pdf", "application/pdf"),
    }

    /** Writes the file and makes a preview; runs on a worker thread. */
    fun save(context: Context, scan: Printer.Scan, fmt: Format): Session.ScanResult {
        val uri = write(context, scan, fmt)
        val preview = ImageFiles.bitmap(scan, maxOf(1, scan.width / 1200))
        val folder = context.getString(if (fmt == Format.PDF) R.string.folder_documents else R.string.folder_pictures)
        return Session.ScanResult(uri, fmt.mime, preview,
            context.getString(R.string.scan_saved, folder, scan.width, scan.height, scan.dpi))
    }

    private fun write(context: Context, scan: Printer.Scan, fmt: Format): Uri {
        val resolver = context.contentResolver
        val name = "scan-" + SimpleDateFormat("yyyyMMdd-HHmmss", Locale.ROOT).format(Date()) + "." + fmt.ext
        val values = ContentValues().apply {
            put(MediaStore.MediaColumns.DISPLAY_NAME, name)
            put(MediaStore.MediaColumns.MIME_TYPE, fmt.mime)
            put(MediaStore.MediaColumns.RELATIVE_PATH,
                if (fmt == Format.PDF) "Documents/SP 1xx Printer" else "Pictures/SP 1xx Printer")
            put(MediaStore.MediaColumns.IS_PENDING, 1)
        }
        val collection = if (fmt == Format.PDF)
            MediaStore.Files.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
        else
            MediaStore.Images.Media.getContentUri(MediaStore.VOLUME_EXTERNAL_PRIMARY)
        val uri = resolver.insert(collection, values) ?: throw IOException(context.getString(R.string.cannot_create_file, name))
        try {
            (resolver.openOutputStream(uri) ?: throw IOException(context.getString(R.string.cannot_write_file, name))).use { raw ->
                val out = raw.buffered(1 shl 20)
                when (fmt) {
                    Format.PNG -> ImageFiles.writePng(scan, out)
                    Format.JPEG -> ImageFiles.writeJpeg(scan, out)
                    Format.PDF -> ImageFiles.writePdf(scan, out)
                }
                out.flush()
            }
            resolver.update(uri, ContentValues().apply {
                put(MediaStore.MediaColumns.IS_PENDING, 0)
            }, null, null)
        } catch (e: Throwable) {
            resolver.delete(uri, null, null)
            throw e
        }
        return uri
    }
}
