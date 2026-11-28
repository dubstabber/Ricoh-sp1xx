package sp1xx.app.pdf

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.io.File
import java.util.Locale
import java.util.zip.Deflater
import java.util.zip.DeflaterOutputStream

/**
 * The bold rewrite on small PDFs written here: which text gets bold, what
 * stays as it was, and that the state after a text object is the one the
 * document expects. Also every corpus file (decrypted first) is rewritten
 * and read back.
 */
class PdfBoldTest {
    // ---------------------------------------------------------- PDFs

    /** A one-page PDF: [content] streams, page [resources] (a dictionary body), [more] objects from number 6. */
    private fun pdf(content: List<String>, resources: String = "", more: List<String> = emptyList(),
                    filter: String? = null, encode: (String) -> ByteArray = { it.toByteArray(Charsets.ISO_8859_1) },
                    page: String = ""): ByteArray {
        val objs = ArrayList<ByteArray>()
        fun add(s: String) = objs.add(s.toByteArray(Charsets.ISO_8859_1))
        val contentNums = content.indices.map { 6 + more.size + it }
        add("<< /Type /Catalog /Pages 2 0 R >>")
        add("<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
        add("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Contents [${contentNums.joinToString(" ") { "$it 0 R" }}] " +
            "/Resources << /Font << /F1 5 0 R >> $resources >> $page>>")
        add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>") // 4: unused
        add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>") // 5
        for (m in more) add(m)
        for (c in content) {
            val data = encode(c)
            val head = "<< /Length ${data.size}${if (filter != null) " /Filter $filter" else ""} >>\nstream\n"
            objs.add(head.toByteArray(Charsets.ISO_8859_1) + data + "\nendstream".toByteArray(Charsets.ISO_8859_1))
        }
        val out = ByteArrayOutputStream()
        out.write("%PDF-1.7\n".toByteArray())
        val offs = ArrayList<Int>()
        for ((i, o) in objs.withIndex()) {
            offs.add(out.size())
            out.write("${i + 1} 0 obj\n".toByteArray()); out.write(o); out.write("\nendobj\n".toByteArray())
        }
        val x = out.size()
        out.write("xref\n0 ${objs.size + 1}\n0000000000 65535 f \n".toByteArray())
        for (o in offs) out.write(String.format(Locale.ROOT, "%010d 00000 n \n", o).toByteArray())
        out.write("trailer\n<< /Size ${objs.size + 1} /Root 1 0 R >>\nstartxref\n$x\n%%EOF\n".toByteArray())
        return out.toByteArray()
    }

    /** A form XObject's object body with [content]. */
    private fun form(content: String) =
        "<< /Type /XObject /Subtype /Form /BBox [0 0 300 300] /Resources << /Font << /F1 5 0 R >> >> /Length ${content.length} >>\nstream\n$content\nendstream"

    private class Out(val content: String, val stats: PdfBold.Stats, val pdf: PdfFile)

    private fun bold(bytes: ByteArray, strength: Double = 0.04): Out {
        val f = File.createTempFile("bold", ".pdf")
        try {
            val stats = PdfBold.make(bytes, strength, f)
            val pdf = PdfFile(f.readBytes()).also { it.open(null) }
            assertFalse("the copy's xref is broken", pdf.repaired)
            val root = pdf.resolve(pdf.trailer["Root"]) as PdfDict
            val page = pdf.resolve((pdf.resolve((pdf.resolve(root["Pages"]) as PdfDict)["Kids"]) as PdfArray).items[0]) as PdfDict
            val streams = when (val c = pdf.resolve(page["Contents"])) {
                is PdfStream -> listOf(c)
                is PdfArray -> c.items.map { pdf.resolve(it) as PdfStream }
                else -> emptyList()
            }
            return Out(streams.joinToString("\n") { String(pdf.decode(it)!!, Charsets.ISO_8859_1) }, stats, pdf)
        } finally {
            f.delete()
        }
    }

    /** The operators of [s], whitespace collapsed (for "contains" checks). */
    private fun ops(s: String) = s.replace(Regex("\\s+"), " ").trim()

    // ------------------------------------------------------------ tests

    @Test
    fun plainTextIsFilledAndStrokedInItsColour() {
        val o = bold(pdf(listOf("BT /F1 12 Tf 0 0 1 rg 10 10 Td (Hello) Tj ET")))
        val c = ops(o.content)
        assertTrue(c, c.startsWith("q BT"))
        assertTrue(c, c.contains("2 Tr [] 0 d 1 j 0 0 1 RG 0.48 w (Hello) Tj ET Q"))
        assertEquals(1, o.stats.shows)
    }

    @Test
    fun stateUsedAfterTheTextObjectIsKept() {
        // a font, a fill colour and a line width set inside BT and used after it (all legal)
        val o = bold(pdf(listOf("BT /F1 12 Tf 1 0 0 rg 3 w (a) Tj ET 0 0 10 10 re f 0 0 m 5 5 l S BT (b) Tj ET")))
        val c = ops(o.content)
        // after the first Q the document's own state comes back before the drawing
        val afterQ = c.substring(c.indexOf("Q") + 1, c.indexOf("re f"))
        assertTrue(afterQ, afterQ.contains("/F1 12 Tf") && afterQ.contains("1 0 0 rg") && afterQ.contains("3 w"))
        // the second text object uses the font set in the first: still bold
        assertEquals(2, o.stats.shows)
    }

    @Test
    fun theLeadingSetByTDIsKept() {
        // TD sets the leading that T* uses later
        val o = bold(pdf(listOf("BT /F1 12 Tf 10 700 Td (a) Tj 0 -14 TD (b) Tj ET BT 10 600 Td (c) Tj T* (d) Tj ET")))
        val c = ops(o.content)
        val afterQ = c.substring(c.indexOf("ET Q") + 4, c.indexOf("BT 10 600"))
        assertTrue(afterQ, afterQ.contains("14 TL"))
    }

    @Test
    fun invisibleTranslucentAndStrokedTextStayAsTheyAre() {
        val o = bold(pdf(listOf(
            "BT /F1 12 Tf 3 Tr (ocr) Tj ET " +                 // invisible (OCR layer)
                "BT /F1 12 Tf 1 Tr (outline) Tj ET " +         // stroked
                "BT /F1 12 Tf 2 Tr 0.5 w (both) Tj ET " +      // already filled and stroked
                "/GS1 gs BT /F1 40 Tf (WATERMARK) Tj ET"),     // translucent
            resources = "/ExtGState << /GS1 << /ca 0.3 /CA 0.3 >> >>"))
        assertEquals(0, o.stats.shows)
        assertFalse(o.content, o.content.contains("2 Tr\n") && o.content.contains("q\nBT"))
    }

    @Test
    fun textObjectsThatOutlineOrClipStayAsTheyAre() {
        val o = bold(pdf(listOf(
            "0 0 1 RG 0.2 w BT /F1 12 Tf (a) Tj 1 Tr (b) Tj ET " +   // filled, then outlined
                "BT /F1 12 Tf 4 Tr (clip) Tj ET 0 0 50 50 re f " +   // a clip (a Q would undo it)
                "BT /F1 12 Tf 7 Tr (clip only) Tj ET")))
        assertEquals(0, o.stats.shows)
        assertFalse(o.content, o.content.contains("2 Tr"))
    }

    @Test
    fun textObjectsHoldingOtherOperatorsStayAsTheyAre() {
        // renderers draw these, but a q/Q around them would change what they mean
        val o = bold(pdf(listOf(
            "BT /F1 12 Tf (a) Tj 0 0 5 5 re f ET " +
                "BT q (b) Tj Q ET " +
                "BT 2 0 0 2 0 0 cm (c) Tj ET " +
                "BT (d) Tj BT (e) Tj ET " +
                "BT /F1 12 Tf (plain) Tj ET")))
        assertEquals(1, o.stats.shows)
        assertEquals(1, Regex("2 Tr").findAll(o.content).count())
        assertTrue(o.content, ops(o.content).contains("[] 0 d 1 j 0 G 0.48 w (plain) Tj ET Q"))
    }

    @Test
    fun patternFilledTextStaysAsItIs() {
        val o = bold(pdf(listOf(
            "/Pattern cs /P1 scn BT /F1 12 Tf (a) Tj ET " +
                "/CS0 cs /P1 scn BT /F1 12 Tf (b) Tj ET " +
                "0 g BT /F1 12 Tf (c) Tj ET"),
            resources = "/ColorSpace << /CS0 [/Pattern /DeviceRGB] >> /Pattern << /P1 << >> >>"))
        assertEquals(1, o.stats.shows)
        assertTrue(o.content, ops(o.content).contains("0 G 0.48 w (c) Tj"))
    }

    @Test
    fun type3TextStaysAsItIs() {
        // its glyphs are drawn by their own content, which would take up our stroke
        val t3 = "<< /Type /Font /Subtype /Type3 /FontBBox [0 0 1 1] /FontMatrix [0.001 0 0 0.001 0 0] " +
            "/CharProcs << >> /Encoding << /Differences [] >> /FirstChar 0 /LastChar 0 /Widths [0] >>"
        val o = bold(pdf(listOf(
            "BT /F3 12 Tf (a) Tj ET " +
                "BT /F1 12 Tf (b) Tj /F3 12 Tf (c) Tj ET " +       // after bold text: the object stays
                "BT /F3 12 Tf (d) Tj /F1 12 Tf (e) Tj ET " +       // before it: fine
                "/GS1 gs BT (f) Tj ET"),                           // set by gs
            resources = "/Font << /F1 5 0 R /F3 6 0 R >> /ExtGState << /GS1 << /Font [6 0 R 12] >> >>",
            more = listOf(t3)))
        assertEquals(1, o.stats.shows)
        assertTrue(o.content, ops(o.content).contains("0.48 w (e) Tj ET Q"))
    }

    @Test
    fun translucentStrokesAndBlendModesStayAsTheyAre() {
        val o = bold(pdf(listOf(
            "/GS1 gs BT /F1 12 Tf (a) Tj ET " +
                "/GS2 gs BT /F1 12 Tf (b) Tj ET " +
                "/GS3 gs BT /F1 12 Tf (c) Tj ET"),
            resources = "/ExtGState << /GS1 << /CA 0.5 >> /GS2 << /CA 1 /BM /Multiply >> /GS3 << /BM [/Normal] >> >>"))
        assertEquals(1, o.stats.shows)
        assertTrue(o.content, ops(o.content).contains("0.48 w (c) Tj"))
    }

    @Test
    fun formsDrawnInSeveralColoursAreBoldOnlyIfTheyComeOutTheSame() {
        // Fm1 takes its colour from where it is drawn (red and blue); Fm2 sets its own
        val o = bold(pdf(listOf("1 0 0 rg /Fm1 Do /Fm2 Do 0 0 1 rg /Fm1 Do /Fm2 Do"),
            resources = "/XObject << /Fm1 6 0 R /Fm2 7 0 R >>",
            more = listOf(form("BT /F1 10 Tf (inherits) Tj ET"), form("0 g BT /F1 10 Tf (own) Tj ET"))))
        fun formText(num: Int) = ops(String(o.pdf.decode(o.pdf.resolve(PdfRef(num, 0)) as PdfStream)!!, Charsets.ISO_8859_1))
        assertEquals("BT /F1 10 Tf (inherits) Tj ET", formText(6))
        assertTrue(formText(7), formText(7).contains("0 G 0.4 w (own) Tj"))
        assertEquals(1, o.stats.shows)
    }

    @Test
    fun formsInFormsGetTheColourTheyAreDrawnIn() {
        val outer = "<< /Type /XObject /Subtype /Form /BBox [0 0 300 300] " +
            "/Resources << /Font << /F1 5 0 R >> /XObject << /In 7 0 R >> >> /Length 15 >>\nstream\n0 1 0 rg /In Do\nendstream"
        val o = bold(pdf(listOf("1 0 0 rg /Out Do /Out Do"), resources = "/XObject << /Out 6 0 R >>",
            more = listOf(outer, form("BT /F1 10 Tf (inner) Tj ET"))))
        val inner = ops(String(o.pdf.decode(o.pdf.resolve(PdfRef(7, 0)) as PdfStream)!!, Charsets.ISO_8859_1))
        assertTrue(inner, inner.contains("0 1 0 RG 0.4 w (inner) Tj"))
        assertEquals(1, o.stats.shows)
    }

    @Test
    fun formsWithTheirOwnResourcesDoNotTakeColourSpacesByName() {
        // /CS0 is not in Fm1's own colour spaces: its text stays as it is. Fm3 has no colour
        // spaces at all: pdfium finds /CS0 in the page's, so it can be bold.
        val o = bold(pdf(listOf("/CS0 cs 0.5 sc /Fm1 Do /Fm3 Do 0 0 1 rg BT /F1 10 Tf (x) Tj /Fm2 Do ET"),
            resources = "/ColorSpace << /CS0 [/Separation /Spot /DeviceGray << /FunctionType 2 /Domain [0 1] /C0 [0] /C1 [1] /N 1 >>] >> " +
                "/XObject << /Fm1 6 0 R /Fm2 7 0 R /Fm3 8 0 R >>",
            more = listOf(form("BT /F1 10 Tf (spot) Tj ET").replace("/Resources << ", "/Resources << /ColorSpace << /Other /DeviceRGB >> "),
                form("BT /F1 10 Tf (in text) Tj ET"), form("BT /F1 10 Tf (page's) Tj ET"))))
        fun formText(num: Int) = ops(String(o.pdf.decode(o.pdf.resolve(PdfRef(num, 0)) as PdfStream)!!, Charsets.ISO_8859_1))
        assertEquals("BT /F1 10 Tf (spot) Tj ET", formText(6))
        assertTrue(formText(8), formText(8).contains("/CS0 CS 0.5 SC 0.4 w (page's) Tj"))
        // a form drawn inside a text object: that object stays, the form is bold
        assertTrue(o.content, ops(o.content).contains("BT /F1 10 Tf (x) Tj /Fm2 Do ET") && !o.content.contains("2 Tr"))
        assertTrue(formText(7), formText(7).contains("0 0 1 RG 0.4 w (in text) Tj"))
        assertEquals(2, o.stats.shows)
    }

    @Test
    fun formsInsideFormsLearnEveryStateTheyAreDrawnIn() {
        // F is drawn red at size 12, red at 10, then blue: its copies differ after the first two,
        // and G (drawn by F) is drawn red and blue, so it stays as it is
        val f = "<< /Type /XObject /Subtype /Form /BBox [0 0 300 300] /Resources << /Font << /F1 5 0 R >> " +
            "/XObject << /G 7 0 R >> >> /Length 28 >>\nstream\nBT 200 10 Td (x) Tj ET /G Do\nendstream"
        val o = bold(pdf(listOf("1 0 0 rg BT /F1 12 Tf ET /F Do BT /F1 10 Tf ET /F Do 0 0 1 rg /F Do"),
            resources = "/XObject << /F 6 0 R >>", more = listOf(f, form("BT /F1 48 Tf (Gg) Tj ET"))))
        val g = ops(String(o.pdf.decode(o.pdf.resolve(PdfRef(7, 0)) as PdfStream)!!, Charsets.ISO_8859_1))
        assertEquals("BT /F1 48 Tf (Gg) Tj ET", g)
    }

    @Test
    fun formsDrawnFromUnreadableContentStayAsTheyAre() {
        // F (drawn red, then blue) cannot be parsed to its end: the states G is drawn in through
        // it are not all known, so G stays as it is
        val f = "<< /Type /XObject /Subtype /Form /BBox [0 0 300 300] /Resources << /Font << /F1 5 0 R >> " +
            "/XObject << /G 7 0 R >> >> /Length 26 >>\nstream\n/G Do BT /F1 10 Tf [(trunc\nendstream"
        val o = bold(pdf(listOf("1 0 0 rg /F Do 0 0 1 rg /F Do"),
            resources = "/XObject << /F 6 0 R >>", more = listOf(f, form("BT /F1 48 Tf (Gg) Tj ET"))))
        val g = ops(String(o.pdf.decode(o.pdf.resolve(PdfRef(7, 0)) as PdfStream)!!, Charsets.ISO_8859_1))
        assertEquals("BT /F1 48 Tf (Gg) Tj ET", g)
    }

    @Test
    fun contentStreamsAreJoinedWithASpace() {
        // pdfium joins a page's streams with a space: a comment at the end of one runs on into the next
        val o = bold(pdf(listOf("BT /F1 12 Tf (a) Tj ET % note", "0 0 300 300 re f")))
        assertTrue(o.content, o.content.contains("% note 0 0 300 300 re f"))
    }

    @Test
    fun newObjectsDoNotTakeTheNumbersOfMissingOnes() {
        // the page refers to object 20, which does not exist: the new content stream must not become it
        val o = bold(pdf(listOf("BT /F1 12 Tf (a) Tj ET"), resources = "/Properties << /P 20 0 R >>"))
        val page = o.pdf.resolve((o.pdf.resolve((o.pdf.resolve((o.pdf.resolve(o.pdf.trailer["Root"]) as PdfDict)["Pages"]) as PdfDict)["Kids"]) as PdfArray).items[0]) as PdfDict
        assertTrue((page["Contents"] as PdfRef).num > 20)
        assertEquals(null, o.pdf.resolve(PdfRef(20, 0)))
    }

    @Test
    fun aBareScIsRepeatedInTheColourSpaceItWorksIn() {
        // sc with no cs: in the colour space rg (or the initial gray) chose, whatever the stroke's is
        val o = bold(pdf(listOf("1 0 0 RG 0.5 sc BT /F1 12 Tf (a) Tj ET 0 G 1 0 0 rg 0 1 0 sc BT /F1 12 Tf (b) Tj ET")))
        val c = ops(o.content)
        assertTrue(c, c.contains("/DeviceGray CS 0.5 SC 0.48 w (a) Tj"))
        assertTrue(c, c.contains("/DeviceRGB CS 0 1 0 SC 0.48 w (b) Tj"))
    }

    @Test
    fun translucentGroupsAndAnnotationsStayAsTheyAre() {
        // a group drawn at 30 % and an annotation at 30 %: an opaque gs inside does not make them opaque
        fun opaqueInside(f: String) = f.replace("/Resources << ", "/Resources << /ExtGState << /O << /ca 1 >> >> ")
        val group = opaqueInside(form("/O gs BT /F1 9 Tf (g) Tj ET")).replace("/BBox", "/Group << /S /Transparency >> /BBox")
        fun page(alpha: String) = bold(pdf(listOf("/T gs /G Do"),
            resources = "/ExtGState << /T << /ca $alpha /CA $alpha >> >> /XObject << /G 6 0 R >>",
            more = listOf(group, "<< /Type /Annot /Subtype /Stamp /Rect [0 0 100 100] /CA $alpha /AP << /N 8 0 R >> >>",
                opaqueInside(form("/O gs BT /F1 9 Tf (a) Tj ET"))),
            page = "/Annots [7 0 R] "))
        assertEquals(0, page("0.3").stats.shows)
        assertEquals(2, page("1").stats.shows)
    }

    @Test
    fun theOutlineHasNoDashesAndRoundJoins() {
        val o = bold(pdf(listOf("[3 1] 0 d 0 j BT /F1 12 Tf (a) Tj [2 2] 0 d (b) Tj ET")))
        val c = ops(o.content)
        assertTrue(c, c.contains("[] 0 d 1 j 0 G 0.48 w (a) Tj [2 2] 0 d [] 0 d 1 j (b) Tj ET Q"))
        // and the document's own dash is back after the text
        assertTrue(c, c.substring(c.indexOf("ET Q")).contains("[2 2] 0 d"))
    }

    @Test
    fun inlineImageDataIsNotRead() {
        // binary data containing "EI", "BT" and "Tj" between spaces
        val img = "BI /W 4 /H 1 /BPC 8 /CS /G ID \u00ff EI BT \u0001\u00fe EI Q"
        val o = bold(pdf(listOf("q 4 0 0 1 0 0 cm $img BT /F1 9 Tf (x) Tj ET")))
        assertTrue(o.content, o.content.contains(img))
        assertEquals(1, o.stats.shows)
    }

    @Test
    fun inlineImagesEndWhereTheirDataEnds() {
        // data that holds " EI " followed by text: found by its size, or by decoding it
        val raw = "a EI BT "
        val stored = ByteArrayOutputStream().also { bo ->
            DeflaterOutputStream(bo, Deflater(0)).use { it.write("$raw$raw$raw".toByteArray()) } // stored: bytes as they are
        }.toByteArray()
        val images = listOf(
            "BI /W 8 /H 1 /BPC 8 /CS /G ID $raw\nEI",
            "BI /W 3 /H 1 /BPC 8 /CS /CS0 ID ${raw}1\nEI",
            "BI /W 8 /H 1 /IM true ID $raw\nEI".replace("/W 8", "/W 64"),
            "BI /W 8 /H 3 /BPC 8 /CS /G /F /Fl ID " + String(stored, Charsets.ISO_8859_1) + "\nEI",
        )
        for (img in images) {
            val o = bold(pdf(listOf("q $img Q BT /F1 9 Tf (x) Tj ET"), resources = "/ColorSpace << /CS0 /DeviceRGB >>"))
            assertTrue(img, o.content.contains(img))
            assertEquals(img, 1, o.stats.shows)
        }
    }

    @Test
    fun widthFollowsTheTextMatrix() {
        val o = bold(pdf(listOf("BT /F1 1 Tf 20 0 0 20 10 10 Tm (big) Tj ET")))
        assertTrue(o.content, ops(o.content).contains("0.8 w (big) Tj"))
    }

    @Test
    fun formsAreBoldInTheColourTheyAreDrawnIn() {
        val o = bold(pdf(listOf("1 0 0 rg /Fm1 Do"), resources = "/XObject << /Fm1 6 0 R >>",
            more = listOf(form("BT /F1 10 Tf (in a form) Tj ET"))))
        val f = String(o.pdf.decode(o.pdf.resolve(PdfRef(6, 0)) as PdfStream)!!, Charsets.ISO_8859_1)
        assertTrue(f, ops(f).contains("2 Tr [] 0 d 1 j 1 0 0 RG 0.4 w (in a form) Tj"))
        assertEquals(1, o.stats.shows)
    }

    @Test
    fun aTextObjectMaySpanContentStreams() {
        val o = bold(pdf(listOf("BT /F1 10 Tf", "(split) Tj ET")))
        assertTrue(o.content, ops(o.content).contains("q BT /F1 10 Tf 2 Tr [] 0 d 1 j 0 G 0.4 w (split) Tj ET Q"))
    }

    @Test
    fun everyFilterIsRead() {
        val text = "BT /F1 10 Tf (filtered) Tj ET"
        fun flate(s: String): ByteArray {
            val bo = ByteArrayOutputStream()
            DeflaterOutputStream(bo, Deflater()).use { it.write(s.toByteArray()) }
            return bo.toByteArray()
        }
        val cases = mapOf<String, (String) -> ByteArray>(
            "/FlateDecode" to ::flate,
            "/ASCIIHexDecode" to { s -> (s.toByteArray().joinToString("") { "%02X".format(it) } + ">").toByteArray() },
            "/RunLengthDecode" to { s -> byteArrayOf((s.length - 1).toByte()) + s.toByteArray() + byteArrayOf(-128) },
            "/ASCII85Decode" to { s -> ascii85(s.toByteArray()) },
            "[/ASCII85Decode /FlateDecode]" to { s -> ascii85(flate(s)) },
            "/LZWDecode" to { s -> lzw(s.toByteArray()) },
        )
        for ((filter, enc) in cases) {
            val o = bold(pdf(listOf(text), filter = filter, encode = enc))
            assertEquals(filter, 1, o.stats.shows)
            assertTrue(filter, ops(o.content).contains("(filtered) Tj ET Q"))
        }
    }

    @Test
    fun anObjectWhoseXrefOffsetIsWrongIsFoundByItsHeader() {
        // the page tree's entry points past the end of the file (readers find it by scanning)
        val good = String(pdf(listOf("BT /F1 12 Tf (a) Tj ET")), Charsets.ISO_8859_1)
        val entry = Regex("(?m)^\\d{10} 00000 n \r?\n").findAll(good).toList()[1] // object 2
        val broken = good.replaceRange(entry.range, "4294967295 00000 n \n").toByteArray(Charsets.ISO_8859_1)
        val o = bold(broken)
        assertEquals(1, o.stats.pages)
        assertEquals(1, o.stats.shows)
    }

    @Test
    fun numbersMissingFromTheCopyAreListedAsFree() {
        // object 4 is free but referred to: the copy's table lists it as free too (a null), not missing
        val good = String(pdf(listOf("BT /F1 12 Tf (a) Tj ET"), resources = "/Properties << /P 4 0 R >>"), Charsets.ISO_8859_1)
        val entry = Regex("(?m)^\\d{10} 00000 n \r?\n").findAll(good).toList()[3] // object 4
        val freed = good.replaceRange(entry.range, "0000000000 00001 f \n").toByteArray(Charsets.ISO_8859_1)
        val f = File.createTempFile("bold", ".pdf")
        try {
            val stats = PdfBold.make(freed, 0.04, f)
            assertEquals(1, stats.shows)
            val text = String(f.readBytes(), Charsets.ISO_8859_1)
            val table = text.substring(text.lastIndexOf("\nxref") + 1, text.lastIndexOf("trailer"))
            val size = Regex("xref\\s+0 (\\d+)").find(table)!!.groupValues[1].toInt()
            val rows = Regex("(\\d{10}) (\\d{5}) ([nf])").findAll(table).map { it.groupValues }.toList()
            assertEquals(size, rows.size)
            // the free ones are linked from entry 0
            var free = rows[0][1].toInt()
            val seen = HashSet<Int>()
            while (free != 0 && seen.add(free)) { assertEquals("f", rows[free][3]); free = rows[free][1].toInt() }
            assertEquals(setOf(4), seen)
            assertEquals(rows.count { it[3] == "f" } - 1, seen.size)
        } finally {
            f.delete()
        }
    }

    /** Every corpus file, decrypted where it is encrypted, makes a readable copy with its pages. */
    @Test(timeout = 300_000)
    fun everyCorpusFileGetsABoldCopy() {
        val dir = File(javaClass.getResource("/pdf/cases.tsv")!!.toURI()).parentFile
        val failures = ArrayList<String>()
        var n = 0
        for (line in File(dir, "cases.tsv").readLines(Charsets.UTF_8).filter { it.isNotBlank() && !it.startsWith("#") }) {
            val f = line.split('\t')
            for ((name, pw) in listOf(f[0] to (if (f[2] == "-") "" else f[2]), f[1] to "")) {
                n++
                val plain = File.createTempFile("plain", ".pdf")
                val out = File.createTempFile("bold", ".pdf")
                try {
                    val src = File(dir, name)
                    val r = PdfDecryptor.decrypt(src, pw, plain)
                    val input = if (r === PdfDecryptor.Result.Decrypted) plain else src
                    val stats = PdfBold.make(input, 0.035, out)
                    val a = PdfFile(input.readBytes()).also { it.open(null) }
                    val b = PdfFile(out.readBytes()).also { it.open(null) }
                    if (b.repaired) failures.add("$name: broken xref")
                    if (pageCount(a) != pageCount(b)) failures.add("$name: ${pageCount(a)} pages became ${pageCount(b)}")
                    if (stats.shows == 0) failures.add("$name: no text made bold")
                } catch (e: Exception) {
                    failures.add("$name: ${e.javaClass.simpleName}: ${e.message}")
                } finally {
                    plain.delete()
                    out.delete()
                }
            }
        }
        assertTrue("${failures.size} of $n:\n" + failures.distinct().joinToString("\n"), failures.isEmpty())
    }

    private fun pageCount(pdf: PdfFile): Int {
        val root = pdf.resolve(pdf.trailer["Root"]) as PdfDict
        return ((pdf.resolve(root["Pages"]) as PdfDict)["Count"] as PdfNumber).int!!
    }

    // ------------------------------------------------- encoders for tests

    private fun ascii85(b: ByteArray): ByteArray {
        val sb = StringBuilder()
        var i = 0
        while (i < b.size) {
            val n = minOf(4, b.size - i)
            var v = 0L
            for (k in 0 until 4) v = (v shl 8) or (if (k < n) (b[i + k].toLong() and 0xff) else 0L)
            val c = CharArray(5)
            for (k in 4 downTo 0) { c[k] = ('!'.code + (v % 85).toInt()).toChar(); v /= 85 }
            if (n == 4 && c.all { it == '!' }) sb.append('z') else sb.append(c, 0, n + 1)
            i += 4
        }
        return (sb.toString() + "~>").toByteArray()
    }

    /** LZW with EarlyChange 1, as PDF has it. */
    private fun lzw(input: ByteArray): ByteArray {
        val out = ByteArrayOutputStream()
        var buf = 0L
        var bits = 0
        var width = 9
        fun put(code: Int) {
            buf = (buf shl width) or code.toLong()
            bits += width
            while (bits >= 8) { out.write(((buf shr (bits - 8)) and 0xff).toInt()); bits -= 8 }
        }
        val dict = HashMap<String, Int>()
        for (c in 0 until 256) dict[c.toChar().toString()] = c
        var next = 258
        put(256)
        var w = ""
        for (byte in input) {
            val c = (byte.toInt() and 0xff).toChar()
            val wc = w + c
            if (dict.containsKey(wc)) { w = wc; continue }
            put(dict[w]!!)
            dict[wc] = next++
            if (next + 1 >= (1 shl width) && width < 12) width++
            w = c.toString()
        }
        if (w.isNotEmpty()) put(dict[w]!!)
        put(257)
        if (bits > 0) out.write(((buf shl (8 - bits)) and 0xff).toInt())
        return out.toByteArray()
    }
}
