package sp1xx.app

import java.io.File

/**
 * One native print job: renders the pages of a [PageSource] and writes the
 * printer's stream, to USB ([session] of an open printer) or, with
 * [PrintOptions.file], into that file ([session] 0; network printing).
 * [cancel] and [progress] may be called from any thread until [run] ends.
 */
internal class RenderJob(session: Long, title: String, options: PrintOptions, private val spool: File) {
    private val lock = Any()
    private var handle = Native.printBegin(session, options.native(), "android", title, spool.path)

    /** Stop after the current page, or at once. */
    fun cancel(now: Boolean) = synchronized(lock) {
        if (handle != 0L) Native.printCancel(handle, now)
    }

    /** {bytes sent, pages sent}, or null once the job has ended. */
    fun progress(): LongArray? = synchronized(lock) {
        if (handle != 0L) Native.printProgress(handle) else null
    }

    /**
     * Renders and writes every page, then the copies, back sides and the
     * job end; frees the job. [closed]: the output went away (the printer
     * was unplugged), so a stop is a failure rather than a cancel.
     */
    fun run(
        source: PageSource, options: PrintOptions, cancel: Printer.CancelToken, closed: () -> Boolean,
        progress: (page: Int, pages: Int) -> Unit,
    ): Printer.PrintResult {
        val j = handle
        var ok = false
        var complete = false
        var error = ""
        var thrown: Throwable? = null
        try {
            val (w, h) = Native.pageGeometry(options.paper.widthPt, options.paper.heightPt, options.xdpi)
                .let { it[0] to it[1] }
            val n = source.pageCount
            var i = 0
            while (i < n) {
                progress(i + 1, n)
                val strip = Strip(source, i, options.paper, w, h)
                val sent = try {
                    Native.printPage(j, options.paper.widthPt, options.paper.heightPt, options.xdpi, strip)
                } finally {
                    strip.recycle()
                }
                if (!sent) break
                i++
            }
            complete = i == n
            ok = complete || cancel.level != 0
        } catch (e: Throwable) { // the native job is ended below in every case
            error = e.message ?: e.toString()
            thrown = e
        }
        progress(0, 0)
        var code = Native.printEnd(j, ok, complete)
        if (error.isEmpty() || code < 0) error = Native.printError(j).ifEmpty { error }
        if (code == 1 && cancel.level == 0 && closed()) { // stopped by close(), not by a cancel
            code = -1
            error = "The printer was disconnected."
        }
        val stamp = Native.printStamp(j)
        val pages = Native.printProgress(j)[1]
        synchronized(lock) {
            Native.printFree(j)
            handle = 0L
        }
        spool.delete()
        if (thrown is Error) throw thrown
        return Printer.PrintResult(if (thrown != null && code == 0) -1 else code, error, stamp, pages)
    }
}
