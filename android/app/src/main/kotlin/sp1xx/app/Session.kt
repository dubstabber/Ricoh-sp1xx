package sp1xx.app

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.graphics.Bitmap
import android.hardware.usb.UsbDevice
import android.hardware.usb.UsbManager
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.Looper
import java.io.File
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

/**
 * Process-wide state, independent of any screen: the open printer, the
 * running print job or scan and the last results. Screens subscribe with
 * [listen] and render from it, so a screen reopened (for example from the
 * notification) joins the same connection and the running job.
 * Everything here is used on the main thread unless noted.
 */
object Session {
    /** USB commands, opening and closing run on this thread. */
    val usb: ExecutorService = Executors.newSingleThreadExecutor()
    private val work: ExecutorService = Executors.newSingleThreadExecutor() // print / scan
    private val net: ExecutorService = Executors.newSingleThreadExecutor() // print server status
    private val main = Handler(Looper.getMainLooper())
    private lateinit var app: Context
    private lateinit var usbManager: UsbManager

    var printer: Printer? = null
        private set
    var connecting: UsbDevice? = null
        private set
    var connectError: String? = null
        private set
    @Volatile var generation = 0 // bumped on every (dis)connect
        private set

    enum class Kind { PRINT, SCAN }

    /** Where a job goes: the printer on USB, or the print server. */
    enum class Route { USB, NETWORK }

    /** The print server set up in the app (null: none). */
    var server: PrintServer? = null
        private set
    /** Its last status, or why it could not be read. */
    var serverStatus: PrintServer.Status? = null
        private set
    var serverError: String? = null
        private set
    private var serverQuery = false

    /**
     * USB when the printer is open, the print server (if set up) while no
     * printer is plugged in; none while a plugged-in printer is not open
     * (connecting, no permission, failed).
     */
    fun route(): Route? = when {
        printer != null -> Route.USB
        server != null && usbManager.deviceList.values.none(Printer::isPrinter) -> Route.NETWORK
        else -> null
    }

    /** A job can start now on [route] (the default route if null). */
    fun canPrint(route: Route? = route()): Boolean = op == null && when (route) {
        Route.USB -> printer != null && leftover == null
        Route.NETWORK -> server != null
        null -> false
    }

    /** A scan can start now (USB, or the print server's scanner). */
    fun canScan(): Boolean = op == null && when (route()) {
        Route.USB -> printer != null
        Route.NETWORK -> server != null
        null -> false
    }

    /** The running print job or scan. */
    class Op(val kind: Kind, val title: String) {
        val cancel = Printer.CancelToken()
        @Volatile var net: NetPrint? = null // a job through the print server
        @Volatile var page = -1 // -1 not started, 0 copies/back sides, else the page
        @Volatile var pages = 0
        @Volatile var percent = 0
        @Volatile var saving = false
    }

    var op: Op? = null
        private set

    /**
     * The title of a cancelled job that the printer still holds: it was cut
     * off while the printer took no data (out of paper, jam). Its end is
     * sent as soon as the printer takes data again (after Stop on the
     * printer); new print jobs wait for that, or the printer would read
     * them as the cut page's image data.
     */
    var leftover: String? = null
        private set

    /** Shared files a running print still reads (read on other threads). */
    @Volatile var activeDocDir: File? = null
        private set
    var printMessage = ""
        private set

    class ScanResult(val uri: Uri, val mime: String, val preview: Bitmap, val text: String)

    var scanResult: ScanResult? = null
        private set
    var scanMessage = ""
        private set

    private val listeners = LinkedHashSet<() -> Unit>()

    fun listen(l: () -> Unit) { listeners += l }
    fun unlisten(l: () -> Unit) { listeners -= l }
    private fun changed() { for (l in listeners.toList()) l() }

    fun init(context: Context) {
        if (::app.isInitialized) return
        app = context.applicationContext
        // left by a process that died mid-job (nothing runs yet in this one); the
        // documents may be decrypted copies of protected PDFs
        File(app.cacheDir, "printjobs").deleteRecursively()
        File(app.cacheDir, "docs").deleteRecursively()
        app.cacheDir.listFiles { f ->
            f.name.startsWith("spool-") && f.name.endsWith(".bin") ||
                f.name.startsWith("net-") && f.name.endsWith(".prn") // a print-server job's stream
        }?.forEach { it.delete() }
        usbManager = app.getSystemService(UsbManager::class.java)
        server = PrintServer.load(serverPrefs())
        val detached = object : BroadcastReceiver() {
            override fun onReceive(c: Context, intent: Intent) {
                val device = if (Build.VERSION.SDK_INT >= 33)
                    intent.getParcelableExtra(UsbManager.EXTRA_DEVICE, UsbDevice::class.java)
                else @Suppress("DEPRECATION") intent.getParcelableExtra(UsbManager.EXTRA_DEVICE)
                val name = device?.deviceName ?: return
                if (name == printer?.device?.deviceName || name == connecting?.deviceName) disconnect()
            }
        }
        val filter = IntentFilter(UsbManager.ACTION_USB_DEVICE_DETACHED)
        if (Build.VERSION.SDK_INT >= 33)
            app.registerReceiver(detached, filter, Context.RECEIVER_NOT_EXPORTED)
        else
            app.registerReceiver(detached, filter)
    }

    // ------------------------------------------------------------ USB

    /** Opens [device] (permission already granted) unless open or opening. */
    fun connect(device: UsbDevice) {
        if (printer != null || connecting != null) return
        connecting = device
        connectError = null
        val gen = ++generation
        changed()
        usb.execute {
            val result = runCatching { Printer.open(usbManager, device) }
            val p = result.getOrNull()
            if (p != null && gen != generation) {
                p.close() // stale: unplugged or replaced meanwhile
                return@execute
            }
            main.post {
                if (gen != generation) {
                    if (p != null) usb.execute { p.close() }
                    return@post
                }
                connecting = null
                if (p != null) printer = p
                else connectError = result.exceptionOrNull()?.let { it.message ?: it.toString() }
                changed()
            }
        }
    }

    /** Forgets the printer (unplugged); a running job or scan is stopped. */
    fun disconnect() {
        generation++
        connecting = null
        val p = printer
        printer = null
        if (leftover != null) { // off or unplugged: a held job is no longer ours to end
            leftover = null
            printMessage = if (printMessage == LEFTOVER_MESSAGE) "Cancelled."
            else printMessage.removeSuffix(LEFTOVER_HINT)
        }
        if (p != null) usb.execute { p.close() }
        updateBusy()
        changed()
    }

    /** The printer no longer appears on the bus (or was re-enumerated). */
    fun gone(p: Printer) = usbManager.deviceList.values.none { it.deviceName == p.device.deviceName }

    // ------------------------------------------------- print and scan

    /**
     * Starts a print job; false if busy or not connected. [onDone] (main
     * thread) gets 0 printed, 1 canceled or -1 failed, and a message.
     */
    fun print(
        title: String, open: () -> PageSource, options: PrintOptions, docDir: File?,
        via: Route? = null, onDone: ((Int, String) -> Unit)? = null,
    ): Boolean {
        val route = via ?: route() ?: return false
        if (!canPrint(route)) return false
        if (route == Route.NETWORK) return printThroughServer(server!!, title, open, options, docDir, onDone)
        val p = printer ?: return false
        val o = Op(Kind.PRINT, title)
        op = o
        activeDocDir = docDir
        printMessage = ""
        updateBusy()
        changed()
        val spool = File(app.cacheDir, "spool-${System.nanoTime()}.bin")
        work.execute {
            val result = runCatching {
                open().use { source ->
                    p.print(title, source, options, spool, o.cancel) { n, total -> o.page = n; o.pages = total }
                }
            }
            val held = runCatching { p.streamOpen() }.getOrDefault(false)
            main.post {
                op = null
                activeDocDir = null
                if (held && printer === p) {
                    leftover = title
                    scheduleEnd(p)
                }
                updateBusy()
                val base = result.fold({ r ->
                    when (r.code) {
                        0 -> "Sent to the printer (${r.pages} page${if (r.pages == 1L) "" else "s"})."
                        1 -> "Cancelled." + if (r.message.isEmpty()) "" else " ${r.message}"
                        else -> "Printing failed: ${r.message.ifEmpty { "unknown error" }}"
                    }
                }, { "Printing failed: ${it.message ?: it}" })
                printMessage = when {
                    leftover == null -> base
                    result.getOrNull()?.code == 1 -> LEFTOVER_MESSAGE
                    else -> base + LEFTOVER_HINT
                }
                val r = result.getOrNull()
                onDone?.invoke(r?.code ?: -1, r?.message ?: (result.exceptionOrNull()?.message ?: ""))
                changed()
            }
        }
        return true
    }

    private fun printThroughServer(
        server: PrintServer, title: String, open: () -> PageSource, options: PrintOptions, docDir: File?,
        onDone: ((Int, String) -> Unit)?,
    ): Boolean {
        val o = Op(Kind.PRINT, title)
        val job = NetPrint(server)
        o.net = job
        op = o
        activeDocDir = docDir
        printMessage = ""
        updateBusy()
        changed()
        work.execute {
            val result = runCatching {
                open().use { source ->
                    job.run(title, source, options, app.cacheDir, o.cancel) { n, total -> o.page = n; o.pages = total }
                }
            }
            main.post {
                op = null
                activeDocDir = null
                updateBusy()
                printMessage = result.fold({ r ->
                    val n = "${r.pages} page${if (r.pages == 1L) "" else "s"}"
                    when (r.code) {
                        0 -> if (options.capture != null) "Captured ($n)." else
                            if (r.message.isEmpty()) "Printed through the print server ($n)."
                            else "Sent to the print server ($n). ${r.message}"
                        1 -> "Cancelled." + if (r.message.isEmpty()) "" else " ${r.message}"
                        else -> "Printing failed: ${r.message.ifEmpty { "unknown error" }}"
                    }
                }, { "Printing failed: ${it.message ?: it}" })
                val r = result.getOrNull()
                onDone?.invoke(r?.code ?: -1, r?.message ?: (result.exceptionOrNull()?.message ?: ""))
                refreshServer()
                changed()
            }
        }
        return true
    }

    // ---------------------------------------------------- print server

    private fun serverPrefs() = app.getSharedPreferences("server", Context.MODE_PRIVATE)

    /** Sets up (or with null forgets) the print server. */
    fun setServer(s: PrintServer?) {
        if (s == null) PrintServer.clear(serverPrefs()) else s.save(serverPrefs())
        server = s
        serverStatus = null
        serverError = null
        changed()
        refreshServer()
    }

    /** Reads the print server's status in the background; [changed] follows. */
    fun refreshServer() {
        val s = server ?: return
        if (serverQuery) return
        serverQuery = true
        net.execute {
            val result = runCatching { s.status() }
            main.post {
                serverQuery = false
                if (server != s) return@post // changed meanwhile
                serverStatus = result.getOrNull()
                serverError = result.exceptionOrNull()?.let { it.message ?: it.toString() }
                changed()
            }
        }
    }

    /** Starts a scan saved as [format]; false if busy or not connected. */
    fun scan(color: Boolean, dpi: Int, format: ScanSaver.Format): Boolean {
        if (!canScan()) return false
        val p = printer
        val s = server.takeIf { p == null } // the print server's scanner
        if (p == null && s == null) return false
        val o = Op(Kind.SCAN, "Scan")
        op = o
        scanMessage = ""
        updateBusy()
        changed()
        work.execute {
            val result = runCatching {
                val progress = { rows: Int, max: Int -> o.percent = rows * 100 / max }
                val scan = if (p != null) p.scan(color, dpi, o.cancel, progress)
                else NetScan(s!!).run(color, dpi, o.cancel, progress)
                if (scan.canceled) return@runCatching null
                o.saving = true // no cancelling from here on
                main.post { changed() }
                ScanSaver.save(app, scan, format)
            }
            main.post {
                op = null
                updateBusy()
                result.onSuccess { r ->
                    if (r == null) scanMessage = "Scan cancelled."
                    else {
                        scanResult = r // the old preview is left to the GC (a screen may show it)
                        scanMessage = r.text
                    }
                }.onFailure { scanMessage = "Scanning failed: ${it.message ?: it}" }
                changed()
            }
        }
        return true
    }

    /** Retries sending the end of the [leftover] job every few seconds. */
    private fun scheduleEnd(p: Printer) {
        main.postDelayed({
            if (leftover == null || printer !== p) return@postDelayed
            usb.execute {
                val r = runCatching { p.endStream(END_TRY_MS) }.getOrDefault(Printer.END_ERROR)
                if (BuildConfig.DEBUG) android.util.Log.d("sp1xx", "endStream -> $r")
                main.post {
                    if (leftover == null || printer !== p) return@post
                    if (r != Printer.END_SENT && r != Printer.END_BY_PRINTER) {
                        scheduleEnd(p)
                        return@post
                    }
                    leftover = null
                    printMessage = if (printMessage != LEFTOVER_MESSAGE) printMessage.removeSuffix(LEFTOVER_HINT)
                    else if (r == Printer.END_SENT) "Cancelled. The job has ended on the printer."
                    else "Cancelled. The printer has cleared the job."
                    updateBusy()
                    changed()
                }
            }
        }, END_RETRY_MS)
    }

    private var busyText: String? = null

    /** Keeps the foreground notification up while there is something to do. */
    private fun updateBusy() {
        val o = op
        val text = when {
            o?.kind == Kind.PRINT -> "Printing ${o.title}"
            o?.kind == Kind.SCAN -> "Scanning…"
            leftover != null -> "Part of an earlier job is still on the printer: press Stop on the printer"
            else -> null
        }
        if (text == busyText) return
        busyText = text
        if (text == null) BusyService.stop(app) else BusyService.start(app, text)
    }

    private const val END_RETRY_MS = 2000L
    private const val END_TRY_MS = 1000
    private const val LEFTOVER_MESSAGE = "Cancelled. The printer took no more data, so part of the job is " +
        "still on it: press Stop on the printer to clear it (the app then ends the job there)."
    private const val LEFTOVER_HINT = " Part of the job is still on the printer: press Stop on the printer " +
        "to clear it (the app then ends the job there)."

    /** Cancels the running job (after the page, or [now]) or scan. */
    fun cancel(now: Boolean) {
        val o = op ?: return
        val p = printer
        when (o.kind) {
            Kind.PRINT -> {
                o.cancel.level = maxOf(o.cancel.level, if (now) 2 else 1)
                val n = o.net
                if (n != null) Thread { n.cancel(now) }.start() // may wait on the network
                else p?.cancel(o.cancel, now)
            }
            Kind.SCAN -> if (!o.saving) {
                o.cancel.level = 1
                p?.cancelScan(o.cancel)
            }
        }
        changed()
    }
}
