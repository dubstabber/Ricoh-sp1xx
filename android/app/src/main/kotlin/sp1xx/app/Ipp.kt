package sp1xx.app

import java.io.ByteArrayOutputStream
import java.io.DataOutputStream
import java.io.File
import java.io.IOException
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URL
import java.nio.ByteBuffer

/**
 * A small IPP/1.1 client (RFC 8010/8011) for a CUPS print server: just the
 * operations the app needs, over plain HTTP on the local network. Calls
 * block: use them from a worker thread.
 */
object Ipp {
    const val PRINT_JOB = 0x0002
    const val CANCEL_JOB = 0x0008
    const val GET_JOB_ATTRIBUTES = 0x0009
    const val GET_PRINTER_ATTRIBUTES = 0x000B
    const val CUPS_GET_PRINTERS = 0x4002

    // delimiter tags
    private const val OPERATION = 0x01
    private const val JOB = 0x02
    private const val END = 0x03
    private const val PRINTER = 0x04

    // value tags
    private const val INTEGER = 0x21
    private const val BOOLEAN = 0x22
    private const val ENUM = 0x23
    private const val TEXT_WITH_LANGUAGE = 0x35
    private const val NAME_WITH_LANGUAGE = 0x36
    private const val BEG_COLLECTION = 0x34
    private const val END_COLLECTION = 0x37
    private const val NAME = 0x42
    private const val KEYWORD = 0x44
    private const val URI = 0x45
    private const val CHARSET = 0x47
    private const val LANGUAGE = 0x48
    private const val MIME = 0x49

    /** One attribute group of a response: name -> values (Int, Boolean, String or ByteArray). */
    class Group(val tag: Int) {
        val attrs = LinkedHashMap<String, MutableList<Any?>>()
        fun string(name: String): String? = attrs[name]?.firstOrNull() as? String
        fun strings(name: String): List<String> = attrs[name].orEmpty().filterIsInstance<String>()
        fun int(name: String): Int? = attrs[name]?.firstOrNull() as? Int
        fun ints(name: String): List<Int> = attrs[name].orEmpty().filterIsInstance<Int>()
        fun bool(name: String): Boolean? = attrs[name]?.firstOrNull() as? Boolean
    }

    class Response(val status: Int, val groups: List<Group>) {
        val ok get() = status < 0x0100
        val operation get() = groups.firstOrNull { it.tag == OPERATION }
        val printers get() = groups.filter { it.tag == PRINTER }
        val job get() = groups.firstOrNull { it.tag == JOB }
        val message get() = operation?.string("status-message").orEmpty()
    }

    /** An IPP error answer; [status] is the IPP status code. */
    class StatusException(val status: Int, message: String) : IOException(message)

    /** A request: the operation attributes (charset and language come first). */
    class Request(private val operation: Int) {
        private val body = ByteArrayOutputStream()
        private val out = DataOutputStream(body)

        init {
            out.writeShort(0x0101) // IPP/1.1: what every CUPS version takes
            out.writeShort(operation)
            out.writeInt(nextId())
            out.writeByte(OPERATION)
            string(CHARSET, "attributes-charset", "utf-8")
            string(LANGUAGE, "attributes-natural-language", "en")
        }

        fun uri(name: String, value: String) = string(URI, name, value)
        fun name(name: String, value: String) = string(NAME, name, value)
        fun mime(name: String, value: String) = string(MIME, name, value)
        fun keywords(name: String, vararg values: String) = apply {
            values.forEachIndexed { i, v -> value(KEYWORD, if (i == 0) name else "", v.toByteArray()) }
        }

        fun integer(name: String, value: Int) = apply {
            value(INTEGER, name, ByteBuffer.allocate(4).putInt(value).array())
        }

        private fun string(tag: Int, name: String, value: String) = apply {
            value(tag, name, value.toByteArray(Charsets.UTF_8).let { if (it.size > 1023) it.copyOf(1023) else it })
        }

        private fun value(tag: Int, name: String, value: ByteArray) {
            val n = name.toByteArray(Charsets.US_ASCII)
            out.writeByte(tag)
            out.writeShort(n.size)
            out.write(n)
            out.writeShort(value.size)
            out.write(value)
        }

        fun bytes(): ByteArray {
            out.writeByte(END)
            out.flush()
            return body.toByteArray()
        }
    }

    private var requestId = 0
    @Synchronized private fun nextId() = ++requestId

    /**
     * Posts [request] to http://[host]:[port]/[path], followed by the
     * contents of [document] if given; [sent] gets the document bytes
     * written so far. Throws IOException on network errors and [StatusException] on an
     * IPP error status.
     */
    fun send(
        host: String, port: Int, path: String, request: Request, document: File? = null,
        timeoutMs: Int = 15_000, sent: ((Long) -> Unit)? = null,
        connection: ((HttpURLConnection) -> Unit)? = null,
    ): Response {
        val head = request.bytes()
        val url = URL("http", host, port, "/" + path.trimStart('/'))
        val where = if (':' in host) "[$host]:$port" else "$host:$port"
        val c = url.openConnection() as HttpURLConnection
        connection?.invoke(c) // lets a cancel disconnect it
        val response = try {
            exchange(c, head, document, timeoutMs, sent)
        } catch (e: java.net.UnknownHostException) {
            throw IOException("Unknown print server address: $host.", e)
        } catch (e: java.net.ConnectException) {
            throw IOException("Cannot connect to the print server at $where. Is it on and on this network?", e)
        } catch (e: java.net.SocketTimeoutException) {
            throw IOException("The print server at $where does not answer.", e)
        } catch (e: java.net.NoRouteToHostException) {
            throw IOException("No route to the print server at $where. Is this device on the same network?", e)
        } catch (e: ServerAnswer) {
            throw e.cause ?: e
        } catch (e: IOException) {
            throw IOException("Lost the connection to the print server at $where.", e)
        } finally {
            c.disconnect()
        }
        if (!response.ok) throw StatusException(response.status,
            response.message.ifEmpty { statusText(response.status) })
        return response
    }

    /** Wraps an answer that is not a network failure, so [send] passes it on. */
    private class ServerAnswer(cause: IOException) : IOException(cause)

    private fun exchange(
        c: HttpURLConnection, head: ByteArray, document: File?, timeoutMs: Int, sent: ((Long) -> Unit)?,
    ): Response {
        c.requestMethod = "POST"
        c.doOutput = true
        c.connectTimeout = 5_000
        c.readTimeout = timeoutMs
        c.setRequestProperty("Content-Type", "application/ipp")
        c.setFixedLengthStreamingMode(head.size + (document?.length() ?: 0L))
        c.outputStream.use { os ->
            os.write(head)
            document?.inputStream()?.use { ins ->
                val buf = ByteArray(64 * 1024)
                var total = 0L
                while (true) {
                    val n = ins.read(buf)
                    if (n < 0) break
                    os.write(buf, 0, n)
                    total += n
                    sent?.invoke(total)
                }
            }
        }
        val code = c.responseCode
        if (code != HttpURLConnection.HTTP_OK) {
            throw ServerAnswer(IOException(when (code) {
                401, 403 -> "The print server refused the request (HTTP $code)."
                404 -> "The print server has no such printer (HTTP 404)."
                else -> "The print server answered HTTP $code."
            }))
        }
        val type = c.contentType.orEmpty()
        if (!type.startsWith("application/ipp", ignoreCase = true))
            throw ServerAnswer(IOException("This address answers, but not as an IPP print server."))
        return c.inputStream.use { parse(it) }
    }

    private fun statusText(status: Int) = when (status) {
        0x0400 -> "The print server did not understand the request."
        0x0401 -> "The print server does not allow this."
        0x0403, 0x0404 -> "Not found on the print server."
        0x0406 -> "The print server has no such printer."
        0x040A -> "The print server does not take this kind of document."
        0x0506, 0x0507 -> "The printer on the server is not accepting jobs."
        else -> "The print server answered with IPP status 0x%04x.".format(status)
    }

    /** Parses a response; values of collections are skipped. */
    fun parse(input: InputStream): Response {
        val data = input.readBytes()
        if (data.size < 9) throw ServerAnswer(IOException("The print server sent a short answer."))
        return try {
            parse(data)
        } catch (e: RuntimeException) { // lengths past the end and the like
            throw ServerAnswer(IOException("The print server sent an answer that is not valid IPP.", e))
        }
    }

    private fun parse(data: ByteArray): Response {
        val b = ByteBuffer.wrap(data)
        b.short // version
        val status = b.short.toInt() and 0xffff
        b.int // request id
        val groups = ArrayList<Group>()
        var group: Group? = null
        var last: MutableList<Any?>? = null
        var depth = 0 // inside a collection
        while (b.hasRemaining()) {
            val tag = b.get().toInt() and 0xff
            if (tag < 0x10) { // a delimiter
                if (tag == END) break
                group = Group(tag).also { groups += it }
                last = null
                continue
            }
            if (b.remaining() < 2) break
            val name = ByteArray(b.short.toInt() and 0xffff).also { b.get(it) }
            if (b.remaining() < 2) break
            val value = ByteArray(b.short.toInt() and 0xffff).also { b.get(it) }
            when (tag) {
                BEG_COLLECTION -> { depth++; continue }
                END_COLLECTION -> { if (depth > 0) depth--; continue }
            }
            if (depth > 0) continue
            val v: Any? = when {
                tag == INTEGER || tag == ENUM -> if (value.size == 4) ByteBuffer.wrap(value).int else null
                tag == BOOLEAN -> value.isNotEmpty() && value[0].toInt() != 0
                tag == TEXT_WITH_LANGUAGE || tag == NAME_WITH_LANGUAGE -> withLanguage(value)
                tag in 0x41..0x49 -> String(value, Charsets.UTF_8)
                tag in 0x10..0x1f -> null // out of band: unknown, no-value ...
                else -> value
            }
            if (name.isNotEmpty()) {
                val g = group ?: Group(0).also { group = it; groups += it }
                last = ArrayList<Any?>().also { g.attrs[String(name, Charsets.US_ASCII)] = it }
            }
            last?.add(v)
        }
        return Response(status, groups)
    }

    private fun withLanguage(v: ByteArray): String? {
        val b = ByteBuffer.wrap(v)
        if (b.remaining() < 2) return null
        b.position(2 + (b.short.toInt() and 0xffff))
        if (b.remaining() < 2) return null
        val n = b.short.toInt() and 0xffff
        if (b.remaining() < n) return null
        return String(v, b.position(), n, Charsets.UTF_8)
    }
}
