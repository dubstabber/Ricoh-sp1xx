package sp1xx.app

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.graphics.Bitmap
import android.os.Handler
import android.os.Looper
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.Spinner
import android.widget.TextView

/** The "Scan" part of the main screen; the scan itself runs in [Session]. */
class ScanPanel(private val activity: Activity) {
    private val main = Handler(Looper.getMainLooper())
    private val prefs = activity.getSharedPreferences("scan", Context.MODE_PRIVATE)

    private val mode: Spinner
    private val resolution: Spinner
    private val format: Spinner
    private val scanButton: Button
    private val cancelButton: Button
    private val shareButton: Button
    private val progressText: TextView
    private val preview: ImageView
    private var shown: Bitmap? = null
    private var destroyed = false

    val view: LinearLayout = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }

    private val ticker = object : Runnable {
        override fun run() {
            render()
        }
    }

    init {
        view.addView(text(activity.getString(R.string.scan), 17f, bold = true).apply { setPadding(0, dp(20), 0, dp(6)) })
        view.addView(text(activity.getString(R.string.scan_instructions), 15f))
        mode = spinner(listOf(activity.getString(R.string.grey), activity.getString(R.string.colour)), prefs.getInt("mode", 0)) {
            prefs.edit().putInt("mode", it).apply()
        }
        resolution = spinner(listOf("300 dpi", "600 dpi"), prefs.getInt("dpi", 0)) {
            prefs.edit().putInt("dpi", it).apply()
        }
        format = spinner(activity.resources.getStringArray(R.array.scan_format_labels).toList(), prefs.getInt("format", 0)) {
            prefs.edit().putInt("format", it).apply()
        }
        view.addView(option(activity.getString(R.string.mode), mode))
        view.addView(option(activity.getString(R.string.resolution), resolution))
        view.addView(option(activity.getString(R.string.save_as), format))
        val buttons = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL }
        scanButton = Button(activity).apply { text = activity.getString(R.string.scan); setOnClickListener { start() } }
        cancelButton = Button(activity).apply { text = activity.getString(R.string.cancel); setOnClickListener { Session.cancel(false) } }
        shareButton = Button(activity).apply { text = activity.getString(R.string.share); setOnClickListener { share() } }
        buttons.addView(scanButton)
        buttons.addView(cancelButton)
        buttons.addView(shareButton)
        view.addView(buttons)
        progressText = text("", 14f)
        view.addView(progressText)
        preview = ImageView(activity).apply {
            adjustViewBounds = true
            scaleType = ImageView.ScaleType.FIT_START
            visibility = View.GONE
        }
        view.addView(preview, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(8) })
        render()
    }

    /** Shows the session's state: the running scan or the last result. */
    fun render() {
        main.removeCallbacks(ticker)
        if (destroyed) return
        val o = Session.op
        val scanning = o?.kind == Session.Kind.SCAN
        scanButton.isEnabled = Session.canScan()
        cancelButton.visibility = if (scanning && !o!!.saving) View.VISIBLE else View.GONE
        cancelButton.isEnabled = o?.cancel?.level == 0
        for (v in listOf(mode, resolution, format)) v.isEnabled = !scanning
        val result = Session.scanResult
        shareButton.visibility = if (result != null && !scanning) View.VISIBLE else View.GONE
        progressText.text = when {
            scanning && o!!.saving -> activity.getString(R.string.saving)
            scanning && o!!.cancel.level > 0 -> activity.getString(R.string.cancelling)
            scanning && o!!.percent == 0 -> activity.getString(R.string.starting_scanner)
            scanning -> activity.getString(R.string.scanning_percent, o!!.percent)
            else -> Session.scanMessage
        }
        if (result?.preview != shown) {
            shown = result?.preview
            preview.setImageBitmap(shown)
            preview.visibility = if (shown != null) View.VISIBLE else View.GONE
        }
        if (scanning) main.postDelayed(ticker, 500)
    }

    fun destroy() {
        destroyed = true
        main.removeCallbacks(ticker)
    }

    private fun start() {
        BusyService.askToNotify(activity)
        val color = mode.selectedItemPosition == 1
        val dpi = if (resolution.selectedItemPosition == 1) 600 else 300
        Session.scan(color, dpi, ScanSaver.Format.entries[format.selectedItemPosition])
    }

    private fun share() {
        val r = Session.scanResult ?: return
        val send = Intent(Intent.ACTION_SEND).setType(r.mime).putExtra(Intent.EXTRA_STREAM, r.uri)
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or
                Intent.FLAG_ACTIVITY_NEW_DOCUMENT or Intent.FLAG_ACTIVITY_MULTIPLE_TASK)
        activity.startActivity(Intent.createChooser(send, activity.getString(R.string.share_scan)))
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
}
