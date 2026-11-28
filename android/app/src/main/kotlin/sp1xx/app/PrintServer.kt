package sp1xx.app

import android.content.SharedPreferences
import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URI

/**
 * A CUPS print server that shares the printer (server-setup.sh in the
 * desktop driver) and the queue the app prints to. The app renders jobs
 * itself, exactly as for USB, and sends the finished printer stream as a
 * raw job: the server's backend passes it on and follows it.
 */
data class PrintServer(val host: String, val port: Int, val queue: String, val model: String) {
    private val uriHost get() = if (':' in host) "[$host]" else host
    val printerUri get() = "ipp://$uriHost:$port/printers/$queue"
    private val path get() = "printers/$queue"

    /** "192.168.88.7" or "192.168.88.7:8631". */
    val address get() = if (port == DEFAULT_PORT) host else "$uriHost:$port"

    /** "Ricoh SP 112SU" from "Ricoh SP 112SU DDST, ricoh-sp1xx 1.0.0". */
    val modelName get() = model.substringBefore(',').removeSuffix(" DDST").trim().ifEmpty { "Ricoh SP 1xx" }

    fun save(prefs: SharedPreferences) = prefs.edit()
        .putString("host", host).putInt("port", port).putString("queue", queue).putString("model", model)
        .apply()

    /** What the printer's queue on the server reports. */
    fun status(): Status {
        val r = Ipp.send(host, port, path, Ipp.Request(Ipp.GET_PRINTER_ATTRIBUTES)
            .uri("printer-uri", printerUri)
            .keywords("requested-attributes", "printer-state", "printer-state-reasons",
                "printer-state-message", "printer-is-accepting-jobs", "marker-levels", "marker-message",
                "printer-make-and-model", "queued-job-count"))
        val g = r.printers.firstOrNull() ?: throw IOException("The print server sent no printer status.")
        return Status(
            state = g.int("printer-state") ?: 0,
            reasons = g.strings("printer-state-reasons").filter { it != "none" },
            message = g.string("printer-state-message").orEmpty(),
            accepting = g.bool("printer-is-accepting-jobs") ?: true,
            toner = g.ints("marker-levels").firstOrNull() ?: -1,
            tonerText = g.strings("marker-message").firstOrNull().orEmpty(),
            model = g.string("printer-make-and-model").orEmpty(),
            queued = g.int("queued-job-count") ?: 0,
        )
    }

    /** Sends a finished printer stream as a raw job; returns the job id. */
    fun submit(file: File, title: String, sent: (Long) -> Unit, connection: (HttpURLConnection) -> Unit): Int {
        val r = Ipp.send(host, port, path, Ipp.Request(Ipp.PRINT_JOB)
            .uri("printer-uri", printerUri)
            .name("requesting-user-name", USER)
            .name("job-name", title.ifEmpty { "Android" })
            .mime("document-format", "application/vnd.cups-raw"),
            document = file, timeoutMs = 120_000, sent = sent, connection = connection)
        return r.job?.int("job-id") ?: throw IOException("The print server did not return a job number.")
    }

    class Job(val state: Int, val message: String, val reasons: List<String>)

    fun job(id: Int): Job {
        val r = Ipp.send(host, port, path, Ipp.Request(Ipp.GET_JOB_ATTRIBUTES)
            .uri("printer-uri", printerUri)
            .integer("job-id", id)
            .name("requesting-user-name", USER)
            .keywords("requested-attributes", "job-state", "job-state-reasons", "job-printer-state-message"))
        val g = r.job ?: throw IOException("The print server sent no job status.")
        return Job(g.int("job-state") ?: 0, g.string("job-printer-state-message").orEmpty(),
            g.strings("job-state-reasons"))
    }

    fun cancel(id: Int) {
        Ipp.send(host, port, path, Ipp.Request(Ipp.CANCEL_JOB)
            .uri("printer-uri", printerUri)
            .integer("job-id", id)
            .name("requesting-user-name", USER))
    }

    /** The queue's state, as shown on the app's status card. */
    class Status(
        val state: Int, val reasons: List<String>, val message: String, val accepting: Boolean,
        val toner: Int, val tonerText: String, val model: String, val queued: Int,
    ) {
        /** {title, detail, severity} for the status card. */
        fun describe(server: PrintServer): Triple<String, String, String> {
            val worst = reasons.maxByOrNull { rank(it) }
            val (title, severity) = when {
                worst != null && rank(worst) >= 2 -> reasonText(worst) to severityOf(worst)
                !accepting -> "Not accepting jobs" to "warning"
                state == STOPPED -> "Paused on the print server" to "warning"
                state == PROCESSING -> "Printing" to "busy"
                worst != null -> reasonText(worst) to severityOf(worst)
                else -> "Ready" to "ok"
            }
            val lines = ArrayList<String>()
            if (message.isNotEmpty()) lines += message
            for (r in reasons) if (r != worst) reasonText(r).let { if (it !in lines) lines += it }
            if (queued > 0) lines += "$queued job${if (queued == 1) "" else "s"} on the server"
            lines += "Through the print server at ${server.address}"
            return Triple(title, lines.joinToString("\n"), severity)
        }

        private fun rank(r: String) = when {
            r.endsWith("-error") || r == "connecting-to-device" -> 3
            r.endsWith("-warning") || r == "paused" -> 2
            else -> 1
        }

        private fun severityOf(r: String) = when (rank(r)) {
            3 -> "error"
            2 -> "warning"
            else -> "info"
        }

        private fun reasonText(r: String): String {
            val key = r.removeSuffix("-error").removeSuffix("-warning").removeSuffix("-report")
            return REASONS[key] ?: key.substringAfterLast('.').replace('-', ' ')
                .replaceFirstChar { it.uppercase() }
        }
    }

    companion object {
        const val DEFAULT_PORT = 631
        const val IDLE = 3
        const val PROCESSING = 4
        const val STOPPED = 5
        private const val USER = "android" // as in the stream's PJL; owns the job on the server

        private val REASONS = mapOf(
            "media-empty" to "Out of paper",
            "media-jam" to "Paper jam",
            "media-needed" to "Load the paper the job needs",
            "cover-open" to "Cover open",
            "toner-low" to "Toner low",
            "toner-empty" to "Toner empty",
            "marker-supply-missing" to "No toner cartridge",
            "com.ricoh-flip-stack" to "Turn the printed stack over, then press Start",
            "com.ricoh-service-call" to "Service call: the printer needs repair",
            "com.ricoh-memory" to "Printer memory full",
            "com.ricoh-cooling" to "Cooling down",
            "connecting-to-device" to "The print server cannot find the printer",
            "paused" to "Paused on the print server",
            "offline" to "Printer offline",
            "other" to "Printer error",
        )

        fun load(prefs: SharedPreferences): PrintServer? {
            val host = prefs.getString("host", null) ?: return null
            val queue = prefs.getString("queue", null) ?: return null
            return PrintServer(host, prefs.getInt("port", DEFAULT_PORT), queue, prefs.getString("model", "").orEmpty())
        }

        fun clear(prefs: SharedPreferences) = prefs.edit().clear().apply()

        /**
         * The Ricoh SP 1xx queues (this driver's) that the server at
         * [address] shares. [address]: "host", "host:port", or a printer
         * URI like ipp://host:631/printers/NAME.
         */
        fun find(address: String): List<PrintServer> {
            val text = address.trim()
            if (text.isEmpty()) throw IOException("Enter the print server's address.")
            val uri = runCatching { URI(if ("://" in text) text else "ipp://$text") }.getOrNull()
            val host = uri?.host?.removePrefix("[")?.removeSuffix("]")
                ?: throw IOException("\"$text\" is not an address.")
            val port = uri.port.takeIf { it > 0 } ?: DEFAULT_PORT
            val named = uri.path.orEmpty().trim('/').removePrefix("printers/").takeIf { it.isNotEmpty() && '/' !in it }
            val found = if (named != null) {
                val s = PrintServer(host, port, named, "")
                listOf(s.copy(model = s.status().model))
            } else {
                val r = try {
                    Ipp.send(host, port, "", Ipp.Request(Ipp.CUPS_GET_PRINTERS)
                        .keywords("requested-attributes", "printer-name", "printer-make-and-model"))
                } catch (e: Ipp.StatusException) {
                    throw IOException("$text is not a CUPS print server (${e.message})")
                }
                r.printers.mapNotNull { g ->
                    val name = g.string("printer-name") ?: return@mapNotNull null
                    PrintServer(host, port, name, g.string("printer-make-and-model").orEmpty())
                }
            }
            val ricoh = found.filter { "ricoh-sp1xx" in it.model.lowercase() }
            if (ricoh.isEmpty()) throw IOException(
                if (found.isEmpty()) "The print server at $text shares no printers. Run server-setup.sh there."
                else "The print server at $text shares no printer with the Ricoh SP 1xx driver " +
                    "(found: ${found.joinToString { it.queue }}).")
            return ricoh
        }
    }
}

/**
 * A job printed through a [PrintServer]: rendered into a file here, sent
 * to the server, then followed there until the printer has finished it.
 * [cancel] may be called from any thread.
 */
class NetPrint(private val server: PrintServer) {
    enum class Phase { RENDER, SEND, REMOTE }

    @Volatile var phase = Phase.RENDER
        private set
    @Volatile var sent = 0L
        private set
    @Volatile var size = 0L
        private set
    /** What the server says about the job while it is there. */
    @Volatile var remote = ""
        private set

    private val lock = Any()
    private var render: RenderJob? = null
    private var connection: HttpURLConnection? = null
    private var jobId = 0
    private var cancelSent = false

    fun cancel(now: Boolean) {
        val id = synchronized(lock) {
            render?.cancel(now)
            connection?.disconnect()
            if (jobId != 0 && !cancelSent) { cancelSent = true; jobId } else 0
        }
        if (id != 0) runCatching { server.cancel(id) } // the job may have ended meanwhile
    }

    /** Blocks until the job has ended (call it on a print thread). */
    fun run(
        title: String, source: PageSource, options: PrintOptions, dir: File,
        cancel: Printer.CancelToken, progress: (page: Int, pages: Int) -> Unit,
    ): Printer.PrintResult {
        if (cancel.level != 0) return Printer.PrintResult(1, "", "", 0)
        val stamp = System.nanoTime()
        val out = File(dir, "net-$stamp.prn")
        val spool = File(dir, "spool-$stamp.bin")
        try {
            val job = RenderJob(0L, title, options.copy(capture = null, file = out.path), spool)
            synchronized(lock) {
                render = job
                if (cancel.level != 0) job.cancel(cancel.level == 2)
            }
            val r = try {
                job.run(source, options, cancel, { false }, progress)
            } finally {
                synchronized(lock) { render = null }
            }
            if (r.code != 0 || cancel.level != 0)
                return if (r.code == -1) r else r.copy(code = 1, message = "Nothing was sent to the printer.")
            if (options.capture != null) { // debug: keep the stream, send nothing
                out.copyTo(File(options.capture), overwrite = true) // to external storage
                return r
            }
            phase = Phase.SEND
            size = out.length()
            val id = try {
                server.submit(out, title, { sent = it }) { c -> synchronized(lock) { connection = c } }
            } catch (e: IOException) {
                if (cancel.level != 0) return r.copy(code = 1, message = "Nothing was sent to the printer.")
                return r.copy(code = -1, message = "Cannot send the job to the print server: ${e.message}")
            } finally {
                synchronized(lock) { connection = null }
            }
            out.delete()
            var cancelNow = false
            synchronized(lock) {
                jobId = id
                cancelNow = cancel.level != 0 && !cancelSent
                if (cancelNow) cancelSent = true
            }
            if (cancelNow) runCatching { server.cancel(id) }
            phase = Phase.REMOTE
            return follow(id, r)
        } finally {
            out.delete()
            spool.delete()
        }
    }

    /** Polls the job on the server until it has ended. */
    private fun follow(id: Int, r: Printer.PrintResult): Printer.PrintResult {
        var failures = 0
        while (true) {
            Thread.sleep(POLL_MS)
            val j = try {
                server.job(id).also { failures = 0 }
            } catch (e: Ipp.StatusException) {
                return r.copy(message = "The print server no longer lists the job.")
            } catch (e: IOException) {
                if (++failures * POLL_MS >= LOST_MS)
                    return r.copy(message = "Sent to the print server, which no longer answers: " +
                        "the printer may still print it.")
                continue
            }
            val msg = j.message
            remote = when (j.state) {
                3, 4 -> "Waiting on the print server" + if (msg.isNotEmpty()) ": $msg" else ""
                5 -> msg.ifEmpty { "Printing" }
                6 -> "Stopped on the print server" + if (msg.isNotEmpty()) ": $msg" else ""
                else -> remote
            }
            when (j.state) {
                7 -> return r.copy(code = 1, message = "The print server stopped the job.")
                8 -> return r.copy(code = -1, message = "The print server aborted the job" +
                    if (msg.isNotEmpty()) ": $msg" else ".")
                9 -> return when {
                    "reports the job as cancelled" in msg -> r.copy(code = 1, message = "The printer reports the job as cancelled.")
                    "reports the job as failed" in msg -> r.copy(code = -1, message = "The printer reports the job as failed.")
                    else -> r
                }
            }
        }
    }

    companion object {
        private const val POLL_MS = 2000L
        private const val LOST_MS = 90_000L
    }
}
