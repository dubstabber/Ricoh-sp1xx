package sp1xx.app

import android.app.Activity
import android.os.Bundle
import android.os.CancellationSignal
import android.os.ParcelFileDescriptor
import android.print.PageRange
import android.print.PrintAttributes
import android.print.PrintDocumentAdapter
import android.print.PrintDocumentInfo
import android.print.PrintManager
import java.io.File

/**
 * Debug builds: opens Android's own print dialog for a PDF file, to test
 * the print service end to end (adb: am start -n sp1xx.app/.MainActivity
 * --es sp1xx.debug.printFile /sdcard/Android/data/sp1xx.app/files/x.pdf).
 */
object DebugPrint {
    const val EXTRA = "sp1xx.debug.printFile"

    fun start(activity: Activity, path: String) {
        val file = File(path)
        val adapter = object : PrintDocumentAdapter() {
            override fun onLayout(old: PrintAttributes?, new: PrintAttributes, cancel: CancellationSignal?,
                                  callback: LayoutResultCallback, extras: Bundle?) {
                callback.onLayoutFinished(PrintDocumentInfo.Builder(file.name)
                    .setContentType(PrintDocumentInfo.CONTENT_TYPE_DOCUMENT).build(), true)
            }

            override fun onWrite(pages: Array<out PageRange>, destination: ParcelFileDescriptor,
                                 cancel: CancellationSignal?, callback: WriteResultCallback) {
                runCatching {
                    file.inputStream().use { input ->
                        ParcelFileDescriptor.AutoCloseOutputStream(destination).use { input.copyTo(it) }
                    }
                }.onSuccess { callback.onWriteFinished(arrayOf(PageRange.ALL_PAGES)) }
                    .onFailure { callback.onWriteFailed(it.message) }
            }
        }
        activity.getSystemService(PrintManager::class.java).print(file.name, adapter, null)
    }
}
