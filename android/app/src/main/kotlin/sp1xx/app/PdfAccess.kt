package sp1xx.app

import android.graphics.Bitmap
import android.graphics.Matrix
import android.graphics.Rect
import android.graphics.pdf.LoadParams
import android.graphics.pdf.PdfRenderer
import android.graphics.pdf.RenderParams
import android.os.Build
import android.os.ParcelFileDescriptor
import java.io.Closeable

/**
 * Android's PDF renderer. From Android 15 it opens password-protected files
 * itself (part of the system, with or without Google Play); on older
 * versions [PdfDecryptor][sp1xx.app.pdf.PdfDecryptor] writes a decrypted
 * copy that the plain renderer opens. (Android 12-14 can get the same
 * through PdfRendererPreV, but only with a Google Play system update: the
 * app does not depend on that.)
 */
object PdfAccess {
    /** A renderer of any Android version. */
    interface Renderer : Closeable {
        val pageCount: Int
        fun openPage(index: Int): Page
    }

    /** One open page, [width] x [height] points. */
    interface Page : Closeable {
        val index: Int
        val width: Int
        val height: Int
        /** Draws into [bitmap] within [clip], page points mapped by [m]; for printing. */
        fun render(bitmap: Bitmap, clip: Rect, m: Matrix)
    }

    /** Debug builds: use our own decryptor even where Android takes passwords. */
    @Volatile var forceDecryptor = false

    /** Android's renderer opens protected files with a password (Android 15+). */
    val takesPasswords: Boolean get() = !forceDecryptor && Build.VERSION.SDK_INT >= 35

    /**
     * Opens [fd]; with a [password] only where [takesPasswords]. A
     * protected file without (or with a wrong) password throws
     * SecurityException.
     */
    fun open(fd: ParcelFileDescriptor, password: String?): Renderer = when {
        password == null -> Platform(PdfRenderer(fd))
        takesPasswords -> Platform(V35.open(fd, password))
        else -> throw SecurityException("Android cannot open password-protected PDFs here")
    }

    /** PdfRenderer: every version; LoadParams and RenderParams from Android 15. */
    private class Platform(private val r: PdfRenderer) : Renderer {
        override val pageCount get() = r.pageCount
        override fun openPage(index: Int): Page = PlatformPage(r.openPage(index))
        override fun close() = r.close()
    }

    private class PlatformPage(private val p: PdfRenderer.Page) : Page {
        override val index get() = p.index
        override val width get() = p.width
        override val height get() = p.height
        override fun render(bitmap: Bitmap, clip: Rect, m: Matrix) {
            if (Build.VERSION.SDK_INT >= 35) V35.render(p, bitmap, clip, m)
            else p.render(bitmap, clip, m, PdfRenderer.Page.RENDER_MODE_FOR_PRINT)
        }
        override fun close() = p.close()
    }

    /** Android 15+ only: only loaded there. */
    @android.annotation.TargetApi(35)
    private object V35 {
        /** Printing, with text and highlight annotations. */
        private val print: RenderParams = RenderParams.Builder(RenderParams.RENDER_MODE_FOR_PRINT)
            .setRenderFlags(RenderParams.FLAG_RENDER_TEXT_ANNOTATIONS or RenderParams.FLAG_RENDER_HIGHLIGHT_ANNOTATIONS)
            .build()

        fun open(fd: ParcelFileDescriptor, password: String) =
            PdfRenderer(fd, LoadParams.Builder().setPassword(password).build())

        fun render(p: PdfRenderer.Page, bitmap: Bitmap, clip: Rect, m: Matrix) = p.render(bitmap, clip, m, print)
    }
}
