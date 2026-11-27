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

    /** The running print job or scan. */
    class Op(val kind: Kind, val title: String) {
        val cancel = Printer.CancelToken()
        @Volatile var page = -1 // -1 not started, 0 copies/back sides, else the page
        @Volatile var pages = 0
        @Volatile var percent = 0
        @Volatile var saving = false
    }

    var op: Op? = null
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
        // left by a process that died mid-job (nothing runs yet in this one)
        File(app.cacheDir, "printjobs").deleteRecursively()
        app.cacheDir.listFiles { f -> f.name.startsWith("spool-") && f.name.endsWith(".bin") }
            ?.forEach { it.delete() }
        usbManager = app.getSystemService(UsbManager::class.java)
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
        if (p != null) usb.execute { p.close() }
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
        onDone: ((Int, String) -> Unit)? = null,
    ): Boolean {
        val p = printer ?: return false
        if (op != null) return false
        val o = Op(Kind.PRINT, title)
        op = o
        activeDocDir = docDir
        printMessage = ""
        BusyService.start(app, "Printing $title")
        changed()
        val spool = File(app.cacheDir, "spool-${System.nanoTime()}.bin")
        work.execute {
            val result = runCatching {
                open().use { source ->
                    p.print(title, source, options, spool, o.cancel) { n, total -> o.page = n; o.pages = total }
                }
            }
            main.post {
                op = null
                activeDocDir = null
                BusyService.stop(app)
                printMessage = result.fold({ r ->
                    when (r.code) {
                        0 -> "Sent to the printer (${r.pages} page${if (r.pages == 1L) "" else "s"})."
                        1 -> "Cancelled." + if (r.message.isEmpty()) "" else " ${r.message}"
                        else -> "Printing failed: ${r.message.ifEmpty { "unknown error" }}"
                    }
                }, { "Printing failed: ${it.message ?: it}" })
                val r = result.getOrNull()
                onDone?.invoke(r?.code ?: -1, r?.message ?: (result.exceptionOrNull()?.message ?: ""))
                changed()
            }
        }
        return true
    }

    /** Starts a scan saved as [format]; false if busy or not connected. */
    fun scan(color: Boolean, dpi: Int, format: ScanSaver.Format): Boolean {
        val p = printer ?: return false
        if (op != null) return false
        val o = Op(Kind.SCAN, "Scan")
        op = o
        scanMessage = ""
        BusyService.start(app, "Scanning…")
        changed()
        work.execute {
            val result = runCatching {
                val scan = p.scan(color, dpi, o.cancel) { rows, max -> o.percent = rows * 100 / max }
                if (scan.canceled) return@runCatching null
                o.saving = true // no cancelling from here on
                main.post { changed() }
                ScanSaver.save(app, scan, format)
            }
            main.post {
                op = null
                BusyService.stop(app)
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

    /** Cancels the running job (after the page, or [now]) or scan. */
    fun cancel(now: Boolean) {
        val o = op ?: return
        val p = printer
        when (o.kind) {
            Kind.PRINT -> {
                o.cancel.level = maxOf(o.cancel.level, if (now) 2 else 1)
                p?.cancel(o.cancel, now)
            }
            Kind.SCAN -> if (!o.saving) {
                o.cancel.level = 1
                p?.cancelScan(o.cancel)
            }
        }
        changed()
    }
}
