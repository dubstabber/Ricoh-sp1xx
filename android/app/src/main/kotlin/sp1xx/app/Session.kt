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
import org.json.JSONObject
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
    private val liveExec: ExecutorService = Executors.newSingleThreadExecutor() // its status service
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
     * What the print server's live status service (ricoh-sp1xx-server)
     * said: [available] false with a [note] when it is not there. [state]
     * is {"busy", "status", "age", "writes"}; [info], [counters] and
     * [joblog] are the tool's JSON, as over USB.
     */
    class Live(
        val available: Boolean, val note: String, val state: JSONObject?,
        val info: JSONObject?, val counters: JSONObject?, val joblog: JSONObject?,
    ) {
        /** The printer's live status, unless it could not be read. */
        val status: JSONObject? get() = state?.optJSONObject("status")?.takeIf { !it.has("error") }
        val busy: String get() = state?.takeIf { !it.isNull("busy") }?.optString("busy").orEmpty()
        val writes: Boolean get() = state?.optBoolean("writes") == true
    }

    var live: Live? = null
        private set
    private var liveQuery = false
    private var liveAgain = 0 // a full refresh asked for while one ran: 1, 2 with fresh readings
    private var liveTried = 0L // when a missing service was last asked (uptime ms)
    private var liveSeen = false // it answered for this server: a failure is an outage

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
            printMessage = if (printMessage == leftoverMessage()) app.getString(R.string.cancelled)
            else printMessage.removeSuffix(leftoverHint())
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
                        0 -> app.getString(R.string.sent_to_printer, pageCount(r.pages))
                        1 -> app.getString(R.string.cancelled) + if (r.message.isEmpty()) "" else " ${r.message}"
                        else -> app.getString(R.string.printing_failed,
                            r.message.ifEmpty { app.getString(R.string.unknown_error) })
                    }
                }, { app.getString(R.string.printing_failed, it.message ?: it) })
                printMessage = when {
                    leftover == null -> base
                    result.getOrNull()?.code == 1 -> leftoverMessage()
                    else -> base + leftoverHint()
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
                    val n = pageCount(r.pages)
                    when (r.code) {
                        0 -> if (options.capture != null) app.getString(R.string.captured_pages, n) else
                            if (r.message.isEmpty()) app.getString(R.string.printed_through_server, n)
                            else app.getString(R.string.sent_to_server, n, r.message)
                        1 -> app.getString(R.string.cancelled) + if (r.message.isEmpty()) "" else " ${r.message}"
                        else -> app.getString(R.string.printing_failed,
                            r.message.ifEmpty { app.getString(R.string.unknown_error) })
                    }
                }, { app.getString(R.string.printing_failed, it.message ?: it) })
                val r = result.getOrNull()
                onDone?.invoke(r?.code ?: -1, r?.message ?: (result.exceptionOrNull()?.message ?: ""))
                refreshServer()
                refreshLive(full = true, fresh = true) // the job log shows the job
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
        live = null
        liveSeen = false
        changed()
        refreshServer()
        refreshLive(full = true)
    }

    /**
     * Reads the live status from the print server's status service, and with
     * [full] (or the first time) also its info, counters and job log, with
     * [fresh] past the server's short caches (after a job); [changed] follows.
     */
    fun refreshLive(full: Boolean, fresh: Boolean = false) {
        val s = server ?: return
        if (liveQuery) { // runs once this one has ended
            if (full) liveAgain = maxOf(liveAgain, if (fresh) 2 else 1)
            return
        }
        // a server without the service: ask again once a minute, or when asked to
        val now = android.os.SystemClock.uptimeMillis()
        if (!full && live?.available == false && !liveSeen && now - liveTried < LIVE_RETRY_MS) return
        liveTried = now
        liveQuery = true
        val prev = live?.takeIf { it.available }
        liveExec.execute {
            val svc = StatusService(s.host)
            val result = runCatching {
                val state = svc.state()
                // Keep an earlier reading, unless a full read is asked for, or it failed
                // and the printer can be read now (it was off, or a scan ran).
                val readable = state.optJSONObject("status")?.has("error") == false && state.isNull("busy")
                fun keep(o: JSONObject?) = o?.takeIf { !full && !(readable && it.has("error")) }
                Live(true, "", state,
                    keep(prev?.info) ?: svc.read("info"),
                    keep(prev?.counters) ?: svc.read("counters", fresh),
                    keep(prev?.joblog) ?: svc.read("joblog", fresh))
            }
            main.post {
                liveQuery = false
                val again = liveAgain
                liveAgain = 0
                if (server == s) { // not changed meanwhile
                    live = result.getOrElse { Live(false, it.message ?: it.toString(), null, null, null, null) }
                    if (result.isSuccess) liveSeen = true
                    changed()
                }
                if (again > 0) refreshLive(full = true, fresh = again == 2)
            }
        }
    }

    /** The service for [server], for one-off calls (settings, reports). */
    fun statusService(): StatusService? = server?.let { StatusService(it.host) }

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
        val o = Op(Kind.SCAN, app.getString(R.string.scan))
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
                    if (r == null) scanMessage = app.getString(R.string.scan_cancelled)
                    else {
                        scanResult = r // the old preview is left to the GC (a screen may show it)
                        scanMessage = r.text
                    }
                }.onFailure { scanMessage = app.getString(R.string.scanning_failed, it.message ?: it) }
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
                    printMessage = if (printMessage != leftoverMessage()) printMessage.removeSuffix(leftoverHint())
                    else if (r == Printer.END_SENT) app.getString(R.string.cancelled_job_ended)
                    else app.getString(R.string.cancelled_job_cleared)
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
            o?.kind == Kind.PRINT -> app.getString(R.string.notification_printing, o.title)
            o?.kind == Kind.SCAN -> app.getString(R.string.scanning)
            leftover != null -> app.getString(R.string.notification_leftover)
            else -> null
        }
        if (text == busyText) return
        busyText = text
        if (text == null) BusyService.stop(app) else BusyService.start(app, text)
    }

    private const val END_RETRY_MS = 2000L
    private const val LIVE_RETRY_MS = 60_000L
    private const val END_TRY_MS = 1000
    private fun leftoverMessage() = app.getString(R.string.leftover_message)
    private fun leftoverHint() = app.getString(R.string.leftover_hint)
    private fun pageCount(pages: Long) = app.resources.getQuantityString(
        R.plurals.page_count, pages.toInt(), pages)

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
