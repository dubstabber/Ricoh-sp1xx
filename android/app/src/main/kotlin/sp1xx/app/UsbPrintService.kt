package sp1xx.app

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.hardware.usb.UsbDevice
import android.hardware.usb.UsbManager
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.print.PrintAttributes
import android.print.PrinterCapabilitiesInfo
import android.print.PrinterId
import android.print.PrinterInfo
import android.printservice.PrintJob
import android.printservice.PrintService
import android.printservice.PrinterDiscoverySession
import java.io.File
import java.io.FileInputStream
import sp1xx.app.pdf.PdfDecryptor
import java.util.concurrent.Executors

/**
 * Android's Print menu: the USB printer, and the print server set up in
 * the app, appear in every app's print dialog. Jobs arrive as PDF and are
 * printed through [Session] like jobs from the app (one at a time; scans
 * and app jobs go first).
 */
class UsbPrintService : PrintService() {
    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor()
    private lateinit var usb: UsbManager

    /** A job taken from the queue: being copied, ready, or printing. */
    private class Active(val job: PrintJob, val dir: File) {
        var file: File? = null    // the copied PDF, once ready
        var running = false       // handed to Session
        var connectTried = false
        var cancelRequests = 0
    }

    private val queue = ArrayDeque<PrintJob>()
    private var active: Active? = null
    private var destroyed = false
    private val onSession: () -> Unit = { pump() }

    /**
     * Android's print UI sends one cancel request only (its notification and
     * Settings drop Cancel once a job is cancelling): when the page does not
     * end soon after it, e.g. the printer is out of paper and takes no more
     * data, the job is stopped at once (the stream is still ended cleanly).
     */
    private val forceCancel = Runnable {
        val a = active
        if (a != null && a.running && a.cancelRequests > 0) {
            Log.i(TAG, "${a.job.id}: the page did not end after the cancel, stopping at once")
            Session.cancel(now = true)
        }
    }

    private val ticker = object : Runnable {
        override fun run() {
            val a = active ?: return
            val o = Session.op
            val net = o?.net
            if (a.running && net != null && net.phase != NetPrint.Phase.RENDER) {
                a.job.setStatus(if (net.phase == NetPrint.Phase.SEND) getString(R.string.sending_to_print_server)
                else net.remote.ifEmpty { getString(R.string.on_print_server) })
            } else if (a.running && o != null && o.kind == Session.Kind.PRINT) {
                if (o.pages > 0 && o.page > 0) {
                    a.job.setProgress((o.page - 1).toFloat() / o.pages)
                    a.job.setStatus(getString(R.string.printing_page, o.page, o.pages))
                } else if (o.page == 0) {
                    a.job.setStatus(getString(R.string.finishing))
                }
            }
            main.postDelayed(this, 1000)
        }
    }

    override fun onCreate() {
        super.onCreate()
        usb = getSystemService(UsbManager::class.java)
        Session.init(this)
        Session.listen(onSession)
    }

    override fun onDestroy() {
        // the service was turned off (the system fails its jobs) or the app is going away
        destroyed = true
        Session.unlisten(onSession)
        main.removeCallbacks(ticker)
        main.removeCallbacks(forceCancel)
        queue.clear()
        active?.let { a ->
            if (a.running) Session.cancel(now = true) // its onDone still cleans up
            else { active = null; a.dir.deleteRecursively() }
        }
        io.shutdown()
        super.onDestroy()
    }

    override fun onCreatePrinterDiscoverySession(): PrinterDiscoverySession = Discovery()

    override fun onPrintJobQueued(printJob: PrintJob) {
        queue.addLast(printJob)
        pump()
    }

    override fun onRequestCancelPrintJob(printJob: PrintJob) {
        val a = active
        if (a != null && a.job.id == printJob.id) {
            a.cancelRequests++
            Log.i(TAG, "${printJob.id}: cancel requested (${a.cancelRequests}), running=${a.running}")
            if (a.running) {
                Session.cancel(now = a.cancelRequests > 1) // after the page...
                main.removeCallbacks(forceCancel)
                main.postDelayed(forceCancel, FORCE_CANCEL_MS) // ...or at once
            } else {
                finish(a, 1, "")
            }
        } else if (queue.removeAll { it.id == printJob.id }) {
            printJob.cancel()
        }
    }

    // ------------------------------------------------------------ jobs

    /** Moves the queue along whenever something changed. */
    private fun pump() {
        if (destroyed) return
        val a = active
        if (a != null) {
            if (a.file != null && !a.running) startPrinting(a)
            return
        }
        val job = queue.removeFirstOrNull() ?: return
        if (!job.isQueued || !job.start()) {
            pump()
            return
        }
        val next = Active(job, File(cacheDir, "printjobs/${System.nanoTime()}").apply { mkdirs() })
        active = next
        job.setStatus(getString(R.string.preparing))
        val data = job.document.data
        val file = File(next.dir, "job.pdf")
        io.execute {
            val copied = runCatching {
                requireNotNull(data) { "no document" }.use { pfd ->
                    FileInputStream(pfd.fileDescriptor).use { input ->
                        file.outputStream().use { input.copyTo(it) }
                    }
                }
                printable(file)
            }
            main.post {
                if (active !== next) { // canceled meanwhile
                    next.dir.deleteRecursively()
                    return@post
                }
                if (copied.isFailure) {
                    finish(next, -1, getString(R.string.cannot_read_document, copied.exceptionOrNull()?.message))
                } else {
                    next.file = copied.getOrNull()
                    startPrinting(next)
                }
            }
        }
    }

    /**
     * [file], or a decrypted copy if only its permissions are protected
     * (Android's renderer refused it); there is no one to ask for a password.
     */
    private fun printable(file: File): File {
        var refused: java.io.IOException? = null // Android cannot read it at all
        try {
            PdfSource(file).use { it.pageCount }
            return file
        } catch (_: SecurityException) {
        } catch (e: java.io.IOException) {
            refused = e
        }
        val plain = File(file.parentFile, "decrypted.pdf")
        val needsPassword = java.io.IOException(getString(R.string.pdf_password_open_app))
        when (val r = PdfDecryptor.decrypt(file, "", plain)) {
            PdfDecryptor.Result.Decrypted -> {}
            PdfDecryptor.Result.WrongPassword -> throw needsPassword
            is PdfDecryptor.Result.Unsupported -> throw when {
                refused != null && !r.encrypted -> refused
                // Android asked for a password and opens the file with one: our limits are not the problem
                refused == null && !r.noPasswordHelps && PdfAccess.takesPasswords -> needsPassword
                else -> java.io.IOException(r.reason)
            }
        }
        PdfSource(plain).use { it.pageCount }
        return plain
    }

    /** Hands a ready job to Session once the printer is free and open. */
    private fun startPrinting(a: Active) {
        if (destroyed || !a.job.isStarted) { // failed or canceled by the system meanwhile
            finish(a, -1, "")
            return
        }
        if (Session.op != null) {
            a.job.setStatus(if (Session.op?.kind == Session.Kind.SCAN) getString(R.string.waiting_for_scan)
            else getString(R.string.waiting_current_job))
            return
        }
        val route = if (a.job.info.printerId?.localId == NET_ID) Session.Route.NETWORK else Session.Route.USB
        if (route == Session.Route.NETWORK) {
            if (Session.server == null) {
                finish(a, -1, getString(R.string.no_server_any_more))
                return
            }
        } else if (Session.leftover != null) { // pump() runs again once it has ended
            a.job.setStatus(getString(R.string.waiting_leftover))
            return
        } else if (Session.printer == null) {
            if (Session.connecting != null) {
                a.job.setStatus(getString(R.string.connecting_printer))
                return
            }
            val device = usb.deviceList.values.firstOrNull(Printer::isPrinter)
            when {
                device == null -> finish(a, -1, getString(R.string.printer_not_connected_retry))
                !usb.hasPermission(device) ->
                    finish(a, -1, getString(R.string.open_app_allow_printer))
                a.connectTried -> finish(a, -1, Session.connectError ?: getString(R.string.cannot_open_printer_period))
                else -> {
                    a.connectTried = true
                    a.job.setStatus(getString(R.string.connecting_printer))
                    Session.connect(device) // pump() runs again when it is open
                }
            }
            return
        }
        val info = a.job.info
        if (info.copies > MAX_COPIES) {
            finish(a, -1, getString(R.string.maximum_copies, MAX_COPIES))
            return
        }
        val attrs = info.attributes
        // The system dialog has no resolution control: the app's Quality setting
        // applies, unless the printing app asked for 1200 x 600 itself (matched
        // by id: landscape swaps the dpi values).
        val prefs = getSharedPreferences("print", Context.MODE_PRIVATE)
        val options = PrintOptions(
            paper = paperFor(attrs.mediaSize),
            copies = info.copies.coerceIn(1, MAX_COPIES),
            xdpi = if (prefs.getInt("quality", 0) == 1 || attrs.resolution?.id == RES_1200) 1200 else 600,
            halftone = PrintOptions.HALFTONES[prefs.getInt("halftone", 0)
                .coerceIn(0, PrintOptions.HALFTONES.size - 1)],
            tonerSave = prefs.getBoolean("tonerSave", false),
            scanText = PrintOptions.SCAN_TEXT[prefs.getInt("scanText", 0)
                .coerceIn(0, PrintOptions.SCAN_TEXT.size - 1)],
            mediaType = PrintOptions.MEDIA_TYPES[prefs.getInt("media", 0)
                .coerceIn(0, PrintOptions.MEDIA_TYPES.size - 1)],
        )
        var opts = options
        if (BuildConfig.DEBUG) { // adb: touch files/capture-next to capture one job
            val dir = getExternalFilesDir(null)
            if (File(dir, "capture-next").delete()) opts = opts.copy(capture = File(dir, "capture.prn").path)
        }
        val file = a.file ?: return
        val title = a.job.document.info.name
        val started = Session.print(title, { PdfSource(file) }, opts, null, route) { code, message ->
            finish(a, code, message)
        }
        if (started) {
            a.running = true
            a.job.setStatus(getString(R.string.printing_generic))
            main.removeCallbacks(ticker)
            main.postDelayed(ticker, 1000)
        }
    }

    private fun finish(a: Active, code: Int, message: String) {
        if (active !== a) return
        Log.i(TAG, "${a.job.id}: ended with $code ${message.take(200)}")
        active = null
        main.removeCallbacks(ticker)
        main.removeCallbacks(forceCancel)
        a.dir.deleteRecursively()
        when {
            a.job.isCancelled || a.job.isCompleted || a.job.isFailed -> {}
            code == 0 -> { a.job.setProgress(1f); a.job.complete() }
            code == 1 -> a.job.cancel()
            else -> a.job.fail(message.ifEmpty { getString(R.string.printing_failed_generic) })
        }
        if (!destroyed) pump()
    }

    // ------------------------------------------------------- printers

    private inner class Discovery : PrinterDiscoverySession() {
        private var registered = false
        private val onChange: () -> Unit = { update() }

        private val receiver = object : BroadcastReceiver() {
            override fun onReceive(context: Context, intent: Intent) = update()
        }

        override fun onStartPrinterDiscovery(priorityList: MutableList<PrinterId>) {
            if (!registered) {
                val filter = IntentFilter().apply {
                    addAction(UsbManager.ACTION_USB_DEVICE_ATTACHED)
                    addAction(UsbManager.ACTION_USB_DEVICE_DETACHED)
                }
                if (Build.VERSION.SDK_INT >= 33)
                    registerReceiver(receiver, filter, Context.RECEIVER_NOT_EXPORTED)
                else
                    registerReceiver(receiver, filter)
                Session.listen(onChange)
                registered = true
            }
            Session.refreshServer()
            update()
        }

        override fun onStopPrinterDiscovery() = unregister()
        override fun onValidatePrinters(printerIds: MutableList<PrinterId>) = update()
        override fun onStartPrinterStateTracking(printerId: PrinterId) {
            if (printerId.localId == NET_ID) Session.refreshServer()
            update()
        }
        override fun onStopPrinterStateTracking(printerId: PrinterId) {}
        override fun onDestroy() = unregister()

        private fun unregister() {
            if (!registered) return
            runCatching { unregisterReceiver(receiver) }
            Session.unlisten(onChange)
            registered = false
        }

        private fun update() {
            if (isDestroyed) return
            val add = ArrayList<PrinterInfo>()
            val remove = ArrayList<PrinterId>()
            val id = generatePrinterId(LOCAL_ID)
            val device = usb.deviceList.values.firstOrNull(Printer::isPrinter)
            if (device == null) {
                if (printers.any { it.id == id }) remove += id
            } else {
                val permitted = usb.hasPermission(device)
                val status = when {
                    !permitted -> PrinterInfo.STATUS_UNAVAILABLE
                    Session.op != null || Session.leftover != null -> PrinterInfo.STATUS_BUSY
                    else -> PrinterInfo.STATUS_IDLE
                }
                val info = PrinterInfo.Builder(id, "Ricoh ${modelName(device)}", status)
                    .setDescription(if (permitted) "USB" else getString(R.string.no_usb_access))
                    .setCapabilities(capabilities(id))
                if (!permitted) info.setInfoIntent(PendingIntent.getActivity(this@UsbPrintService, 0,
                    Intent(this@UsbPrintService, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE))
                add += info.build()
            }
            val netId = generatePrinterId(NET_ID)
            val server = Session.server
            if (server == null) {
                if (printers.any { it.id == netId }) remove += netId
            } else {
                val st = Session.serverStatus
                val status = when {
                    st == null && Session.serverError != null -> PrinterInfo.STATUS_UNAVAILABLE
                    Session.op != null || st?.state == PrintServer.PROCESSING -> PrinterInfo.STATUS_BUSY
                    else -> PrinterInfo.STATUS_IDLE
                }
                add += PrinterInfo.Builder(netId, getString(R.string.model_print_server, server.modelName), status)
                    .setDescription(getString(R.string.print_server_description, server.address))
                    .setCapabilities(capabilities(netId))
                    .build()
            }
            if (remove.isNotEmpty()) removePrinters(remove)
            if (add.isNotEmpty()) addPrinters(add)
        }
    }

    private fun capabilities(id: PrinterId): PrinterCapabilitiesInfo {
        val b = PrinterCapabilitiesInfo.Builder(id)
        for ((size, default) in MEDIA) b.addMediaSize(size, default)
        b.addResolution(PrintAttributes.Resolution("600", "600 dpi", 600, 600), true)
        b.addResolution(PrintAttributes.Resolution(RES_1200, "1200 × 600 dpi", 1200, 600), false)
        b.setColorModes(PrintAttributes.COLOR_MODE_MONOCHROME, PrintAttributes.COLOR_MODE_MONOCHROME)
        b.setDuplexModes(PrintAttributes.DUPLEX_MODE_NONE, PrintAttributes.DUPLEX_MODE_NONE)
        val m = (HARDWARE_MARGIN_PT / 72 * 1000).toInt() + 1 // mils
        b.setMinMargins(PrintAttributes.Margins(m, m, m, m))
        return b.build()
    }

    companion object {
        private const val TAG = "sp1xx"
        private const val LOCAL_ID = "usb-ricoh-sp1xx"
        private const val NET_ID = "net-ricoh-sp1xx"
        private const val RES_1200 = "1200x600"
        private const val MAX_COPIES = 999 // PJL COPIES and the spooler's limit
        private const val FORCE_CANCEL_MS = 10_000L

        private val EXECUTIVE = PrintAttributes.MediaSize("NA_EXECUTIVE_SP1XX", "Executive", 7250, 10500)

        /** Sizes offered, A4 as the default (as in the desktop PPDs). */
        private val MEDIA = listOf(
            PrintAttributes.MediaSize.ISO_A4 to true,
            PrintAttributes.MediaSize.NA_LETTER to false,
            PrintAttributes.MediaSize.NA_LEGAL to false,
            PrintAttributes.MediaSize.ISO_A5 to false,
            PrintAttributes.MediaSize.JIS_B5 to false,
            EXECUTIVE to false,
            PrintAttributes.MediaSize.ISO_A6 to false,
        )

        fun paperFor(size: PrintAttributes.MediaSize?): Paper {
            val s = size?.asPortrait() ?: return Paper.A4
            when (s.id) {
                PrintAttributes.MediaSize.ISO_A4.id -> return Paper.A4
                PrintAttributes.MediaSize.NA_LETTER.id -> return Paper.LETTER
                PrintAttributes.MediaSize.NA_LEGAL.id -> return Paper.LEGAL
                PrintAttributes.MediaSize.ISO_A5.id -> return Paper.A5
                PrintAttributes.MediaSize.JIS_B5.id -> return Paper.B5
                EXECUTIVE.id -> return Paper.EXECUTIVE
                PrintAttributes.MediaSize.ISO_A6.id -> return Paper.A6
            }
            // nearest by size
            return Paper.entries.minBy {
                kotlin.math.abs(it.widthPt / 72 * 1000 - s.widthMils) +
                    kotlin.math.abs(it.heightPt / 72 * 1000 - s.heightMils)
            }
        }

        fun modelName(device: UsbDevice) = when (device.productId) {
            0x0447 -> "SP 112"
            0x0448 -> "SP 112SU"
            0x0449 -> "SP 112SF"
            else -> "SP 1xx"
        }
    }
}
