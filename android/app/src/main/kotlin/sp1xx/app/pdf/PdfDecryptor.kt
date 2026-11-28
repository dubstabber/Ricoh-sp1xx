package sp1xx.app.pdf

import java.io.BufferedOutputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.security.GeneralSecurityException
import java.util.Locale
import java.util.zip.DataFormatException
import java.util.zip.Inflater

/**
 * Writes a decrypted copy of a password-protected PDF, for Android versions
 * whose PDF renderer takes no password. The copy has every object as a
 * plain indirect object (object streams unpacked), a new cross-reference
 * table and no /Encrypt; content streams keep their compression.
 */
object PdfDecryptor {
    sealed class Result {
        object Decrypted : Result()
        object WrongPassword : Result()

        /**
         * [noPasswordHelps]: not a password matter (certificate encryption,
         * say); [encrypted]: the file has an encryption dictionary (else it
         * is damaged, too large, or not encrypted at all).
         */
        class Unsupported(val reason: String, val noPasswordHelps: Boolean, val encrypted: Boolean = false) : Result()
    }

    /** Checks [password] (user or owner) and writes the decrypted [input] to [output]. */
    fun decrypt(input: File, password: String, output: File): Result {
        // too large for us is not too large for Android's renderer: a password may still help there
        if (input.length() > MAX_INPUT) return Result.Unsupported("The PDF is too large to decrypt here.", false)
        return try {
            decrypt(input.readBytes(), password, output)
        } catch (_: OutOfMemoryError) {
            Result.Unsupported("The PDF is too large to decrypt here.", false)
        }
    }

    fun decrypt(buf: ByteArray, password: String, output: File): Result {
        val pdf = try {
            PdfFile(buf)
        } catch (e: PdfException) {
            return Result.Unsupported("The PDF is damaged (${e.message}).", false)
        }
        val encRef = pdf.trailer["Encrypt"]
            ?: return Result.Unsupported("The PDF is not encrypted, but it cannot be opened.", true)
        val enc = pdf.resolve(encRef) as? PdfDict
            ?: return Result.Unsupported("The PDF's encryption dictionary is missing.", false, encrypted = true)
        val ids = pdf.resolve(pdf.trailer["ID"]) as? PdfArray
        val id0 = (pdf.resolve(ids?.items?.firstOrNull()) as? PdfString)?.bytes ?: ByteArray(0)
        try {
            val sec = try {
                StandardSecurity.read(enc, id0) { pdf.resolve(it) } // never encrypted themselves
            } catch (e: UnsupportedEncryption) {
                return Result.Unsupported(e.message ?: "Unsupported encryption.", e.noPasswordHelps, encrypted = true)
            }
            if (!sec.authenticate(password)) return Result.WrongPassword
            // what the password check cannot tell, a Flate stream decrypted both ways does
            if (sec.shortV4Key) sec.padShortKey = inflatesWith(pdf, sec, default = false) { sec.padShortKey = it }
            if (sec.unspecifiedDefault) sec.unspecifiedIsRc4 = inflatesWith(pdf, sec, default = true) { sec.unspecifiedIsRc4 = it }
            pdf.open { s, num, gen -> sec.decryptStream(s, num, gen, cryptFilter(s)) }
            val root = pdf.resolve(pdf.trailer["Root"]) as? PdfDict
            val catalogMetadata = (root?.get("Metadata") as? PdfRef)?.num
            write(pdf, sec, (encRef as? PdfRef)?.num, catalogMetadata, output)
        } catch (e: PdfException) {
            return Result.Unsupported("The PDF is damaged (${e.message}).", false, encrypted = true)
        } catch (_: NoSpace) {
            return Result.Unsupported(NO_SPACE, true, encrypted = true)
        } catch (e: IOException) { // writing the copy (a full disk)
            return Result.Unsupported("$NO_SPACE (${e.message})", true, encrypted = true)
        } catch (_: GeneralSecurityException) { // a key or cipher Java refuses: no password changes that
            return Result.Unsupported("This PDF's encryption cannot be decrypted here.", true, encrypted = true)
        }
        return Result.Decrypted
    }

    private class NoSpace : IOException("not enough free storage")

    private const val NO_SPACE = "There is not enough free storage to decrypt this PDF. Free some space and try again."

    private fun write(pdf: PdfFile, sec: StandardSecurity, encryptNum: Int?, catalogMetadata: Int?, output: File) {
        val part = File(output.path + ".part")
        // overlapping objects of a damaged file must not grow without end...
        val runaway = pdf.buf.size * 16L + (64L shl 20)
        // ...nor fill the device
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
                    if (pos + b.size > runaway) throw PdfException("the PDF's objects overlap; it is too large to decrypt")
                    if (pos + b.size > room) throw NoSpace()
                    os.write(b)
                    pos += b.size
                }
                put("%PDF-${version(pdf.buf)}\n%âãÏÓ\n".toByteArray(Charsets.ISO_8859_1))
                // plain objects first, then each object stream's members together (decoded once)
                val order = pdf.entries.keys.sortedWith(compareBy({ pdf.entries[it]?.stream ?: -1 },
                    { pdf.entries[it]?.index ?: 0 }, { it }))
                for (num in order) {
                    if (num == encryptNum) continue
                    val e = pdf.entries[num] ?: continue
                    if (e === PdfFile.FREE) continue
                    val obj: PdfObject
                    val gen: Int
                    if (e.compressed) {
                        // strings in object streams are not encrypted themselves (the stream was)
                        obj = pdf.load(num) ?: continue
                        gen = 0
                    } else {
                        val ind = pdf.objectAt(e) ?: continue
                        gen = ind.gen // the key uses the generation the object was written with
                        obj = decryptObject(ind.obj, num, gen, sec, 0, num == catalogMetadata)
                    }
                    if (obj is PdfStream && obj.dict.name("Type").let { it == "XRef" || it == "ObjStm" }) continue
                    // written as the xref had it (what references use), in an entry's five digits
                    val outGen = (if (e.compressed) 0 else e.gen).coerceIn(0, 65535)
                    if (count == wNum.size) {
                        wNum = wNum.copyOf(count * 2)
                        wOff = wOff.copyOf(count * 2)
                        wGen = wGen.copyOf(count * 2)
                    }
                    wNum[count] = num
                    wOff[count] = pos
                    wGen[count] = outGen
                    count++
                    val bo = ByteArrayOutputStream(if (obj is PdfStream) obj.data.size + 256 else 256)
                    bo.write("$num $outGen obj\n".toByteArray(Charsets.ISO_8859_1))
                    PdfWriter.write(obj, bo)
                    bo.write("\nendobj\n".toByteArray(Charsets.ISO_8859_1))
                    put(bo.toByteArray())
                }
                // the table: the free head, then one subsection per run of numbers
                val xref = pos
                put("xref\n0 1\n0000000000 65535 f \n".toByteArray(Charsets.ISO_8859_1))
                // (number << 32 | index): sorting these sorts by number (numbers are unique)
                val keys = LongArray(count) { (wNum[it].toLong() shl 32) or it.toLong() }
                keys.sort()
                val nums = IntArray(count) { (keys[it] ushr 32).toInt() }
                var i = 0
                while (i < nums.size) {
                    var j = i
                    while (j + 1 < nums.size && nums[j + 1] == nums[j] + 1) j++
                    put("${nums[i]} ${j - i + 1}\n".toByteArray(Charsets.ISO_8859_1))
                    var k = i
                    while (k <= j) { // in pieces: a run may hold a million objects
                        val sb = StringBuilder()
                        val stop = minOf(j, k + 4095)
                        for (m in k..stop) {
                            val ix = keys[m].toInt()
                            sb.append(String.format(Locale.ROOT, "%010d %05d n \n", wOff[ix], wGen[ix])) // ASCII digits in every locale
                        }
                        put(sb.toString().toByteArray(Charsets.ISO_8859_1))
                        k = stop + 1
                    }
                    i = j + 1
                }
                val t = PdfDict()
                t.map["Size"] = PdfNumber.of((nums.lastOrNull()?.toLong() ?: 0L) + 1)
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

    /**
     * [o] (of object [num] [gen]) with its strings and stream data decrypted;
     * [catalogMetadata]: it is the catalog's /Metadata.
     */
    private fun decryptObject(o: PdfObject, num: Int, gen: Int, sec: StandardSecurity, depth: Int,
                              catalogMetadata: Boolean = false): PdfObject {
        if (depth > PdfParser.MAX_DEPTH) throw PdfException("objects nested too deeply")
        return when (o) {
            is PdfString -> PdfString(sec.decryptString(o.bytes, num, gen))
            is PdfArray -> PdfArray(o.items.mapTo(ArrayList(o.items.size)) { decryptObject(it, num, gen, sec, depth + 1) })
            is PdfDict -> decryptDict(o, num, gen, sec, depth)
            is PdfStream -> {
                val cf = cryptFilter(o)
                if (sec.keepsMetadata(o, catalogMetadata, cf)) { // stored in clear, dictionary and all (as pdfium)
                    val d = PdfDict(LinkedHashMap(o.dict.map))
                    d.map["Length"] = PdfNumber.of(o.data.size.toLong())
                    return PdfStream(d, o.data)
                }
                val data = sec.decryptStream(o, num, gen, cf)
                val d = decryptDict(o.dict, num, gen, sec, depth)
                if (o.dict.name("Type") != "XRef") removeCryptFilter(d)
                d.map["Length"] = PdfNumber.of(data.size.toLong())
                PdfStream(d, data)
            }
            else -> o
        }
    }

    private fun decryptDict(d: PdfDict, num: Int, gen: Int, sec: StandardSecurity, depth: Int): PdfDict {
        // a signature's /Contents is not encrypted (as pdfium reads it)
        val signature = d.name("Type").let { it == "Sig" || it == "DocTimeStamp" } ||
            (d["ByteRange"] is PdfArray && d["Contents"] is PdfString && d["Filter"] is PdfName)
        val out = PdfDict()
        for ((k, v) in d.map) {
            out.map[k] = if (signature && k == "Contents") v else decryptObject(v, num, gen, sec, depth + 1)
        }
        return out
    }

    /**
     * A choice the password check cannot make (a short V4 key zero-padded as
     * Acrobat does, pdf.js issue 19484; a crypt filter without /CFM): [set]
     * it both ways and keep the one with which Flate streams inflate;
     * [default] if they do not tell.
     */
    private fun inflatesWith(pdf: PdfFile, sec: StandardSecurity, default: Boolean, set: (Boolean) -> Unit): Boolean {
        var tried = 0
        for (num in pdf.entries.keys.sorted()) {
            val e = pdf.entries[num] ?: continue
            if (e === PdfFile.FREE || e.compressed) continue
            val ind = pdf.objectAt(e) ?: continue
            val s = ind.obj as? PdfStream ?: continue
            val first = when (val f = s.dict["Filter"]) {
                is PdfName -> f.value
                is PdfArray -> (f.items.firstOrNull() as? PdfName)?.value
                else -> null
            }
            if (first != "FlateDecode" || s.data.size < 16 || s.dict.name("Type") == "XRef") continue
            set(false)
            val off = inflates(sec.decryptStream(s, ind.num, ind.gen, null))
            set(true)
            val on = inflates(sec.decryptStream(s, ind.num, ind.gen, null))
            set(default)
            if (off != on) return on
            if (++tried >= 20) break
        }
        return default
    }

    /** The data starts as a zlib stream would. */
    private fun inflates(data: ByteArray): Boolean {
        val inf = Inflater()
        return try {
            inf.setInput(data, 0, minOf(data.size, 4096))
            inf.inflate(ByteArray(1024)) > 0
        } catch (_: DataFormatException) {
            false
        } finally {
            inf.end()
        }
    }

    /** The crypt filter named by a stream's first filter /Crypt, if it has one. */
    fun cryptFilter(s: PdfStream): String? {
        val filters = s.dict["Filter"]
        val first = when (filters) {
            is PdfName -> filters.value
            is PdfArray -> (filters.items.firstOrNull() as? PdfName)?.value
            else -> null
        }
        if (first != "Crypt") return null
        val parms = when (val p = s.dict["DecodeParms"]) {
            is PdfDict -> p
            is PdfArray -> p.items.firstOrNull() as? PdfDict
            else -> null
        }
        return parms?.name("Name") ?: "Identity"
    }

    /** Drops a /Crypt filter (and its parameters) from a decrypted stream's dictionary. */
    private fun removeCryptFilter(d: PdfDict) {
        when (val f = d["Filter"]) {
            is PdfName -> if (f.value == "Crypt") { d.map.remove("Filter"); d.map.remove("DecodeParms") }
            is PdfArray -> {
                val i = f.items.indexOfFirst { (it as? PdfName)?.value == "Crypt" }
                if (i >= 0) {
                    val parms = d["DecodeParms"] as? PdfArray
                    f.items.removeAt(i)
                    if (parms != null && i < parms.items.size) parms.items.removeAt(i)
                    if (f.items.isEmpty()) { d.map.remove("Filter"); d.map.remove("DecodeParms") }
                    else if (parms != null && parms.items.all { it === PdfNull }) d.map.remove("DecodeParms")
                }
            }
            else -> {}
        }
    }

    /** "1.7" from the header, or 1.7 if it is unreadable. */
    private fun version(buf: ByteArray): String {
        val head = String(buf, 0, minOf(buf.size, 1024), Charsets.ISO_8859_1)
        return Regex("%PDF-(\\d\\.\\d)").find(head)?.groupValues?.get(1) ?: "1.7"
    }

    private val DROPPED_TRAILER_KEYS = setOf("Size", "Encrypt", "Prev", "XRefStm", "Type", "W", "Index",
        "Filter", "DecodeParms", "Length")
    const val MAX_INPUT = 96L shl 20
}
