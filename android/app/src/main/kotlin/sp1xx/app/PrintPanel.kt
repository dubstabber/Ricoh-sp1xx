package sp1xx.app

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.OpenableColumns
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.CheckBox
import android.widget.LinearLayout
import android.widget.Spinner
import android.widget.TextView
import java.io.File
import java.util.concurrent.Executors

/** The "Print" part of the main screen: documents and options; jobs run in [Session]. */
class PrintPanel(private val activity: Activity) {
    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor()
    private val prefs = activity.getSharedPreferences("print", Context.MODE_PRIVATE)

    private class Doc(val name: String, val pdf: File?, val images: List<File>, val pages: Int,
                      val dir: File, val note: String) {
        fun open(): PageSource = if (pdf != null) PdfSource(pdf) else ImagesSource(images)
    }

    private var doc: Doc? = null
    private var loading = false
    private var loadGen = 0 // a share overtaken by a newer one is dropped
    private var destroyed = false

    private val docText: TextView
    private val printButton: Button
    private val testButton: Button
    private val cancelButton: Button
    private val progressText: TextView
    private var copies = prefs.getInt("copies", 1)
    private val copiesText: TextView
    private val paper: Spinner
    private val quality: Spinner
    private val halftone: Spinner
    private val media: Spinner
    private val tonerSave: CheckBox

    val view: LinearLayout = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }

    private val ticker = object : Runnable {
        override fun run() {
            render()
        }
    }

    init {
        view.addView(text("Print", 17f, bold = true).apply { setPadding(0, dp(20), 0, dp(6)) })
        docText = text("Share a PDF or photos to SP 1xx Printer, or print a test page.", 15f)
        view.addView(docText)

        paper = spinner(Paper.entries.map { it.label }, prefs.getInt("paper", 0)) {
            prefs.edit().putInt("paper", it).apply()
        }
        quality = spinner(listOf("600 dpi", "1200 × 600 dpi"), prefs.getInt("quality", 0)) {
            prefs.edit().putInt("quality", it).apply()
        }
        halftone = spinner(PrintOptions.HALFTONES.map { it.second }, prefs.getInt("halftone", 0)) {
            prefs.edit().putInt("halftone", it).apply()
        }
        media = spinner(PrintOptions.MEDIA_TYPES.map { it.second }, prefs.getInt("media", 0)) {
            prefs.edit().putInt("media", it).apply()
        }
        view.addView(option("Paper size", paper))
        view.addView(option("Quality", quality))
        view.addView(option("Halftone", halftone))
        view.addView(option("Paper type", media))

        copiesText = text(copies.toString(), 17f).apply { gravity = Gravity.CENTER; minWidth = dp(40) }
        val copiesBox = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            addView(Button(activity).apply { text = "−"; setOnClickListener { setCopies(copies - 1) } })
            addView(copiesText)
            addView(Button(activity).apply { text = "+"; setOnClickListener { setCopies(copies + 1) } })
        }
        view.addView(option("Copies", copiesBox))
        tonerSave = CheckBox(activity).apply {
            text = "Toner save"
            isChecked = prefs.getBoolean("tonerSave", false)
            setOnCheckedChangeListener { _, on -> prefs.edit().putBoolean("tonerSave", on).apply() }
        }
        view.addView(tonerSave)

        val buttons = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL }
        printButton = Button(activity).apply { text = "Print"; setOnClickListener { start(test = false) } }
        testButton = Button(activity).apply { text = "Print test page"; setOnClickListener { start(test = true) } }
        cancelButton = Button(activity).apply { text = "Cancel"; setOnClickListener { cancel() } }
        buttons.addView(printButton)
        buttons.addView(testButton)
        buttons.addView(cancelButton)
        view.addView(buttons)
        progressText = text("", 14f)
        view.addView(progressText)
        render()
    }

    /** Shows the session's state: the running job or the last result. */
    fun render() {
        main.removeCallbacks(ticker)
        if (destroyed) return
        val o = Session.op
        val printing = o?.kind == Session.Kind.PRINT
        val connected = Session.printer != null
        val free = connected && o == null && Session.leftover == null
        printButton.isEnabled = free && !loading && doc != null
        testButton.isEnabled = free
        cancelButton.visibility = if (printing) View.VISIBLE else View.GONE
        val level = o?.cancel?.level ?: 0
        cancelButton.text = if (level == 0) "Cancel" else "Stop now"
        cancelButton.isEnabled = level < 2
        for (v in listOf(paper, quality, halftone, media, tonerSave)) v.isEnabled = !printing
        if (printing) {
            val kb = (Session.printer?.progress()?.get(0) ?: 0L) / 1024
            progressText.text = when {
                level == 2 -> "Stopping… ($kb KB sent)"
                level == 1 -> "Cancelling after this page… ($kb KB sent). Tap Stop now to stop at once."
                o!!.page < 0 -> "Starting…"
                o.page > 0 -> "Preparing and sending page ${o.page} of ${o.pages}… ($kb KB sent)"
                else -> "Finishing… ($kb KB sent)"
            }
            main.postDelayed(ticker, 500)
        } else {
            progressText.text = Session.printMessage
        }
    }

    /** Takes a shared/opened document; false if the intent is not one. */
    fun handle(intent: Intent): Boolean {
        val uris: List<Uri> = when (intent.action) {
            Intent.ACTION_SEND -> listOfNotNull(intent.streamUri())
            Intent.ACTION_SEND_MULTIPLE -> intent.streamUris()
            Intent.ACTION_VIEW -> listOfNotNull(intent.data)
            else -> return false
        }
        if (uris.isEmpty()) return false
        docText.text = "Opening…"
        doc = null
        loading = true
        render()
        val hint = intent.type
        val gen = ++loadGen
        io.execute {
            val result = runCatching { load(uris, hint) }
            main.post {
                if (destroyed || gen != loadGen) { // a newer share, or the screen is gone
                    result.getOrNull()?.dir?.let { d -> if (d != Session.activeDocDir) d.deleteRecursively() }
                    return@post
                }
                loading = false
                result.onSuccess {
                    doc = it
                    docText.text = "Ready: ${it.name} (${it.pages} page${if (it.pages == 1) "" else "s"})" +
                        if (it.note.isEmpty()) "" else "\n${it.note}"
                }.onFailure {
                    doc = null
                    docText.text = "Cannot open the document: ${it.message ?: it}"
                }
                render()
            }
        }
        return true
    }

    fun destroy() {
        destroyed = true
        main.removeCallbacks(ticker)
        io.shutdown()
    }

    // ---------------------------------------------------------------

    private fun load(uris: List<Uri>, hint: String?): Doc {
        val resolver = activity.contentResolver
        val docs = File(activity.cacheDir, "docs")
        val dir = File(docs, System.nanoTime().toString())
        dir.mkdirs()
        // older shares, except what a running job still reads
        docs.listFiles()?.forEach { if (it != dir && it != Session.activeDocDir) it.deleteRecursively() }
        fun copy(uri: Uri, file: File) {
            resolver.openInputStream(uri).use { input ->
                requireNotNull(input) { "no data" }
                file.outputStream().use { input.copyTo(it) }
            }
        }
        val first = uris.first()
        val type = resolver.getType(first) ?: hint ?: ""
        val name = displayName(first)
        if (type == "application/pdf" || name.endsWith(".pdf", ignoreCase = true)) {
            val f = File(dir, "document.pdf")
            copy(first, f)
            val n = PdfSource(f).use { it.pageCount }
            val note = if (uris.size > 1) "Only the first file is printed." else ""
            return Doc(name, f, emptyList(), n, dir, note)
        }
        val files = uris.mapIndexed { i, uri -> File(dir, "image-$i").also { copy(uri, it) } }
            .filter { f -> // keep only what decodes as an image
                val o = android.graphics.BitmapFactory.Options().apply { inJustDecodeBounds = true }
                android.graphics.BitmapFactory.decodeFile(f.path, o)
                (o.outWidth > 0 && o.outHeight > 0).also { if (!it) f.delete() }
            }
        if (files.isEmpty()) throw java.io.IOException("This is not a PDF or a photo.")
        val skipped = uris.size - files.size
        val note = if (skipped > 0) "$skipped item${if (skipped == 1) " is" else "s are"} not a photo and will be skipped." else ""
        return Doc(if (files.size == 1) name else "${files.size} photos", null, files, files.size, dir, note)
    }

    private fun displayName(uri: Uri): String {
        runCatching {
            activity.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)
                ?.use { c -> if (c.moveToFirst()) return c.getString(0) ?: "document" }
        }
        return uri.lastPathSegment ?: "document"
    }

    private fun options() = PrintOptions(
        paper = Paper.entries[paper.selectedItemPosition],
        copies = copies,
        xdpi = if (quality.selectedItemPosition == 1) 1200 else 600,
        halftone = PrintOptions.HALFTONES[halftone.selectedItemPosition].first,
        tonerSave = tonerSave.isChecked,
        mediaType = PrintOptions.MEDIA_TYPES[media.selectedItemPosition].first,
    )

    private fun start(test: Boolean) {
        val d = doc
        if (!test && d == null) return
        BusyService.askToNotify(activity)
        var opts = options()
        if (BuildConfig.DEBUG) { // adb: touch files/capture-next to capture one job
            val dir = activity.getExternalFilesDir(null)
            val flag = File(dir, "capture-next")
            if (flag.delete()) opts = opts.copy(capture = File(dir, "capture.prn").path)
        }
        val title = if (test) "Android test page" else d!!.name
        Session.print(title, { if (test) TestPage(Strip.deviceName) else d!!.open() }, opts, d?.dir)
    }

    private fun cancel() {
        val o = Session.op ?: return
        Session.cancel(now = o.cancel.level > 0)
    }

    private fun setCopies(n: Int) {
        copies = n.coerceIn(1, 99)
        copiesText.text = copies.toString()
        prefs.edit().putInt("copies", copies).apply()
    }

    // ---------------------------------------------------------------- views

    private fun spinner(items: List<String>, selected: Int, onSelect: (Int) -> Unit) =
        Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_item, items).also {
                it.setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item)
            }
            setSelection(selected.coerceIn(0, items.size - 1))
            onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
                override fun onItemSelected(parent: AdapterView<*>?, v: View?, pos: Int, id: Long) = onSelect(pos)
                override fun onNothingSelected(parent: AdapterView<*>?) {}
            }
        }

    private fun option(label: String, control: View) = LinearLayout(activity).apply {
        orientation = LinearLayout.HORIZONTAL
        gravity = Gravity.CENTER_VERTICAL
        addView(text(label, 15f), LinearLayout.LayoutParams(dp(130), -2))
        addView(control, LinearLayout.LayoutParams(0, -2, 1f))
    }

    private fun text(s: String, sp: Float, bold: Boolean = false) = TextView(activity).apply {
        text = s
        setTextSize(TypedValue.COMPLEX_UNIT_SP, sp)
        if (bold) setTypeface(typeface, android.graphics.Typeface.BOLD)
    }

    private fun dp(v: Int) = (v * activity.resources.displayMetrics.density + 0.5f).toInt()

    private fun Intent.streamUri(): Uri? =
        if (Build.VERSION.SDK_INT >= 33) getParcelableExtra(Intent.EXTRA_STREAM, Uri::class.java)
        else @Suppress("DEPRECATION") getParcelableExtra(Intent.EXTRA_STREAM)

    private fun Intent.streamUris(): List<Uri> =
        (if (Build.VERSION.SDK_INT >= 33) getParcelableArrayListExtra(Intent.EXTRA_STREAM, Uri::class.java)
        else @Suppress("DEPRECATION") getParcelableArrayListExtra(Intent.EXTRA_STREAM)).orEmpty()
}
