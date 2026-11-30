package sp1xx.app

import android.app.Activity
import android.app.AlertDialog
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.hardware.usb.UsbDevice
import android.hardware.usb.UsbManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.InputType
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.WindowInsets
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.ScrollView
import android.widget.TextView
import org.json.JSONObject
import java.text.DateFormat
import java.util.Date

/**
 * The app's screen: printer status, printing and scanning. The connection
 * and running jobs live in [Session]; this screen shows them.
 */
class MainActivity : Activity() {

    private lateinit var usb: UsbManager
    private val main = Handler(Looper.getMainLooper())

    private var pending: UsbDevice? = null // permission asked for
    private var denied = false             // access refused: wait for Retry or replug
    private var resumed = false
    private var busy = 0                   // queries in flight
    private var destroyed = false
    private var shownGeneration = -1       // connection whose details are shown
    private var shownScan = false          // a scan was running at the last render
    private var shownPrint = false         // a print job was running at the last render
    private var shownServer = false        // the print server's details are shown

    // views
    private lateinit var header: TextView
    private lateinit var dot: View
    private lateinit var statusTitle: TextView
    private lateinit var statusDetail: TextView
    private lateinit var tonerBar: ProgressBar
    private lateinit var tonerText: TextView
    private lateinit var paperText: TextView
    private lateinit var counterText: TextView
    private lateinit var actionButton: Button
    private lateinit var serverButton: Button
    private lateinit var settingsButton: Button
    private lateinit var infoBox: LinearLayout
    private lateinit var countersBox: LinearLayout
    private lateinit var jobsBox: LinearLayout
    private lateinit var updated: TextView
    private lateinit var printPanel: PrintPanel
    private lateinit var scanPanel: ScanPanel

    private val poll = Runnable { tick() }
    private val refreshToken = Any() // delayed refreshes, removed in onDestroy
    private val onSession: () -> Unit = { render() }

    private val receiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            val device = intent.usbDevice() ?: return
            when (intent.action) {
                ACTION_PERMISSION -> {
                    pending = null
                    if (intent.getBooleanExtra(UsbManager.EXTRA_PERMISSION_GRANTED, false)) {
                        denied = false
                        Session.connect(device)
                    } else {
                        denied = true
                        showDenied()
                    }
                }
                UsbManager.ACTION_USB_DEVICE_ATTACHED -> if (Printer.isPrinter(device)) {
                    denied = false // a new plug-in: ask again
                    if (resumed) findPrinter()
                }
            }
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        usb = getSystemService(UsbManager::class.java)
        Session.init(this)
        setContentView(buildViews())
        val filter = IntentFilter().apply {
            addAction(ACTION_PERMISSION)
            addAction(UsbManager.ACTION_USB_DEVICE_ATTACHED)
        }
        if (Build.VERSION.SDK_INT >= 33)
            registerReceiver(receiver, filter, RECEIVER_NOT_EXPORTED)
        else
            registerReceiver(receiver, filter)
        Session.listen(onSession)
        // a recreated screen does not handle its original share or plug-in again
        if (savedInstanceState == null) handleIntent(intent)
        render()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleIntent(intent)
    }

    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (!printPanel.onActivityResult(requestCode, resultCode, data))
            super.onActivityResult(requestCode, resultCode, data)
    }

    override fun onResume() {
        super.onResume()
        resumed = true
        if (Session.printer == null) findPrinter() else refreshAll()
        if (Session.printer == null) {
            Session.refreshServer()
            Session.refreshLive(full = true)
        }
        main.removeCallbacks(poll)
        main.postDelayed(poll, POLL_MS)
    }

    override fun onPause() {
        resumed = false
        main.removeCallbacks(poll)
        super.onPause()
    }

    override fun onDestroy() {
        destroyed = true
        Session.unlisten(onSession)
        printPanel.destroy()
        scanPanel.destroy()
        unregisterReceiver(receiver)
        main.removeCallbacks(poll)
        main.removeCallbacksAndMessages(refreshToken)
        // The connection and any running job stay with Session.
        super.onDestroy()
    }

    // ------------------------------------------------------------ USB

    private fun handleIntent(intent: Intent?) {
        if (BuildConfig.DEBUG) intent?.getStringExtra(DebugPrint.EXTRA)?.let {
            DebugPrint.start(this, it)
            return
        }
        if (intent != null && printPanel.handle(intent)) return // a shared document
        // Started by plugging in the printer: Android already granted access.
        if (intent?.action == UsbManager.ACTION_USB_DEVICE_ATTACHED) {
            val device = intent.usbDevice()
            if (device != null && Printer.isPrinter(device)) {
                denied = false
                if (usb.hasPermission(device)) Session.connect(device) else findPrinter()
            }
        }
    }

    private fun findPrinter() {
        if (Session.printer != null || Session.connecting != null) return
        val device = usb.deviceList.values.firstOrNull(Printer::isPrinter)
        when {
            device == null && Session.server != null -> showServer()
            device == null -> showMessage(getString(R.string.no_printer_connected),
                getString(R.string.no_printer_connected_detail), "offline", null)
            usb.hasPermission(device) -> Session.connect(device)
            denied -> showDenied()
            pending == null -> askPermission(device)
        }
    }

    private fun askPermission(device: UsbDevice) {
        pending = device
        showMessage(getString(R.string.allow_printer_access),
            getString(R.string.allow_printer_access_detail), "busy", null)
        val intent = Intent(ACTION_PERMISSION).setPackage(packageName)
        val flags = PendingIntent.FLAG_MUTABLE // the system adds the device and the answer
        usb.requestPermission(device, PendingIntent.getBroadcast(this, 0, intent, flags))
    }

    private fun showDenied() = showMessage(getString(R.string.no_printer_access),
        getString(R.string.no_printer_access_detail), "offline", getString(R.string.retry))

    /** Brings the screen in line with [Session]. */
    private fun render() {
        if (destroyed) return
        printPanel.render()
        scanPanel.render()
        val p = Session.printer
        val scanning = Session.op?.kind == Session.Kind.SCAN
        when {
            p != null && shownGeneration != Session.generation -> { // newly connected
                shownGeneration = Session.generation
                if (scanning) showMessage(getString(R.string.scanning), "", "busy", null) else refreshAll()
            }
            p != null && scanning -> showMessage(getString(R.string.scanning), "", "busy", null)
            p != null && shownScan -> refreshLater(500) // a scan ended
            p != null && shownPrint && Session.op == null -> { // a job ended: the log shows it
                refreshLater(3000)
                refreshLater(30000)
            }
            p == null && Session.connecting != null -> showMessage(getString(R.string.connecting), "", "busy", null)
            p == null && Session.connectError != null && usb.deviceList.values.any(Printer::isPrinter) -> {
                shownGeneration = -1
                showMessage(getString(R.string.cannot_open_printer), Session.connectError!!, "error", getString(R.string.retry))
            }
            p == null && shownGeneration != -1 -> { // it was connected
                shownGeneration = -1
                clearDetails()
                if (Session.server != null) showServer()
                else showMessage(getString(R.string.printer_disconnected),
                    getString(R.string.printer_disconnected_detail), "offline", null)
            }
            p == null && Session.server != null && usb.deviceList.values.none(Printer::isPrinter) ->
                showServer()
            p == null && shownServer -> { // the print server was removed
                clearDetails()
                findPrinter()
            }
        }
        if (p != null) shownServer = false
        serverButton.text = Session.server?.let { getString(R.string.print_server_address, it.address) }
            ?: getString(R.string.print_server_action)
        settingsButton.isEnabled = Session.route() != null && Session.op == null
        shownScan = scanning
        shownPrint = Session.op?.kind == Session.Kind.PRINT
    }

    // ----------------------------------------------------------- data

    private fun refreshLater(ms: Long) = main.postAtTime({ if (resumed && !destroyed) refreshAll() },
        refreshToken, android.os.SystemClock.uptimeMillis() + ms)

    /** Run commands on the USB thread; deliver results if still current. */
    private fun query(vararg commands: Array<String>, done: (List<JSONObject>) -> Unit) {
        val p = Session.printer ?: return
        val gen = Session.generation
        busy++
        Session.usb.execute {
            val results = commands.map { cmd ->
                runCatching { p.command(*cmd) }
                    .getOrElse { JSONObject().put("error", it.message ?: it.toString()) }
            }
            main.post {
                busy--
                if (gen != Session.generation || destroyed) return@post
                if (results.any { it.has("error") } && Session.gone(p)) {
                    Session.disconnect() // unplugged without (or before) the broadcast
                    findPrinter()
                    return@post
                }
                if (Session.op?.kind == Session.Kind.SCAN) return@post // keep "Scanning…"
                done(results)
            }
        }
    }

    private fun refreshAll() {
        if (Session.op?.kind == Session.Kind.SCAN || busy > 0) return // no queries while scanning
        query(arrayOf("info"), arrayOf("status"), arrayOf("counters"), arrayOf("joblog")) { r ->
            showInfo(r[0])
            showStatus(r[1])
            showCounters(r[2])
            showJobs(r[3])
        }
    }

    /** Every 5 s: one status query at a time, or look for the printer. */
    private fun tick() {
        main.removeCallbacks(poll)
        if (!resumed) return
        if (Session.printer == null) {
            findPrinter()
            if (Session.printer == null && Session.connecting == null) {
                Session.refreshServer()
                Session.refreshLive(full = false)
            }
        } else if (busy == 0 && Session.op?.kind != Session.Kind.SCAN)
            query(arrayOf("status")) { showStatus(it[0]) }
        main.postDelayed(poll, POLL_MS)
    }

    // ------------------------------------------------------------ views

    private fun showStatus(st: JSONObject) {
        val error = st.optString("error")
        if (error.isNotEmpty()) {
            showMessage(getString(R.string.cannot_read_printer_status), error, "offline", getString(R.string.retry))
            return
        }
        showMessage(PrinterText.of(this, st.str("title")).ifEmpty { "?" },
            PrinterText.of(this, st.str("detail")).replace("\\n", "\n"),
            st.str("severity").ifEmpty { "info" }, getString(R.string.refresh))
        showLiveDetails(st)
    }

    /** A string field; "" when it is missing or null (optString gives "null" for a JSON null). */
    private fun JSONObject.str(name: String): String = if (isNull(name)) "" else optString(name)

    private fun showInfo(info: JSONObject) {
        infoBox.removeAllViews()
        val fields = info.optJSONArray("fields") ?: return
        val name = getString(R.string.printer_model_serial,
            info.optString("model"), info.optString("serial"))
        header.text = name
        for (i in 0 until fields.length()) {
            val f = fields.optJSONArray(i) ?: continue
            infoBox.addView(row(PrinterText.of(this, f.optString(0)),
                PrinterText.of(this, f.optString(1))))
        }
    }

    private fun showCounters(c: JSONObject) {
        countersBox.removeAllViews()
        val list = c.optJSONArray("counters") ?: return
        for (i in 0 until list.length()) {
            val o = list.optJSONObject(i) ?: continue
            countersBox.addView(row(PrinterText.of(this, o.optString("label")), o.optLong("value").toString()))
        }
    }

    private fun showJobs(log: JSONObject) {
        jobsBox.removeAllViews()
        val error = log.optString("error")
        if (error.isNotEmpty()) {
            jobsBox.addView(text(getString(R.string.cannot_read_job_log, error), 14f))
            return
        }
        val jobs = log.optJSONArray("jobs")
        if (jobs == null || jobs.length() == 0) {
            jobsBox.addView(text(getString(R.string.no_jobs_recorded), 14f))
            return
        }
        for (i in 0 until jobs.length()) {
            val j = jobs.optJSONObject(i) ?: continue
            val pages = j.optInt("pages")
            val pageText = resources.getQuantityString(R.plurals.page_count, pages, pages)
            jobsBox.addView(row(
                j.optString("file").ifEmpty { getString(R.string.no_name) },
                getString(R.string.job_log_entry, PrinterText.of(this, j.optString("status")), pageText,
                    j.optString("date"), j.optString("user"))))
        }
    }

    private fun showMessage(title: String, detail: String, severity: String, action: String?) {
        statusTitle.text = title
        statusDetail.text = detail
        statusDetail.visibility = if (detail.isEmpty()) View.GONE else View.VISIBLE
        (dot.background as GradientDrawable).setColor(severityColor(severity))
        actionButton.text = action ?: ""
        actionButton.visibility = if (action == null) View.GONE else View.VISIBLE
    }

    /**
     * The print server's printer, when no printer is plugged in: the
     * printer's own data from the server's status service (as over USB),
     * the queue's state from CUPS (which alone knows when the queue is
     * paused or the server lost the printer).
     */
    private fun showServer() {
        val s = Session.server ?: return
        val st = Session.serverStatus
        val error = Session.serverError
        val live = Session.live
        val liveStatus = live?.status
        shownServer = true
        header.text = getString(R.string.model_print_server, s.modelName)
        val extra = ArrayList<String>()
        if (live?.busy == "scanning") extra += getString(R.string.scanner_in_use)
        if (live != null && live.available && liveStatus == null)
            live.state?.optJSONObject("status")?.str("error")?.takeIf { it.isNotEmpty() }
                ?.let { extra += getString(R.string.live_status_error, it) }
        when {
            st != null && (st.queueProblem || liveStatus == null) -> {
                val (title, detail, severity) = st.describe(s)
                showMessage(title, detail, severity, getString(R.string.refresh))
                if (liveStatus != null) showLiveDetails(liveStatus)
                else {
                    tonerBar.progress = st.toner.coerceIn(0, 100)
                    tonerText.text = when {
                        st.tonerText.isNotEmpty() && st.toner >= 0 -> getString(R.string.toner_percent_and_text, st.toner, PrinterText.of(this, st.tonerText))
                        st.toner >= 0 -> "${st.toner} %"
                        else -> getString(R.string.unknown)
                    }
                    paperText.text = "—"
                    counterText.text = "—"
                    updated.text = getString(R.string.updated_at, DateFormat.getTimeInstance().format(Date()))
                }
                addDetail(extra)
            }
            st == null && error != null -> { // CUPS (printing) is not reachable
                showMessage(getString(R.string.cannot_reach_print_server), error, "offline", getString(R.string.retry)) // names the address
                if (liveStatus != null) showLiveDetails(liveStatus)
                addDetail(extra)
            }
            liveStatus != null -> {
                showStatus(liveStatus)
                if (st != null && st.queued > 0) extra += resources.getQuantityString(
                R.plurals.server_job_count, st.queued, st.queued)
                extra += getString(R.string.through_print_server, s.address)
                addDetail(extra)
            }
            else -> showMessage(getString(R.string.connecting_to_print_server), s.address, "busy", null)
        }
        infoBox.removeAllViews()
        infoBox.addView(row(getString(R.string.print_server), s.address))
        infoBox.addView(row(getString(R.string.printer_queue), s.queue))
        val fields = live?.info?.optJSONArray("fields")
        if (fields != null) for (i in 0 until fields.length()) {
            val f = fields.optJSONArray(i) ?: continue
            infoBox.addView(row(PrinterText.of(this, f.optString(0)),
                PrinterText.of(this, f.optString(1))))
        } else (st?.model ?: s.model).takeIf { it.isNotEmpty() }?.let { infoBox.addView(row(getString(R.string.driver), it)) }
        val missing = when {
            live == null -> getString(R.string.reading)
            !live.available -> live.note
            else -> null
        }
        live?.counters?.let { showCounters(it) } ?: run {
            countersBox.removeAllViews()
            countersBox.addView(text(missing ?: "—", 14f))
        }
        live?.joblog?.let { showJobs(it) } ?: run {
            jobsBox.removeAllViews()
            jobsBox.addView(text(missing ?: "—", 14f))
        }
    }

    /** Toner, paper and page counter from the printer's own status. */
    private fun showLiveDetails(st: JSONObject) {
        val toner = st.optJSONObject("toner")
        val percent = toner?.optInt("percent", -1) ?: -1
        tonerBar.progress = if (percent >= 0) percent else 0
        tonerText.text = PrinterText.of(this, toner?.str("text").orEmpty())
            .ifEmpty { getString(R.string.unknown) }
        val paper = st.optJSONObject("paper")
        paperText.text = listOfNotNull(paper?.str("size"), paper?.str("type"))
            .filter { it.isNotEmpty() }.map { PrinterText.of(this, it) }
            .joinToString(", ").ifEmpty { "—" }
        val total = st.optJSONObject("counters")?.optLong("total", -1) ?: -1
        counterText.text = if (total >= 0) resources.getQuantityString(R.plurals.page_count, total.toInt(), total) else "—"
        updated.text = getString(R.string.updated_at, DateFormat.getTimeInstance().format(Date()))
    }

    /** More lines under the status card's detail. */
    private fun addDetail(lines: List<String>) {
        if (lines.isEmpty()) return
        val text = (listOf(statusDetail.text.toString()) + lines).filter { it.isNotEmpty() }.joinToString("\n")
        statusDetail.text = text
        statusDetail.visibility = View.VISIBLE
    }

    /** Sets up, changes or removes the print server. */
    private fun serverDialog() {
        val current = Session.server
        val pad = dp(20)
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, dp(8), pad, 0)
        }
        box.addView(text(getString(R.string.server_dialog_intro), 14f))
        val edit = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            isSingleLine = true
            hint = "192.168.88.7"
            setText(current?.address.orEmpty())
        }
        box.addView(edit)
        val result = text("", 14f)
        box.addView(result)
        val builder = AlertDialog.Builder(this).setTitle(R.string.print_server).setView(box)
            .setPositiveButton(R.string.connect, null).setNegativeButton(R.string.cancel, null)
        if (current != null) builder.setNeutralButton(R.string.remove, null)
        val dialog = builder.create()
        dialog.setOnShowListener {
            val connect = dialog.getButton(AlertDialog.BUTTON_POSITIVE)
            connect.setOnClickListener {
                connect.isEnabled = false
                result.text = getString(R.string.connecting)
                val address = edit.text.toString()
                Thread {
                    val found = runCatching { PrintServer.find(address) }
                    main.post {
                        if (destroyed || !dialog.isShowing) return@post
                        connect.isEnabled = true
                        found.onFailure { result.text = it.message ?: it.toString() }
                        val list = found.getOrNull() ?: return@post
                        if (list.size == 1) {
                            Session.setServer(list[0])
                            dialog.dismiss()
                        } else {
                            AlertDialog.Builder(this).setTitle(R.string.which_printer)
                                .setItems(list.map { "${it.queue} (${it.modelName})" }.toTypedArray()) { _, i ->
                                    Session.setServer(list[i])
                                    dialog.dismiss()
                                }.show()
                        }
                    }
                }.start()
            }
            dialog.getButton(AlertDialog.BUTTON_NEUTRAL)?.setOnClickListener {
                Session.setServer(null)
                dialog.dismiss()
            }
        }
        dialog.show()
    }

    private fun clearDetails() {
        header.text = getString(R.string.app_name)
        tonerBar.progress = 0
        tonerText.text = "—"
        paperText.text = "—"
        counterText.text = "—"
        infoBox.removeAllViews()
        countersBox.removeAllViews()
        jobsBox.removeAllViews()
        updated.text = ""
        shownServer = false
    }

    private fun onAction() {
        when {
            Session.printer != null -> refreshAll()
            Session.server != null && usb.deviceList.values.none(Printer::isPrinter) -> {
                Session.refreshServer()
                Session.refreshLive(full = true)
            }
            else -> {
                pending = null
                denied = false
                findPrinter()
            }
        }
    }

    private fun buildViews(): View {
        val pad = dp(16)
        val column = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad, pad, pad)
        }
        header = text(getString(R.string.app_name), 20f, bold = true)
        column.addView(header)

        // status card
        val card = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(0, dp(12), 0, dp(4))
        }
        dot = View(this).apply {
            background = GradientDrawable().apply { shape = GradientDrawable.OVAL }
        }
        card.addView(dot, LinearLayout.LayoutParams(dp(18), dp(18)).apply { marginEnd = dp(12) })
        val texts = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        statusTitle = text("", 22f, bold = true)
        statusDetail = text("", 15f)
        texts.addView(statusTitle)
        texts.addView(statusDetail)
        card.addView(texts, LinearLayout.LayoutParams(0, -2, 1f))
        column.addView(card)
        actionButton = Button(this).apply { setOnClickListener { onAction() } }
        column.addView(actionButton, LinearLayout.LayoutParams(-2, -2))
        serverButton = Button(this).apply {
            text = getString(R.string.print_server_action)
            isAllCaps = false
            setOnClickListener { serverDialog() }
        }
        column.addView(serverButton, LinearLayout.LayoutParams(-2, -2))
        settingsButton = Button(this).apply {
            text = getString(R.string.printer_settings_action)
            isAllCaps = false
            setOnClickListener { SettingsDialog(this@MainActivity).show() }
        }
        column.addView(settingsButton, LinearLayout.LayoutParams(-2, -2))

        printPanel = PrintPanel(this)
        column.addView(printPanel.view)
        scanPanel = ScanPanel(this)
        column.addView(scanPanel.view)

        column.addView(section(getString(R.string.toner)))
        tonerBar = ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal).apply { max = 100 }
        column.addView(tonerBar, LinearLayout.LayoutParams(-1, dp(24)))
        tonerText = text("—", 15f)
        column.addView(tonerText)

        column.addView(section(getString(R.string.paper_tray_setting)))
        paperText = text("—", 15f)
        column.addView(paperText)
        column.addView(section(getString(R.string.page_counter)))
        counterText = text("—", 15f)
        column.addView(counterText)

        column.addView(section(getString(R.string.printer_information)))
        infoBox = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        column.addView(infoBox)
        column.addView(section(getString(R.string.counters)))
        countersBox = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        column.addView(countersBox)
        column.addView(section(getString(R.string.job_log_stored)))
        jobsBox = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        column.addView(jobsBox)

        updated = text("", 13f).apply { setPadding(0, dp(16), 0, 0) }
        column.addView(updated)
        column.addView(text(getString(R.string.two_sided_next), 13f))

        val scroll = ScrollView(this).apply { addView(column) }
        if (Build.VERSION.SDK_INT >= 30) {
            scroll.setOnApplyWindowInsetsListener { v, insets ->
                val bars = insets.getInsets(WindowInsets.Type.systemBars() or
                    WindowInsets.Type.displayCutout())
                v.setPadding(bars.left, bars.top, bars.right, bars.bottom)
                insets
            }
        }
        showMessage(getString(R.string.looking_for_printer), "", "busy", null)
        return scroll
    }

    private fun section(title: String) = text(title, 17f, bold = true).apply {
        setPadding(0, dp(20), 0, dp(6))
    }

    private fun row(label: String, value: String): View =
        LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            setPadding(0, dp(3), 0, dp(3))
            addView(text(label, 15f), LinearLayout.LayoutParams(0, -2, 1f))
            addView(text(value, 15f).apply { gravity = Gravity.END },
                LinearLayout.LayoutParams(0, -2, 1f))
        }

    private fun text(s: String, sp: Float, bold: Boolean = false) = TextView(this).apply {
        text = s
        setTextSize(TypedValue.COMPLEX_UNIT_SP, sp)
        if (bold) setTypeface(typeface, Typeface.BOLD)
    }

    private fun dp(v: Int) = (v * resources.displayMetrics.density + 0.5f).toInt()

    private fun severityColor(s: String) = Color.parseColor(when (s) {
        "ok" -> "#2e7d32"
        "busy", "info" -> "#1565c0"
        "warning" -> "#ef6c00"
        "error", "service" -> "#c62828"
        else -> "#757575"
    })

    private fun Intent.usbDevice(): UsbDevice? =
        if (Build.VERSION.SDK_INT >= 33)
            getParcelableExtra(UsbManager.EXTRA_DEVICE, UsbDevice::class.java)
        else
            @Suppress("DEPRECATION") getParcelableExtra(UsbManager.EXTRA_DEVICE)

    companion object {
        private const val ACTION_PERMISSION = "sp1xx.app.USB_PERMISSION"
        private const val POLL_MS = 5000L
    }
}
