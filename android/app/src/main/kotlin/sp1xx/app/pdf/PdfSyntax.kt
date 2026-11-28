package sp1xx.app.pdf

import java.io.ByteArrayOutputStream
import java.io.IOException

/*
 * PDF objects and their syntax (ISO 32000-1 section 7.3), read from a byte
 * array. Plain JVM code: it runs in host unit tests too.
 */

/** A malformed file, or one beyond the limits we accept. */
class PdfException(message: String) : IOException(message)

sealed class PdfObject

object PdfNull : PdfObject()

class PdfBool(val value: Boolean) : PdfObject()

/** A number, kept as written (so it is written back unchanged). */
class PdfNumber(val text: String) : PdfObject() {
    val long: Long? get() = text.toLongOrNull() ?: text.toDoubleOrNull()?.let {
        if (it.isFinite() && it == Math.floor(it) && Math.abs(it) < 1e15) it.toLong() else null
    }
    val int: Int? get() = long?.takeIf { it in Int.MIN_VALUE..Int.MAX_VALUE }?.toInt()

    companion object {
        fun of(v: Long) = PdfNumber(v.toString())
    }
}

/** A name without its slash, its bytes (after #xx decoding) as ISO-8859-1 characters. */
class PdfName(val value: String) : PdfObject() {
    override fun equals(other: Any?) = other is PdfName && other.value == value
    override fun hashCode() = value.hashCode()
    override fun toString() = "/$value"
}

class PdfString(var bytes: ByteArray) : PdfObject()

class PdfArray(val items: MutableList<PdfObject>) : PdfObject()

/** Keys are names without their slash (as in [PdfName.value]). */
class PdfDict(val map: LinkedHashMap<String, PdfObject> = LinkedHashMap()) : PdfObject() {
    operator fun get(key: String): PdfObject? = map[key]
    fun name(key: String): String? = (map[key] as? PdfName)?.value
}

class PdfRef(val num: Int, val gen: Int) : PdfObject()

/** A stream with its data as stored in the file (filtered, maybe encrypted). */
class PdfStream(val dict: PdfDict, var data: ByteArray) : PdfObject()

/** An indirect object "num gen obj ... endobj". */
class IndirectObject(val num: Int, val gen: Int, val obj: PdfObject)

/**
 * Reads objects from [buf] between [pos] and [end]. [length] resolves an
 * indirect stream /Length (null: unknown). [boundary] gives, for a stream
 * whose /Length is wrong, where its data must end at the latest (the next
 * "endstream", "endobj" or object, as pdfium reads it; -1 if none): without
 * it the parser searches for "endstream" itself.
 */
class PdfParser(
    private val buf: ByteArray,
    var pos: Int,
    private val end: Int = buf.size,
    private val length: ((PdfRef) -> Long?)? = null,
    private val boundary: ((Int) -> Int)? = null,
) {
    /** The object at [pos]; an unexpected token gives [PdfNull] (and is skipped). */
    fun readObject(depth: Int = 0): PdfObject {
        if (depth > MAX_DEPTH) throw PdfException("objects nested too deeply")
        skipSpace()
        if (pos >= end) throw PdfException("unexpected end of data")
        val c = buf[pos].toInt() and 0xff
        return when {
            c == '/'.code -> readName()
            c == '('.code -> readLiteralString()
            c == '<'.code && peek(1) == '<'.code -> readDict(depth)
            c == '<'.code -> readHexString()
            c == '['.code -> readArray(depth)
            c == '+'.code || c == '-'.code || c == '.'.code || isDigit(c) -> readNumberOrRef()
            else -> {
                val word = readKeyword()
                when (word) {
                    "true" -> PdfBool(true)
                    "false" -> PdfBool(false)
                    "null" -> PdfNull
                    "" -> { pos++; PdfNull } // a stray delimiter such as ')' or '>'
                    else -> PdfNull // an unknown keyword: tolerated as null
                }
            }
        }
    }

    /**
     * Reads "num gen obj <object> [stream ... endstream] endobj" at [pos];
     * null if there is no object header there, or not that of object
     * [expect] (checked before the body is read).
     */
    fun readIndirect(expect: Int = -1): IndirectObject? {
        skipSpace()
        val start = pos
        val num = readUInt() ?: return null.also { pos = start }
        skipSpace()
        val gen = readUInt() ?: return null.also { pos = start }
        skipSpace()
        if (readKeyword() != "obj") return null.also { pos = start }
        if (expect >= 0 && num != expect.toLong()) return null.also { pos = start }
        var obj = readObject()
        if (obj is PdfDict) {
            val save = pos
            skipSpace()
            if (startsWith("stream")) obj = readStream(obj, pos + 6)
            else pos = save
        }
        return IndirectObject(num.toInt().coerceAtMost(Int.MAX_VALUE), gen.toInt(), obj)
    }

    /** The stream data after "stream" at [afterKeyword], its length from /Length or found by "endstream". */
    private fun readStream(dict: PdfDict, afterKeyword: Int): PdfStream {
        var p = afterKeyword
        // "stream" ends with CRLF or LF (CR alone and spaces tolerated)
        while (p < end && (buf[p] == ' '.code.toByte() || buf[p] == '\t'.code.toByte())) p++
        if (p < end && buf[p] == '\r'.code.toByte()) p++
        if (p < end && buf[p] == '\n'.code.toByte()) p++
        val dataStart = p
        val declared = when (val l = dict["Length"]) {
            is PdfNumber -> l.long
            is PdfRef -> length?.invoke(l)
            else -> null
        }
        var dataEnd = -1
        if (declared != null && declared >= 0 && dataStart + declared <= end) {
            val e = (dataStart + declared).toInt()
            if (endstreamAt(e)) dataEnd = e
        }
        if (dataEnd < 0) { // a wrong /Length: up to "endstream" (or the object's end), without the EOL before it
            val k = boundary?.invoke(dataStart) ?: indexOf(ENDSTREAM, dataStart)
            if (k < 0) throw PdfException("stream without endstream")
            dataEnd = minOf(k, end)
            if (dataEnd > dataStart && buf[dataEnd - 1] == '\n'.code.toByte()) dataEnd--
            if (dataEnd > dataStart && buf[dataEnd - 1] == '\r'.code.toByte()) dataEnd--
        }
        val data = buf.copyOfRange(dataStart, dataEnd)
        pos = dataEnd
        skipSpace()
        if (startsWith("endstream")) pos += 9
        return PdfStream(dict, data)
    }

    private fun endstreamAt(e: Int): Boolean {
        var p = e
        while (p < end && isSpace(buf[p].toInt() and 0xff)) p++
        return regionMatches(p, ENDSTREAM)
    }

    private fun readDict(depth: Int): PdfDict {
        pos += 2
        val d = PdfDict()
        while (true) {
            skipSpace()
            if (pos >= end) throw PdfException("unterminated dictionary")
            if (buf[pos] == '>'.code.toByte() && peek(1) == '>'.code) { pos += 2; return d }
            if (atKeyword("endobj")) return d // a missing ">>" (left for the caller, as pdfium does)
            val key = readObject(depth + 1)
            if (key !is PdfName) continue // garbage where a key belongs: skipped
            skipSpace()
            if (pos < end && buf[pos] == '>'.code.toByte() && peek(1) == '>'.code) { pos += 2; return d } // key without value
            val value = readObject(depth + 1)
            if (value !== PdfNull) d.map[key.value] = value // a null value is the same as no entry
        }
    }

    private fun readArray(depth: Int): PdfArray {
        pos++
        val items = ArrayList<PdfObject>()
        while (true) {
            skipSpace()
            if (pos >= end) throw PdfException("unterminated array")
            if (buf[pos] == ']'.code.toByte()) { pos++; return PdfArray(items) }
            // a missing "]": the enclosing dictionary or object ends it (as pdfium reads it)
            if ((buf[pos] == '>'.code.toByte() && peek(1) == '>'.code) || atKeyword("endobj")) return PdfArray(items)
            if (items.size >= MAX_ARRAY) throw PdfException("array too long")
            items.add(readObject(depth + 1))
        }
    }

    private fun readName(): PdfName {
        pos++
        val out = ByteArrayOutputStream()
        while (pos < end) {
            val c = buf[pos].toInt() and 0xff
            if (isSpace(c) || isDelimiter(c)) break
            if (c == '#'.code && hex(peek(1)) >= 0 && hex(peek(2)) >= 0) {
                out.write(hex(peek(1)) * 16 + hex(peek(2)))
                pos += 3
                continue
            }
            out.write(c)
            pos++
        }
        return PdfName(String(out.toByteArray(), Charsets.ISO_8859_1))
    }

    /** A literal string: balanced parentheses, escapes; raw line ends are kept as they are. */
    private fun readLiteralString(): PdfString {
        pos++
        val out = ByteArrayOutputStream()
        var nesting = 1
        while (pos < end) {
            var c = buf[pos++].toInt() and 0xff
            when (c) {
                '('.code -> nesting++
                ')'.code -> if (--nesting == 0) return PdfString(out.toByteArray())
                '\\'.code -> {
                    if (pos >= end) break
                    c = buf[pos++].toInt() and 0xff
                    when (c) {
                        'n'.code -> c = '\n'.code
                        'r'.code -> c = '\r'.code
                        't'.code -> c = '\t'.code
                        'b'.code -> c = 8
                        'f'.code -> c = 12
                        '\r'.code -> { // a line continuation: nothing
                            if (pos < end && buf[pos] == '\n'.code.toByte()) pos++
                            continue
                        }
                        '\n'.code -> continue
                        in '0'.code..'7'.code -> {
                            var v = c - '0'.code
                            for (i in 0 until 2) {
                                if (pos < end && buf[pos] in '0'.code.toByte()..'7'.code.toByte()) {
                                    v = v * 8 + (buf[pos++] - '0'.code.toByte())
                                } else break
                            }
                            c = v and 0xff
                        }
                        else -> {} // \( \) \\ and unknown escapes: the character itself
                    }
                }
            }
            out.write(c)
        }
        return PdfString(out.toByteArray()) // unterminated: what there is
    }

    private fun readHexString(): PdfString {
        pos++
        val out = ByteArrayOutputStream()
        var high = -1
        while (pos < end) {
            val c = buf[pos++].toInt() and 0xff
            if (c == '>'.code) break
            val v = hex(c)
            if (v < 0) continue // whitespace and garbage are skipped
            if (high < 0) high = v else { out.write(high * 16 + v); high = -1 }
        }
        if (high >= 0) out.write(high * 16) // an odd digit count: a final 0 is assumed
        return PdfString(out.toByteArray())
    }

    /** A number, or "num gen R". */
    private fun readNumberOrRef(): PdfObject {
        val start = pos
        val text = readNumberText()
        if (text.isNotEmpty() && text.all { isDigit(it.code) }) {
            val save = pos
            skipSpace()
            val gen = readUInt()
            if (gen != null) {
                skipSpace()
                if (pos < end && buf[pos] == 'R'.code.toByte() &&
                    (pos + 1 >= end || isSpace(buf[pos + 1].toInt() and 0xff) || isDelimiter(buf[pos + 1].toInt() and 0xff))) {
                    pos++
                    val num = text.toLongOrNull()
                    if (num != null && num <= Int.MAX_VALUE && gen <= Int.MAX_VALUE) return PdfRef(num.toInt(), gen.toInt())
                    return PdfNull
                }
            }
            pos = save
        }
        if (text.isEmpty()) { pos = start + 1; return PdfNull }
        return PdfNumber(normalizeNumber(text))
    }

    private fun readNumberText(): String {
        val sb = StringBuilder()
        while (pos < end) {
            val c = buf[pos].toInt() and 0xff
            if (isDigit(c) || c == '.'.code || c == '+'.code || c == '-'.code) { sb.append(c.toChar()); pos++ } else break
        }
        return sb.toString()
    }

    private fun readUInt(): Long? {
        val start = pos
        var v = 0L
        while (pos < end && isDigit(buf[pos].toInt() and 0xff)) {
            v = v * 10 + (buf[pos] - '0'.code.toByte())
            if (v > Int.MAX_VALUE) { pos = start; return null }
            pos++
        }
        return if (pos > start) v else null
    }

    /** A keyword (a content-stream operator, say) at [pos]; "" at a delimiter. */
    fun readWord(): String = readKeyword()

    private fun readKeyword(): String {
        val start = pos
        while (pos < end) {
            val c = buf[pos].toInt() and 0xff
            if (isSpace(c) || isDelimiter(c)) break
            pos++
        }
        return String(buf, start, pos - start, Charsets.ISO_8859_1)
    }

    fun skipSpace() {
        while (pos < end) {
            val c = buf[pos].toInt() and 0xff
            if (isSpace(c)) pos++
            else if (c == '%'.code) { // a comment, to the end of the line
                while (pos < end && buf[pos] != '\n'.code.toByte() && buf[pos] != '\r'.code.toByte()) pos++
            } else break
        }
    }

    fun startsWith(word: String) = regionMatches(pos, word.toByteArray(Charsets.ISO_8859_1))

    /** [word] as a whole keyword at [pos]. */
    private fun atKeyword(word: String): Boolean {
        if (!startsWith(word)) return false
        val c = peek(word.length)
        return c < 0 || isSpace(c) || isDelimiter(c)
    }

    private fun regionMatches(p: Int, word: ByteArray): Boolean {
        if (p < 0 || p + word.size > end) return false
        for (i in word.indices) if (buf[p + i] != word[i]) return false
        return true
    }

    private fun indexOf(word: ByteArray, from: Int): Int {
        var p = from
        while (p + word.size <= end) {
            if (buf[p] == word[0] && regionMatches(p, word)) return p
            p++
        }
        return -1
    }

    private fun peek(k: Int) = if (pos + k < end) buf[pos + k].toInt() and 0xff else -1

    companion object {
        const val MAX_DEPTH = 200
        const val MAX_ARRAY = 1_000_000
        private val ENDSTREAM = "endstream".toByteArray(Charsets.ISO_8859_1)

        fun isSpace(c: Int) = c == 0 || c == 9 || c == 10 || c == 12 || c == 13 || c == 32
        fun isDelimiter(c: Int) = c == '('.code || c == ')'.code || c == '<'.code || c == '>'.code ||
            c == '['.code || c == ']'.code || c == '{'.code || c == '}'.code || c == '/'.code || c == '%'.code
        fun isDigit(c: Int) = c in '0'.code..'9'.code
        fun hex(c: Int) = when (c) {
            in '0'.code..'9'.code -> c - '0'.code
            in 'a'.code..'f'.code -> c - 'a'.code + 10
            in 'A'.code..'F'.code -> c - 'A'.code + 10
            else -> -1
        }

        /**
         * "4." "-.5" "+3" are kept as they are; "--5" or "1.2.3" become what a
         * reader makes of them. One linear pass (this runs for every number).
         */
        fun normalizeNumber(text: String): String {
            var i = if (text.startsWith('+') || text.startsWith('-')) 1 else 0
            var digits = 0
            var dots = 0
            while (i < text.length) {
                val c = text[i]
                if (c in '0'..'9') digits++ else if (c == '.' && dots == 0) dots++ else break
                i++
            }
            if (i == text.length && digits > 0) return text
            // malformed: the sign of the leading run of signs, then the first digits[.digits]
            val neg = text.trimStart('+').startsWith('-')
            var p = 0
            while (p < text.length && (text[p] == '+' || text[p] == '-')) p++
            val start = p
            while (p < text.length && text[p] in '0'..'9') p++
            if (p < text.length && text[p] == '.') {
                p++
                while (p < text.length && text[p] in '0'..'9') p++
            }
            val num = text.substring(start, p)
            return (if (neg) "-" else "") + (if (num.any { it in '0'..'9' }) num else "0")
        }
    }
}

/** Writes objects in PDF syntax. */
object PdfWriter {
    fun write(obj: PdfObject, out: ByteArrayOutputStream) {
        when (obj) {
            PdfNull -> out.ascii("null")
            is PdfBool -> out.ascii(if (obj.value) "true" else "false")
            is PdfNumber -> out.ascii(obj.text)
            is PdfName -> writeName(obj.value, out)
            is PdfString -> { // hex: no escaping questions
                out.write('<'.code)
                for (b in obj.bytes) {
                    val v = b.toInt() and 0xff
                    out.write(HEX[v shr 4].code)
                    out.write(HEX[v and 15].code)
                }
                out.write('>'.code)
            }
            is PdfArray -> {
                out.write('['.code)
                obj.items.forEachIndexed { i, o -> if (i > 0) out.write(' '.code); write(o, out) }
                out.write(']'.code)
            }
            is PdfDict -> {
                out.ascii("<<")
                for ((k, v) in obj.map) {
                    writeName(k, out)
                    out.write(' '.code)
                    write(v, out)
                    out.write('\n'.code)
                }
                out.ascii(">>")
            }
            is PdfRef -> out.ascii("${obj.num} ${obj.gen} R")
            is PdfStream -> {
                write(obj.dict, out)
                out.ascii("\nstream\n")
                out.write(obj.data)
                out.ascii("\nendstream")
            }
        }
    }

    private fun writeName(name: String, out: ByteArrayOutputStream) {
        out.write('/'.code)
        for (ch in name) {
            val c = ch.code and 0xff
            if (c in 0x21..0x7e && c != '#'.code && !PdfParser.isDelimiter(c)) out.write(c)
            else { out.write('#'.code); out.write(HEX[c shr 4].code); out.write(HEX[c and 15].code) }
        }
    }

    private fun ByteArrayOutputStream.ascii(s: String) = write(s.toByteArray(Charsets.ISO_8859_1))
    private val HEX = "0123456789ABCDEF".toCharArray()
}
