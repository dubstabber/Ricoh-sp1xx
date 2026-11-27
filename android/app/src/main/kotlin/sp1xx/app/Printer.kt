package sp1xx.app

import android.hardware.usb.UsbDevice
import android.hardware.usb.UsbDeviceConnection
import android.hardware.usb.UsbManager
import android.util.Log
import org.json.JSONObject
import java.io.Closeable
import java.io.File
import java.io.IOException
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

/**
 * An open Ricoh SP 1xx printer. Calls block on USB: use them from a worker
 * thread. They are serialised here (and in the C library).
 */
class Printer private constructor(
    val device: UsbDevice,
    private val connection: UsbDeviceConnection,
    @Volatile private var handle: Long,
) : Closeable {

    /** Runs a ricoh-sp1xx command; the JSON has "error" on failure. */
    fun command(vararg args: String): JSONObject = synchronized(this) {
        if (handle == 0L) throw IOException("The printer is not connected.")
        val json = String(Native.run(handle, arrayOf(*args)), Charsets.UTF_8)
        if (Log.isLoggable(TAG, Log.DEBUG) || BuildConfig.DEBUG)
            Log.d(TAG, "${args.joinToString(" ")} -> ${json.take(2000)}")
        JSONObject(json)
    }

    // ---- printing and scanning ----

    /** Cancel request of one print or scan: 1 after the page/block, 2 at once. */
    class CancelToken {
        @Volatile var level = 0
    }

    private val printLock = ReentrantLock() // held for a whole job or scan
    private val jobLock = Any()   // guards the running native job/scan handles
    private var job = 0L
    private var jobToken: CancelToken? = null
    private var scanHandle = 0L
    private var scanToken: CancelToken? = null
    @Volatile private var closed = false // close() ran (unplugged): aborts are failures

    /** Result of [print]: [code] 0 printed, 1 canceled, -1 failed. */
    data class PrintResult(val code: Int, val message: String, val stamp: String, val pages: Long)

    /**
     * Renders and sends [source]; blocks (call it on a print thread).
     * Status commands keep working meanwhile. [progress] gets the page
     * being rendered (1-based) or 0 while copies/back sides are sent.
     */
    fun print(
        title: String, source: PageSource, options: PrintOptions, spool: File,
        cancel: CancelToken, progress: (page: Int, pages: Int) -> Unit,
    ): PrintResult = printLock.withLock {
        if (cancel.level != 0) return PrintResult(1, "", "", 0) // canceled before it began
        val session = handle
        if (session == 0L) throw IOException("The printer is not connected.")
        val j = Native.printBegin(session, options.native(), "android", title, spool.path)
        synchronized(jobLock) {
            job = j
            jobToken = cancel
            if (cancel.level != 0) Native.printCancel(j, cancel.level == 2)
        }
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
        if (code == 1 && cancel.level == 0 && closed) { // stopped by close(), not by a cancel
            code = -1
            error = "The printer was disconnected."
        }
        val stamp = Native.printStamp(j)
        val pages = Native.printProgress(j)[1]
        synchronized(jobLock) {
            Native.printFree(j)
            job = 0L
            jobToken = null
        }
        spool.delete()
        if (thrown is Error) throw thrown
        return PrintResult(if (thrown != null && code == 0) -1 else code, error, stamp, pages)
    }

    /** Asks the job of [token] to stop after the current page, or at once. */
    fun cancel(token: CancelToken, now: Boolean) {
        token.level = maxOf(token.level, if (now) 2 else 1)
        synchronized(jobLock) {
            if (job != 0L && jobToken === token) Native.printCancel(job, now)
        }
    }

    /** {bytes sent, pages sent} of the running job, or null. */
    fun progress(): LongArray? = synchronized(jobLock) {
        if (job != 0L) Native.printProgress(job) else null
    }

    /** A finished scan: [width] x [height] pixels, 1 (grey) or 3 (RGB) bytes each. */
    class Scan(val pixels: java.nio.ByteBuffer, val width: Int, val height: Int,
               val color: Boolean, val dpi: Int, val canceled: Boolean)

    /**
     * Scans the glass; blocks (call it on a worker thread). [progress] gets
     * the lines read so far and the lines expected.
     */
    fun scan(color: Boolean, dpi: Int, cancel: CancelToken, progress: (Int, Int) -> Unit): Scan =
        printLock.withLock {
            val session = handle
            if (session == 0L) throw IOException("The printer is not connected.")
            val width = Native.scanPixels(dpi)
            val maxLines = Native.scanMaxLines(dpi)
            if (cancel.level != 0)
                return Scan(java.nio.ByteBuffer.allocateDirect(1), width, 0, color, dpi, canceled = true)
            val buffer = java.nio.ByteBuffer.allocateDirect(width * maxLines * (if (color) 3 else 1))
            val s = Native.scanBegin(session, color, dpi)
            synchronized(jobLock) {
                scanHandle = s
                scanToken = cancel
                if (cancel.level != 0) Native.scanCancel(s)
            }
            var rows = 0
            var error = ""
            try {
                while (rows < maxLines) {
                    val n = Native.scanRead(s, buffer, rows, maxLines - rows)
                    if (n < 0) {
                        error = Native.scanError(s)
                        break
                    }
                    if (n == 0) break
                    rows += n
                    progress(rows, maxLines)
                }
            } finally {
                synchronized(jobLock) { // cancel() can no longer reach the handle
                    scanHandle = 0L
                    scanToken = null
                }
                Native.scanEnd(s) // slow USB teardown: outside the lock
            }
            val canceled = cancel.level != 0
            if (error.isNotEmpty() && !canceled) throw IOException(error)
            if (rows == 0 && !canceled) throw IOException("The scanner sent no image.")
            Scan(buffer, width, rows, color, dpi, canceled)
        }

    /**
     * True when the last job was cut off while the printer took no data:
     * the printer still holds it, and its end goes out with [endStream].
     */
    fun streamOpen(): Boolean = printLock.withLock {
        handle != 0L && Native.streamOpen(handle)
    }

    /**
     * Tries to send the end of a job cut off while the printer took no data
     * (the printer reads data again after Stop, or once it has paper):
     * [END_SENT], [END_BY_PRINTER] (its job log shows it ended the job, as
     * after Stop and Start: nothing must be sent then), [END_WAIT] (no data
     * taken within [timeoutMs], or a job or scan runs) or [END_ERROR].
     */
    fun endStream(timeoutMs: Int): Int {
        if (!printLock.tryLock()) return END_WAIT
        try {
            val session = handle
            return if (session == 0L) END_ERROR else Native.endStream(session, timeoutMs)
        } finally {
            printLock.unlock()
        }
    }

    /** Asks the scan of [token] to stop after the current block of lines. */
    fun cancelScan(token: CancelToken) {
        token.level = 1
        synchronized(jobLock) {
            if (scanHandle != 0L && scanToken === token) Native.scanCancel(scanHandle)
        }
    }

    override fun close() {
        closed = true
        synchronized(jobLock) { // stop a running job or scan at once
            if (job != 0L) Native.printCancel(job, true)
            if (scanHandle != 0L) Native.scanCancel(scanHandle)
        }
        printLock.withLock { // then wait for it to end
            synchronized(this) {
                if (handle != 0L) {
                    Native.close(handle)
                    handle = 0L
                }
                connection.close()
            }
        }
    }

    companion object {
        private const val TAG = "sp1xx"
        const val END_SENT = 0
        const val END_WAIT = 1
        const val END_BY_PRINTER = 2
        const val END_ERROR = -1
        const val VENDOR_ID = 0x05ca
        private val PRODUCT_IDS = setOf(0x0447, 0x0448, 0x0449)

        fun isPrinter(device: UsbDevice) =
            device.vendorId == VENDOR_ID && device.productId in PRODUCT_IDS

        /** Opens a device the app already has permission for. */
        fun open(usb: UsbManager, device: UsbDevice): Printer {
            val connection = usb.openDevice(device)
                ?: throw IOException("Android did not open the USB device.")
            try {
                return Printer(device, connection, Native.open(connection.fileDescriptor))
            } catch (e: Throwable) {
                connection.close()
                throw e
            }
        }
    }
}
