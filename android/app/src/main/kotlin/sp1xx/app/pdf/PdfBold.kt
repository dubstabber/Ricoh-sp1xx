package sp1xx.app.pdf

import java.io.ByteArrayOutputStream
import java.io.File
import java.util.Locale
import java.util.zip.Deflater
import java.util.zip.DeflaterOutputStream
import kotlin.math.abs
import kotlin.math.sqrt

/**
 * Makes the visible text of a PDF bolder, as synthetic bold: filled text
 * (text rendering mode 0) is drawn filled and stroked (mode 2), the stroke
 * in the fill colour, [strength] em wide, with round joins. The layout does
 * not change. Invisible text (OCR layers), outlined and clipping text,
 * translucent text (watermarks), pattern-filled text and everything that is
 * not text stay as they are. Pages, form XObjects and annotation appearances
 * are rewritten; the original bytes are kept and operators only inserted: q
 * before a text object and Q after it, and after the Q the state operators
 * the text object used, so the rest of the page sees the state it saw
 * before. A text object that also holds other operators (paths, images,
 * q/Q, cm: allowed by renderers, though not by the standard) or that
 * outlines or clips some of its text is left as it is.
 */
object PdfBold {
    /** The PDF is encrypted: decrypt it first (see [PdfDecryptor]). */
    class Encrypted : java.io.IOException("the PDF is encrypted")

    /** What was done, for tests and messages. */
    class Stats {
        var pages = 0
        var streams = 0       // content streams rewritten (pages, forms, appearances)
        var shows = 0         // text-showing operators made bold
        var unreadable = 0    // content streams left as they were (a filter or syntax we cannot read)
    }

    /** Writes [input] to [output] with its text [strength] em bolder. Throws [Encrypted], [PdfException]. */
    fun make(input: File, strength: Double, output: File): Stats {
        if (input.length() > PdfDecryptor.MAX_INPUT) throw PdfException("the PDF is too large")
        return make(input.readBytes(), strength, output)
    }

    fun make(buf: ByteArray, strength: Double, output: File): Stats {
        val pdf = PdfFile(buf)
        if (pdf.trailer["Encrypt"] != null) throw Encrypted()
        pdf.open(null)
        val job = Job(pdf, strength)
        job.run()
        PdfCopy.write(pdf, output, job.extra) { num, _, obj, _ -> job.replaced[num] ?: obj }
        return job.stats
    }

    // ------------------------------------------------------------------

    private class Job(val pdf: PdfFile, val strength: Double) {
        val replaced = HashMap<Int, PdfObject>()
        val extra = HashMap<Int, PdfObject>()
        val stats = Stats()
        private var nextNum = highestNumber() + 1
        private val forms = HashMap<Int, Form>() // XObjects drawn, by object number
        private val pending = ArrayDeque<Form>() // forms drawn in a state not yet tried
        private val frozen = HashSet<Int>()      // forms left as they are, whatever states they are drawn in

        /** How a form is drawn: the state, its resources (its own or its caller's) and the page's. */
        private class Call(val state: GState, val res: PdfDict?, val pageRes: PdfDict?)

        /** A form XObject ([stream] null: some other XObject) and the ways it is drawn. */
        private class Form(val ref: PdfRef, val stream: PdfStream?, val ownRes: PdfDict?, val depth: Int) {
            val calls = LinkedHashMap<String, Call>()
            var queued = false
            var fellBack = false  // its content takes resources from the page (as pdfium does)
            var shows = 0
            var unreadable = false
        }

        fun run() {
            val root = pdf.resolve(pdf.trailer["Root"]) as? PdfDict ?: throw PdfException("no document catalog")
            walk(root["Pages"], null, 0, HashSet())
            while (pending.isNotEmpty()) {
                val f = pending.removeFirst()
                f.queued = false
                bold(f)
            }
            for (num in frozen) replaced.remove(num)
            for (f in forms.values) {
                if (f.ref.num in replaced) { stats.streams++; stats.shows += f.shows }
                if (f.unreadable) stats.unreadable++
            }
        }

        /**
         * The highest object number in use or referred to: a new object must
         * not take the number of one that is referred to but missing (that
         * reference is null, and must stay so).
         */
        private fun highestNumber(): Int {
            var max = PdfCopy.maxObjectNumber(pdf)
            (pdf.trailer["Size"] as? PdfNumber)?.long?.let { if (it - 1 in max..PdfFile.MAX_OBJECTS) max = (it - 1).toInt() }
            fun scan(o: PdfObject?, depth: Int) {
                if (depth > 64) return
                when (o) {
                    is PdfRef -> if (o.num > max && o.num <= PdfFile.MAX_OBJECTS) max = o.num
                    is PdfDict -> for (v in o.map.values) scan(v, depth + 1)
                    is PdfArray -> for (v in o.items) scan(v, depth + 1)
                    is PdfStream -> scan(o.dict, depth + 1)
                    else -> {}
                }
            }
            for (num in pdf.entries.keys.toList()) {
                val o = try { pdf.load(num) } catch (_: Exception) { null }
                scan(o, 0)
            }
            scan(pdf.trailer, 0)
            return max
        }

        /** The page tree, with inherited /Resources. */
        private fun walk(node: PdfObject?, inherited: PdfDict?, depth: Int, seen: HashSet<Int>) {
            if (depth > 64) return
            val ref = node as? PdfRef
            if (ref != null && !seen.add(ref.num)) return // a cycle
            val d = pdf.resolve(node) as? PdfDict ?: return
            val res = pdf.resolve(d["Resources"]) as? PdfDict ?: inherited
            val kids = pdf.resolve(d["Kids"]) as? PdfArray
            if (kids == null || d.name("Type") == "Page") {
                if (ref != null) page(ref.num, d, res)
                return
            }
            for (k in kids.items) walk(k, res, depth + 1, seen)
        }

        private fun page(num: Int, d: PdfDict, res: PdfDict?) {
            stats.pages++
            val streams = when (val c = pdf.resolve(d["Contents"])) {
                is PdfStream -> listOf(c)
                is PdfArray -> c.items.mapNotNull { pdf.resolve(it) as? PdfStream }
                else -> emptyList()
            }
            if (streams.isNotEmpty()) {
                val decoded = streams.map { pdf.decode(it) }
                if (decoded.any { it == null }) {
                    stats.unreadable++
                    freeze(null, listOfNotNull(res)) // its forms are drawn in states not known
                } else {
                    // one sequence, joined with a space as pdfium does: a text object may begin in
                    // one stream and end in the next
                    val joined = ByteArrayOutputStream()
                    for (b in decoded) { joined.write(b!!); joined.write(' '.code) }
                    val c = Content(this, res, res, 0)
                    val out = c.bold(joined.toByteArray(), GState())
                    if (c.failed) {
                        stats.unreadable++
                        freeze(null, listOfNotNull(res))
                    }
                    if (out != null) {
                        val n = nextNum++
                        extra[n] = flate(PdfDict(), out)
                        val nd = PdfDict(LinkedHashMap(d.map))
                        nd.map["Contents"] = PdfRef(n, 0)
                        replaced[num] = nd
                        stats.streams++
                        stats.shows += c.shows
                    }
                }
            }
            // annotation appearances (filled-in form fields and the like), as they print
            val annots = pdf.resolve(d["Annots"]) as? PdfArray ?: return
            for (a in annots.items) {
                val ad = pdf.resolve(a) as? PdfDict ?: continue
                val ap = pdf.resolve(ad["AP"]) as? PdfDict ?: continue
                // drawn at the annotation's opacity: a translucent one (a watermark) stays as it is
                val alpha = (pdf.resolve(ad["CA"]) as? PdfNumber)?.text?.toDoubleOrNull() ?: 1.0
                val st = GState(outerAlpha = alpha)
                when (val n = ap["N"]) {
                    is PdfRef -> form(n, st, res, res, 0)
                    else -> (pdf.resolve(n) as? PdfDict)?.map?.values?.forEach { if (it is PdfRef) form(it, st, res, res, 0) }
                }
            }
        }

        /**
         * A resource as pdfium finds it: in [res], or in the page's [pageRes]
         * when [res] has no dictionary of that [type]; and whether it came
         * from the page.
         */
        fun lookup(res: PdfDict?, pageRes: PdfDict?, type: String, name: String): Pair<PdfObject?, Boolean> {
            (pdf.resolve(res?.get(type)) as? PdfDict)?.let { return it[name] to false }
            if (pageRes == null || pageRes === res) return null to false
            val o = (pdf.resolve(pageRes[type]) as? PdfDict)?.get(name) ?: return null to false
            return o to true
        }

        /** An XObject drawn in [state] from content with resources [callerRes]: forms are made bold later. */
        fun form(ref: PdfRef, state: GState, callerRes: PdfDict?, pageRes: PdfDict?, depth: Int) {
            val f = forms.getOrPut(ref.num) {
                val s = (pdf.resolve(ref) as? PdfStream)?.takeIf { it.dict.name("Subtype") == "Form" }
                Form(ref, s, s?.let { pdf.resolve(it.dict["Resources"]) as? PdfDict }, depth)
            }
            if (f.stream == null || ref.num in frozen) return
            val res = f.ownRes ?: callerRes
            if (depth > 32) { freeze(f, resOf(f) + listOfNotNull(res, pageRes)); return }
            val st = state.copy()
            // a colour space inherited by its name: it may mean something else, or nothing, here
            fun foreign(op: String?): Boolean {
                val cs = op?.trimEnd()?.removeSuffix("cs")?.trim()?.removePrefix("/") ?: return false
                if (res === callerRes || cs in DEVICE_SPACES) return false
                val mine = lookup(res, pageRes, "ColorSpace", cs).first
                val theirs = lookup(callerRes, pageRes, "ColorSpace", cs).first
                return mine == null || !(mine === theirs || (mine is PdfRef && theirs is PdfRef && mine.num == theirs.num))
            }
            if (foreign(st.fillCs)) st.fillUnknown = true
            if (foreign(st.pendingCs)) st.pendingForeign = true
            if (f.stream.dict["Group"] != null) { // a transparency group: drawn at the caller's alpha as a whole
                st.outerAlpha *= minOf(st.fillAlpha, st.strokeAlpha)
                st.fillAlpha = 1.0
                st.strokeAlpha = 1.0
            }
            val key = "${st.key()}|${resKey(res)}|${resKey(pageRes)}"
            if (key in f.calls) return
            if (f.calls.size >= 4096) { freeze(f, resOf(f)); return }
            f.calls[key] = Call(st, res, pageRes)
            if (!f.queued) { f.queued = true; pending.addLast(f) }
        }

        /**
         * Form [f] made bold for each way it is drawn (every one is tried, so
         * the forms it draws learn all theirs). Its text may take its colour
         * from where it is drawn: if the copies differ, it is left as it is
         * (one object cannot be both).
         */
        private fun bold(f: Form) {
            val s = f.stream ?: return
            replaced.remove(f.ref.num)
            f.shows = 0
            if (f.ref.num in frozen) return
            val data = pdf.decode(s) ?: run { f.unreadable = true; freeze(f, resOf(f)); return }
            while (true) {
                // calls that differ only in what the form does not use come out the same
                val runs = LinkedHashMap<String, Call>()
                for (c in f.calls.values)
                    runs.putIfAbsent("${c.state.key()}|${resKey(c.res)}|${if (f.fellBack) resKey(c.pageRes) else ""}", c)
                if (runs.size > 16) { freeze(f, resOf(f)); return }
                var out: ByteArray? = null
                var same = true
                var restart = false
                for ((i, call) in runs.values.withIndex()) {
                    val c = Content(this, call.res, call.pageRes, f.depth)
                    val o = c.bold(data, call.state.copy())
                    if (c.failed) { f.unreadable = true; freeze(f, resOf(f)); return }
                    if (c.fellBack && !f.fellBack) { f.fellBack = true; restart = true; break }
                    if (i == 0) { out = o; f.shows = c.shows } else if (!(o contentEquals out)) same = false
                }
                if (restart) continue
                if (!same) { f.shows = 0; return }
                val nd = PdfDict(LinkedHashMap(s.dict.map))
                nd.map.remove("DecodeParms")
                nd.map.remove("Filter")
                replaced[f.ref.num] = flate(nd, out ?: return)
                return
            }
        }

        /** The resources form [f]'s names can come from. */
        private fun resOf(f: Form): List<PdfDict> {
            val all = ArrayList<PdfDict>()
            f.ownRes?.let { all.add(it) }
            for (c in f.calls.values) {
                if (f.ownRes == null) c.res?.let { all.add(it) }
                if (f.fellBack || f.ownRes?.get("XObject") == null) c.pageRes?.let { all.add(it) }
            }
            return all
        }

        /**
         * Leaves form [f] (if any) and every form it can draw, through the
         * resources [where], as they are: they may be drawn in states not
         * known here (from content that could not be read, say).
         */
        private fun freeze(f: Form?, where: List<PdfDict>) {
            val todo = ArrayDeque<Pair<Int?, List<PdfDict>>>()
            todo.add(f?.ref?.num to where)
            while (todo.isNotEmpty()) {
                val (num, from) = todo.removeFirst()
                if (num != null) {
                    if (!frozen.add(num)) continue
                    replaced.remove(num)
                }
                for (r in from) {
                    val xo = pdf.resolve(r["XObject"]) as? PdfDict ?: continue
                    for (v in xo.map.values) {
                        val ref = v as? PdfRef ?: continue
                        if (ref.num in frozen) continue
                        val st = (pdf.resolve(ref) as? PdfStream)?.takeIf { it.dict.name("Subtype") == "Form" } ?: continue
                        val own = pdf.resolve(st.dict["Resources"]) as? PdfDict
                        todo.add(ref.num to (listOfNotNull(own) + if (own?.get("XObject") == null) from else emptyList()))
                    }
                }
            }
        }

        private val resIds = java.util.IdentityHashMap<PdfDict, Int>()
        private val resContents = HashMap<String, Int>()

        /** The same number for resource dictionaries with the same entries (pages often share theirs). */
        private fun resKey(d: PdfDict?): Int {
            d ?: return -1
            return resIds.getOrPut(d) {
                val bo = ByteArrayOutputStream()
                PdfWriter.write(d, bo)
                if (bo.size() > (1 shl 20)) -2 - resIds.size // too large to compare: its own number
                else resContents.getOrPut(bo.toString(Charsets.ISO_8859_1.name())) { resContents.size }
            }
        }

        private fun flate(dict: PdfDict, data: ByteArray): PdfStream {
            val bo = ByteArrayOutputStream(data.size / 3 + 64)
            DeflaterOutputStream(bo, Deflater(6)).use { it.write(data) }
            dict.map["Filter"] = PdfName("FlateDecode")
            dict.map["Length"] = PdfNumber.of(bo.size().toLong())
            return PdfStream(dict, bo.toByteArray())
        }
    }

    /**
     * The graphics state that matters here. Colours are kept as the
     * operators that set them ([fillCs]: the "cs" that chose a colour space,
     * [fill]: the colour), so the fill can be repeated as a stroke.
     */
    private class GState(
        var fillCs: String? = null,
        var fill: String = "0 g",
        var strokeCs: String? = null,
        var stroke: String = "0 G",
        var width: String = "1 w",
        var tr: Int = 0,
        var fontSize: Double = 0.0,
        var fillAlpha: Double = 1.0,
        var fillPattern: Boolean = false,
        var strokeAlpha: Double = 1.0,
        var blend: Boolean = false,  // a blend mode other than Normal
        var type3: Boolean = false,  // the font is a Type 3 font
        var fillUnknown: Boolean = false, // the fill colour cannot be repeated (see Job.form)
        // a "cs" not yet followed by "sc"/"scn": pdfium keeps drawing the colour before it
        var pendingCs: String? = null,
        var pendingPattern: Boolean = false,
        var pendingForeign: Boolean = false, // ... named in a caller's resources
        var outerAlpha: Double = 1.0, // of a group or annotation it is part of (as a whole)
        var fillDevice: String = "/DeviceGray", // the colour space g, rg or k chose (in which a bare sc works)
    ) {
        fun copy() = GState(fillCs, fill, strokeCs, stroke, width, tr, fontSize, fillAlpha, fillPattern,
            strokeAlpha, blend, type3, fillUnknown, pendingCs, pendingPattern, pendingForeign, outerAlpha, fillDevice)

        /** What a bold copy depends on (forms drawn in states of equal keys come out the same). */
        fun key() = "$fillCs|$fill|$tr|$fontSize|$fillAlpha|$fillPattern|$strokeAlpha|$blend|$type3|$fillUnknown|$pendingCs|$pendingPattern|$pendingForeign|$outerAlpha|$fillDevice"

        /** The operators that make the stroke colour the fill colour. */
        fun fillAsStroke(): String {
            val colour = toStroking(fill)
            // an sc with no cs before it: in the device space g, rg or k chose (or the initial gray)
            val space = fillCs?.let(::toStroking) ?: if (colour.endsWith("SC") || colour.endsWith("SCN")) "$fillDevice CS" else null
            return listOfNotNull(space, colour.takeIf { it.isNotBlank() }).joinToString(" ")
        }
    }

    /** "1 0 0 rg" -> "1 0 0 RG" (and g, k, cs, sc, scn). */
    private fun toStroking(op: String): String {
        val t = op.trimEnd()
        val i = t.indexOfLast { PdfParser.isSpace(it.code) || PdfParser.isDelimiter(it.code) } + 1
        val name = t.substring(i)
        val stroking = when (name) {
            "g" -> "G"; "rg" -> "RG"; "k" -> "K"; "cs" -> "CS"; "sc" -> "SC"; "scn" -> "SCN"
            else -> return ""
        }
        return t.substring(0, i) + stroking
    }

    /** One content stream: its operators, made bold where they show text. */
    private class Content(val job: Job, val res: PdfDict?, val pageRes: PdfDict?, val depth: Int) {
        private val insertions = ArrayList<Pair<Int, String>>() // (offset, operators) in the order added
        var shows = 0         // text-showing operators made bold
        var failed = false    // it could not be read
        var fellBack = false  // it took resources from the page's resources

        /** Resource [name] of [type], as pdfium finds it (see [Job.lookup]). */
        private fun resource(type: String, name: String): PdfObject? {
            val (o, page) = job.lookup(res, pageRes, type, name)
            if (page) fellBack = true
            return o
        }

        /** [data] with bold text, or null if nothing changed (or it cannot be read: [failed]). */
        fun bold(data: ByteArray, initial: GState): ByteArray? {
            try {
                run(data, initial)
            } catch (e: PdfException) {
                failed = true
                return null
            } catch (e: RuntimeException) {
                failed = true
                return null
            }
            if (insertions.isEmpty()) return null
            val sorted = insertions.withIndex().sortedWith(compareBy({ it.value.first }, { it.index })).map { it.value }
            val out = ByteArrayOutputStream(data.size + insertions.sumOf { it.second.length + 2 })
            var last = 0
            for ((at, text) in sorted) {
                out.write(data, last, at - last)
                out.write("\n$text\n".toByteArray(Charsets.ISO_8859_1))
                last = at
            }
            out.write(data, last, data.size - last)
            return out.toByteArray()
        }

        private fun run(data: ByteArray, initial: GState) {
            var st = initial
            val stack = ArrayDeque<GState>()
            val p = PdfParser(data, 0)
            val operands = ArrayList<PdfObject>()
            var first = -1 // where the operands of the next operator begin

            // the text object being read
            var inText = false
            var btAt = -1
            var firstInsertion = 0         // its insertions begin here (dropped if it is left as it is)
            var plain = true               // only text, colour and state operators, fill or invisible text
            var objShows = 0               // its text made bold
            val replay = StringBuilder()   // its state operators, for after the Q
            var tm = doubleArrayOf(1.0, 0.0, 0.0, 1.0)
            // in effect in the stream (after our insertions): mode; stroke, width and our solid round
            // joins, null/false = the document's own
            var curTr = st.tr
            var curStroke: String? = null
            var curWidth: String? = null
            var curJoin = false

            fun record(raw: String) { if (inText) replay.append(raw).append('\n') }
            fun num(o: PdfObject?) = (o as? PdfNumber)?.text?.toDoubleOrNull()

            fun show(at: Int) {
                if (st.type3) {
                    // its glyphs are drawn by their own content (the mode does not apply), which
                    // would take up the stroke set here
                    if (insertions.size > firstInsertion) plain = false
                    return
                }
                when (st.tr) {
                    0 -> {}
                    3 -> return // invisible (an OCR layer): stays invisible
                    else -> { plain = false; return } // outlined, or clipping (a Q would undo the clip)
                }
                val size = abs(st.fontSize) * sqrt(abs(tm[0] * tm[3] - tm[1] * tm[2]))
                // translucent (a watermark), blended or pattern-filled text, or text of no size: as it
                // is (a stroke over a fill would show where they overlap)
                val bold = st.fillAlpha >= 0.999 && st.strokeAlpha >= 0.999 && st.outerAlpha >= 0.999 && !st.blend && !st.fillPattern &&
                    !st.fillUnknown && size > 0.0
                val sb = StringBuilder()
                if (bold) {
                    if (curTr != 2) { sb.append("2 Tr "); curTr = 2 }
                    if (!curJoin) { sb.append("[] 0 d 1 j "); curJoin = true } // no dashes, no miter spikes
                    val stroke = st.fillAsStroke()
                    if (curStroke != stroke) { sb.append(stroke).append(' '); curStroke = stroke }
                    val w = fmt(job.strength * size)
                    if (curWidth != w) { sb.append("$w w "); curWidth = w }
                    objShows++
                } else if (curTr != 0) {
                    sb.append("0 Tr ")
                    curTr = 0
                }
                if (sb.isNotEmpty()) insertions.add(at to sb.toString().trimEnd())
            }

            fun endText(at: Int) {
                if (plain && objShows > 0) {
                    insertions.add(btAt to "q")
                    insertions.add(at to "Q\n$replay".trimEnd())
                    shows += objShows
                } else {
                    while (insertions.size > firstInsertion) insertions.removeAt(insertions.size - 1)
                }
                inText = false
            }

            /** Whether [font] (a font dictionary or a reference to one) is a Type 3 font. */
            fun isType3(font: PdfObject?) = (job.pdf.resolve(font) as? PdfDict)?.name("Subtype") == "Type3"

            fun extGState(name: PdfObject?) {
                val gs = job.pdf.resolve(resource("ExtGState", (name as? PdfName)?.value ?: return)) as? PdfDict ?: return
                num(job.pdf.resolve(gs["ca"]))?.let { st.fillAlpha = it }
                num(job.pdf.resolve(gs["CA"]))?.let { st.strokeAlpha = it }
                job.pdf.resolve(gs["BM"])?.let { bm ->
                    val first = (bm as? PdfArray)?.items?.firstOrNull()?.let { job.pdf.resolve(it) } ?: bm
                    st.blend = (first as? PdfName)?.value !in setOf("Normal", "Compatible")
                }
                num(job.pdf.resolve(gs["LW"]))?.let { st.width = fmt(it) + " w"; curWidth = null }
                (job.pdf.resolve(gs["Font"]) as? PdfArray)?.items?.let { f ->
                    f.getOrNull(1)?.let { s -> num(job.pdf.resolve(s))?.let { st.fontSize = it } }
                    st.type3 = isType3(f.getOrNull(0))
                }
                if (gs["D"] != null || gs["LJ"] != null) curJoin = false
            }

            /** A fill colour space that is /Pattern (by name, or a resource that is one). */
            fun isPattern(o: PdfObject?): Boolean {
                val n = (o as? PdfName)?.value ?: return false
                if (n == "Pattern") return true
                val cs = job.pdf.resolve(resource("ColorSpace", n))
                return (cs as? PdfName)?.value == "Pattern" || ((cs as? PdfArray)?.items?.firstOrNull() as? PdfName)?.value == "Pattern"
            }

            while (true) {
                p.skipSpace()
                if (p.pos >= data.size) break
                val c = data[p.pos].toInt() and 0xff
                val start = p.pos
                if (PdfParser.isDigit(c) || c == '+'.code || c == '-'.code || c == '.'.code || c == '/'.code ||
                    c == '('.code || c == '<'.code || c == '['.code) {
                    if (operands.isEmpty()) first = start
                    operands.add(p.readObject())
                    continue
                }
                val word = p.readWord()
                if (word.isEmpty()) { p.pos++; operands.clear(); continue } // a stray delimiter
                when (word) {
                    "true", "false", "null" -> {
                        if (operands.isEmpty()) first = start
                        operands.add(if (word == "null") PdfNull else PdfBool(word == "true"))
                        continue
                    }
                }
                val from = if (operands.isEmpty()) start else first
                val raw = String(data, from, p.pos - from, Charsets.ISO_8859_1)
                if (inText && word in NOT_IN_TEXT) plain = false // allowed by pdfium, not wrapped in q/Q here
                when (word) {
                    "q" -> if (stack.size < 4096) stack.addLast(st.copy())
                    "Q" -> stack.removeLastOrNull()?.let { st = it }
                    "BT" -> if (!inText) {
                        inText = true
                        btAt = from
                        firstInsertion = insertions.size
                        plain = true
                        objShows = 0
                        replay.setLength(0)
                        tm = doubleArrayOf(1.0, 0.0, 0.0, 1.0)
                        curTr = st.tr
                        curStroke = null
                        curWidth = null
                        curJoin = false
                    }
                    "ET" -> if (inText) endText(p.pos)
                    "Tf" -> {
                        num(operands.getOrNull(1))?.let { st.fontSize = it }
                        val name = (operands.getOrNull(0) as? PdfName)?.value
                        st.type3 = name != null && isType3(resource("Font", name))
                        record(raw)
                    }
                    "Tc", "Tw", "Tz", "TL", "Ts" -> record(raw)
                    "TD" -> (operands.getOrNull(1) as? PdfNumber)?.text?.let { ty -> // it sets the leading too
                        record((if (ty.startsWith("-")) ty.substring(1) else "-" + ty.removePrefix("+")) + " TL")
                    }
                    "Tr" -> { num(operands.getOrNull(0))?.let { st.tr = it.toInt(); curTr = st.tr }; record(raw) }
                    "g", "rg", "k" -> {
                        st.fillCs = null
                        st.fill = raw
                        st.fillDevice = when (word) { "g" -> "/DeviceGray"; "rg" -> "/DeviceRGB"; else -> "/DeviceCMYK" }
                        st.pendingCs = null
                        st.fillPattern = false
                        st.fillUnknown = false
                        record(raw)
                    }
                    "cs" -> { // the colour drawn stays the one before, until "sc"/"scn" (pdfium)
                        st.pendingCs = raw
                        st.pendingForeign = false
                        st.pendingPattern = isPattern(operands.getOrNull(0))
                        if (st.pendingPattern) st.fillPattern = true
                        record(raw)
                    }
                    "sc", "scn" -> {
                        st.pendingCs?.let {
                            st.fillCs = it
                            st.fillPattern = st.pendingPattern
                            st.fillUnknown = st.pendingForeign
                            st.pendingCs = null
                        }
                        st.fill = raw
                        if (operands.lastOrNull() is PdfName) st.fillPattern = true
                        record(raw)
                    }
                    "G", "RG", "K" -> { st.strokeCs = null; st.stroke = raw; curStroke = null; record(raw) }
                    "CS" -> { st.strokeCs = raw; st.stroke = ""; curStroke = null; record(raw) }
                    "SC", "SCN" -> { st.stroke = raw; curStroke = null; record(raw) }
                    "w" -> { st.width = raw; curWidth = null; record(raw) }
                    "d", "j", "M" -> { curJoin = false; record(raw) }
                    "J", "ri", "i" -> record(raw)
                    "gs" -> { extGState(operands.getOrNull(0)); record(raw) }
                    "Tm" -> if (operands.size >= 6) {
                        tm = doubleArrayOf(num(operands[0]) ?: 1.0, num(operands[1]) ?: 0.0, num(operands[2]) ?: 0.0, num(operands[3]) ?: 1.0)
                    }
                    "Tj", "TJ", "'" -> if (inText) show(from)
                    "\"" -> if (inText) {
                        // it sets the word and character spacing too
                        record("${(operands.getOrNull(0) as? PdfNumber)?.text ?: "0"} Tw ${(operands.getOrNull(1) as? PdfNumber)?.text ?: "0"} Tc")
                        show(from)
                    }
                    "Do" -> { // (in a text object too: that object stays as it is, the form can be bold)
                        val ref = (operands.getOrNull(0) as? PdfName)?.let { resource("XObject", it.value) } as? PdfRef
                        if (ref != null) job.form(ref, st, res, pageRes, depth + 1)
                    }
                    "BI" -> skipInlineImage(data, p)
                }
                operands.clear()
            }
            if (inText) { // never ended: left as it is
                plain = false
                endText(data.size)
            }
        }

        /** After "BI": the image dictionary, "ID", the data and "EI" (left as they are), skipped as pdfium does. */
        private fun skipInlineImage(data: ByteArray, p: PdfParser) {
            val dict = HashMap<String, PdfObject>()
            while (true) {
                p.skipSpace()
                if (p.pos >= data.size) return
                val c = data[p.pos].toInt() and 0xff
                if (c == '/'.code) {
                    val key = (p.readObject() as PdfName).value
                    dict[key] = p.readObject()
                    continue
                }
                val w = p.readWord()
                if (w == "ID") break
                if (w.isEmpty()) p.pos++
            }
            val dataStart = minOf(p.pos + 1, data.size) // one white-space character after ID
            val end = imageDataEnd(dict, data, dataStart)
            if (end in dataStart..data.size) {
                val ei = findEI(data, end, requireText = false)
                if (ei >= 0) { p.pos = ei + 2; return }
            }
            // unknown size: "EI" between white space, followed by text rather than binary data
            val ei = findEI(data, dataStart, requireText = true)
            p.pos = if (ei >= 0) ei + 2 else data.size
        }

        /** The next "EI" keyword at or after [from] (preceded by white space unless right at [from]). */
        private fun findEI(data: ByteArray, from: Int, requireText: Boolean): Int {
            var i = from
            while (i + 1 < data.size) {
                if (data[i] == 'E'.code.toByte() && data[i + 1] == 'I'.code.toByte() &&
                    (i == from || PdfParser.isSpace(data[i - 1].toInt() and 0xff)) &&
                    (i + 2 >= data.size || PdfParser.isSpace(data[i + 2].toInt() and 0xff) ||
                        PdfParser.isDelimiter(data[i + 2].toInt() and 0xff)) &&
                    (!requireText || textFollows(data, i + 2))) return i
                i++
            }
            return -1
        }

        /** Where an inline image's data ends, from its size or its first filter's data; -1 if unknown. */
        private fun imageDataEnd(d: Map<String, PdfObject>, data: ByteArray, start: Int): Int {
            fun int(vararg keys: String) = keys.firstNotNullOfOrNull { (d[it] as? PdfNumber)?.long }
            val filter = when (val f = d["F"] ?: d["Filter"]) {
                is PdfName -> f.value
                is PdfArray -> (f.items.firstOrNull() as? PdfName)?.value
                else -> null
            }
            when (filter) {
                null -> {
                    val w = int("W", "Width") ?: return -1
                    val h = int("H", "Height") ?: return -1
                    val mask = ((d["IM"] ?: d["ImageMask"]) as? PdfBool)?.value == true
                    val bpc = if (mask) 1L else int("BPC", "BitsPerComponent") ?: 1L
                    val comps = if (mask) 1L else components(d["CS"] ?: d["ColorSpace"] ?: PdfName("G"), 0) ?: return -1
                    if (w <= 0 || h <= 0 || bpc <= 0) return -1
                    val size = h * ((w * bpc * comps + 7) / 8)
                    return if (start + size <= data.size) (start + size).toInt() else -1
                }
                "Fl", "FlateDecode" -> {
                    val inf = java.util.zip.Inflater()
                    try {
                        inf.setInput(data, start, data.size - start)
                        val sink = ByteArray(65536)
                        var produced = 0L
                        while (!inf.finished()) {
                            val n = inf.inflate(sink)
                            if (n == 0 && (inf.needsInput() || inf.needsDictionary())) return -1
                            produced += n
                            if (produced > (64L shl 20)) return -1
                        }
                        return data.size - inf.remaining
                    } catch (_: java.util.zip.DataFormatException) {
                        return -1
                    } finally {
                        inf.end()
                    }
                }
                "A85", "ASCII85Decode" -> {
                    for (i in start until data.size - 1) if (data[i] == '~'.code.toByte() && data[i + 1] == '>'.code.toByte()) return i + 2
                    return -1
                }
                "AHx", "ASCIIHexDecode" -> {
                    for (i in start until data.size) if (data[i] == '>'.code.toByte()) return i + 1
                    return -1
                }
                "RL", "RunLengthDecode" -> {
                    var i = start
                    while (i < data.size) {
                        val l = data[i].toInt() and 0xff
                        i += when {
                            l == 128 -> return i + 1
                            l < 128 -> l + 2
                            else -> 2
                        }
                    }
                    return -1
                }
                "DCT", "DCTDecode" -> return jpegEnd(data, start)
                else -> return -1 // CCITT, JBIG2, LZW...: found by "EI"
            }
        }

        /** The number of colour components of an (inline image's) colour space; null if unknown. */
        private fun components(o: PdfObject?, depth: Int): Long? {
            if (depth > 4) return null
            return when (val cs = job.pdf.resolve(o)) {
                is PdfName -> when (cs.value) {
                    "G", "DeviceGray", "CalGray", "I", "Indexed", "Separation" -> 1L
                    "RGB", "DeviceRGB", "CalRGB", "Lab" -> 3L
                    "CMYK", "DeviceCMYK" -> 4L
                    else -> components(resource("ColorSpace", cs.value), depth + 1)
                }
                is PdfArray -> when ((cs.items.firstOrNull() as? PdfName)?.value) {
                    "I", "Indexed", "Separation", "CalGray" -> 1L
                    "CalRGB", "Lab" -> 3L
                    "DeviceN" -> (job.pdf.resolve(cs.items.getOrNull(1)) as? PdfArray)?.items?.size?.toLong()
                    "ICCBased" -> ((job.pdf.resolve(cs.items.getOrNull(1)) as? PdfStream)?.dict?.get("N") as? PdfNumber)?.long
                    else -> components(cs.items.firstOrNull(), depth + 1)
                }
                else -> null
            }
        }

        /** The end of a JPEG (after its EOI marker), walking its segments; -1 if it is not one. */
        private fun jpegEnd(data: ByteArray, start: Int): Int {
            fun b(i: Int) = data[i].toInt() and 0xff
            if (start + 2 > data.size || b(start) != 0xFF || b(start + 1) != 0xD8) return -1
            var q = start + 2
            while (q + 1 < data.size) {
                if (b(q) != 0xFF) return -1
                var m = b(q + 1)
                while (m == 0xFF && q + 2 < data.size) { q++; m = b(q + 1) } // fill bytes
                when {
                    m == 0xD9 -> return q + 2
                    m in 0xD0..0xD7 || m == 0x01 -> q += 2
                    else -> {
                        if (q + 3 >= data.size) return -1
                        q += 2 + ((b(q + 2) shl 8) or b(q + 3))
                        if (m == 0xDA) { // entropy-coded data, up to the next marker
                            while (q + 1 < data.size && !(b(q) == 0xFF && b(q + 1) != 0 && b(q + 1) !in 0xD0..0xD7)) q++
                        }
                    }
                }
            }
            return -1
        }

        /** The bytes after [at] look like content-stream text (no binary in the next 64). */
        private fun textFollows(data: ByteArray, at: Int): Boolean {
            for (k in at until minOf(data.size, at + 64)) {
                val c = data[k].toInt() and 0xff
                if (c < 0x09 || c in 0x0e..0x1f || c > 0x7e) return false
            }
            return true
        }
    }

    private val DEVICE_SPACES = setOf("DeviceGray", "DeviceRGB", "DeviceCMYK", "Pattern")

    /** Operators a text object may hold for pdfium but that rule out wrapping it in q/Q. */
    private val NOT_IN_TEXT = setOf("q", "Q", "cm", "Do", "BI", "sh", "BT", "d0", "d1",
        "m", "l", "c", "v", "y", "h", "re", "S", "s", "f", "F", "f*", "B", "B*", "b", "b*", "n", "W", "W*")

    private fun fmt(v: Double) = String.format(Locale.ROOT, "%.4f", v).trimEnd('0').trimEnd('.')
}
