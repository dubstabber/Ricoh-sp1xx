package sp1xx.app.pdf

import java.io.BufferedOutputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.util.Locale

/**
 * Writes a PDF anew: every object as a plain indirect object (object
 * streams unpacked; xref and object streams and the linearization
 * dictionary left out), a new cross-reference table, the trailer kept. Used to write decrypted and bolded copies.
 */
internal object PdfCopy {
    /** The copy does not fit in the free storage. */
    class NoSpace : IOException("not enough free storage")

    /**
     * Writes [pdf] to [output]. Each object goes through [transform] (its
     * number, the generation it was written with, the object as stored, and
     * whether it came from an object stream): the object to write, or null
     * to leave it out. [extra] objects are added. Streams get a direct, exact
     * /Length. Throws [PdfException] when overlapping objects of a damaged
     * file would make the copy grow without end, [NoSpace] when it would not
     * fit.
     */
    fun write(
        pdf: PdfFile,
        output: File,
        extra: Map<Int, PdfObject> = emptyMap(),
        transform: (num: Int, gen: Int, obj: PdfObject, compressed: Boolean) -> PdfObject?,
    ) {
        val part = File(output.path + ".part")
        val runaway = pdf.buf.size * 16L + (64L shl 20) + extra.values.sumOf { (it as? PdfStream)?.data?.size?.toLong() ?: 256L }
        val room = (output.absoluteFile.parentFile?.usableSpace ?: 0L) - (16L shl 20)
        try {
            // the objects written: numbers, offsets and generations, sorted by number at the end
            var wNum = IntArray(1024)
            var wOff = LongArray(1024)
            var wGen = IntArray(1024)
            var count = 0
            var pos = 0L
            BufferedOutputStream(FileOutputStream(part), 1 shl 16).use { os ->
                fun put(b: ByteArray) {
                    if (pos + b.size > runaway) throw PdfException("the PDF's objects overlap; it is too large to copy")
                    if (pos + b.size > room) throw NoSpace()
                    os.write(b)
                    pos += b.size
                }
                fun putObject(num: Int, gen: Int, o: PdfObject) {
                    val obj = if (o is PdfStream) withLength(o) else o
                    if (count == wNum.size) {
                        wNum = wNum.copyOf(count * 2)
                        wOff = wOff.copyOf(count * 2)
                        wGen = wGen.copyOf(count * 2)
                    }
                    wNum[count] = num
                    wOff[count] = pos
                    wGen[count] = gen
                    count++
                    val bo = ByteArrayOutputStream(if (obj is PdfStream) obj.data.size + 256 else 256)
                    bo.write("$num $gen obj\n".toByteArray(Charsets.ISO_8859_1))
                    PdfWriter.write(obj, bo)
                    bo.write("\nendobj\n".toByteArray(Charsets.ISO_8859_1))
                    put(bo.toByteArray())
                }
                put("%PDF-${version(pdf.buf)}\n%âãÏÓ\n".toByteArray(Charsets.ISO_8859_1))
                // plain objects first, then each object stream's members together (decoded once)
                val order = pdf.entries.keys.sortedWith(compareBy({ pdf.entries[it]?.stream ?: -1 },
                    { pdf.entries[it]?.index ?: 0 }, { it }))
                for (num in order) {
                    if (num in extra) continue
                    val e = pdf.entries[num] ?: continue
                    if (e === PdfFile.FREE) continue
                    val stored: PdfObject
                    val gen: Int
                    if (e.compressed) {
                        stored = pdf.load(num) ?: continue
                        gen = 0
                    } else {
                        val ind = pdf.objectAt(e) ?: continue
                        stored = ind.obj
                        gen = ind.gen // (an encryption key uses the generation the object was written with)
                    }
                    if (stored is PdfStream && stored.dict.name("Type").let { it == "XRef" || it == "ObjStm" }) continue
                    if (stored is PdfDict && stored["Linearized"] != null) continue // its offsets no longer hold
                    val obj = transform(num, gen, stored, e.compressed) ?: continue
                    // written as the xref had it (what references use), in an entry's five digits
                    putObject(num, (if (e.compressed) 0 else e.gen).coerceIn(0, 65535), obj)
                }
                for ((num, obj) in extra.toSortedMap()) putObject(num, 0, obj)
                // the table: numbers not written are listed as free (a reference to one is null,
                // as it was in the original); one subsection per run where numbering is very sparse
                val xref = pos
                // (number << 32 | index): sorting these sorts by number (numbers are unique)
                val keys = LongArray(count) { (wNum[it].toLong() shl 32) or it.toLong() }
                keys.sort()
                val nums = IntArray(count) { (keys[it] ushr 32).toInt() }
                val max = nums.lastOrNull() ?: 0
                fun line(ix: Int) = String.format(Locale.ROOT, "%010d %05d n \n", wOff[ix], wGen[ix]) // ASCII digits in every locale
                if (max + 1L <= count * 4L + 65536) {
                    // free entries form a list: 0 -> the first free number -> ... -> 0
                    val at = IntArray(max + 1) { -1 } // number -> index into keys
                    for (k in nums.indices) at[nums[k]] = k
                    val next = IntArray(max + 1)
                    var head = 0
                    for (n in max downTo 1) if (at[n] < 0) { next[n] = head; head = n }
                    put("xref\n0 ${max + 1}\n".toByteArray(Charsets.ISO_8859_1))
                    var n = 0
                    while (n <= max) { // in pieces: there may be a million objects
                        val sb = StringBuilder()
                        val stop = minOf(max, n + 4095)
                        for (m in n..stop) sb.append(when {
                            m == 0 -> String.format(Locale.ROOT, "%010d 65535 f \n", head)
                            at[m] >= 0 -> line(keys[at[m]].toInt())
                            else -> String.format(Locale.ROOT, "%010d 00000 f \n", next[m])
                        })
                        put(sb.toString().toByteArray(Charsets.ISO_8859_1))
                        n = stop + 1
                    }
                } else {
                    put("xref\n0 1\n0000000000 65535 f \n".toByteArray(Charsets.ISO_8859_1))
                    var i = 0
                    while (i < nums.size) {
                        var j = i
                        while (j + 1 < nums.size && nums[j + 1] == nums[j] + 1) j++
                        put("${nums[i]} ${j - i + 1}\n".toByteArray(Charsets.ISO_8859_1))
                        var k = i
                        while (k <= j) {
                            val sb = StringBuilder()
                            val stop = minOf(j, k + 4095)
                            for (m in k..stop) sb.append(line(keys[m].toInt()))
                            put(sb.toString().toByteArray(Charsets.ISO_8859_1))
                            k = stop + 1
                        }
                        i = j + 1
                    }
                }
                val t = PdfDict()
                t.map["Size"] = PdfNumber.of(max + 1L)
                for ((k, v) in pdf.trailer.map) if (k !in DROPPED_TRAILER_KEYS) t.map[k] = v
                val bo = ByteArrayOutputStream()
                bo.write("trailer\n".toByteArray(Charsets.ISO_8859_1))
                PdfWriter.write(t, bo)
                bo.write("\nstartxref\n$xref\n%%EOF\n".toByteArray(Charsets.ISO_8859_1))
                put(bo.toByteArray())
            }
            if (!part.renameTo(output)) throw IOException("cannot write ${output.name}")
        } finally {
            part.delete()
        }
    }

    /** [s] with /Length set to its data's size (directly). */
    private fun withLength(s: PdfStream): PdfStream {
        val l = s.dict["Length"]
        if (l is PdfNumber && l.long == s.data.size.toLong()) return s
        val d = PdfDict(LinkedHashMap(s.dict.map))
        d.map["Length"] = PdfNumber.of(s.data.size.toLong())
        return PdfStream(d, s.data)
    }

    /** "1.7" from the header, or 1.7 if it is unreadable. */
    private fun version(buf: ByteArray): String {
        val head = String(buf, 0, minOf(buf.size, 1024), Charsets.ISO_8859_1)
        return Regex("%PDF-(\\d\\.\\d)").find(head)?.groupValues?.get(1) ?: "1.7"
    }

    /** The highest object number in use (for adding objects). */
    fun maxObjectNumber(pdf: PdfFile): Int = pdf.entries.keys.maxOrNull() ?: 0

    private val DROPPED_TRAILER_KEYS = setOf("Size", "Encrypt", "Prev", "XRefStm", "Type", "W", "Index",
        "Filter", "DecodeParms", "Length")
}
