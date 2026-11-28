package sp1xx.app

import android.app.Activity
import android.app.AlertDialog
import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.text.Editable
import android.text.InputType
import android.text.TextWatcher
import android.util.TypedValue
import android.view.Gravity
import android.view.KeyEvent
import android.view.View
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.Spinner
import android.widget.TextView
import java.io.File
import java.util.concurrent.Executors

/**
 * The "Print" part of the main screen: the document, its format's settings
 * with a preview, and the printer settings; jobs run in [Session].
 */
class PrintPanel(private val activity: Activity) {
    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor()
    private val prefs = activity.getSharedPreferences("print", Context.MODE_PRIVATE)

    private var doc: Document? = null
    private var loading = false
    private var loadGen = 0 // a share overtaken by a newer one is dropped
    private var destroyed = false

    /** What the settings print, worked out on [io] after each change. */
    private class Prepared(
        val gen: Int,
        val count: Int,          // pages of the document
        val order: IntArray?,    // pages to print, in order; null if the range is wrong
        val reversed: Boolean,
        val rangeError: String?,
        val remarks: String,
        val preview: Bitmap?,
        val error: String?,      // the document cannot be prepared
    )

    private var passwordDialog: AlertDialog? = null
    private var prepared: Prepared? = null
    private var prepareGen = 0 // bumped by every change: older results are dropped
    private var quiet = false  // the panel itself is setting controls

    private val docText: TextView
    private val chooseButton: Button
    private val formatTitle: TextView
    private val pagesRow: View
    private val pagesEdit: EditText
    private val pdfBox: LinearLayout
    private val pdfScale: Spinner
    private val pdfOrientation: Spinner
    private val pdfBold: Spinner
    private val photoBox: LinearLayout
    private val photoSize: Spinner
    private val photoOrientation: Spinner
    private val photoMargin: Spinner
    private val textBox: LinearLayout
    private val textFont: Spinner
    private val textSize: Spinner
    private val textMargin: Spinner
    private val textHeader: CheckBox
    private val reverse: CheckBox
    private val previewBox: LinearLayout
    private val preview: ImageView
    private val previewText: TextView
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

    private val ticker = Runnable { render() }
    private val prepareTask = Runnable { prepareNow() }
    private val slowNotice = Runnable { // a long text takes a while to lay out again
        val d = doc ?: return@Runnable
        docText.text = "${d.name}: preparing the pages…"
        previewBox.visibility = View.GONE
    }

    init {
        view.addView(text("Print", 17f, bold = true).apply { setPadding(0, dp(20), 0, dp(6)) })
        docText = text("Share a PDF, photos or a text file to SP 1xx Printer, or choose one here. " +
            "You can also print a test page.", 15f)
        view.addView(docText)
        chooseButton = Button(activity).apply { text = "Choose file…"; setOnClickListener { choose() } }
        view.addView(chooseButton, LinearLayout.LayoutParams(-2, -2))

        // ---- settings of the document's format, remembered per format
        formatTitle = text("", 15f, bold = true).apply { setPadding(0, dp(10), 0, dp(2)) }
        view.addView(formatTitle)
        pagesEdit = EditText(activity).apply {
            hint = "All (or e.g. 1-3, 5)"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
            isSingleLine = true
            imeOptions = EditorInfo.IME_ACTION_DONE
            addTextChangedListener(object : TextWatcher {
                override fun beforeTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
                override fun onTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
                override fun afterTextChanged(s: Editable?) {
                    if (!quiet) prepare(delayMs = 400)
                }
            })
            setOnEditorActionListener { v, action, _ ->
                if (action == EditorInfo.IME_ACTION_DONE) v.clearFocus()
                false // the system still hides the keyboard
            }
        }
        pagesRow = option("Pages", pagesEdit)
        view.addView(pagesRow)

        pdfScale = spinner(PDF_SCALES.map { it.second }, "pdf.scale", 0)
        pdfOrientation = spinner(Orientation.entries.map { it.label }, "pdf.orientation", 0)
        pdfBold = spinner(BOLD_LEVELS, "pdf.bold", 0)
        pdfBox = box(option("Scale", pdfScale), option("Orientation", pdfOrientation), option("Bold text", pdfBold))

        photoSize = spinner(PHOTO_SIZES.map { it.second }, "photo.size", 0)
        photoOrientation = spinner(Orientation.entries.map { it.label }, "photo.orientation", 0)
        photoMargin = spinner(PHOTO_MARGINS_MM.map { marginLabel(it) }, "photo.margin", 0)
        photoBox = box(option("Size", photoSize), option("Orientation", photoOrientation),
            option("Margins", photoMargin))

        textFont = spinner(TextFont.entries.map { it.label }, "text.font", 0)
        textSize = spinner(TEXT_SIZES.map { "${it.toInt()} pt" }, "text.size", TEXT_SIZES.indexOf(10f))
        textMargin = spinner(TEXT_MARGINS_MM.map { "$it mm" }, "text.margin", TEXT_MARGINS_MM.indexOf(15))
        textHeader = checkBox("File name and page numbers at the top", "text.header", true)
        textBox = box(option("Font", textFont), option("Text size", textSize), option("Margins", textMargin),
            textHeader)

        view.addView(pdfBox)
        view.addView(photoBox)
        view.addView(textBox)
        reverse = CheckBox(activity).apply {
            text = "Last page first"
            setOnCheckedChangeListener { _, _ -> if (!quiet) prepare() }
        }
        view.addView(reverse)

        preview = ImageView(activity).apply {
            adjustViewBounds = true
            scaleType = ImageView.ScaleType.FIT_START
            maxHeight = dp(320)
            setBackgroundColor(Color.rgb(0x9e, 0x9e, 0x9e)) // a thin frame round the white sheet
            setPadding(dp(1), dp(1), dp(1), dp(1))
            contentDescription = "Preview of the first page to print"
        }
        previewText = text("", 13f)
        previewBox = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(0, dp(8), 0, dp(4))
            addView(preview, LinearLayout.LayoutParams(-2, -2))
            addView(previewText)
        }
        view.addView(previewBox)

        // ---- printer settings, for every format
        view.addView(text("Printer settings", 15f, bold = true).apply { setPadding(0, dp(10), 0, dp(2)) })
        paper = spinner(Paper.entries.map { it.label }, "paper", 0)
        quality = spinner(listOf("600 dpi", "1200 × 600 dpi"), "quality", 0, preview = false)
        halftone = spinner(PrintOptions.HALFTONES.map { it.second }, "halftone", 0, preview = false)
        media = spinner(PrintOptions.MEDIA_TYPES.map { it.second }, "media", 0, preview = false)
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
        tonerSave = checkBox("Toner save", "tonerSave", false, preview = false)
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
        showFormat(null)
        render()
    }

    /** Shows the session's state: the running job or the last result. */
    fun render() {
        main.removeCallbacks(ticker)
        if (destroyed) return
        val o = Session.op
        val printing = o?.kind == Session.Kind.PRINT
        val free = Session.canPrint()
        val p = prepared
        val ready = doc != null && !loading && p != null && p.gen == prepareGen && p.order != null
        printButton.isEnabled = free && ready
        testButton.isEnabled = free
        cancelButton.visibility = if (printing) View.VISIBLE else View.GONE
        val level = o?.cancel?.level ?: 0
        cancelButton.text = if (level == 0) "Cancel" else "Stop now"
        cancelButton.isEnabled = level < 2
        chooseButton.isEnabled = !printing
        for (v in listOf(paper, quality, halftone, media, tonerSave, pagesEdit, pdfScale, pdfOrientation, pdfBold,
            photoSize, photoOrientation, photoMargin, textFont, textSize, textMargin, textHeader, reverse))
            v.isEnabled = !printing
        val net = o?.net
        if (printing && net != null) {
            progressText.text = when {
                level == 2 -> "Stopping…"
                level == 1 -> "Cancelling…"
                o!!.page < 0 -> "Starting…"
                net.phase == NetPrint.Phase.RENDER && o.page > 0 -> "Preparing page ${o.page} of ${o.pages}…"
                net.phase == NetPrint.Phase.RENDER -> "Preparing copies and back sides…"
                net.phase == NetPrint.Phase.SEND ->
                    "Sending to the print server… (${net.sent / 1024} of ${net.size / 1024} KB)"
                else -> net.remote.ifEmpty { "On the print server" }
            }
            main.postDelayed(ticker, 500)
        } else if (printing) {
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
        if (uris.isNotEmpty()) {
            val hint = intent.type
            open { Documents.load(activity, uris, hint) }
            return true
        }
        // a piece of text shared by an app rather than a file
        val shared = if (intent.action == Intent.ACTION_SEND)
            intent.getCharSequenceExtra(Intent.EXTRA_TEXT)?.toString() else null
        if (shared.isNullOrBlank()) return false
        val title = intent.getStringExtra(Intent.EXTRA_SUBJECT)?.takeIf { it.isNotBlank() } ?: "Shared text"
        open { Documents.fromText(activity, shared, title) }
        return true
    }

    /** The answer of the file picker opened by Choose file; false if not for this panel. */
    fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?): Boolean {
        if (requestCode != REQUEST_OPEN) return false
        if (resultCode != Activity.RESULT_OK || data == null) return true
        val clip = data.clipData
        val uris = if (clip != null) (0 until clip.itemCount).map { clip.getItemAt(it).uri }
        else listOfNotNull(data.data)
        if (uris.isNotEmpty()) open { Documents.load(activity, uris, null) }
        return true
    }

    fun destroy() {
        destroyed = true
        closePasswordDialog()
        main.removeCallbacks(ticker)
        main.removeCallbacks(prepareTask)
        main.removeCallbacks(slowNotice)
        io.shutdown()
    }

    // ------------------------------------------------------------ documents

    private fun choose() {
        val pick = Intent(Intent.ACTION_OPEN_DOCUMENT)
            .addCategory(Intent.CATEGORY_OPENABLE)
            .setType("*/*")
            .putExtra(Intent.EXTRA_MIME_TYPES, arrayOf("application/pdf", "image/*", "text/*"))
            .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true) // several photos
        try {
            activity.startActivityForResult(pick, REQUEST_OPEN)
        } catch (_: ActivityNotFoundException) {
            docText.text = "This device has no file picker: share the file to SP 1xx Printer instead."
        }
    }

    private fun open(load: () -> Document) {
        closePasswordDialog() // a newer document replaces one waiting for its password
        docText.text = "Opening…"
        doc = null
        prepared = null
        prepareGen++
        loading = true
        showFormat(null)
        render()
        val gen = ++loadGen
        io.execute {
            val result = runCatching(load)
            main.post {
                if (destroyed || gen != loadGen) { // a newer share, or the screen is gone
                    result.getOrNull()?.dir?.let { d -> if (d != Session.activeDocDir) d.deleteRecursively() }
                    return@post
                }
                val e = result.exceptionOrNull()
                if (e is Documents.PasswordNeeded) {
                    askPassword(e.locked, gen)
                    return@post
                }
                loading = false
                result.onSuccess { loaded(it) }.onFailure {
                    doc = null
                    docText.text = "Cannot open the document: ${it.message ?: it}"
                }
                render()
            }
        }
    }

    /** Shows a newly opened document. */
    private fun loaded(d: Document) {
        doc = d
        quiet = true // a new document: all pages, first page first
        pagesEdit.setText("")
        pagesEdit.error = null
        reverse.isChecked = false
        quiet = false
        showFormat(d)
        docText.text = "${d.name}: preparing the pages…"
        prepare()
    }

    /**
     * Asks for the password of [locked] (load [gen]) until it opens or the
     * user gives up. The password is only kept in memory, with the document.
     */
    private fun askPassword(locked: Documents.Locked, gen: Int) {
        docText.text = "“${locked.name}” is protected by a password."
        val field = EditText(activity).apply {
            hint = "Password"
            isSingleLine = true // first: it would replace the password masking set by inputType
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            imeOptions = EditorInfo.IME_ACTION_DONE
        }
        val show = CheckBox(activity).apply {
            text = "Show password"
            setOnCheckedChangeListener { _, on ->
                val at = field.selectionEnd
                field.inputType = InputType.TYPE_CLASS_TEXT or
                    if (on) InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD else InputType.TYPE_TEXT_VARIATION_PASSWORD
                field.setSelection(at.coerceIn(0, field.length()))
            }
        }
        val status = text("", 14f).apply {
            visibility = View.GONE
            accessibilityLiveRegion = View.ACCESSIBILITY_LIVE_REGION_POLITE // read out by TalkBack
        }
        val box = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(24), dp(8), dp(24), 0)
            addView(field)
            addView(show)
            addView(status)
        }
        val dialog = AlertDialog.Builder(activity)
            .setTitle("Password needed")
            .setMessage("“${locked.name}” is protected. Enter its password to print it.")
            .setView(box)
            .setPositiveButton("Open", null) // set below: a wrong password keeps the dialog open
            .setNegativeButton("Cancel", null)
            .create()
        passwordDialog = dialog
        var checking = false
        fun giveUp() {
            if (passwordDialog !== dialog) return
            passwordDialog = null
            dialog.dismiss()
            loading = false
            if (locked.dir != Session.activeDocDir) locked.dir.deleteRecursively()
            docText.text = "Not opened: “${locked.name}” needs its password."
            render()
        }
        fun submit() {
            if (checking) return
            checking = true
            val password = field.text.toString()
            field.error = null
            status.text = "Checking…"
            status.setTextColor(docText.currentTextColor)
            status.visibility = View.VISIBLE
            dialog.getButton(AlertDialog.BUTTON_POSITIVE).isEnabled = false
            io.execute {
                val result = runCatching { Documents.unlock(activity, locked, password) }
                main.post {
                    checking = false
                    if (destroyed || gen != loadGen || passwordDialog !== dialog) return@post // replaced meanwhile
                    val e = result.exceptionOrNull()
                    if (e is Documents.WrongPassword) {
                        status.text = when {
                            password.isEmpty() -> "Enter the password."
                            e.detail != null -> e.detail
                            else -> "Wrong password. Try again."
                        }
                        status.setTextColor(Color.rgb(0xd3, 0x2f, 0x2f))
                        field.error = status.text // also read when the field has focus
                        dialog.getButton(AlertDialog.BUTTON_POSITIVE).isEnabled = true
                        field.selectAll()
                        return@post
                    }
                    passwordDialog = null
                    dialog.dismiss()
                    loading = false
                    result.onSuccess { loaded(it) }.onFailure {
                        if (locked.dir != Session.activeDocDir) locked.dir.deleteRecursively()
                        docText.text = "Cannot open the document: ${it.message ?: it}"
                    }
                    render()
                }
            }
        }
        field.setOnEditorActionListener { _, action, event ->
            // the keyboard's Done, or Enter on a hardware keyboard (IME_NULL before Android 14)
            val go = if (event == null) action == EditorInfo.IME_ACTION_DONE
            else event.action == KeyEvent.ACTION_DOWN && event.repeatCount == 0
            if (go) submit()
            true
        }
        dialog.setCanceledOnTouchOutside(false)
        dialog.setOnCancelListener { giveUp() } // Back
        dialog.setOnShowListener {
            dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener { submit() }
            dialog.getButton(AlertDialog.BUTTON_NEGATIVE).setOnClickListener { giveUp() }
            field.requestFocus()
        }
        dialog.window?.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_STATE_ALWAYS_VISIBLE)
        dialog.show()
        render()
    }

    /** Closes the password dialog without its Cancel action (a newer document, or the screen goes). */
    private fun closePasswordDialog() {
        val d = passwordDialog ?: return
        passwordDialog = null
        d.setOnCancelListener(null)
        d.dismiss()
    }

    /** Shows the settings of [d]'s format. */
    private fun showFormat(d: Document?) {
        formatTitle.text = when (d) {
            is Document.Pdf -> "PDF settings"
            is Document.Photos -> "Photo settings"
            is Document.Text -> "Text settings"
            null -> ""
        }
        formatTitle.visibility = if (d == null) View.GONE else View.VISIBLE
        val paged = d is Document.Pdf || d is Document.Text
        pagesRow.visibility = if (paged) View.VISIBLE else View.GONE
        reverse.visibility = if (paged) View.VISIBLE else View.GONE
        pdfBox.visibility = if (d is Document.Pdf) View.VISIBLE else View.GONE
        photoBox.visibility = if (d is Document.Photos) View.VISIBLE else View.GONE
        textBox.visibility = if (d is Document.Text) View.VISIBLE else View.GONE
        previewBox.visibility = View.GONE // until there is a preview
    }

    /** Works out the pages and the preview again, after [delayMs] (typing). */
    private fun prepare(delayMs: Long = 0) {
        prepareGen++ // results in flight are now stale
        main.removeCallbacks(prepareTask)
        main.removeCallbacks(slowNotice)
        if (doc != null) main.postDelayed(prepareTask, delayMs)
        render()
    }

    private fun prepareNow() {
        val d = doc ?: return
        val gen = prepareGen
        val sheet = Paper.entries[paper.selectedItemPosition]
        val styles = styles()
        val range = if (d is Document.Photos) "" else pagesEdit.text.toString()
        val reversed = reverse.isChecked && d !is Document.Photos
        main.postDelayed(slowNotice, 400)
        io.execute {
            if (gen != prepareGen) return@execute // already changed again (read without a lock: a hint only)
            val p = try {
                val count = d.pageCount(sheet, styles)
                if (count == 0) throw java.io.IOException("the document has no pages")
                try {
                    val chosen = PageRanges.parse(range, count)
                    val order = if (reversed) chosen.reversedArray() else chosen
                    // bold text: Android draws strokes thinner than a pixel a pixel wide, so a
                    // plain preview would look bolder than the print; at 8x it looks as it prints
                    val ss = if (d is Document.Pdf && styles.pdfBold > 0) 8 else 1
                    val bmp = d.open(sheet, styles, PREVIEW_IMAGE_SIDE).use { it.preview(order[0], sheet, PREVIEW_PX, ss) }
                    Prepared(gen, count, order, reversed, null, d.remarks(sheet, styles), bmp, null)
                } catch (e: PageRanges.Error) {
                    Prepared(gen, count, null, reversed, e.message, "", null, null)
                }
            } catch (e: Exception) {
                Prepared(gen, 0, null, reversed, null, "", null, e.message ?: e.toString())
            }
            main.post {
                if (destroyed || gen != prepareGen || doc !== d) return@post
                main.removeCallbacks(slowNotice)
                prepared = p
                show(d, p)
                render()
            }
        }
    }

    private fun show(d: Document, p: Prepared) {
        pagesEdit.error = p.rangeError
        val lines = ArrayList<String>()
        lines += if (p.error != null) "${d.name}: cannot prepare the pages: ${p.error}"
        else "Ready: ${d.name} (${p.count} page${if (p.count == 1) "" else "s"})"
        val order = p.order
        if (order != null && (order.size != p.count || p.reversed)) {
            val chosen = if (p.reversed) order.reversedArray() else order
            lines += "Printing " + (if (order.size == p.count) "all pages" else
                "page${if (order.size == 1) "" else "s"} ${PageRanges.describe(chosen)}") +
                (if (p.reversed) ", last page first" else "") + "."
        }
        if (d.note.isNotEmpty()) lines += d.note
        if (p.remarks.isNotEmpty()) lines += p.remarks
        docText.text = lines.joinToString("\n")
        if (p.preview != null && order != null) {
            preview.setImageBitmap(p.preview) // the old one is left to the GC
            previewText.text = if (p.count == 1) "Preview" else "Preview of page ${order[0] + 1}, the first to print"
            previewBox.visibility = View.VISIBLE
        } else {
            previewBox.visibility = View.GONE
        }
    }

    private fun styles() = Styles(
        pdfScale = PDF_SCALES[pdfScale.selectedItemPosition].first,
        pdfOrientation = Orientation.entries[pdfOrientation.selectedItemPosition],
        pdfBold = pdfBold.selectedItemPosition,
        photo = PhotoStyle(
            size = PHOTO_SIZES[photoSize.selectedItemPosition].first,
            orientation = Orientation.entries[photoOrientation.selectedItemPosition],
            marginPt = marginPt(PHOTO_MARGINS_MM[photoMargin.selectedItemPosition]),
        ),
        text = TextStyle(
            font = TextFont.entries[textFont.selectedItemPosition],
            sizePt = TEXT_SIZES[textSize.selectedItemPosition],
            marginPt = marginPt(TEXT_MARGINS_MM[textMargin.selectedItemPosition]),
            header = textHeader.isChecked,
        ),
    )

    // ------------------------------------------------------------ printing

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
        val p = prepared
        val order = p?.order
        if (!test && (d == null || p == null || p.gen != prepareGen || order == null)) return
        BusyService.askToNotify(activity)
        var opts = options()
        if (BuildConfig.DEBUG) { // adb: touch files/capture-next to capture one job
            val dir = activity.getExternalFilesDir(null)
            val flag = File(dir, "capture-next")
            if (flag.delete()) opts = opts.copy(capture = File(dir, "capture.prn").path)
        }
        if (test || d == null || p == null || order == null) {
            Session.print("Android test page", { TestPage(Strip.deviceName) }, opts, null)
            return
        }
        val styles = styles() // as prepared: any change since would have bumped prepareGen
        val sheet = opts.paper
        val all = !p.reversed && order.size == p.count
        Session.print(d.name, {
            val source = d.open(sheet, styles)
            if (all) source else SelectedPages(source, order)
        }, opts, d.dir)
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

    /** A choice saved under [key]; a change redraws the preview unless [preview] is false. */
    private fun spinner(items: List<String>, key: String, default: Int, preview: Boolean = true) =
        Spinner(activity).apply {
            adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_item, items).also {
                it.setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item)
            }
            var current = prefs.getInt(key, default).coerceIn(0, items.size - 1)
            setSelection(current)
            onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
                override fun onItemSelected(parent: AdapterView<*>?, v: View?, pos: Int, id: Long) {
                    if (pos == current) return // also the call after the first layout
                    current = pos
                    prefs.edit().putInt(key, pos).apply()
                    if (preview) prepare()
                }
                override fun onNothingSelected(parent: AdapterView<*>?) {}
            }
        }

    private fun checkBox(label: String, key: String, default: Boolean, preview: Boolean = true) =
        CheckBox(activity).apply {
            text = label
            isChecked = prefs.getBoolean(key, default)
            setOnCheckedChangeListener { _, on ->
                prefs.edit().putBoolean(key, on).apply()
                if (preview) prepare()
            }
        }

    private fun box(vararg rows: View) = LinearLayout(activity).apply {
        orientation = LinearLayout.VERTICAL
        for (r in rows) addView(r)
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

    private companion object {
        const val REQUEST_OPEN = 0x5101
        const val PREVIEW_PX = 480          // preview width in pixels
        const val PREVIEW_IMAGE_SIDE = 600  // photos are decoded this small for it

        val PDF_SCALES = listOf(
            Scale.AUTO to "Auto (100 % on matching paper)",
            Scale.FIT to "Fit to printable area",
            Scale.ACTUAL to "Actual size (100 %)",
        )
        val PHOTO_SIZES = listOf(
            Scale.FIT to "Fit to page",
            Scale.FILL to "Fill the page (crop)",
            Scale.ACTUAL to "Actual size (by its dpi)",
        )
        val BOLD_LEVELS = listOf("Off", "Slightly bolder", "Bold", "Extra bold") // as Styles.BOLD_STRENGTHS
        val PHOTO_MARGINS_MM = listOf(0, 10, 15, 20) // 0: the printer's minimum
        val TEXT_SIZES = listOf(8f, 9f, 10f, 11f, 12f, 14f, 16f)
        val TEXT_MARGINS_MM = listOf(10, 15, 20, 25)

        fun marginLabel(mm: Int) = if (mm == 0) "Minimum (4.6 mm)" else "$mm mm"
        fun marginPt(mm: Int) = if (mm == 0) HARDWARE_MARGIN_PT.toFloat() else mm * 72f / 25.4f
    }
}
