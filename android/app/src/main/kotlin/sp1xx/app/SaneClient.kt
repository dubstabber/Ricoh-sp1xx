package sp1xx.app

import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.Closeable
import java.io.DataInputStream
import java.io.DataOutputStream
import java.io.EOFException
import java.io.IOException
import java.net.ConnectException
import java.net.InetSocketAddress
import java.net.NoRouteToHostException
import java.net.Socket
import java.net.SocketException
import java.net.SocketTimeoutException
import java.nio.ByteBuffer

/**
 * A client for saned, SANE's network scanner server (the SANE network
 * protocol, version 3, of sane-backends 1.x): just what scanning on the
 * print server needs. server-setup.sh shares the printer's scanner there
 * through SANE's ricoh2 backend.
 *
 * saned answers one request at a time, with no header, and drops a request
 * sent early, so every call writes a request and reads its whole reply
 * before returning; use it from one thread. Words are 4-byte big-endian,
 * strings carry their NUL in the length (0 = NULL), pointers start with an
 * is-NULL word, arrays with their length.
 */
class SaneClient private constructor(private val socket: Socket) : Closeable {
    private val input = DataInputStream(BufferedInputStream(socket.getInputStream()))
    private val output = DataOutputStream(BufferedOutputStream(socket.getOutputStream()))

    class Device(val name: String, val vendor: String, val model: String, val type: String)

    /** An option; [strings] or [words] hold its list constraint, if it has one. */
    class Option(
        val index: Int, val name: String, val type: Int, val size: Int, val cap: Int,
        val strings: List<String>, val words: List<Int>,
    ) {
        val settable get() = cap and CAP_SOFT_SELECT != 0 && cap and CAP_INACTIVE == 0
    }

    class Parameters(
        val format: Int, val lastFrame: Boolean, val bytesPerLine: Int,
        val pixelsPerLine: Int, val lines: Int, val depth: Int,
    )

    /** saned answered with a SANE status other than GOOD. */
    class StatusException(val status: Int, what: String) : IOException("$what (${statusText(status)}).")

    // ------------------------------------------------------------ wire

    private fun word(v: Int) = output.writeInt(v)

    private fun string(v: String?) {
        if (v == null) {
            output.writeInt(0)
            return
        }
        val b = v.toByteArray(Charsets.ISO_8859_1)
        output.writeInt(b.size + 1)
        output.write(b)
        output.writeByte(0)
    }

    private fun readWord() = input.readInt()

    private fun readCount(max: Int): Int {
        val n = input.readInt()
        if (n < 0 || n > max) throw IOException("The scanner server sent a bad length ($n).")
        return n
    }

    private fun readString(): String? {
        val n = readCount(MAX_STRING)
        if (n == 0) return null
        val b = ByteArray(n)
        input.readFully(b)
        val end = b.indexOf(0).let { if (it < 0) n else it }
        return String(b, 0, end, Charsets.ISO_8859_1)
    }

    private fun skip(n: Int) {
        val b = ByteArray(minOf(n, 8192))
        var left = n
        while (left > 0) {
            val k = minOf(left, b.size)
            input.readFully(b, 0, k)
            left -= k
        }
    }

    private fun noAuth(resource: String?) {
        if (resource != null) throw IOException("The scanner on the print server asks for a password " +
            "(saned.users); the app does not support that.")
    }

    // ------------------------------------------------------- procedures

    private fun init(user: String) {
        word(INIT)
        word(VERSION_CODE)
        string(user)
        output.flush()
        val status = try {
            readWord()
        } catch (e: IOException) {
            // saned checks saned.conf before it reads anything: a host it refuses has
            // the connection closed with our INIT unread, which Linux answers with a
            // reset (or, rarely, a plain end)
            if (e !is EOFException && e !is SocketException) throw e
            throw IOException("The print server's scanner service (saned) does not let this device in: " +
                "its saned.conf must allow this network (server-setup.sh does).", e)
        }
        val version = readWord()
        if (status != GOOD) throw StatusException(status, "The scanner server refused the connection")
        if (version ushr 24 != 1 || version and 0xffff != PROTOCOL)
            throw IOException("The scanner server speaks an unknown SANE protocol (0x%08x).".format(version))
    }

    fun devices(): List<Device> {
        word(GET_DEVICES)
        output.flush()
        val status = readWord()
        val n = readCount(MAX_ITEMS) // pointers, the last one NULL
        val list = ArrayList<Device>()
        repeat(n) {
            if (readWord() == 0) {
                val name = readString().orEmpty()
                val vendor = readString().orEmpty()
                val model = readString().orEmpty()
                val type = readString().orEmpty()
                list += Device(name, vendor, model, type)
            }
        }
        if (status != GOOD) throw StatusException(status, "The scanner server cannot list its scanners")
        return list
    }

    fun open(name: String): Int {
        word(OPEN)
        string(name)
        output.flush()
        val status = readWord()
        val handle = readWord()
        noAuth(readString())
        if (status != GOOD) throw StatusException(status, "Cannot open the scanner")
        return handle
    }

    fun options(handle: Int): List<Option> {
        word(GET_OPTION_DESCRIPTORS)
        word(handle)
        output.flush()
        val n = readCount(MAX_ITEMS)
        val list = ArrayList<Option>()
        for (i in 0 until n) {
            if (readWord() != 0) continue // a NULL slot
            val name = readString().orEmpty()
            readString() // title
            readString() // description
            val type = readWord()
            readWord() // unit
            val size = readWord()
            val cap = readWord()
            var strings = emptyList<String>()
            var words = emptyList<Int>()
            when (val c = readWord()) {
                CONSTRAINT_NONE -> {}
                CONSTRAINT_RANGE -> if (readWord() == 0) repeat(3) { readWord() } // min, max, quant
                CONSTRAINT_WORD_LIST -> words = List(readCount(MAX_ITEMS)) { readWord() }.drop(1) // [count, values...]
                CONSTRAINT_STRING_LIST -> strings = List(readCount(MAX_ITEMS)) { readString() }.filterNotNull()
                else -> throw IOException("The scanner server sent an unknown constraint ($c).")
            }
            list += Option(i, name, type, size, cap, strings, words)
        }
        return list
    }

    /** Sets a string option, e.g. mode = Gray. */
    fun set(handle: Int, o: Option, value: String) {
        if (o.type != TYPE_STRING) throw IOException("The scanner's ${o.name} option is not text.")
        val b = value.toByteArray(Charsets.ISO_8859_1)
        val n = minOf(o.size, b.size + 1).coerceAtLeast(1)
        val v = ByteArray(n) // the text and its NUL (cut to the option's size)
        System.arraycopy(b, 0, v, 0, minOf(b.size, n))
        word(CONTROL_OPTION)
        word(handle)
        word(o.index)
        word(ACTION_SET)
        word(TYPE_STRING)
        word(n)
        word(n) // the array: its length in bytes, then the bytes
        output.write(v)
        output.flush()
        controlReply("Cannot set the scanner's ${o.name}")
    }

    /** Sets an integer option, e.g. resolution = 300. */
    fun set(handle: Int, o: Option, value: Int) {
        if (o.type != TYPE_INT) throw IOException("The scanner's ${o.name} option is not a number.")
        word(CONTROL_OPTION)
        word(handle)
        word(o.index)
        word(ACTION_SET)
        word(TYPE_INT)
        word(4)
        word(1) // one word
        word(value)
        output.flush()
        controlReply("Cannot set the scanner's ${o.name}")
    }

    private fun controlReply(what: String) {
        val status = readWord()
        readWord() // info
        val type = readWord()
        readWord() // value size
        val count = readCount(MAX_VALUE)
        if (type == TYPE_STRING) skip(count) else repeat(count) { readWord() }
        noAuth(readString())
        if (status != GOOD) throw StatusException(status, what)
    }

    fun parameters(handle: Int): Parameters {
        word(GET_PARAMETERS)
        word(handle)
        output.flush()
        val status = readWord()
        val format = readWord()
        val last = readWord() != 0
        val bpl = readWord()
        val ppl = readWord()
        val lines = readWord()
        val depth = readWord()
        if (status != GOOD) throw StatusException(status, "Cannot read the scan size")
        return Parameters(format, last, bpl, ppl, lines, depth)
    }

    /**
     * Starts a scan; returns its data connection. It is opened at once:
     * after a good START saned waits for it (and holds the scanner) until
     * it comes.
     */
    fun start(handle: Int): Socket {
        word(START)
        word(handle)
        output.flush()
        val status = readWord()
        val port = readWord()
        readWord() // byte order: only 16-bit samples would need it
        noAuth(readString())
        if (status != GOOD) throw StatusException(status, "The scanner did not start")
        val data = Socket()
        try {
            data.connect(InetSocketAddress(socket.inetAddress, port), CONNECT_MS)
        } catch (e: IOException) {
            runCatching { data.close() }
            // saned now waits in accept() and reads no more requests: do not wait for replies
            runCatching { socket.close() }
            throw IOException("Cannot open the scan's data connection (port $port): the print server's " +
                "firewall must allow saned's data ports (server-setup.sh opens 10000-10100).", e)
        }
        data.soTimeout = DATA_MS
        data.tcpNoDelay = true
        runCatching { data.shutdownOutput() } // the client never writes there
        return data
    }

    /** CANCEL without its reply: a running scan's data must be read to the end first. */
    fun sendCancel(handle: Int) {
        word(CANCEL)
        word(handle)
        output.flush()
    }

    fun readCancelReply() {
        readWord()
    }

    /** Also releases the scanner after a finished scan (ricoh2 does that in cancel). */
    fun cancel(handle: Int) {
        sendCancel(handle)
        readCancelReply()
    }

    fun close(handle: Int) {
        word(CLOSE)
        word(handle)
        output.flush()
        readWord()
    }

    /** EXIT (no reply) and the connection closed. */
    override fun close() {
        runCatching {
            word(EXIT)
            output.flush()
        }
        runCatching { socket.close() }
    }

    companion object {
        const val DEFAULT_PORT = 6566
        private const val PROTOCOL = 3
        private const val VERSION_CODE = (1 shl 24) or PROTOCOL // SANE 1.0, network protocol 3

        private const val INIT = 0
        private const val GET_DEVICES = 1
        private const val OPEN = 2
        private const val CLOSE = 3
        private const val GET_OPTION_DESCRIPTORS = 4
        private const val CONTROL_OPTION = 5
        private const val GET_PARAMETERS = 6
        private const val START = 7
        private const val CANCEL = 8
        private const val EXIT = 10

        const val GOOD = 0
        const val DEVICE_BUSY = 3
        const val EOF = 5
        const val TYPE_INT = 1
        const val TYPE_STRING = 3
        const val FRAME_GRAY = 0
        const val FRAME_RGB = 1
        private const val ACTION_SET = 1
        private const val CAP_SOFT_SELECT = 1
        private const val CAP_INACTIVE = 32
        private const val CONSTRAINT_NONE = 0
        private const val CONSTRAINT_RANGE = 1
        private const val CONSTRAINT_WORD_LIST = 2
        private const val CONSTRAINT_STRING_LIST = 3

        private const val MAX_STRING = 64 * 1024
        private const val MAX_ITEMS = 10_000
        private const val MAX_VALUE = 1 shl 20
        private const val CONNECT_MS = 5_000
        private const val CONTROL_MS = 30_000
        const val DATA_MS = 30_000 // ricoh2 waits up to 20 s for each USB chunk

        private val STATUS = listOf("success", "not supported", "cancelled", "the scanner is busy",
            "invalid request", "end of data", "document feeder jammed", "no document",
            "the scanner's cover is open", "the scanner had an I/O error", "out of memory", "access denied")

        fun statusText(status: Int): String = STATUS.getOrNull(status) ?: "SANE status $status"

        /** Connects to saned on [host] and says hello (INIT). */
        fun connect(host: String, port: Int = DEFAULT_PORT, user: String = "android"): SaneClient {
            val where = if (':' in host) "[$host]:$port" else "$host:$port"
            val socket = Socket()
            try {
                socket.connect(InetSocketAddress(host, port), CONNECT_MS)
                socket.soTimeout = CONTROL_MS
                socket.tcpNoDelay = true
            } catch (e: IOException) {
                runCatching { socket.close() }
                throw IOException(when (e) {
                    is ConnectException -> "The print server at $host has no scanner service (saned on " +
                        "port $port): run server-setup.sh there to share the scanner."
                    is SocketTimeoutException -> "The scanner service at $where does not answer."
                    is NoRouteToHostException -> "No route to the print server at $host. Is this device on " +
                        "the same network?"
                    else -> "Cannot connect to the scanner service at $where (${e.message})."
                }, e)
            }
            val client = SaneClient(socket)
            try {
                client.init(user)
            } catch (e: Throwable) {
                runCatching { socket.close() }
                throw e
            }
            return client
        }
    }
}

/**
 * A scan on the print server's scanner (its saned), giving the same
 * [Printer.Scan] as a scan over USB.
 */
class NetScan(private val server: PrintServer) {

    /** Blocks (call it on a worker thread); [cancel] level 1 stops it. */
    fun run(color: Boolean, dpi: Int, cancel: Printer.CancelToken, progress: (Int, Int) -> Unit): Printer.Scan {
        // ricoh2 resets the printer's USB device when a scan starts, which
        // would break a job the server is printing.
        if (runCatching { server.status() }.getOrNull()?.state == PrintServer.PROCESSING)
            throw IOException("The printer is printing. Scan when it has finished: starting the " +
                "scanner now would interrupt the print job.")
        SaneClient.connect(server.host).use { sane ->
            val devices = sane.devices()
            val device = devices.firstOrNull { it.name.startsWith("ricoh2:") }
                ?: devices.firstOrNull { it.vendor.equals("Ricoh", ignoreCase = true) }
                ?: throw IOException(if (devices.isEmpty())
                    "The print server lists no scanner: it is busy (printing or scanning for someone " +
                        "else), or saned there has no ricoh2 backend."
                else "The print server shares no Ricoh scanner (it has ${devices.joinToString { it.model }}).")
            val handle = sane.open(device.name)
            try {
                return scan(sane, handle, device, color, dpi, cancel, progress)
            } finally {
                runCatching { sane.close(handle) }
            }
        }
    }

    private fun scan(
        sane: SaneClient, handle: Int, device: SaneClient.Device, color: Boolean, dpi: Int,
        cancel: Printer.CancelToken, progress: (Int, Int) -> Unit,
    ): Printer.Scan {
        val options = sane.options(handle).associateBy { it.name }
        // ricoh2 takes any value without checking its own lists: check here
        val wanted = if (color) "Color" else "Gray"
        val mode = options["mode"]
        if (mode == null || !mode.settable || (mode.strings.isNotEmpty() && wanted !in mode.strings))
            throw IOException("The scanner on the print server cannot scan in ${if (color) "colour" else "grey"}.")
        sane.set(handle, mode, wanted)
        val res = options["resolution"]
        if (res == null || !res.settable || (res.words.isNotEmpty() && dpi !in res.words))
            throw IOException("The scanner on the print server cannot scan at $dpi dpi.")
        sane.set(handle, res, dpi)
        val p = sane.parameters(handle)
        val bpp = if (color) 3 else 1
        if (p.depth != 8 || p.format != (if (color) SaneClient.FRAME_RGB else SaneClient.FRAME_GRAY) ||
            p.bytesPerLine != p.pixelsPerLine * bpp || p.lines <= 0 || !p.lastFrame)
            throw IOException("The scanner sends an image the app cannot read (format ${p.format}, " +
                "depth ${p.depth}, ${p.lines} lines).")
        val bpl = p.bytesPerLine
        val lines = p.lines
        if (cancel.level != 0)
            return Printer.Scan(ByteBuffer.allocateDirect(1), p.pixelsPerLine, 0, color, dpi, canceled = true)
        val image = ByteBuffer.allocateDirect(bpl * lines)
        var bytes = 0 // image bytes kept (at most the announced size)
        var status = -1 // after the end marker
        var cancelled = false
        sane.start(handle).use { data ->
            val din = DataInputStream(BufferedInputStream(data.getInputStream(), 1 shl 16))
            val buf = ByteArray(64 * 1024)
            try {
                while (true) {
                    if (cancel.level != 0 && !cancelled) {
                        cancelled = true
                        sane.sendCancel(handle) // then read to the end: saned closes the data connection
                    }
                    val len = din.readInt()
                    if (len == -1) { // 0xFFFFFFFF: the end, then a status byte
                        status = din.read()
                        break
                    }
                    if (len < 0 || len > MAX_RECORD) throw IOException("The scanner server sent a bad record ($len).")
                    var left = len
                    while (left > 0) {
                        val n = minOf(left, buf.size)
                        din.readFully(buf, 0, n)
                        val k = minOf(n, image.capacity() - bytes)
                        if (k > 0 && !cancelled) {
                            image.put(buf, 0, k)
                            bytes += k
                        }
                        left -= n
                    }
                    progress(bytes / bpl, lines)
                }
                // saned 1.4 sends a few bytes after the status byte, then closes: read
                // them, so it never writes into a closed connection (SIGPIPE ends it
                // without releasing the scanner)
                data.soTimeout = DRAIN_MS
                try {
                    while (din.read(buf) >= 0) Unit
                } catch (_: IOException) {} // the image is complete either way
            } catch (e: EOFException) {
                if (!cancelled) throw IOException("The scan's data connection ended early.", e)
            } catch (e: SocketTimeoutException) {
                throw IOException("The scanner stopped sending data.", e)
            }
        }
        if (cancelled) {
            sane.readCancelReply()
            return Printer.Scan(image, p.pixelsPerLine, 0, color, dpi, canceled = true)
        }
        sane.cancel(handle) // after the last frame: ricoh2 releases the scanner here
        if (status != SaneClient.EOF)
            throw IOException(if (status < 0) "The scan's data connection ended early."
            else "The scan failed (${SaneClient.statusText(status)}).")
        var rows = bytes / bpl
        if (device.name.startsWith("ricoh2:")) {
            // ricoh2 hands out its read buffer before it has filled it: the first
            // chunk (61200 bytes in every mode) is leftover memory, nearly all
            // zero (black; a few stray bytes from the allocator on some systems),
            // the image follows it and its end does not fit the announced size.
            // Drop the chunk and fill the lines pushed out (and the data saned
            // drops with the end) with white: a page of the announced size, as
            // a scan over USB. ricoh-monitor's Scan tab does the same.
            val lead = RICOH2_CHUNK / bpl
            if (RICOH2_CHUNK % bpl == 0 && rows > lead && mostlyZero(image, lead * bpl)) {
                image.position(lead * bpl)
                image.limit(rows * bpl)
                image.compact()
                rows -= lead
                if (lines - rows in 1..3 * lead) {
                    image.limit(image.capacity())
                    image.position(rows * bpl)
                    val white = ByteArray(bpl) { 0xff.toByte() }
                    while (image.remaining() >= bpl) image.put(white)
                    rows = lines
                }
            }
        }
        if (rows == 0) throw IOException("The scanner sent no image.") // as over USB
        image.clear()
        progress(lines, lines)
        return Printer.Scan(image, p.pixelsPerLine, rows, color, dpi, canceled = false)
    }

    /** At least 99 % of the first [n] bytes are zero (ricoh2's unfilled buffer). */
    private fun mostlyZero(b: ByteBuffer, n: Int): Boolean {
        var zeros = 0
        for (i in 0 until n) if (b.get(i).toInt() == 0) zeros++
        return zeros >= n / 100 * 99
    }

    companion object {
        private const val RICOH2_CHUNK = 61200 // image bytes per ricoh2 USB read
        private const val MAX_RECORD = 16 shl 20
        private const val DRAIN_MS = 3_000
    }
}
