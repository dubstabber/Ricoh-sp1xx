package sp1xx.app

import org.json.JSONException
import org.json.JSONObject
import java.io.IOException
import java.net.ConnectException
import java.net.HttpURLConnection
import java.net.NoRouteToHostException
import java.net.SocketTimeoutException
import java.net.URL
import java.net.UnknownHostException

/**
 * The print server's live status service (ricoh-sp1xx-server, set up by
 * server-setup.sh): the printer's status, info, counters, job log and
 * settings exactly as the ricoh-sp1xx tool reports them over USB, and
 * setting changes and the printer's own pages with the server's PIN.
 * Calls block: use them from a worker thread.
 */
class StatusService(private val host: String, private val port: Int = DEFAULT_PORT) {

    /** The service is not there (not installed, or an older server). */
    class Unavailable(message: String, cause: Throwable? = null) : IOException(message, cause)

    /**
     * The service refused the request: [code] is pin_required, pin_wrong,
     * pin_locked, no_pin, writes_disabled, busy, forbidden_network, ...
     */
    class Refused(val code: String, message: String) : IOException(message)

    /** {"service", "api", "version", "writes", "writes_note"}. */
    fun hello(): JSONObject = call("GET", "hello", null, null)

    /** {"busy": null|"printing"|"scanning", "status": status JSON, "age", "writes"}. */
    fun state(): JSONObject = call("GET", "state", null, null)

    /**
     * The tool's JSON for [kind] (info, counters, joblog, schema, settings),
     * or {"error": ...} as the tool gives it.
     */
    fun read(kind: String, fresh: Boolean = false): JSONObject =
        call("GET", kind + if (fresh) "?fresh=1" else "", null, null).optJSONObject("data")
            ?: JSONObject().put("error", "The print server sent no data.")

    /** Changes settings ({"name": value}): the tool's {"ok": true} or {"error": ...}. */
    fun set(values: JSONObject, pin: String): JSONObject =
        call("POST", "settings", JSONObject().put("values", values), pin)

    /** Prints the printer's own "test" or "config" page. */
    fun report(kind: String, pin: String): JSONObject =
        call("POST", "report", JSONObject().put("kind", kind), pin)

    private fun call(method: String, path: String, body: JSONObject?, pin: String?): JSONObject {
        val where = if (':' in host) "[$host]:$port" else "$host:$port"
        val url = URL("http", host, port, "/api/v1/$path")
        val c = url.openConnection() as HttpURLConnection
        try {
            c.requestMethod = method
            c.connectTimeout = 5_000
            c.readTimeout = READ_MS
            c.setRequestProperty("Accept", "application/json")
            if (pin != null) c.setRequestProperty("X-Ricoh-PIN", pin)
            if (body != null) {
                val bytes = body.toString().toByteArray(Charsets.UTF_8)
                c.doOutput = true
                c.setRequestProperty("Content-Type", "application/json")
                c.setFixedLengthStreamingMode(bytes.size)
                c.outputStream.use { it.write(bytes) }
            }
            val code = c.responseCode
            val text = (if (code >= 400) c.errorStream else c.inputStream)?.use {
                String(it.readBytes(), Charsets.UTF_8)
            }.orEmpty()
            val json = try {
                JSONObject(text)
            } catch (e: JSONException) {
                if (code == 404) throw Unavailable("The print server's live status service is not there.", e)
                throw IOException("The print server's status service sent an answer that is not JSON.", e)
            }
            if (code !in 200..299)
                throw Refused(json.optString("code"), json.optString("error").ifEmpty { "HTTP $code" })
            return json
        } catch (e: ConnectException) { // nothing listens there: no service on this server
            throw Unavailable("The print server at $host has no live status service (port $port): " +
                "run server-setup.sh there again to add it.", e)
        } catch (e: UnknownHostException) {
            throw IOException("Unknown print server address: $host.", e)
        } catch (e: SocketTimeoutException) {
            // A firewall that drops the port (postmarketOS's does) looks like this
            // when the service is not set up there.
            if (e.message.orEmpty().contains("connect", ignoreCase = true))
                throw Unavailable("No live status from the print server at $host (port $port): run " +
                    "server-setup.sh there again to add it, or check that it is on.", e)
            throw IOException("The print server's status service at $where does not answer.", e)
        } catch (e: NoRouteToHostException) {
            throw IOException("No route to the print server at $where. Is this device on the same network?", e)
        } finally {
            c.disconnect()
        }
    }

    companion object {
        const val DEFAULT_PORT = 6631
        private const val READ_MS = 60_000 // the server waits for the printer (up to 45 s)
    }
}
