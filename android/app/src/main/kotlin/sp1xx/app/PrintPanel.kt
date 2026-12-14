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
import java.util.concurrent.CancellationException
import java.util.concurrent.Executors
import kotlin.math.max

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
    @Volatile private var destroyed = false

    /** What the settings print, worked out on [io] after each change. */
    private class Prepared(
        val gen: Int,
        val count: Int,          // pages of the document
        val order: IntArray?,    // pages to print, in order; null if the range is wrong
        val reversed: Boolean,
        val rangeError: String?,
        val remarks: String,
        val preview: Bitmap?,
        val previewNote: String, // under the preview ("" if nothing to say)
        val error: String?,      // the document cannot be prepared
    )

    private var passwordDialog: AlertDialog? = null
    private var viewer: PreviewViewer? = null
    private var prepared: Prepared? = null
    @Volatile private var prepareGen = 0 // bumped by every change: older results are dropped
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
    private val scanText: Spinner // a PrintOptions.SCAN_TEXT index: 0 off, else the level
    private val media: Spinner
    private val tonerSave: CheckBox

    val view: LinearLayout = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }

    private val ticker = Runnable { render() }
    private val prepareTask = Runnable { prepareNow() }
    private val slowNotice = Runnable { // a long text takes a while to lay out again
        val d = doc ?: return@Runnable
        docText.text = activity.getString(R.string.preparing_document_pages, d.name)
        previewBox.visibility = View.GONE
    }

    init {
        view.addView(text(activity.getString(R.string.print), 17f, bold = true).apply { setPadding(0, dp(20), 0, dp(6)) })
        docText = text(activity.getString(R.string.print_intro), 15f)
        view.addView(docText)
        chooseButton = Button(activity).apply { text = activity.getString(R.string.choose_file); setOnClickListener { choose() } }
        view.addView(chooseButton, LinearLayout.LayoutParams(-2, -2))

        // ---- settings of the document's format, remembered per format
        formatTitle = text("", 15f, bold = true).apply { setPadding(0, dp(10), 0, dp(2)) }
        view.addView(formatTitle)
        pagesEdit = EditText(activity).apply {
            hint = activity.getString(R.string.all_pages_hint)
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
        pagesRow = option(activity.getString(R.string.pages), pagesEdit)
        view.addView(pagesRow)

        pdfScale = spinner(activity.resources.getStringArray(R.array.pdf_scale_labels).toList(), "pdf.scale", 0)
        pdfOrientation = spinner(activity.resources.getStringArray(R.array.orientation_labels).toList(), "pdf.orientation", 0)
        pdfBold = spinner(activity.resources.getStringArray(R.array.bold_level_labels).toList(), "pdf.bold", 0)
        pdfBox = box(option(activity.getString(R.string.scale), pdfScale),
            option(activity.getString(R.string.orientation), pdfOrientation),
            option(activity.getString(R.string.bold_text), pdfBold))

        photoSize = spinner(activity.resources.getStringArray(R.array.photo_size_labels).toList(), "photo.size", 0)
        photoOrientation = spinner(activity.resources.getStringArray(R.array.orientation_labels).toList(), "photo.orientation", 0)
        photoMargin = spinner(PHOTO_MARGINS_MM.map { marginLabel(it) }, "photo.margin", 0)
        photoBox = box(option(activity.getString(R.string.size), photoSize),
            option(activity.getString(R.string.orientation), photoOrientation),
            option(activity.getString(R.string.margins), photoMargin))

        textFont = spinner(activity.resources.getStringArray(R.array.font_labels).toList(), "text.font", 0)
        textSize = spinner(TEXT_SIZES.map { activity.getString(R.string.points, it.toInt()) }, "text.size", TEXT_SIZES.indexOf(10f))
        textMargin = spinner(TEXT_MARGINS_MM.map { activity.getString(R.string.margin_mm, it) }, "text.margin", TEXT_MARGINS_MM.indexOf(15))
        textHeader = checkBox(activity.getString(R.string.file_header), "text.header", true)
        textBox = box(option(activity.getString(R.string.font), textFont),
            option(activity.getString(R.string.text_size), textSize),
            option(activity.getString(R.string.margins), textMargin),
            textHeader)

        view.addView(pdfBox)
        view.addView(photoBox)
        view.addView(textBox)
        reverse = CheckBox(activity).apply {
            text = activity.getString(R.string.last_page_first)
            setOnCheckedChangeListener { _, _ -> if (!quiet) prepare() }
        }
        view.addView(reverse)

        preview = ImageView(activity).apply {
            adjustViewBounds = true
            scaleType = ImageView.ScaleType.FIT_START
            maxHeight = dp(320)
            setBackgroundColor(Color.rgb(0x9e, 0x9e, 0x9e)) // a thin frame round the white sheet
            setPadding(dp(1), dp(1), dp(1), dp(1))
            contentDescription = activity.getString(R.string.preview_first_page) + ". " +
                activity.getString(R.string.tap_preview_larger)
            isClickable = true
            isFocusable = true
            foreground = TypedValue().let { // the ripple of a tap
                activity.theme.resolveAttribute(android.R.attr.selectableItemBackground, it, true)
                activity.getDrawable(it.resourceId)
            }
            setOnClickListener { openViewer() }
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
        view.addView(text(activity.getString(R.string.printer_settings), 15f, bold = true).apply { setPadding(0, dp(10), 0, dp(2)) })
        paper = spinner(Paper.entries.map { it.label }, "paper", 0)
        quality = spinner(listOf("600 dpi", "1200 × 600 dpi"), "quality", 0, preview = false)
        halftone = spinner(activity.resources.getStringArray(R.array.halftone_labels).toList(), "halftone", 0, preview = false)
        scanText = spinner(activity.resources.getStringArray(R.array.scan_text_labels).toList(), "scanText", 0)
        media = spinner(activity.resources.getStringArray(R.array.media_type_labels).toList(), "media", 0, preview = false)
        view.addView(option(activity.getString(R.string.paper_size), paper))
        view.addView(option(activity.getString(R.string.quality), quality))
        view.addView(option(activity.getString(R.string.halftone), halftone))
        view.addView(option(activity.getString(R.string.scanned_text), scanText))
        view.addView(option(activity.getString(R.string.paper_type), media))

        copiesText = text(copies.toString(), 17f).apply { gravity = Gravity.CENTER; minWidth = dp(40) }
        val copiesBox = LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            addView(Button(activity).apply { text = "−"; setOnClickListener { setCopies(copies - 1) } })
            addView(copiesText)
            addView(Button(activity).apply { text = "+"; setOnClickListener { setCopies(copies + 1) } })
        }
        view.addView(option(activity.getString(R.string.copies), copiesBox))
        tonerSave = checkBox(activity.getString(R.string.toner_save), "tonerSave", false, preview = false)
        view.addView(tonerSave)

        val buttons = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL }
        printButton = Button(activity).apply { text = activity.getString(R.string.print); setOnClickListener { start(test = false) } }
        testButton = Button(activity).apply { text = activity.getString(R.string.print_test_page); setOnClickListener { start(test = true) } }
        cancelButton = Button(activity).apply { text = activity.getString(R.string.cancel); setOnClickListener { cancel() } }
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
        cancelButton.text = activity.getString(if (level == 0) R.string.cancel else R.string.stop_now)
        cancelButton.isEnabled = level < 2
        chooseButton.isEnabled = !printing
        for (v in listOf(paper, quality, halftone, scanText, media, tonerSave, pagesEdit, pdfScale, pdfOrientation, pdfBold,
            photoSize, photoOrientation, photoMargin, textFont, textSize, textMargin, textHeader, reverse))
            v.isEnabled = !printing
        val net = o?.net
        if (printing && net != null) {
            progressText.text = when {
                level == 2 -> activity.getString(R.string.stopping)
                level == 1 -> activity.getString(R.string.cancelling)
                o!!.page < 0 -> activity.getString(R.string.starting)
                net.phase == NetPrint.Phase.RENDER && o.page > 0 ->
                    activity.getString(R.string.preparing_page, o.page, o.pages)
                net.phase == NetPrint.Phase.RENDER -> activity.getString(R.string.preparing_copies)
                net.phase == NetPrint.Phase.SEND ->
                    activity.getString(R.string.sending_to_server, net.sent / 1024, net.size / 1024)
                else -> net.remote.ifEmpty { activity.getString(R.string.on_print_server) }
            }
            main.postDelayed(ticker, 500)
        } else if (printing) {
            val kb = (Session.printer?.progress()?.get(0) ?: 0L) / 1024
            progressText.text = when {
                level == 2 -> activity.getString(R.string.stopping_sent, kb)
                level == 1 -> activity.getString(R.string.cancelling_after_page, kb)
                o!!.page < 0 -> activity.getString(R.string.starting)
                o.page > 0 -> activity.getString(R.string.preparing_sending_page, o.page, o.pages, kb)
                else -> activity.getString(R.string.finishing_sent, kb)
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
        val title = intent.getStringExtra(Intent.EXTRA_SUBJECT)?.takeIf { it.isNotBlank() } ?: activity.getString(R.string.shared_text)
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
        dropDoc()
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
            docText.text = activity.getString(R.string.no_file_picker)
        }
    }

    private fun open(load: () -> Document) {
        closePasswordDialog() // a newer document replaces one waiting for its password
        docText.text = activity.getString(R.string.opening)
        dropDoc()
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
                    docText.text = activity.getString(R.string.cannot_open_document, it.message ?: it)
                }
                render()
            }
        }
    }

    /** The document goes: its work (a bold copy being made) stops, unless a running print reads it. */
    private fun dropDoc() {
        closeViewer()
        preview.setImageDrawable(null)
        val d = doc ?: return
        doc = null
        if (d.dir != Session.activeDocDir) d.close()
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
        docText.text = activity.getString(R.string.preparing_document_pages, d.name)
        prepare()
    }

    /**
     * Asks for the password of [locked] (load [gen]) until it opens or the
     * user gives up. The password is only kept in memory, with the document.
     */
    private fun askPassword(locked: Documents.Locked, gen: Int) {
        docText.text = activity.getString(R.string.password_protected_name, locked.name)
        val field = EditText(activity).apply {
            hint = activity.getString(R.string.password)
            isSingleLine = true // first: it would replace the password masking set by inputType
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            imeOptions = EditorInfo.IME_ACTION_DONE
        }
        val show = CheckBox(activity).apply {
            text = activity.getString(R.string.show_password)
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
            .setTitle(R.string.password_needed)
            .setMessage(activity.getString(R.string.password_dialog_message, locked.name))
            .setView(box)
            .setPositiveButton(R.string.open, null) // set below: a wrong password keeps the dialog open
            .setNegativeButton(R.string.cancel, null)
            .create()
        passwordDialog = dialog
        var checking = false
        fun giveUp() {
            if (passwordDialog !== dialog) return
            passwordDialog = null
            dialog.dismiss()
            loading = false
            if (locked.dir != Session.activeDocDir) locked.dir.deleteRecursively()
            docText.text = activity.getString(R.string.not_opened_password, locked.name)
            render()
        }
        fun submit() {
            if (checking) return
            checking = true
            val password = field.text.toString()
            field.error = null
            status.text = activity.getString(R.string.checking)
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
                            password.isEmpty() -> activity.getString(R.string.enter_password)
                            e.detail != null -> e.detail
                            else -> activity.getString(R.string.wrong_password_retry)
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
                        docText.text = activity.getString(R.string.cannot_open_document, it.message ?: it)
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
            is Document.Pdf -> activity.getString(R.string.pdf_settings)
            is Document.Photos -> activity.getString(R.string.photo_settings)
            is Document.Text -> activity.getString(R.string.text_settings)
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
        closeViewer()
        preview.isEnabled = false // wait for the settings shown to match the page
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
        val scan = scanText.selectedItemPosition // Scanned text level, 0 = off
        main.postDelayed(slowNotice, 400)
        io.execute {
            if (gen != prepareGen || destroyed) return@execute
            val p = try {
                val count = d.pageCount(sheet, styles)
                if (count == 0) throw java.io.IOException(activity.getString(R.string.document_has_no_pages))
                try {
                    val chosen = PageRanges.parse(range, count, activity)
                    val order = if (reversed) chosen.reversedArray() else chosen
                    val drawn = drawPreview(d, sheet, styles, scan, order[0], PREVIEW_PX) {
                        destroyed || gen != prepareGen
                    }
                    var remarks = d.remarks(sheet, styles)
                    // no text to make bold: a scanned PDF, so point to Scanned text unless it is on
                    if (scan == 0 && d is Document.Pdf && d.noTextToBold(styles))
                        remarks += " " + activity.getString(R.string.try_scanned_text)
                    Prepared(gen, count, order, reversed, null, remarks, drawn.bitmap, drawn.note, null)
                } catch (e: PageRanges.Error) {
                    Prepared(gen, count, null, reversed, e.message, "", null, "", null)
                }
            } catch (_: CancellationException) {
                return@execute // changed again while the preview was made
            } catch (e: Exception) {
                Prepared(gen, 0, null, reversed, null, "", null, "", e.message ?: e.toString())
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
        lines += if (p.error != null) activity.getString(R.string.cannot_prepare_pages, d.name, p.error)
        else activity.getString(R.string.ready_document, d.name,
            activity.resources.getQuantityString(R.plurals.page_count, p.count, p.count))
        val order = p.order
        if (order != null && (order.size != p.count || p.reversed)) {
            val chosen = if (p.reversed) order.reversedArray() else order
            val all = order.size == p.count
            lines += activity.getString(when {
                all && p.reversed -> R.string.printing_all_pages_reversed
                all -> R.string.printing_all_pages
                p.reversed -> R.string.printing_selected_pages_reversed
                else -> R.string.printing_selected_pages
            }, *if (all) emptyArray() else arrayOf(PageRanges.describe(chosen)))
        }
        if (d.note.isNotEmpty()) lines += d.note
        if (p.remarks.isNotEmpty()) lines += p.remarks
        docText.text = lines.joinToString("\n")
        if (p.preview != null && order != null) {
            preview.setImageBitmap(p.preview) // the old one is left to the GC
            preview.isEnabled = true
            val label = if (p.count == 1) activity.getString(R.string.preview)
            else activity.getString(R.string.preview_page, order[0] + 1)
            previewText.text = listOf(label, p.previewNote, activity.getString(R.string.tap_preview_larger))
                .filter { it.isNotEmpty() }.joinToString("\n")
            previewBox.visibility = View.VISIBLE
        } else {
            previewBox.visibility = View.GONE
        }
    }

    /**
     * Shows the preview larger ([PreviewViewer]): the pages to print, drawn
     * again at [largeSize] with the settings of the preview. Only for the
     * preview of the current settings; also while a job prints.
     */
    private fun openViewer() {
        val d = doc ?: return
        val p = prepared ?: return
        val order = p.order ?: return
        val small = p.preview ?: return
        if (destroyed || loading || p.gen != prepareGen || viewer != null) return
        // as prepared: any change since would have bumped prepareGen
        val sheet = Paper.entries[paper.selectedItemPosition]
        val styles = styles()
        val scan = scanText.selectedItemPosition
        val (width, height) = largeSize(sheet)
        val inOrder = order.size == p.count && !p.reversed
        val label = { i: Int ->
            when {
                p.count == 1 -> activity.getString(R.string.preview)
                d is Document.Photos -> activity.getString(R.string.preview_photo_of, order[i] + 1, p.count)
                inOrder -> activity.getString(R.string.preview_page_of, order[i] + 1, p.count)
                else -> activity.getString(R.string.preview_page_to_print, order[i] + 1, i + 1, order.size)
            }
        }
        val v = PreviewViewer(activity, width, height, order.size, label, small) { i, stop, done ->
            if (!destroyed) io.execute { // after prepare's work: one thread reads the document
                if (stop()) return@execute
                val drawn = try {
                    drawPreview(d, sheet, styles, scan, order[i], width, stop)
                } catch (_: CancellationException) {
                    return@execute // another page, or closed
                } catch (_: OutOfMemoryError) {
                    PreviewViewer.Drawn(null, activity.getString(R.string.preview_no_memory))
                } catch (e: Exception) {
                    PreviewViewer.Drawn(null, activity.getString(R.string.preview_cannot_draw, e.message ?: e.toString()))
                }
                if (stop()) drawn.bitmap?.recycle() // never handed to a view
                else main.post { if (!destroyed) done(drawn) }
            }
        }
        v.onClosed = { if (viewer === v) viewer = null }
        viewer = v
        v.show()
    }

    /** Closes the larger preview, if it shows; its draw stops. */
    private fun closeViewer() {
        val v = viewer ?: return
        viewer = null
        v.close()
    }

    /**
     * The thumbnail and the enlarged sheet use the same print settings.
     * Scanned text always processes a full 600-dpi page. For the plain
     * thumbnail alone we can decode photos at a lower resolution.
     */
    private fun drawPreview(d: Document, sheet: Paper, styles: Styles, scan: Int, index: Int, width: Int,
                            stop: () -> Boolean): PreviewViewer.Drawn {
        val large = width > PREVIEW_PX
        val scanned = if (scan == 0) null else d.open(sheet, styles).use {
            it.scanPreview(index, sheet, width, scan, stop)
        }
        val bmp = scanned ?: run {
            if (stop()) throw CancellationException()
            val ss = if (d is Document.Pdf && styles.pdfBold > 0) boldSupersample(sheet, width) else 1
            // Larger bands (about 8 MiB) reduce passes over the PDF in the viewer.
            val rows = if (large) max(32, (8 shl 20) / (4 * width * ss * ss)) else 32
            val source = if (large) d.open(sheet, styles) else d.open(sheet, styles, PREVIEW_IMAGE_SIDE)
            source.use { it.preview(index, sheet, width, ss, rows, stop) }
        }
        if (large) bmp.setHasMipMap(true) // smooth small text when zoomed out
        val note = if (scan > 0 && scanned == null) activity.getString(R.string.preview_without_scanned_text) else ""
        return PreviewViewer.Drawn(bmp, note)
    }

    private fun styles() = Styles(
        pdfScale = PDF_SCALES[pdfScale.selectedItemPosition],
        pdfOrientation = Orientation.entries[pdfOrientation.selectedItemPosition],
        pdfBold = pdfBold.selectedItemPosition,
        photo = PhotoStyle(
            size = PHOTO_SIZES[photoSize.selectedItemPosition],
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
        halftone = PrintOptions.HALFTONES[halftone.selectedItemPosition],
        tonerSave = tonerSave.isChecked,
        scanText = PrintOptions.SCAN_TEXT[scanText.selectedItemPosition],
        mediaType = PrintOptions.MEDIA_TYPES[media.selectedItemPosition],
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
            Session.print(activity.getString(R.string.android_test_page), { TestPage(Strip.deviceName) }, opts, null)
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

    private fun marginLabel(mm: Int) = if (mm == 0) activity.getString(R.string.minimum_margin)
        else activity.getString(R.string.margin_mm, mm)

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

        val PDF_SCALES = listOf(Scale.AUTO, Scale.FIT, Scale.ACTUAL)
        val PHOTO_SIZES = listOf(Scale.FIT, Scale.FILL, Scale.ACTUAL)
        val PHOTO_MARGINS_MM = listOf(0, 10, 15, 20) // 0: the printer's minimum
        val TEXT_SIZES = listOf(8f, 9f, 10f, 11f, 12f, 14f, 16f)
        val TEXT_MARGINS_MM = listOf(10, 15, 20, 25)

        fun marginPt(mm: Int) = if (mm == 0) HARDWARE_MARGIN_PT.toFloat() else mm * 72f / 25.4f
    }
}
