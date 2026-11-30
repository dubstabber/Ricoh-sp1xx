package sp1xx.app

/** The C side (app/src/main/cpp): the ricoh-sp1xx commands and printing. */
internal object Native {
    init {
        System.loadLibrary("sp1xx")
    }

    /** Opens the printer from a UsbDeviceConnection fd; throws IOException. */
    @JvmStatic external fun open(fd: Int): Long

    /** Runs a command ("status", "info", ...) and returns its JSON. */
    @JvmStatic external fun run(handle: Long, args: Array<String>): ByteArray

    @JvmStatic external fun close(handle: Long)

    // ---- printing (print_jni.c) ----

    /** Claims the printer interface and starts a job; throws IOException. */
    @JvmStatic external fun printBegin(
        handle: Long, options: Array<String>, user: String, title: String, spoolPath: String,
    ): Long

    /** Pixel size {width, height} of a sheet as sent to the printer. */
    @JvmStatic external fun pageGeometry(widthPt: Double, heightPt: Double, xdpi: Int): IntArray

    /** Renders one page from [source] (a [Strip]) and sends it. */
    @JvmStatic external fun printPage(job: Long, widthPt: Double, heightPt: Double, xdpi: Int, source: Strip): Boolean

    /**
     * Sends copies/back sides and ends the job ([complete]: every page was
     * handed over): 0 printed, 1 a cancel held something back, -1 failed.
     */
    @JvmStatic external fun printEnd(job: Long, pagesOk: Boolean, complete: Boolean): Int

    @JvmStatic external fun printCancel(job: Long, now: Boolean)

    /** {bytes sent, pages sent}. */
    @JvmStatic external fun printProgress(job: Long): LongArray

    @JvmStatic external fun printError(job: Long): String

    /** The job's PJL timestamp ("yyyy/mm/dd hh:mm:ss"), as the job log shows it. */
    @JvmStatic external fun printStamp(job: Long): String

    @JvmStatic external fun printFree(job: Long)

    /**
     * A preview with Scanned text at [level] (1..3): the page from [source]
     * ([width] x [height] pixels at 600 dpi) processed as it prints, averaged
     * down into [out] (ARGB_8888). False if it cannot be made (out of memory).
     */
    @JvmStatic external fun scanPreview(source: Strip, width: Int, height: Int, level: Int, out: android.graphics.Bitmap): Boolean

    /** True while the printer holds a job of ours whose end did not go out. */
    @JvmStatic external fun streamOpen(handle: Long): Boolean

    /**
     * Sends the rest of that job: 0 sent, 2 the printer ended the job
     * itself, 1 it took no data within [timeoutMs], -1 a USB error.
     */
    @JvmStatic external fun endStream(handle: Long, timeoutMs: Int): Int

    // ---- scanning (scan_jni.c) ----

    /** Claims the scanner and starts a scan (300 or 600 dpi); throws IOException. */
    @JvmStatic external fun scanBegin(handle: Long, color: Boolean, dpi: Int): Long

    /** Pixels per line and the number of lines a scan announces. */
    @JvmStatic external fun scanPixels(dpi: Int): Int
    @JvmStatic external fun scanMaxLines(dpi: Int): Int

    /** Reads lines into a direct buffer at [row]: count, 0 at the end, -1 on error. */
    @JvmStatic external fun scanRead(scan: Long, dst: java.nio.ByteBuffer, row: Int, maxRows: Int): Int

    @JvmStatic external fun scanCancel(scan: Long)
    @JvmStatic external fun scanError(scan: Long): String
    @JvmStatic external fun scanEnd(scan: Long)
}
