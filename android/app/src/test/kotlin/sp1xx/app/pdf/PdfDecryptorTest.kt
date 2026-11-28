package sp1xx.app.pdf

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.io.File
import java.util.Random

/**
 * Decrypts PDFs that other tools encrypted (qpdf, pypdf, Ghostscript,
 * LibreOffice; see tests/make_encrypted_pdfs.py) and compares the result
 * with the plain twin of each: page boxes, decompressed page contents and
 * XObjects, annotation and info strings. cases.tsv lists them:
 * file, twin, user password, owner password, then notes ("fonts-differ":
 * the twin comes from another run of the tool, with other font subsets).
 *
 * -Dsp1xx.pdfCorpus=DIR also runs every case listed in DIR/cases.tsv.
 */
class PdfDecryptorTest {
    private class Case(val dir: File, val file: String, val twin: String, val user: String, val owner: String,
                       val notes: String) {
        override fun toString() = file
    }

    private fun cases(): List<Case> {
        val dirs = listOfNotNull(
            javaClass.getResource("/pdf/cases.tsv")?.let { File(it.toURI()).parentFile },
            System.getProperty("sp1xx.pdfCorpus")?.let { File(it) },
        )
        return dirs.flatMap { dir ->
            File(dir, "cases.tsv").readLines(Charsets.UTF_8)
                .filter { it.isNotBlank() && !it.startsWith("#") }
                .map { line ->
                    val f = line.split('\t')
                    Case(dir, f[0], f[1], unescape(f[2]), unescape(f[3]), f.drop(4).joinToString(" "))
                }
        }
    }

    /** Passwords in cases.tsv: "-" for empty, \t \\ escapes. */
    private fun unescape(s: String) = if (s == "-") "" else s.replace("\\t", "\t").replace("\\\\", "\\")

    @Test
    fun decryptsWithTheUserPassword() = forEachCase { c -> check(c, c.user) }

    @Test
    fun decryptsWithTheOwnerPassword() = forEachCase { c -> if (c.owner.isNotEmpty()) check(c, c.owner) }

    @Test
    fun refusesAWrongPassword() = forEachCase { c ->
        val out = File.createTempFile("wrong", ".pdf")
        try {
            // changed at the start: R2-R4 use only the first 32 bytes of a password
            val r = PdfDecryptor.decrypt(File(c.dir, c.file), "x" + c.user, out)
            assertTrue("$c: a wrong password gave $r", r === PdfDecryptor.Result.WrongPassword)
        } finally {
            out.delete()
        }
    }

    /** Intact files are read through their cross-reference, not rebuilt by scanning. */
    @Test
    fun readsIntactFilesWithoutARebuild() = forEachCase { c ->
        val f = PdfFile(File(c.dir, c.file).readBytes())
        assertTrue("$c was rebuilt", !f.repaired)
    }

    @Test
    fun emptyPasswordOpensOnlyOwnerProtectedFiles() = forEachCase { c ->
        val out = File.createTempFile("empty", ".pdf")
        try {
            val r = PdfDecryptor.decrypt(File(c.dir, c.file), "", out)
            if (c.user.isEmpty()) assertTrue("$c: $r", r === PdfDecryptor.Result.Decrypted)
            else assertTrue("$c: an empty password gave $r", r === PdfDecryptor.Result.WrongPassword)
        } finally {
            out.delete()
        }
    }

    /**
     * Damaged files (damaged.tsv: file, twin, user password, expected):
     * "same" decrypts to the twin's content, "decrypted" decrypts (parts may
     * be missing), "unsupported" fails cleanly, "any": no exception.
     */
    @Test
    fun damagedFiles() {
        val dirs = listOfNotNull(
            javaClass.getResource("/pdf/damaged.tsv")?.let { File(it.toURI()).parentFile },
            System.getProperty("sp1xx.pdfCorpus")?.let { File(it) }?.takeIf { File(it, "damaged.tsv").exists() },
        )
        val failures = ArrayList<String>()
        var n = 0
        for (dir in dirs) for (line in File(dir, "damaged.tsv").readLines().filter { it.isNotBlank() && !it.startsWith("#") }) {
            val f = line.split('\t')
            val c = Case(dir, f[0], f[1], unescape(f[2]), "", "")
            n++
            val out = File.createTempFile("dmg", ".pdf")
            try {
                val r = PdfDecryptor.decrypt(File(dir, c.file), c.user, out)
                when (f[3]) {
                    "unsupported" -> if (r !is PdfDecryptor.Result.Unsupported) failures.add("$c: $r")
                    "decrypted" -> if (r !== PdfDecryptor.Result.Decrypted) failures.add("$c: ${(r as? PdfDecryptor.Result.Unsupported)?.reason ?: r}")
                    "same" -> try { check(c, c.user) } catch (e: Throwable) { failures.add("$c: ${e.message}") }
                    "any" -> {} // a clean result of any kind
                }
            } catch (e: Throwable) {
                failures.add("$c: ${e.javaClass.simpleName}: ${e.message}")
            } finally {
                out.delete()
            }
        }
        if (failures.isNotEmpty()) fail("${failures.size} of $n damaged files:\n" + failures.joinToString("\n"))
    }

    /**
     * Files from the code review (regress/regressions.tsv; .gz ones are
     * gzipped): each must give the expected result within 5 s, and a
     * decrypted copy must hold the marker and a valid cross-reference.
     */
    @Test(timeout = 300_000)
    fun regressions() {
        val dir = File(javaClass.getResource("/pdf/regress/regressions.tsv")!!.toURI()).parentFile
        val failures = ArrayList<String>()
        val rows = File(dir, "regressions.tsv").readLines(Charsets.UTF_8).filter { it.isNotBlank() && !it.startsWith("#") }
        for (line in rows) {
            val f = line.split('\t')
            val name = f[0]
            val expected = f[2]
            val marker = f.getOrElse(3) { "" }
            val input = if (name.endsWith(".gz")) gunzip(File(dir, name)) else File(dir, name)
            val out = File.createTempFile("reg", ".pdf")
            try {
                val t0 = System.nanoTime()
                val r = PdfDecryptor.decrypt(input, unescape(f[1]), out)
                val ms = (System.nanoTime() - t0) / 1_000_000
                val ok = when (expected) {
                    "decrypted" -> r === PdfDecryptor.Result.Decrypted
                    "wrong" -> r === PdfDecryptor.Result.WrongPassword
                    "unsupported" -> r is PdfDecryptor.Result.Unsupported
                    "unsupported-final" -> r is PdfDecryptor.Result.Unsupported && r.noPasswordHelps
                    else -> false
                }
                when {
                    !ok -> failures.add("$name: expected $expected, got ${(r as? PdfDecryptor.Result.Unsupported)?.reason ?: r}")
                    ms > 5_000 -> failures.add("$name took $ms ms")
                    r === PdfDecryptor.Result.Decrypted && PdfFile(out.readBytes()).repaired ->
                        failures.add("$name: the copy's cross-reference table is broken")
                    marker.isNotEmpty() && !contains(out, marker) -> failures.add("$name: the copy lacks “$marker”")
                }
            } catch (e: Throwable) {
                failures.add("$name: ${e.javaClass.simpleName}: ${e.message}")
            } finally {
                out.delete()
                if (input.parentFile != dir) input.delete()
            }
        }
        if (failures.isNotEmpty()) fail("${failures.size} of ${rows.size} regressions:\n" + failures.joinToString("\n"))
    }

    private fun gunzip(f: File): File {
        val t = File.createTempFile("gunzip", ".pdf")
        java.util.zip.GZIPInputStream(f.inputStream()).use { i -> t.outputStream().use { o -> i.copyTo(o) } }
        return t
    }

    /** [marker] in the file's bytes, or in one of its streams decoded. */
    private fun contains(file: File, marker: String): Boolean {
        val bytes = file.readBytes()
        val m = marker.toByteArray(Charsets.UTF_8)
        if (indexOf(bytes, m) >= 0) return true
        val pdf = PdfFile(bytes).also { it.open(null) }
        for (num in pdf.entries.keys) {
            val s = pdf.load(num) as? PdfStream ?: continue
            if (indexOf(pdf.decode(s) ?: s.data, m) >= 0) return true
        }
        return false
    }

    private fun indexOf(hay: ByteArray, needle: ByteArray): Int {
        outer@ for (i in 0..hay.size - needle.size) {
            for (j in needle.indices) if (hay[i + j] != needle[j]) continue@outer
            return i
        }
        return -1
    }

    /**
     * 200000 xref entries pointing at one 1 MB stream: each is rejected by
     * its object number before the stream is read (was minutes).
     */
    @Test(timeout = 60_000)
    fun manyEntriesAtOneStream() {
        val out = java.io.ByteArrayOutputStream()
        fun w(s: String) = out.write(s.toByteArray(Charsets.ISO_8859_1))
        w("%PDF-1.7\n")
        val streamAt = out.size()
        w("1 0 obj\n<</Length ${1 shl 20}>>\nstream\n")
        out.write(ByteArray(1 shl 20) { (it * 31).toByte() })
        w("\nendstream\nendobj\n")
        val catalogAt = out.size()
        w("2 0 obj\n<</Type /Catalog>>\nendobj\n")
        val xref = out.size()
        val n = 200_000
        val sb = StringBuilder("xref\n0 ${n + 3}\n0000000000 65535 f \n")
        sb.append(String.format(java.util.Locale.ROOT, "%010d 00000 n \n%010d 00000 n \n", streamAt, catalogAt))
        val entry = String.format(java.util.Locale.ROOT, "%010d 00000 n \n", streamAt)
        repeat(n) { sb.append(entry) }
        w(sb.toString())
        w("trailer\n<</Size ${n + 3} /Root 2 0 R>>\nstartxref\n$xref\n%%EOF\n")
        val t0 = System.nanoTime()
        val pdf = PdfFile(out.toByteArray())
        pdf.open(null)
        var found = 0
        for (num in pdf.entries.keys) if (pdf.load(num) != null) found++
        val ms = (System.nanoTime() - t0) / 1_000_000
        assertTrue("$found objects", found == 2)
        assertTrue("took $ms ms", ms < 10_000)
    }

    /** The cross-reference table has ASCII digits whatever the language of the device. */
    @Test
    fun writesTheSameFileInEveryLocale() {
        val c = cases().first()
        val saved = java.util.Locale.getDefault()
        try {
            java.util.Locale.setDefault(java.util.Locale.forLanguageTag("ar-EG-u-nu-arab"))
            check(c, c.user)
        } finally {
            java.util.Locale.setDefault(saved)
        }
    }

    /** Damaged copies must give a result (any), never an exception or a hang. */
    @Test(timeout = 300_000)
    fun survivesDamagedFiles() {
        val rnd = Random(20261128)
        for (c in cases().take(40)) {
            val good = File(c.dir, c.file).readBytes()
            repeat(25) { round ->
                val bad = mutate(good, rnd)
                val out = File.createTempFile("bad", ".pdf")
                try {
                    val t0 = System.nanoTime()
                    try {
                        PdfDecryptor.decrypt(bad, c.user, out)
                    } catch (e: Throwable) {
                        throw AssertionError("$c round $round: ${e.javaClass.simpleName}: ${e.message}", e)
                    }
                    val ms = (System.nanoTime() - t0) / 1_000_000
                    assertTrue("$c round $round took $ms ms", ms < 5_000)
                } finally {
                    out.delete()
                }
            }
        }
    }

    private fun mutate(b: ByteArray, rnd: Random): ByteArray = when (rnd.nextInt(5)) {
        0 -> b.copyOf(rnd.nextInt(b.size)) // truncated
        1 -> b.copyOf().also { x -> repeat(1 + rnd.nextInt(20)) { x[rnd.nextInt(x.size)] = rnd.nextInt(256).toByte() } }
        2 -> { // a chunk removed
            val from = rnd.nextInt(b.size)
            val len = rnd.nextInt(minOf(4096, b.size - from) + 1)
            b.copyOfRange(0, from) + b.copyOfRange(from + len, b.size)
        }
        3 -> { // digits changed (offsets, lengths, numbers)
            val x = b.copyOf()
            repeat(1 + rnd.nextInt(10)) {
                val i = rnd.nextInt(x.size)
                if (x[i] in '0'.code.toByte()..'9'.code.toByte()) x[i] = ('0'.code + rnd.nextInt(10)).toByte()
            }
            x
        }
        else -> { // a chunk duplicated
            val from = rnd.nextInt(b.size)
            val len = rnd.nextInt(minOf(4096, b.size - from) + 1)
            b.copyOfRange(0, from + len) + b.copyOfRange(from, b.size)
        }
    }

    private fun forEachCase(body: (Case) -> Unit) {
        val all = cases()
        assertTrue("no test cases", all.isNotEmpty())
        val failures = ArrayList<String>()
        for (c in all) {
            try {
                body(c)
            } catch (e: Throwable) {
                failures.add("${c.file}: ${e.message ?: e}")
            }
        }
        if (failures.isNotEmpty()) fail("${failures.size} of ${all.size} cases failed:\n" + failures.joinToString("\n"))
    }

    private fun check(c: Case, password: String) {
        val out = File.createTempFile("dec", ".pdf")
        try {
            val r = PdfDecryptor.decrypt(File(c.dir, c.file), password, out)
            assertTrue("$c: ${(r as? PdfDecryptor.Result.Unsupported)?.reason ?: r}", r === PdfDecryptor.Result.Decrypted)
            System.getProperty("sp1xx.pdfOut")?.let { dir -> out.copyTo(File(dir, c.file), overwrite = true) }
            val got = Summary(out.readBytes())
            val want = Summary(File(c.dir, c.twin).readBytes())
            assertTrue("$c: the copy is still encrypted", got.trailer["Encrypt"] == null)
            assertTrue("$c: the copy's cross-reference table is broken", !got.file.repaired)
            want.compare(got, c.toString(), fonts = "fonts-differ" !in c.notes)
        } finally {
            out.delete()
        }
    }

    /** What must survive decryption, read from an unencrypted file. */
    private class Summary(buf: ByteArray) {
        val file = PdfFile(buf).also { it.open(null) }
        val trailer = file.trailer
        val pages = ArrayList<PdfDict>()

        init {
            val root = file.resolve(trailer["Root"]) as PdfDict
            collect(file.resolve(root["Pages"]), 0)
        }

        private fun collect(node: PdfObject?, depth: Int) {
            val d = node as? PdfDict ?: return
            if (depth > 64) return
            val kids = file.resolve(d["Kids"]) as? PdfArray
            if (kids == null || d.name("Type") == "Page") pages.add(d)
            else for (k in kids.items) collect(file.resolve(k), depth + 1)
        }

        /** [fonts]: compare embedded font programs too (not when the twin was made by another run). */
        fun compare(got: Summary, what: String, fonts: Boolean) {
            assertEquals("$what: pages", pages.size, got.pages.size)
            for (i in pages.indices) {
                val a = pages[i]
                val b = got.pages[i]
                assertEquals("$what p${i + 1}: MediaBox", text(a["MediaBox"]), text(got.file.resolve(b["MediaBox"]), got.file))
                assertArrayEquals("$what p${i + 1}: contents", contents(a), got.contents(b))
                assertEquals("$what p${i + 1}: XObjects", xobjects(a, fonts), got.xobjects(b, fonts))
                assertEquals("$what p${i + 1}: annotations", annotations(a), got.annotations(b))
            }
            assertEquals("$what: info", info(), got.info())
        }

        fun contents(page: PdfDict): ByteArray {
            val c = file.resolve(page["Contents"])
            val streams = when (c) {
                is PdfStream -> listOf(c)
                is PdfArray -> c.items.mapNotNull { file.resolve(it) as? PdfStream }
                else -> emptyList()
            }
            return streams.fold(ByteArray(0)) { acc, s -> acc + data(s) }
        }

        fun xobjects(page: PdfDict, fonts: Boolean): Map<String, String> {
            val res = file.resolve(page["Resources"]) as? PdfDict ?: return emptyMap()
            val out = sortedMapOf<String, String>()
            for (kind in if (fonts) listOf("XObject", "Font") else listOf("XObject")) {
                val xo = file.resolve(res[kind]) as? PdfDict ?: continue
                for ((name, ref) in xo.map) {
                    val o = file.resolve(ref)
                    out["$kind/$name"] = when (o) {
                        is PdfStream -> java.util.Arrays.hashCode(data(o)).toString()
                        is PdfDict -> fontFile(o)
                        else -> "-"
                    }
                }
            }
            return out
        }

        /** A font's embedded program, decompressed (its hash). */
        private fun fontFile(font: PdfDict): String {
            val desc = file.resolve(font["FontDescriptor"]) as? PdfDict ?: return font.name("BaseFont") ?: "-"
            for (k in listOf("FontFile", "FontFile2", "FontFile3")) {
                val s = file.resolve(desc[k]) as? PdfStream ?: continue
                return java.util.Arrays.hashCode(data(s)).toString()
            }
            return font.name("BaseFont") ?: "-"
        }

        fun annotations(page: PdfDict): List<String> {
            val annots = file.resolve(page["Annots"]) as? PdfArray ?: return emptyList()
            return annots.items.mapNotNull { file.resolve(it) as? PdfDict }.map { a ->
                val action = file.resolve(a["A"]) as? PdfDict
                listOf(a.name("Subtype"), text(a["Contents"]), text(a["T"]), text(action?.get("URI")),
                    text(a["Rect"])).joinToString("|")
            }
        }

        fun info(): String {
            val info = file.resolve(trailer["Info"]) as? PdfDict ?: return ""
            return listOf("Title", "Author", "Subject", "Keywords").joinToString("|") { text(info[it]) }
        }

        /** Decoded data when it is Flate (so recompression does not matter), else as stored. */
        private fun data(s: PdfStream): ByteArray = file.decode(s) ?: s.data

        fun text(o: PdfObject?, f: PdfFile = file): String = when (val r = f.resolve(o)) {
            null -> ""
            is PdfString -> r.bytes.joinToString("") { "%02x".format(it) }
            is PdfNumber -> r.text.toDoubleOrNull()?.let { if (it == Math.floor(it)) it.toLong().toString() else it.toString() } ?: r.text
            is PdfArray -> r.items.joinToString(",", "[", "]") { text(it, f) }
            is PdfName -> "/" + r.value
            else -> r.javaClass.simpleName
        }
    }
}
