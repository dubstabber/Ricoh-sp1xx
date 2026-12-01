package sp1xx.app.pdf

import java.io.ByteArrayOutputStream
import java.util.zip.DataFormatException
import java.util.zip.Inflater

/**
 * A PDF file in memory: its cross-reference (classic tables, xref streams,
 * hybrid files and incremental updates, or rebuilt by scanning the file
 * when it is broken) and its objects, also those in object streams.
 * Strings and streams are returned as stored: [decrypt] is applied to
 * object streams (whose contents are then plain) and nothing else.
 * [check] is called before each object is read and in loops over objects
 * (a long job's time limit: it may throw to stop, and then throws at every
 * call after).
 */
class PdfFile(val buf: ByteArray, private val check: (() -> Unit)? = null) {
    /** Where an object is: at [offset] in the file, or [index] in object stream [stream]. */
    class Entry(val num: Int, val gen: Int, val offset: Int = -1, val stream: Int = -1, val index: Int = -1) {
        val compressed get() = stream >= 0
    }

    val entries = HashMap<Int, Entry>()
    var trailer = PdfDict()
        private set
    var repaired = false
        private set

    /** Decrypts an object stream's data: set by [open] once the security handler is known. */
    private var decrypt: ((PdfStream, Int, Int) -> ByteArray)? = null

    /** Offset of "%PDF-": some files have junk before it, and offsets that count from it. */
    private val headerOffset = indexOf("%PDF-".bytes(), 0, minOf(buf.size, 1024)).coerceAtLeast(0)

    /**
     * Makes the objects in object streams readable, with [decrypt] for
     * encrypted files (an object stream is decrypted as a whole); after a
     * rebuild, finds them and the catalog. Call it once, before [load].
     */
    fun open(decrypt: ((PdfStream, Int, Int) -> ByteArray)?) {
        this.decrypt = decrypt
        clearObjStmCache()
        lengths.clear()
        if (!repaired) return
        // object streams in file order: a later definition of an object (an incremental
        // update) wins over an earlier one, compressed or not
        val streams = ArrayList<Entry>()
        val streamNums = HashSet<Int>()
        for (e in entries.values) {
            check?.invoke() // (outside orNull, which would take what it throws)
            if (e === FREE || e.compressed) continue
            val type = (orNull { objectAt(e) }?.obj as? PdfStream)?.dict?.name("Type") ?: continue
            if (type == "ObjStm") streams.add(e)
            if (type == "ObjStm" || type == "XRef") streamNums.add(e.num)
        }
        streams.sortBy { it.offset }
        fun position(e: Entry) = if (e.compressed) entries[e.stream]?.offset ?: -1 else e.offset
        for (s in streams) {
            objectStreamPairs(s.num).forEachIndexed { i, (num, _) ->
                if (num <= 0 || num > MAX_OBJECTS || num in streamNums) return@forEachIndexed
                val old = entries[num]
                if (old == null || old === FREE || position(old) < s.offset) entries[num] = Entry(num, 0, stream = s.num, index = i)
            }
        }
        if (trailer["Root"] == null) {
            for (e in entries.values) {
                check?.invoke()
                if (e === FREE) continue
                val o = orNull { load(e.num) } as? PdfDict ?: continue
                if (o.name("Type") == "Catalog") { trailer.map["Root"] = PdfRef(e.num, e.gen); break }
            }
        }
        if (trailer["Root"] == null) throw PdfException("no document catalog")
    }

    // ------------------------------------------------------------ xref

    /** xref sections (and /XRefStm streams) read, to stop /Prev loops. */
    private val seenSections = HashSet<Long>()

    /** Decoded xref stream bytes and table rows left for the whole chain (then a rebuild is cheaper). */
    private var xrefBudget = MAX_XREF_BYTES

    /** Reads the newest xref section and its /Prev chain; false if that fails (then the file is rebuilt). */
    private fun readXref(): Boolean {
        val sx = lastIndexOf("startxref".bytes(), maxOf(0, buf.size - 4096), buf.size) // pdfium's window
        if (sx < 0) return false
        val p = PdfParser(buf, sx + 9)
        p.skipSpace()
        var offset = (p.readObject() as? PdfNumber)?.long ?: return false
        var first = true
        while (offset >= 0) {
            if (!seenSections.add(offset)) break // a /Prev loop
            if (seenSections.size > MAX_SECTIONS) return false
            // any section that cannot be read: rebuild rather than lose objects
            val section = readSection(offset.toInt()) ?: readSection((offset + headerOffset).toInt()) ?: return false
            if (first) trailer = section
            else for ((k, v) in section.map) if (k !in trailer.map) trailer.map[k] = v // missing keys from older trailers
            first = false
            offset = (section["Prev"] as? PdfNumber)?.long ?: -1
        }
        // spot check: the catalog (or its object stream) must be where the xref says
        val root = trailer["Root"] as? PdfRef ?: return false
        val e = entries[root.num] ?: return false
        if (e === FREE) return false
        return if (e.compressed) (objectAt(entries[e.stream] ?: return false, strict = true)?.obj as? PdfStream) != null
        else objectAt(e, strict = true) != null
    }

    /** One xref section (table or stream) at [offset]: adds its entries (newer sections win), returns its trailer. */
    private fun readSection(offset: Int): PdfDict? {
        if (offset < 0 || offset >= buf.size) return null
        val p = PdfParser(buf, offset)
        p.skipSpace()
        if (!p.startsWith("xref")) return readXrefStream(offset)
        p.pos += 4
        val table = HashMap<Int, Entry>()
        val trailer = readTable(p, table) ?: return null
        // the table must point at real objects (as pdfium checks): its lowest one
        table.entries.filter { it.value !== FREE }.minByOrNull { it.key }?.let { if (objectAt(it.value, strict = true) == null) return null }
        // a hybrid file: the table's objects first; its xref stream adds the compressed
        // ones, which the table leaves out or marks free
        for ((num, e) in table) if (e !== FREE) entries.putIfAbsent(num, e)
        (trailer["XRefStm"] as? PdfNumber)?.long?.let { stm ->
            // its compressed objects would be lost: rebuild instead (readXref's caller)
            if (stm > 0 && seenSections.add(stm) && readXrefStream(stm.toInt()) == null &&
                (headerOffset == 0 || readXrefStream((stm + headerOffset).toInt()) == null))
                throw PdfException("the /XRefStm cannot be read")
        }
        for ((num, e) in table) entries.putIfAbsent(num, e)
        return trailer
    }

    /** A classic table after "xref", into [table]; returns the trailer. */
    private fun readTable(p: PdfParser, table: HashMap<Int, Entry>): PdfDict? {
        while (true) {
            p.skipSpace()
            if (p.startsWith("trailer")) {
                p.pos += 7
                return p.readObject() as? PdfDict
            }
            var start = (p.readObject() as? PdfNumber)?.long ?: return null
            p.skipSpace()
            val count = (p.readObject() as? PdfNumber)?.long ?: return null
            if (start < 0 || count < 0 || start + count > MAX_OBJECTS) return null
            xrefBudget -= count * 20
            if (xrefBudget < 0) throw PdfException("the cross-reference is too large")
            for (i in 0 until count) {
                p.skipSpace()
                val off = (p.readObject() as? PdfNumber)?.long ?: return null
                p.skipSpace()
                val gen = (p.readObject() as? PdfNumber)?.long ?: return null
                p.skipSpace()
                if (p.pos >= buf.size) return null
                val kind = buf[p.pos].toInt().toChar()
                p.pos++
                // "1 N" whose first entry is the free head of the list: a writer bug, the table starts at 0
                if (i == 0L && start == 1L && kind == 'f') start = 0
                val num = (start + i).toInt()
                if (num == 0) continue
                // 'f': deleted in this revision; an older section cannot bring it back. An 'n'
                // whose offset is past the file: found by its "num gen obj" ([objectAt])
                table[num] = if (kind == 'n' && off >= 1) Entry(num, gen.toInt(), offset = if (off < Int.MAX_VALUE) off.toInt() else -1)
                else FREE
            }
        }
    }

    /** An xref stream at [offset]; returns its dictionary (the trailer) or null. */
    private fun readXrefStream(offset: Int): PdfDict? {
        if (offset < 0 || offset >= buf.size) return null
        val obj = PdfParser(buf, offset, length = { ref -> resolveLength(ref) }, boundary = ::boundary).readIndirect() ?: return null
        val s = obj.obj as? PdfStream ?: return null
        val d = s.dict
        val w = (d["W"] as? PdfArray)?.items?.map { (it as? PdfNumber)?.int ?: -1 } ?: return null
        if (w.size < 3 || w.any { it < 0 || it > 8 }) return null
        val size = (d["Size"] as? PdfNumber)?.long ?: return null
        val index = (d["Index"] as? PdfArray)?.items?.map { (it as? PdfNumber)?.long ?: -1 } ?: listOf(0L, size)
        val data = decode(s) ?: return null
        xrefBudget -= data.size
        if (xrefBudget < 0) throw PdfException("the cross-reference is too large")
        val rowLen = w.sum()
        if (rowLen == 0) return d
        var row = 0
        var i = 0
        while (i + 1 < index.size) {
            val start = index[i]
            val count = index[i + 1]
            if (start < 0 || count < 0 || start + count > MAX_OBJECTS) return null
            for (k in 0 until count) {
                if ((row + 1) * rowLen > data.size) return d
                var at = row * rowLen
                val type = if (w[0] == 0) 1 else field(data, at, w[0]).toInt()
                at += w[0]
                val f2 = field(data, at, w[1])
                at += w[1]
                val f3 = if (w[2] == 0) 0 else field(data, at, w[2])
                row++
                val num = (start + k).toInt()
                if (num == 0 || num in entries) continue
                when (type) {
                    0 -> entries[num] = FREE
                    1 -> if (f2 >= 1) entries[num] = Entry(num, f3.toInt(), offset = if (f2 < Int.MAX_VALUE) f2.toInt() else -1)
                    2 -> if (f2 in 1 until Int.MAX_VALUE) entries[num] = Entry(num, 0, stream = f2.toInt(), index = f3.toInt())
                    // other types: ignored (as the spec says)
                }
            }
            i += 2
        }
        return d
    }

    private fun field(data: ByteArray, at: Int, width: Int): Long {
        var v = 0L
        for (i in 0 until width) v = (v shl 8) or (data[at + i].toLong() and 0xff)
        return v
    }

    /** Rebuilds the cross-reference by scanning the file for "num gen obj" (the last one wins). */
    private fun rebuild() {
        repaired = true
        entries.clear()
        trailer = PdfDict()
        var p = 0
        val trailers = ArrayList<Pair<Int, PdfDict>>() // with their offsets
        while (p < buf.size) {
            val c = buf[p].toInt() and 0xff
            if (PdfParser.isDigit(c) && (p == 0 || !PdfParser.isDigit(buf[p - 1].toInt() and 0xff))) {
                val header = objectHeader(p)
                if (header != null) {
                    check?.invoke()
                    if (entries.size >= MAX_OBJECTS) throw PdfException("too many objects")
                    entries[header.first] = Entry(header.first, header.second, offset = p)
                    // continue after the object: stream data may contain "n g obj" too
                    val parser = PdfParser(buf, p, length = { ref -> resolveLength(ref) }, boundary = ::boundary)
                    val after = orNull { parser.readIndirect(); parser.pos } ?: parser.pos
                    p = if (after != null && after > header.third) after else header.third
                    continue
                }
            } else if (c == 't'.code && regionMatches(p, "trailer".bytes())) {
                val parser = PdfParser(buf, p + 7)
                parser.skipSpace()
                if (parser.startsWith("<<")) {
                    orNull { parser.readObject() as? PdfDict }?.let { trailers.add(p to it) }
                    p = maxOf(p + 7, parser.pos) // past what was read: every byte is scanned once
                    continue
                }
            }
            p++
        }
        // xref streams' dictionaries are trailers too
        for (e in entries.values) {
            check?.invoke()
            val d = (orNull { objectAt(e) }?.obj as? PdfStream)?.dict ?: continue
            if (d.name("Type") == "XRef") trailers.add(e.offset to d)
        }
        trailers.sortBy { it.first } // file order: the last is the newest
        // the newest one with a catalog first; missing keys from the others, newest first
        val newest = trailers.lastOrNull { it.second["Root"] != null } ?: trailers.lastOrNull()
        if (newest != null) trailer = PdfDict(LinkedHashMap(newest.second.map))
        for ((_, t) in trailers.asReversed()) for ((k, v) in t.map) if (k !in trailer.map) trailer.map[k] = v
        for (k in listOf("Prev", "XRefStm", "Type", "W", "Index", "Filter", "DecodeParms", "Length")) trailer.map.remove(k)
    }

    /** "num gen obj" at [p]: (num, gen, position after it), or null. */
    private fun objectHeader(p: Int): Triple<Int, Int, Int>? {
        var q = p
        fun uint(): Long? {
            val s = q
            var v = 0L
            while (q < buf.size && PdfParser.isDigit(buf[q].toInt() and 0xff)) {
                v = v * 10 + (buf[q] - '0'.code.toByte()); q++
                if (v > Int.MAX_VALUE) return null
            }
            return if (q > s) v else null
        }
        fun spaces(): Boolean {
            val s = q
            while (q < buf.size && PdfParser.isSpace(buf[q].toInt() and 0xff)) q++
            return q > s
        }
        val num = uint() ?: return null
        if (!spaces()) return null
        val gen = uint() ?: return null
        if (!spaces()) return null
        if (!regionMatches(q, "obj".bytes())) return null
        q += 3
        if (q < buf.size && !(PdfParser.isSpace(buf[q].toInt() and 0xff) || PdfParser.isDelimiter(buf[q].toInt() and 0xff))) return null
        if (num == 0L || num > MAX_OBJECTS) return null
        return Triple(num.toInt(), gen.toInt(), q)
    }

    // --------------------------------------------------------- boundaries

    /** Sorted positions of "endstream", "endobj" and object headers. */
    private class Bounds(val endstreams: IntArray, val endobjs: IntArray, val headers: IntArray)

    private var bounds: Bounds? = null
    private var boundsFailed = false

    /** Found once, when a stream's /Length is wrong; null if there is no memory for it (never retried). */
    private fun bounds(): Bounds? {
        if (bounds == null && !boundsFailed) bounds = try {
            Bounds(positions("endstream".bytes()), positions("endobj".bytes()), headerPositions())
        } catch (_: OutOfMemoryError) {
            boundsFailed = true
            null
        }
        return bounds
    }

    private fun headerPositions(): IntArray {
        val out = IntList()
        for (p in buf.indices) if (headerStart(p) && objectHeader(p) != null) out.add(p)
        return out.toArray()
    }

    private fun headerStart(p: Int) =
        PdfParser.isDigit(buf[p].toInt() and 0xff) && (p == 0 || !PdfParser.isDigit(buf[p - 1].toInt() and 0xff))

    /**
     * Where the data of a stream starting at [dataStart] ends at the latest
     * when its /Length is wrong: the next "endstream", or the next "endobj"
     * or object header if one comes first (as pdfium reads it), so a stream
     * never runs into other objects; -1 if there is none.
     */
    private fun boundary(dataStart: Int): Int {
        val b = bounds() ?: return scanBoundary(dataStart)
        var best = -1
        for (k in intArrayOf(next(b.endstreams, dataStart), next(b.endobjs, dataStart), next(b.headers, dataStart + 1)))
            if (k >= 0 && (best < 0 || k < best)) best = k
        return best
    }

    /** [boundary] without the index: a forward scan (only after running out of memory for it). */
    private fun scanBoundary(dataStart: Int): Int {
        val endstream = "endstream".bytes()
        val endobj = "endobj".bytes()
        for (p in dataStart until buf.size) {
            if (buf[p] == 'e'.code.toByte() && (regionMatches(p, endstream) || regionMatches(p, endobj))) return p
            if (p > dataStart && headerStart(p) && objectHeader(p) != null) return p
        }
        return -1
    }

    /** The first value of sorted [a] at or after [from], or -1. */
    private fun next(a: IntArray, from: Int): Int {
        var lo = 0
        var hi = a.size
        while (lo < hi) {
            val mid = (lo + hi) ushr 1
            if (a[mid] < from) lo = mid + 1 else hi = mid
        }
        return if (lo < a.size) a[lo] else -1
    }

    private fun positions(word: ByteArray): IntArray {
        val out = IntList()
        var p = 0
        while (p + word.size <= buf.size) {
            if (buf[p] == word[0] && regionMatches(p, word)) { out.add(p); p += word.size } else p++
        }
        return out.toArray()
    }

    private class IntList {
        private var a = IntArray(64)
        private var n = 0
        fun add(v: Int) {
            if (n == a.size) a = a.copyOf(n * 2)
            a[n++] = v
        }
        fun toArray() = a.copyOf(n)
    }

    // ---------------------------------------------------------- objects

    /**
     * The indirect object an uncompressed [e] points at, checked against its
     * number; if its offset is wrong, the last object of that number in the
     * file (as a rebuild would find it), unless [strict].
     */
    fun objectAt(e: Entry, strict: Boolean = false): IndirectObject? {
        check?.invoke()
        if (e.compressed) return null
        if (e.offset >= 0) {
            parseAt(e.offset, e.num)?.let { return it }
            if (headerOffset != 0) parseAt(e.offset + headerOffset, e.num)?.let { return it }
        }
        if (strict) return null
        val at = lastHeaders()?.get(e.num) ?: return null
        if (e.offset >= 0 && (at == e.offset || at == e.offset + headerOffset)) return null
        return parseAt(at, e.num)
    }

    private fun parseAt(off: Int, num: Int): IndirectObject? {
        if (off < 0 || off >= buf.size) return null
        val o = orNull { PdfParser(buf, off, length = ::resolveLength, boundary = ::boundary).readIndirect(num) }
        return if (o != null && o.num == num) o else null
    }

    private var lastHeaderMap: HashMap<Int, Int>? = null

    /** The position of the last "num gen obj" of each number (only built when an xref offset is wrong). */
    private fun lastHeaders(): Map<Int, Int>? {
        lastHeaderMap?.let { return it }
        val b = bounds() ?: return null
        val m = HashMap<Int, Int>()
        for (p in b.headers) objectHeader(p)?.let { m[it.first] = p } // file order: the last one wins
        lastHeaderMap = m
        return m
    }

    /** Object [num] as stored (its strings not decrypted), or null if missing. */
    fun load(num: Int): PdfObject? {
        val e = entries[num] ?: return null
        if (e === FREE) return null
        if (!e.compressed) return objectAt(e)?.obj
        val i = objStm(e.stream)?.indexOf(num, e.index) ?: -1
        return if (i < 0) null else objectInStream(e.stream, i)
    }

    fun resolve(o: PdfObject?, depth: Int = 0): PdfObject? =
        if (o is PdfRef && depth < 32) resolve(load(o.num), depth + 1) else o

    private var lengthDepth = 0
    private val lengths = HashMap<Int, Long?>() // resolved /Length objects, failures included

    /** An indirect /Length (only plain integers: they are never encrypted), read once. */
    private fun resolveLength(ref: PdfRef): Long? {
        if (lengths.containsKey(ref.num)) return lengths[ref.num]
        val v = lengthOf(ref.num)
        lengths[ref.num] = v
        return v
    }

    /** The integer object [num], read without parsing anything else (a stream or array there is no length). */
    private fun lengthOf(num: Int): Long? {
        val e = entries[num] ?: return null
        if (e === FREE) return null
        if (!e.compressed) {
            for (off in if (headerOffset == 0) listOf(e.offset) else listOf(e.offset, e.offset + headerOffset)) {
                if (off < 0 || off >= buf.size) continue
                val p = PdfParser(buf, off)
                p.skipSpace()
                val h = (if (p.pos < buf.size) objectHeader(p.pos) else null) ?: continue
                if (h.first == num) return numberAt(buf, h.third, buf.size)
            }
            return null
        }
        if (lengthDepth > 1) return null // an object stream whose /Length is in an object stream...
        lengthDepth++
        try {
            val s = objStm(e.stream) ?: return null
            val i = s.indexOf(num, e.index)
            if (i < 0) return null
            val off = s.first.toLong() + s.pairs[i].second
            return if (off in 0 until s.data.size) numberAt(s.data, off.toInt(), s.data.size) else null
        } finally {
            lengthDepth--
        }
    }

    private fun numberAt(data: ByteArray, at: Int, end: Int): Long? {
        val p = PdfParser(data, at, end)
        p.skipSpace()
        if (p.pos >= end) return null
        val c = data[p.pos].toInt() and 0xff
        if (!(PdfParser.isDigit(c) || c == '+'.code || c == '-'.code || c == '.'.code)) return null
        return (orNull { p.readObject() } as? PdfNumber)?.long
    }

    // ---------------------------------------------------- object streams

    private class ObjStm(val num: Int, val pairs: List<Pair<Int, Int>>, val data: ByteArray, val first: Int) {
        private var index: LongArray? = null // (number << 32 | position) of every pair, sorted

        /**
         * Where object [num] is in [pairs]: at [hint] (its xref entry's index)
         * if it is there, else its first pair; -1 if it has none. (A table of
         * the pairs is made once: a damaged file may ask for many numbers.)
         */
        fun indexOf(num: Int, hint: Int): Int {
            if (hint in pairs.indices && pairs[hint].first == num) return hint
            val ix = index ?: LongArray(pairs.size) { (pairs[it].first.toLong() shl 32) or it.toLong() }
                .also { it.sort(); index = it }
            // the first entry of [num]: its lowest position
            var lo = 0
            var hi = ix.size
            val key = num.toLong() shl 32
            while (lo < hi) {
                val mid = (lo + hi) ushr 1
                if (ix[mid] < key) lo = mid + 1 else hi = mid
            }
            return if (lo < ix.size && (ix[lo] shr 32) == num.toLong()) (ix[lo] and 0xffffffffL).toInt() else -1
        }
    }

    private val objStmCache = LinkedHashMap<Int, ObjStm>(16, 0.75f, true)
    private var objStmCacheBytes = 0L
    private var objStmDepth = 0

    private val badObjStms = HashSet<Int>() // object streams that could not be read

    private fun clearObjStmCache() {
        objStmCache.clear()
        objStmCacheBytes = 0
        badObjStms.clear()
    }

    private fun objStm(num: Int): ObjStm? {
        objStmCache[num]?.let { return it }
        if (num in badObjStms) return null
        if (objStmDepth > 2) return null // an object stream whose /Length is in another object stream...
        val outermost = objStmDepth == 0 && lengthDepth == 0 // (a failure caused by nesting is not final)
        objStmDepth++
        var result: ObjStm? = null
        try {
            val e = entries[num] ?: return null
            val ind = objectAt(e) ?: return null
            val s = ind.obj as? PdfStream ?: return null
            if (s.dict.name("Type") != "ObjStm") return null
            val plain = PdfStream(s.dict, decrypt?.invoke(s, ind.num, ind.gen) ?: s.data)
            val data = decode(plain) ?: return null
            val n = (s.dict["N"] as? PdfNumber)?.int ?: return null
            val first = (s.dict["First"] as? PdfNumber)?.int ?: return null
            if (n < 0 || n > MAX_OBJECTS || first < 0 || first > data.size) return null
            val p = PdfParser(data, 0, end = first)
            val count = minOf(n, first / 4 + 1) // each pair takes 4 bytes at least ("1 2 ")
            val pairs = ArrayList<Pair<Int, Int>>(count)
            for (i in 0 until count) {
                val objNum = (orNull { p.readObject() } as? PdfNumber)?.int ?: break
                val off = (orNull { p.readObject() } as? PdfNumber)?.int ?: break
                pairs.add(objNum to off)
            }
            val o = ObjStm(num, pairs, data, first)
            objStmCache[num] = o
            objStmCacheBytes += data.size + pairs.size * 16L
            while (objStmCacheBytes > MAX_OBJSTM_CACHE && objStmCache.size > 1) { // keep the newest
                val oldest = objStmCache.keys.first()
                objStmCache.remove(oldest)?.let { objStmCacheBytes -= it.data.size + it.pairs.size * 16L }
            }
            result = o
            return o
        } finally {
            objStmDepth--
            if (result == null && outermost) badObjStms.add(num)
        }
    }

    /** (object number, offset) pairs of object stream [num]. */
    fun objectStreamPairs(num: Int): List<Pair<Int, Int>> = objStm(num)?.pairs ?: emptyList()

    /** The [i]th object of object stream [num]. */
    fun objectInStream(num: Int, i: Int): PdfObject? {
        val s = objStm(num) ?: return null
        val off = s.first.toLong() + s.pairs[i].second
        if (off < 0 || off >= s.data.size) return null
        return orNull { PdfParser(s.data, off.toInt()).readObject() }
    }

    // ------------------------------------------------------------ filters

    /**
     * Undoes a stream's filters (Flate and LZW with predictors, ASCIIHex,
     * ASCII85, RunLength); null if it has another one, or cannot.
     */
    fun decode(s: PdfStream): ByteArray? {
        val filters = when (val f = resolve(s.dict["Filter"])) {
            null -> emptyList()
            is PdfName -> listOf(f.value)
            is PdfArray -> f.items.map { (resolve(it) as? PdfName)?.value ?: return null }
            else -> return null
        }
        val parms = when (val d = resolve(s.dict["DecodeParms"])) {
            is PdfDict -> listOf(d)
            is PdfArray -> d.items.map { resolve(it) as? PdfDict }
            else -> emptyList()
        }
        var data = s.data
        for ((i, f) in filters.withIndex()) {
            val parm = parms.getOrNull(i)
            data = when (f) {
                "FlateDecode", "Fl" -> inflate(data) ?: return null
                "LZWDecode", "LZW" -> lzw(data, (parm?.get("EarlyChange") as? PdfNumber)?.int ?: 1) ?: return null
                "ASCIIHexDecode", "AHx" -> asciiHex(data)
                "ASCII85Decode", "A85" -> ascii85(data) ?: return null
                "RunLengthDecode", "RL" -> runLength(data)
                "Crypt" -> data // handled by the decryption already
                else -> return null
            }
            if (parm != null && f in PREDICTED) data = unpredict(data, parm) ?: return null
        }
        return data
    }

    /** LZW as PDF has it: 9-12 bit codes, 256 clear, 257 end; [early] 1: the width grows one code early. */
    private fun lzw(data: ByteArray, early: Int): ByteArray? {
        val prefix = IntArray(4096)
        val suffix = ByteArray(4096)
        val first = ByteArray(4096)
        val length = IntArray(4096)
        for (c in 0 until 256) { prefix[c] = -1; suffix[c] = c.toByte(); first[c] = c.toByte(); length[c] = 1 }
        val out = ByteArrayOutputStream(minOf(maxOf(64, data.size * 3), 1 shl 20))
        val tmp = ByteArray(4096)
        fun emit(code: Int) {
            var c = code
            var n = length[code]
            while (c >= 0 && n > 0) { tmp[--n] = suffix[c]; c = prefix[c] }
            out.write(tmp, 0, length[code])
        }
        var bitBuf = 0L
        var bitCount = 0
        var p = 0
        var width = 9
        var next = 258
        var prev = -1
        while (true) {
            while (bitCount < width && p < data.size) { bitBuf = (bitBuf shl 8) or (data[p++].toLong() and 0xff); bitCount += 8 }
            if (bitCount < width) break
            val code = ((bitBuf shr (bitCount - width)) and ((1L shl width) - 1)).toInt()
            bitCount -= width
            when {
                code == 256 -> { width = 9; next = 258; prev = -1; continue }
                code == 257 -> break
                prev < 0 -> { if (code > 255) break; emit(code); prev = code; continue }
                code > next || next >= 4096 && code == next -> break // damaged: keep what decoded
            }
            val newFirst = if (code < next) first[code] else first[prev]
            if (next < 4096) {
                prefix[next] = prev
                suffix[next] = newFirst
                first[next] = first[prev]
                length[next] = length[prev] + 1
                next++
            }
            emit(code)
            if (out.size() > MAX_INFLATED) throw PdfException("a stream is too large when decompressed")
            prev = code
            if (next + early >= (1 shl width) && width < 12) width++
        }
        return out.toByteArray()
    }

    private fun asciiHex(data: ByteArray): ByteArray {
        val out = ByteArrayOutputStream(data.size / 2 + 1)
        var high = -1
        for (b in data) {
            val c = b.toInt() and 0xff
            if (c == '>'.code) break
            val v = PdfParser.hex(c)
            if (v < 0) continue
            if (high < 0) high = v else { out.write(high * 16 + v); high = -1 }
        }
        if (high >= 0) out.write(high * 16)
        return out.toByteArray()
    }

    private fun ascii85(data: ByteArray): ByteArray? {
        val out = ByteArrayOutputStream(data.size)
        val group = IntArray(5)
        var n = 0
        for (b in data) {
            val c = b.toInt() and 0xff
            if (c == '~'.code) break
            if (PdfParser.isSpace(c)) continue
            if (c == 'z'.code && n == 0) { repeat(4) { out.write(0) }; continue }
            if (c < '!'.code || c > 'u'.code) return null
            group[n++] = c - '!'.code
            if (n == 5) {
                var v = 0L
                for (d in group) v = v * 85 + d
                for (sh in intArrayOf(24, 16, 8, 0)) out.write(((v shr sh) and 0xff).toInt())
                n = 0
            }
        }
        if (n > 1) { // a last group of n characters: n - 1 bytes
            for (k in n until 5) group[k] = 84
            var v = 0L
            for (d in group) v = v * 85 + d
            for (k in 0 until n - 1) out.write(((v shr (24 - 8 * k)) and 0xff).toInt())
        }
        return out.toByteArray()
    }

    private fun runLength(data: ByteArray): ByteArray {
        val out = ByteArrayOutputStream(data.size * 2)
        var p = 0
        while (p < data.size) {
            val l = data[p++].toInt() and 0xff
            when {
                l == 128 -> break
                l < 128 -> { val n = minOf(l + 1, data.size - p); out.write(data, p, n); p += n }
                p < data.size -> { val b = data[p++].toInt(); repeat(257 - l) { out.write(b) } }
            }
            if (out.size() > MAX_INFLATED) throw PdfException("a stream is too large when decompressed")
        }
        return out.toByteArray()
    }

    private fun inflate(data: ByteArray): ByteArray? {
        val inf = Inflater()
        try {
            inf.setInput(data)
            val out = ByteArrayOutputStream(minOf(maxOf(64, data.size * 3), 1 shl 20))
            val chunk = ByteArray(65536)
            while (!inf.finished()) {
                val n = try { inf.inflate(chunk) } catch (_: DataFormatException) { break } // keep what decoded
                if (n == 0 && (inf.needsInput() || inf.needsDictionary())) break
                out.write(chunk, 0, n)
                if (out.size() > MAX_INFLATED) throw PdfException("a stream is too large when decompressed")
            }
            return out.toByteArray()
        } finally {
            inf.end()
        }
    }

    /** PNG predictors (10-15) and TIFF predictor 2, 8 bits per component. */
    private fun unpredict(data: ByteArray, parms: PdfDict): ByteArray? {
        val predictor = (parms["Predictor"] as? PdfNumber)?.int ?: 1
        if (predictor <= 1) return data
        val colors = (parms["Colors"] as? PdfNumber)?.int ?: 1
        val bpc = (parms["BitsPerComponent"] as? PdfNumber)?.int ?: 8
        val columns = (parms["Columns"] as? PdfNumber)?.int ?: 1
        if (colors !in 1..32 || bpc !in listOf(1, 2, 4, 8, 16) || columns !in 1..1_000_000) return null
        val bpp = maxOf(1, colors * bpc / 8)
        val rowLen = (colors * bpc * columns + 7) / 8
        if (predictor == 2) {
            if (bpc != 8) return null
            val out = data.copyOf()
            var r = 0
            while (r + rowLen <= out.size) {
                for (i in bpp until rowLen) out[r + i] = (out[r + i] + out[r + i - bpp]).toByte()
                r += rowLen
            }
            return out
        }
        val out = ByteArrayOutputStream(data.size)
        val bufLen = minOf(rowLen, data.size) // only the last row can be shorter; its missing bytes are never used
        val prev = ByteArray(bufLen)
        val cur = ByteArray(bufLen)
        var p = 0
        while (p < data.size) {
            val type = data[p++].toInt() and 0xff
            val n = minOf(rowLen, data.size - p)
            System.arraycopy(data, p, cur, 0, n)
            p += n
            for (i in 0 until n) {
                val a = if (i >= bpp) cur[i - bpp].toInt() and 0xff else 0
                val b = prev[i].toInt() and 0xff
                val c = if (i >= bpp) prev[i - bpp].toInt() and 0xff else 0
                val x = cur[i].toInt() and 0xff
                cur[i] = when (type) {
                    0 -> x
                    1 -> x + a
                    2 -> x + b
                    3 -> x + (a + b) / 2
                    4 -> {
                        val pa = Math.abs(b - c)
                        val pb = Math.abs(a - c)
                        val pc = Math.abs(a + b - 2 * c)
                        x + if (pa <= pb && pa <= pc) a else if (pb <= pc) b else c
                    }
                    else -> return null
                }.toByte()
            }
            out.write(cur, 0, n)
            System.arraycopy(cur, 0, prev, 0, n)
        }
        return out.toByteArray()
    }

    // ------------------------------------------------------------ bytes

    /** [block]'s value, or null if it throws an Exception (an Error, such as OutOfMemoryError, goes up). */
    private inline fun <T> orNull(block: () -> T): T? = try { block() } catch (_: Exception) { null }

    private fun String.bytes() = toByteArray(Charsets.ISO_8859_1)

    private fun regionMatches(p: Int, word: ByteArray): Boolean {
        if (p < 0 || p + word.size > buf.size) return false
        for (i in word.indices) if (buf[p + i] != word[i]) return false
        return true
    }

    private fun indexOf(word: ByteArray, from: Int, to: Int): Int {
        var p = from
        while (p + word.size <= to) {
            if (regionMatches(p, word)) return p
            p++
        }
        return -1
    }

    private fun lastIndexOf(word: ByteArray, from: Int, to: Int): Int {
        var p = to - word.size
        while (p >= from) {
            if (regionMatches(p, word)) return p
            p--
        }
        return -1
    }

    // Last in the class: Kotlin runs initializers in order, and reading the xref uses every field above.
    init {
        if (buf.size > MAX_FILE) throw PdfException("the file is too large")
        val ok = try { readXref() } catch (_: Exception) { false } // an OutOfMemoryError goes up: the file is too large
        if (!ok || trailer["Root"] == null) rebuild()
    }

    companion object {
        const val MAX_FILE = 256 shl 20       // read into memory
        const val MAX_OBJECTS = 8_000_000L
        const val MAX_SECTIONS = 1024         // xref sections in a /Prev chain
        const val MAX_XREF_BYTES = 64L shl 20 // decoded xref data of the whole chain
        const val MAX_INFLATED = 64 shl 20    // one xref or object stream, decompressed
        const val MAX_OBJSTM_CACHE = 32L shl 20
        private val PREDICTED = setOf("FlateDecode", "Fl", "LZWDecode", "LZW")
        val FREE = Entry(0, 65535)
    }
}
