package sp1xx.app

import android.app.Activity
import android.app.AlertDialog
import android.content.Context
import android.graphics.Typeface
import android.os.Handler
import android.os.Looper
import android.text.InputFilter
import android.text.InputType
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.WindowManager
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Spinner
import android.widget.TextView
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException

/**
 * "Printer settings…": the printer's settings as the ricoh-sp1xx tool knows
 * them (its schema and values), over USB or through the print server's
 * status service, where changes need the server's PIN; and the printer's
 * own test and configuration pages. A change sends the changed values
 * once (a setting write is never repeated).
 */
class SettingsDialog(private val activity: Activity) {
    private val main = Handler(Looper.getMainLooper())
    private val pins = activity.getSharedPreferences("pins", Context.MODE_PRIVATE)
    private val route = Session.route()
    private val server = Session.server
    private lateinit var dialog: AlertDialog
    private val form = LinearLayout(activity).apply { orientation = LinearLayout.VERTICAL }
    private val message = text(activity.getString(R.string.reading_printer_settings), 14f)
    private val controls = ArrayList<Control>()
    private var writes = false
    private var working = false
    private var reportButtons: List<Button> = emptyList()

    /** One setting's control: [read] gives its current value, or null if it is not valid. */
    private class Control(val name: String, val label: String, val baseline: Any, val read: () -> Any?)

    fun show() {
        if (route == null) return
        val pad = dp(20)
        val box = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, dp(8), pad, dp(8))
            addView(message)
            addView(form)
        }
        dialog = AlertDialog.Builder(activity)
            .setTitle(if (route == Session.Route.NETWORK) R.string.printer_settings_server else R.string.printer_settings)
            .setView(ScrollView(activity).apply { addView(box) })
            .setPositiveButton(R.string.save, null)
            .setNegativeButton(R.string.close, null)
            .create()
        dialog.setOnShowListener {
            dialog.getButton(AlertDialog.BUTTON_POSITIVE).apply {
                isEnabled = false
                setOnClickListener { save() }
            }
        }
        dialog.show()
        // AlertDialog keeps the keyboard away from a dialog whose view held no text
        // field when it was shown, and the fields come only once the settings are
        // read: allow it, and shrink the dialog above it so Save stays in reach.
        dialog.window?.apply {
            clearFlags(WindowManager.LayoutParams.FLAG_ALT_FOCUSABLE_IM)
            // deprecated for activities drawing edge to edge; a dialog window still
            // follows it (checked on Android 16), and AlertDialog has no inset hook
            @Suppress("DEPRECATION")
            setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE)
        }
        load()
    }

    // ------------------------------------------------------------ reading

    /** Reads the schema and values; [result] (of a change) stays shown above them. */
    private fun load(result: String = "") {
        working = true
        update()
        work({
            when (route) {
                Session.Route.USB -> {
                    val p = Session.printer ?: throw IOException(activity.getString(R.string.printer_not_connected))
                    Triple(p.command("schema"), p.command("get"), "")
                }
                else -> {
                    val svc = service()
                    val note = runCatching { svc.hello() }.getOrNull()?.optString("writes_note").orEmpty()
                    Triple(svc.read("schema", fresh = true), svc.read("settings", fresh = true), note)
                }
            }
        }) {
            working = false
            it.onSuccess { (schema, values, note) -> build(schema, values, note, result) }
                .onFailure { e -> say(listOf(result, e.message ?: e.toString()).filter { s -> s.isNotEmpty() }
                    .joinToString("\n")) }
            update()
        }
    }

    private fun build(schema: JSONObject, got: JSONObject, note: String, result: String) {
        val error = schema.optString("error").ifEmpty { got.optString("error") }
        if (error.isNotEmpty()) {
            say(listOf(result, activity.getString(R.string.cannot_read_settings, error)).filter { it.isNotEmpty() }.joinToString("\n"))
            return
        }
        writes = schema.optBoolean("writes_enabled", false)
        val values = got.optJSONObject("values") ?: JSONObject()
        form.removeAllViews()
        controls.clear()
        val list = schema.optJSONArray("settings") ?: JSONArray()
        var group = ""
        for (i in 0 until list.length()) {
            val s = list.optJSONObject(i) ?: continue
            val g = s.optString("group")
            if (g != group) {
                group = g
                form.addView(text(PrinterText.of(activity, g), 16f, bold = true).apply { setPadding(0, dp(14), 0, dp(4)) })
            }
            addSetting(s, values)
        }
        form.addView(text(activity.getString(R.string.printer_pages), 16f, bold = true).apply { setPadding(0, dp(14), 0, dp(4)) })
        val row = LinearLayout(activity).apply { orientation = LinearLayout.HORIZONTAL }
        reportButtons = listOf("test" to activity.getString(R.string.print_test_page),
            "config" to activity.getString(R.string.print_configuration_page)).map { (kind, label) ->
            Button(activity).apply {
                text = label
                isAllCaps = false
                setOnClickListener { report(kind, label) }
            }.also { row.addView(it) }
        }
        form.addView(row)
        say(result.ifEmpty {
            when {
                !writes && route == Session.Route.NETWORK ->
                    note.ifEmpty { activity.getString(R.string.changes_need_pin) }
                !writes -> activity.getString(R.string.settings_read_only)
                route == Session.Route.NETWORK -> activity.getString(R.string.server_changes_need_pin)
                else -> ""
            }
        })
    }

    private fun addSetting(s: JSONObject, values: JSONObject) {
        val name = s.optString("name")
        val label = PrinterText.of(activity, s.optString("label", name))
        val type = s.optString("type")
        val unit = PrinterText.of(activity, s.optString("unit"))
        val value: Any? = if (values.isNull(name)) null else values.opt(name)
        val enabled = writes && value != null && !s.optBoolean("readonly", false)
        val control: View
        val read: () -> Any?
        val baseline: Any
        when (type) {
            "bool" -> {
                val on = (value as? Number)?.toInt() == 1 || value == true
                val box = CheckBox(activity).apply { text = label; isChecked = on }
                control = box
                baseline = if (on) 1 else 0
                read = { if (box.isChecked) 1 else 0 }
            }
            "enum" -> {
                val choices = s.optJSONArray("choices") ?: JSONArray()
                val codes = ArrayList<Int>()
                val labels = ArrayList<String>()
                for (k in 0 until choices.length()) {
                    val c = choices.optJSONArray(k) ?: continue
                    codes += c.optInt(0)
                    labels += PrinterText.of(activity, c.optString(1))
                }
                val code = (value as? Number)?.toInt()
                if (code != null && code !in codes) { // a value the printer has that the list lacks
                    codes += code
                    labels += activity.getString(R.string.unknown_value, code)
                }
                val spinner = Spinner(activity).apply {
                    adapter = ArrayAdapter(activity, android.R.layout.simple_spinner_item, labels).also {
                        it.setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item)
                    }
                    if (code != null) setSelection(codes.indexOf(code))
                }
                control = spinner
                baseline = code ?: -1
                read = { codes.getOrNull(spinner.selectedItemPosition) }
            }
            "int" -> {
                val min = s.optInt("min", Int.MIN_VALUE)
                val max = s.optInt("max", Int.MAX_VALUE)
                val edit = EditText(activity).apply {
                    inputType = InputType.TYPE_CLASS_NUMBER or
                        if (min < 0) InputType.TYPE_NUMBER_FLAG_SIGNED else 0
                    isSingleLine = true
                    setText(value?.toString().orEmpty())
                    hint = if (s.has("min")) "$min–$max" + if (unit.isNotEmpty()) " $unit" else "" else unit
                }
                control = edit
                baseline = (value as? Number)?.toLong() ?: Long.MIN_VALUE
                read = { edit.text.toString().trim().toLongOrNull()?.takeIf { it in min..max } }
            }
            else -> { // "string"
                val edit = EditText(activity).apply {
                    isSingleLine = true
                    filters = arrayOf(InputFilter.LengthFilter(s.optInt("max", 20).coerceAtLeast(1)))
                    setText(value?.toString().orEmpty())
                }
                control = edit
                baseline = value?.toString().orEmpty()
                read = { edit.text.toString().takeIf { t -> t.all { it in ' '..'~' } } }
            }
        }
        control.isEnabled = enabled
        if (type == "bool") form.addView(control)
        else form.addView(LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            addView(text(label, 15f), LinearLayout.LayoutParams(dp(150), -2))
            addView(control, LinearLayout.LayoutParams(0, -2, 1f))
        })
        val help = listOf(PrinterText.of(activity, s.optString("help")), if (value == null) activity.getString(R.string.setting_not_reported) else "")
            .filter { it.isNotEmpty() }.joinToString(" ")
        if (help.isNotEmpty()) form.addView(text(help, 13f).apply { alpha = 0.7f })
        if (enabled) controls += Control(name, label, baseline, read)
    }

    // ------------------------------------------------------------ writing

    private fun save() {
        if (busyNow()) return
        val changes = LinkedHashMap<String, Any>()
        for (c in controls) {
            val v = c.read() ?: run {
                say(activity.getString(R.string.invalid_setting_value, c.label))
                return
            }
            if (v != c.baseline) changes[c.name] = v
        }
        if (changes.isEmpty()) {
            say(activity.getString(R.string.nothing_changed))
            return
        }
        write(activity.getString(R.string.saving), { pin ->
            when (route) {
                Session.Route.USB -> printer().command("set", *changes.map { (k, v) -> "$k=$v" }.toTypedArray())
                else -> service().set(JSONObject(changes as Map<*, *>), pin!!)
            }
        }) { ok ->
            if (ok) {
                // the old values are out of date: even if the reload fails, Save must not
                // send this change again
                controls.clear()
                form.removeAllViews()
                load(activity.resources.getQuantityString(R.plurals.saved_settings,
                    changes.size, changes.size))
            }
        }
    }

    private fun report(kind: String, label: String) {
        if (busyNow()) return
        write(activity.getString(R.string.sending), { pin ->
            when (route) {
                Session.Route.USB -> printer().command("report", kind)
                else -> service().report(kind, pin!!)
            }
        }) { ok -> if (ok) say(activity.getString(R.string.report_sent, label)) }
    }

    /** Runs a write (with the server's PIN on the network) once; [done] gets success. */
    private fun write(status: String, call: (String?) -> JSONObject, done: (Boolean) -> Unit) {
        if (route != Session.Route.NETWORK) {
            run(status, null, call, done)
            return
        }
        val stored = pins.getString(pinKey(), null)
        if (stored != null) run(status, stored, call, done) else askPin(null) { pin -> run(status, pin, call, done) }
    }

    private fun run(status: String, pin: String?, call: (String?) -> JSONObject, done: (Boolean) -> Unit) {
        working = true
        say(status)
        update()
        work({ call(pin) }) { result ->
            working = false
            update()
            val r = result.getOrNull()
            val e = result.exceptionOrNull()
            when {
                r != null && r.optBoolean("ok") -> done(true)
                r != null -> say(r.optString("error").ifEmpty { activity.getString(R.string.change_not_confirmed) })
                e is StatusService.Refused && (e.code == "pin_wrong" || e.code == "pin_required") -> {
                    pins.edit().remove(pinKey()).apply()
                    askPin(if (e.code == "pin_wrong") activity.getString(R.string.wrong_pin) else null) { p -> run(status, p, call, done) }
                    say("")
                }
                e != null -> say(e.message ?: e.toString())
            }
        }
    }

    private fun askPin(problem: String?, then: (String) -> Unit) {
        val pad = dp(20)
        val edit = EditText(activity).apply {
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            isSingleLine = true
            hint = "PIN"
        }
        val remember = CheckBox(activity).apply { text = activity.getString(R.string.remember_device); isChecked = true }
        val box = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, dp(8), pad, 0)
            addView(text(listOfNotNull(problem, activity.getString(R.string.server_pin_explanation))
                .joinToString(" "), 14f))
            addView(edit)
            addView(remember)
        }
        val d = AlertDialog.Builder(activity).setTitle("PIN").setView(box)
            .setPositiveButton(android.R.string.ok, null).setNegativeButton(R.string.cancel, null).create()
        d.setOnShowListener {
            d.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
                val pin = edit.text.toString()
                if (pin.isEmpty()) return@setOnClickListener
                if (remember.isChecked) pins.edit().putString(pinKey(), pin).apply()
                d.dismiss()
                then(pin)
            }
        }
        d.show()
    }

    // ------------------------------------------------------------ helpers

    /** Writes wait for the app's print job or scan: the printer is in use. */
    private fun busyNow(): Boolean {
        if (working) return true
        if (Session.op != null) {
            say(activity.getString(R.string.wait_for_job_or_scan))
            return true
        }
        if (Session.route() != route) {
            say(activity.getString(R.string.printer_route_changed))
            return true
        }
        return false
    }

    private fun printer() = Session.printer ?: throw IOException(activity.getString(R.string.printer_not_connected))

    private fun service() = server?.let { StatusService(it.host) }
        ?: throw IOException(activity.getString(R.string.no_print_server_setup))

    private fun pinKey() = "pin:" + (server?.host ?: "")

    /** Runs [task] off the main thread (USB calls on Session.usb, network on their own thread). */
    private fun <T> work(task: () -> T, done: (Result<T>) -> Unit) {
        val body = Runnable {
            val r = runCatching(task)
            main.post { if (dialog.isShowing && !activity.isDestroyed) done(r) }
        }
        if (route == Session.Route.USB) Session.usb.execute(body) else Thread(body).start()
    }

    private fun update() {
        val save = dialog.getButton(AlertDialog.BUTTON_POSITIVE) ?: return
        save.isEnabled = !working && writes && controls.isNotEmpty()
        for (b in reportButtons) b.isEnabled = !working && writes
    }

    private fun say(s: String) {
        message.text = s
        message.visibility = if (s.isEmpty()) View.GONE else View.VISIBLE
    }

    private fun text(s: String, sp: Float, bold: Boolean = false) = TextView(activity).apply {
        text = s
        setTextSize(TypedValue.COMPLEX_UNIT_SP, sp)
        if (bold) setTypeface(typeface, Typeface.BOLD)
    }

    private fun dp(v: Int) = (v * activity.resources.displayMetrics.density + 0.5f).toInt()
}
