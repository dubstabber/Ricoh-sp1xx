package sp1xx.app.pdf

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.io.File
import java.nio.ByteBuffer
import java.util.Locale
import java.util.zip.Deflater
import java.util.zip.DeflaterOutputStream

/**
 * Small crafted PDFs that once made the bold rewrite take minutes or
 * gigabytes (the review of the desktop port found them; the Kotlin had
 * them too), each now done quickly within the unit tests' phone-sized
 * heap; the time limit and cancellation that stop what is still slow;
 * and the decryptor's answer for an encryption dictionary it cannot read.
 */
class PdfLimitsTest {
    // ---------------------------------------------------------- PDFs

    private fun ascii(s: String) = s.toByteArray(Charsets.ISO_8859_1)

    /** "<< /Length n [dict] >> stream ... endstream" for [data]. */
    private fun stream(data: ByteArray, dict: String = "") =
        ascii("<< /Length ${data.size} $dict >>\nstream\n") + data + ascii("\nendstream")

    /** [data] Flate-compressed. */
    private fun flate(data: ByteArray): ByteArray = flate { it.write(data) }

    /** What [write] writes, Flate-compressed as it goes (for data too large to hold). */
    private fun flate(write: (DeflaterOutputStream) -> Unit): ByteArray {
        val bo = ByteArrayOutputStream()
        DeflaterOutputStream(bo, Deflater(9)).use(write)
        return bo.toByteArray()
    }

    /** [count] bytes [b] (in pieces) into [out]. */
    private fun fill(out: DeflaterOutputStream, b: Byte, count: Long) {
        val piece = ByteArray(1 shl 16) { b }
        var left = count
        while (left > 0) {
            val n = minOf(left, piece.size.toLong()).toInt()
            out.write(piece, 0, n)
            left -= n
        }
    }

    /** A file of [objs] (by number; 1 is the catalog) with a classic cross-reference table. */
    private fun build(objs: Map<Int, ByteArray>): ByteArray {
        val out = ByteArrayOutputStream()
        out.write(ascii("%PDF-1.7\n"))
        val offs = HashMap<Int, Int>()
        for (num in objs.keys.sorted()) {
            offs[num] = out.size()
            out.write(ascii("$num 0 obj\n")); out.write(objs.getValue(num)); out.write(ascii("\nendobj\n"))
        }
        val max = objs.keys.max()
        val x = out.size()
        val sb = StringBuilder("xref\n0 ${max + 1}\n0000000000 65535 f \n")
        for (n in 1..max) sb.append(offs[n]?.let { String.format(Locale.ROOT, "%010d 00000 n \n", it) } ?: "0000000000 00000 f \n")
        sb.append("trailer\n<< /Size ${max + 1} /Root 1 0 R >>\nstartxref\n$x\n%%EOF\n")
        out.write(ascii(sb.toString()))
        return out.toByteArray()
    }

    /**
     * A file of plain [objs] and an xref stream (the last object, [size]):
     * the numbers in [compressed] are in the object stream they map to.
     */
    private fun buildWithXrefStream(objs: Map<Int, ByteArray>, compressed: (Int) -> Int?, size: Int, trailer: String = ""): ByteArray {
        val out = ByteArrayOutputStream()
        out.write(ascii("%PDF-1.7\n"))
        val offs = HashMap<Int, Int>()
        for (num in objs.keys.sorted()) {
            offs[num] = out.size()
            out.write(ascii("$num 0 obj\n")); out.write(objs.getValue(num)); out.write(ascii("\nendobj\n"))
        }
        val xoff = out.size()
        val rows = ByteBuffer.allocate((size + 1) * 7)
        for (n in 0..size) {
            val stm = compressed(n)
            when {
                n == 0 -> rows.put(0).putInt(0).putShort(65535.toShort())
                n in offs -> rows.put(1).putInt(offs.getValue(n)).putShort(0)
                n == size -> rows.put(1).putInt(xoff).putShort(0)
                stm != null -> rows.put(2).putInt(stm).putShort(0)
                else -> rows.put(0).putInt(0).putShort(0)
            }
        }
        val z = flate(rows.array())
        out.write(ascii("$size 0 obj\n<< /Type /XRef /Size ${size + 1} /W [1 4 2] /Root 1 0 R $trailer/Length ${z.size} /Filter /FlateDecode >>\nstream\n"))
        out.write(z)
        out.write(ascii("\nendstream\nendobj\nstartxref\n$xoff\n%%EOF\n"))
        return out.toByteArray()
    }

    /** One page drawing [content] with [resources] (a dictionary or a reference), and [more] objects. */
    private fun onePage(content: ByteArray, resources: String = "<< >>", more: Map<Int, ByteArray> = emptyMap(),
                        filter: Boolean = false) = build(mapOf(
        1 to ascii("<< /Type /Catalog /Pages 2 0 R >>"),
        2 to ascii("<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
        3 to ascii("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources $resources /Contents 4 0 R >>"),
        4 to if (filter) stream(flate(content), "/Filter /FlateDecode") else stream(content),
    ) + more)

    private val font = "<< /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >>"

    private fun make(pdf: ByteArray, stop: PdfBold.Stop = PdfBold.Stop()): PdfBold.Stats {
        val out = File.createTempFile("bold", ".pdf")
        try {
            return PdfBold.make(pdf, 0.035, out, stop)
        } finally {
            out.delete()
        }
    }

    // ------------------------------------------------- the review's files

    @Test(timeout = 30_000)
    fun formsLeftAsTheyAreAreQueuedOnce() {
        // unreadable page content drawing 8000 forms that share the page's resources: each form
        // was queued again by every other (8000^2 entries, out of memory)
        val n = 8000
        val objs = HashMap<Int, ByteArray>()
        objs[1] = ascii("<< /Type /Catalog /Pages 2 0 R >>")
        objs[2] = ascii("<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
        objs[3] = ascii("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /XObject << " +
            (0 until n).joinToString(" ") { "/X$it ${10 + it} 0 R" } + " >> >> /Contents 4 0 R >>")
        objs[4] = ascii("<< /Length 3 /Filter /Foo >>\nstream\nabc\nendstream")
        for (i in 0 until n) objs[10 + i] = ascii("<< /Type /XObject /Subtype /Form /BBox [0 0 1 1] /Length 1 >>\nstream\nq\nendstream")
        val s = make(build(objs))
        assertEquals(1, s.unreadable)
        assertEquals(0, s.shows)
    }

    @Test(timeout = 30_000)
    fun aFillColourTooLongToRepeatIsLeftAlone() {
        // a 256 KB "g" before 2000 text objects: it was copied into each (512 MB)
        val content = ascii("0 ".repeat(131072) + "g\n" + "BT /F1 12 Tf (a) Tj ET\n".repeat(2000))
        val out = File.createTempFile("bold", ".pdf")
        try {
            val s = PdfBold.make(onePage(content, font, filter = true), 0.035, out)
            assertEquals(0, s.shows)
            assertTrue("${out.length()} bytes", out.length() < 64 * 1024)
        } finally {
            out.delete()
        }
        // up to 1024 bytes (operands and all) it is repeated as the stroke colour
        fun shows(fill: String) = make(onePage(ascii("$fill BT /F1 12 Tf (a) Tj ET"), font)).shows
        val ok = "00 " + "0 ".repeat(510) + "g"
        assertEquals(1024, ok.length)
        assertEquals(1, shows(ok))
        assertEquals(0, shows("0$ok"))
    }

    @Test(timeout = 60_000)
    fun pagesCopiesOfSharedResourcesAreNotKept() {
        // 60 pages share resources holding a 250000-item array; each page reads its own copy,
        // which was kept for good (15 MB each)
        val pages = 60
        val objs = HashMap<Int, ByteArray>()
        objs[1] = ascii("<< /Type /Catalog /Pages 2 0 R >>")
        objs[2] = ascii("<< /Type /Pages /Kids [" + (0 until pages).joinToString(" ") { "${100 + it} 0 R" } + "] /Count $pages >>")
        objs[4] = stream(ascii("/X0 Do"))
        objs[5] = ascii("<< /Type /XObject /Subtype /Form /BBox [0 0 1 1] /Length 1 >>\nstream\nq\nendstream")
        objs[6] = ascii("<< /XObject << /X0 5 0 R >> /Foo [" + "0 ".repeat(250_000) + "] >>")
        for (i in 0 until pages)
            objs[100 + i] = ascii("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources 6 0 R /Contents 4 0 R >>")
        val s = make(build(objs))
        assertEquals(pages, s.pages)
        assertEquals(0, s.unreadable)
    }

    @Test(timeout = 30_000)
    fun aPagesContentHasABudget() {
        // one 16 MB stream listed 80 times as the page's content (1.3 GB): beyond 64 MB in all,
        // the page is left as it is
        val bomb = flate { out -> out.write('%'.code); fill(out, ' '.code.toByte(), 16L shl 20); out.write('\n'.code) }
        val s = make(build(mapOf(
            1 to ascii("<< /Type /Catalog /Pages 2 0 R >>"),
            2 to ascii("<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
            3 to ascii("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents [" + "4 0 R ".repeat(80) + "] >>"),
            4 to stream(bomb, "/Filter /FlateDecode"),
        )))
        assertEquals(1, s.unreadable)
        assertEquals(0, s.shows)
        // a page under the budget is read: three of them (48 MB) and text
        val text = flate(ascii("BT /F1 12 Tf (a) Tj ET"))
        val ok = make(build(mapOf(
            1 to ascii("<< /Type /Catalog /Pages 2 0 R >>"),
            2 to ascii("<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
            3 to ascii("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources $font /Contents [4 0 R 4 0 R 4 0 R 5 0 R] >>"),
            4 to stream(bomb, "/Filter /FlateDecode"),
            5 to stream(text, "/Filter /FlateDecode"),
        )))
        assertEquals(0, ok.unreadable)
        assertEquals(1, ok.shows)
    }

    @Test(timeout = 60_000)
    fun inlineImageEndsAreFoundInTimeThatGrowsWithTheStream() {
        // 100000 inline images whose data's end each scan looked for up to the stream's end
        for (img in listOf(
            "BI /W 1 /H 1 /CS /G /BPC 8 /F /RL ID zz EI\n",
            "BI /W 1 /H 1 /CS /G /BPC 8 /F /A85 ID zz EI\n",
            "BI /W 1 /H 1 /CS /G /BPC 8 /F /AHx ID 00 EI\n",
            "BI /W 1 /H 1 /CS /G /BPC 8 /F /Fl ID xx EI\n",
        )) {
            val start = System.nanoTime()
            val s = make(onePage(ascii(img.repeat(100_000) + "BT /F1 12 Tf (x) Tj ET"), font, filter = true))
            assertEquals(img, 1, s.shows)
            val ms = (System.nanoTime() - start) / 1_000_000
            assertTrue("$img: $ms ms", ms < 5_000)
        }
    }

    @Test(timeout = 30_000)
    fun objectStreamLookupsDoNotScanEveryPair() {
        // 20000 objects said to be in an object stream of 500000 pairs, none of them theirs:
        // each lookup went through every pair
        val k = 20_000
        val p = 500_000
        val header = ascii("9 0 ".repeat(p))
        val data = flate(header + ascii("null"))
        val objs = mapOf(
            1 to ascii("<< /Type /Catalog /Pages 2 0 R >>"),
            2 to ascii("<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
            3 to ascii("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources $font /Contents 4 0 R >>"),
            4 to stream(ascii("BT /F1 12 Tf (x) Tj ET")),
            5 to stream(data, "/Type /ObjStm /N $p /First ${header.size} /Filter /FlateDecode"),
        )
        val s = make(buildWithXrefStream(objs, { n -> if (n in 10 until 10 + k) 5 else null }, 10 + k))
        assertEquals(1, s.shows)
    }

    @Test(timeout = 60_000)
    fun decryptReportsAnUnreadableEncryptionDictionaryAsDamaged() {
        // /Encrypt is in an object stream too large to inflate: decrypt() threw a PdfException
        val data = flate { out ->
            out.write(ascii("9 0 << /Filter /Standard /V 2 /R 3 >>"))
            fill(out, ' '.code.toByte(), 65L shl 20)
        }
        val pdf = buildWithXrefStream(mapOf(
            1 to ascii("<< /Type /Catalog /Pages 2 0 R >>"),
            2 to ascii("<< /Type /Pages /Kids [] /Count 0 >>"),
            8 to stream(data, "/Type /ObjStm /N 1 /First 4 /Filter /FlateDecode"),
        ), { n -> if (n == 9) 8 else null }, 10, "/Encrypt 9 0 R /ID [<00><00>] ")
        val out = File.createTempFile("plain", ".pdf")
        try {
            val r = PdfDecryptor.decrypt(pdf, "x", out)
            assertTrue(r.javaClass.simpleName, r is PdfDecryptor.Result.Unsupported)
            r as PdfDecryptor.Result.Unsupported
            assertTrue(r.reason, r.reason.startsWith("The PDF is damaged ("))
            assertTrue(r.encrypted)
            assertFalse(r.noPasswordHelps)
        } finally {
            out.delete()
        }
    }

    // ------------------------------------------- time limit, cancellation

    /** Files that take long, through the work the time limit is checked in. */
    private val slow: Map<String, () -> ByteArray> = mapOf(
        // 32000 objects that each run to the end of the file (an unclosed string): reading
        // every object (the highest number, the copy) takes time that grows with their square
        "overlapping objects" to {
            val head = ByteArrayOutputStream()
            head.write(ascii("%PDF-1.7\n"))
            val offs = sortedMapOf<Int, Int>()
            fun add(num: Int, body: String) { offs[num] = head.size(); head.write(ascii("$num 0 obj\n$body\nendobj\n")) }
            add(1, "<< /Type /Catalog /Pages 2 0 R >>")
            add(2, "<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
            add(3, "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>")
            add(4, "<< /Length 22 >>\nstream\nBT /F1 12 Tf (x) Tj ET\nendstream")
            for (i in 0 until 32_000) { offs[10 + i] = head.size(); head.write(ascii("${10 + i} 0 obj (")) }
            head.write('\n'.code)
            val x = head.size()
            val max = offs.lastKey()
            val sb = StringBuilder("xref\n0 ${max + 1}\n0000000000 65535 f \n")
            for (n in 1..max) sb.append(offs[n]?.let { String.format(Locale.ROOT, "%010d 00000 n \n", it) } ?: "0000000000 00000 f \n")
            sb.append("trailer\n<< /Size ${max + 1} /Root 1 0 R >>\nstartxref\n$x\n%%EOF\n")
            head.write(ascii(sb.toString()))
            head.toByteArray()
        },
        // 16000 objects in two object streams of 20 MB each, by turns: the cache (32 MB) holds
        // one, so each object inflates one again
        "object streams by turns" to {
            val objs = HashMap<Int, ByteArray>()
            objs[1] = ascii("<< /Type /Catalog /Pages 2 0 R >>")
            objs[2] = ascii("<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
            objs[3] = ascii("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>")
            objs[4] = stream(ascii("BT /F1 12 Tf (x) Tj ET"))
            val z = flate { out -> out.write(ascii("10 0 ")); fill(out, ' '.code.toByte(), 20L shl 20); out.write(ascii("null")) }
            for (num in 5..6) objs[num] = stream(z, "/Type /ObjStm /N 1 /First 5 /Filter /FlateDecode")
            buildWithXrefStream(objs, { n -> if (n in 10 until 16_010) (if (n % 2 == 1) 5 else 6) else null }, 16_010)
        },
        // eight pages that share one 16 MB content stream
        "a large content stream on every page" to {
            val z = flate { out -> repeat4(out, ascii("q Q "), (16 shl 20) / 4) }
            build(mapOf(
                1 to ascii("<< /Type /Catalog /Pages 2 0 R >>"),
                2 to ascii("<< /Type /Pages /Kids [" + (10..17).joinToString(" ") { "$it 0 R" } + "] /Count 8 >>"),
                4 to stream(z, "/Filter /FlateDecode"),
            ) + (10..17).associateWith { ascii("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>") })
        },
        // a transparency group that draws itself (each time at a lower opacity: a new state)
        "a form that draws itself" to {
            val z = flate { out -> out.write(ascii("/GS0 gs /Me Do\n")); repeat4(out, ascii("q Q "), (4 shl 20) / 4) }
            build(mapOf(
                1 to ascii("<< /Type /Catalog /Pages 2 0 R >>"),
                2 to ascii("<< /Type /Pages /Kids [3 0 R] /Count 1 >>"),
                3 to ascii("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] " +
                    "/Resources << /XObject << /Me 5 0 R >> /ExtGState << /GS0 6 0 R >> >> /Contents 4 0 R >>"),
                4 to stream(ascii("/Me Do")),
                5 to stream(z, "/Type /XObject /Subtype /Form /BBox [0 0 1 1] /Group << /S /Transparency >> /Filter /FlateDecode"),
                6 to ascii("<< /Type /ExtGState /ca 0.5 >>"),
            ))
        },
    )

    private fun repeat4(out: DeflaterOutputStream, unit: ByteArray, count: Int) {
        val piece = ByteArray(unit.size * 4096) { unit[it % unit.size] }
        var left = count
        while (left > 0) {
            val n = minOf(left, 4096)
            out.write(piece, 0, n * unit.size)
            left -= n
        }
    }

    @Test(timeout = 120_000)
    fun aTimeLimitStopsLongWork() {
        for ((name, file) in slow) {
            val pdf = file()
            val out = File.createTempFile("bold", ".pdf")
            out.delete()
            val start = System.nanoTime()
            try {
                PdfBold.make(pdf, 0.035, out, PdfBold.Stop(timeoutMs = 100))
                fail("$name: made in ${(System.nanoTime() - start) / 1_000_000} ms, within the time limit")
            } catch (_: PdfBold.TooLong) {
            } finally {
                out.delete()
            }
            val ms = (System.nanoTime() - start) / 1_000_000
            assertTrue("$name: stopped after $ms ms", ms < 3_000)
            assertFalse(name, File(out.path + ".part").exists())
        }
    }

    @Test(timeout = 60_000)
    fun cancelStopsMakeFromAnotherThread() {
        val pdf = slow.getValue("a large content stream on every page")()
        val stop = PdfBold.Stop()
        var thrown: Throwable? = null
        val t = Thread {
            try {
                make(pdf, stop)
            } catch (e: Throwable) {
                thrown = e
            }
        }
        t.start()
        Thread.sleep(300)
        val start = System.nanoTime()
        stop.cancel()
        t.join(10_000)
        val ms = (System.nanoTime() - start) / 1_000_000
        assertFalse("still running", t.isAlive)
        assertTrue("$thrown", thrown is PdfBold.Cancelled)
        assertTrue("stopped $ms ms after cancel()", ms < 2_000)
    }

    @Test
    fun aCancelledStopStopsAtOnce() {
        val stop = PdfBold.Stop().also { it.cancel() }
        try {
            make(onePage(ascii("BT /F1 12 Tf (a) Tj ET"), font), stop)
            fail("made")
        } catch (_: PdfBold.Cancelled) {
        }
    }
}
