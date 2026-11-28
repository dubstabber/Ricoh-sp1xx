package sp1xx.app.pdf

import java.nio.ByteBuffer
import java.nio.CharBuffer
import java.nio.charset.CodingErrorAction
import java.security.MessageDigest
import java.text.Normalizer
import javax.crypto.Cipher
import javax.crypto.spec.IvParameterSpec
import javax.crypto.spec.SecretKeySpec

/** Encryption we cannot undo; [noPasswordHelps]: whatever password the user types. */
class UnsupportedEncryption(message: String, val noPasswordHelps: Boolean) : Exception(message)

/**
 * The Standard security handler (ISO 32000-2 section 7.6.4): revisions 2-6,
 * RC4 and AES-128/256, crypt filters. [authenticate] checks a user or owner
 * password; then strings and streams decrypt. Where writers and readers
 * differ (key lengths, the metadata tag, password encodings), the variants
 * pdfium and pdf.js accept are tried and the password check decides.
 */
class StandardSecurity private constructor(
    private val v: Int,
    private val r: Int,
    private val o: ByteArray,
    private val u: ByteArray,
    private val oe: ByteArray,
    private val ue: ByteArray,
    private val perms: ByteArray,
    private val p: Int,
    private val id0: ByteArray,
    val encryptMetadata: Boolean,
    private val keyLengths: List<Int>, // file key lengths to try (R2-R4), the likeliest first
    private val filters: Map<String, Method>,
    private val stmF: String,
    private val strF: String,
    private val eff: String,
) {
    /** UNSPECIFIED: a crypt filter without /CFM (RC4 or nothing: see [unspecifiedIsRc4]). */
    enum class Method { IDENTITY, RC4, AESV2, AESV3, UNSPECIFIED }

    private var key: ByteArray? = null

    /** Opened with the owner password (not just the user password). */
    var byOwner = false
        private set

    /** V4 with a key shorter than 16 bytes: Acrobat pads it to 16 for the object keys (see [padShortKey]). */
    val shortV4Key get() = v == 4 && (key?.size ?: 16) < 16

    /** Pad a short V4 key with zeros to 16 bytes for the object keys, as Acrobat and pdf.js do (issue 19484). */
    var padShortKey = false

    /** A default crypt filter has no /CFM: the spec says none, pdfium (Android 15) RC4; a trial decides. */
    val unspecifiedDefault get() = filters[stmF] == Method.UNSPECIFIED || filters[strF] == Method.UNSPECIFIED

    /** How a filter without /CFM decrypts. */
    var unspecifiedIsRc4 = true

    /** Tries [password] as the user, then the owner password, in the encodings writers use. */
    fun authenticate(password: String): Boolean {
        for (pw in candidates(password)) {
            val k = if (r >= 5) {
                userKeyV5(pw) ?: if (pw.isNotEmpty()) ownerKeyV5(pw)?.also { byOwner = true } else null
            } else {
                keyR4(pw)
            }
            if (k != null) { key = k; return true }
        }
        return false
    }

    /** A string of object [num] [gen], decrypted. */
    fun decryptString(data: ByteArray, num: Int, gen: Int): ByteArray = crypt(method(strF), data, num, gen)

    /**
     * A stream's stored data decrypted (still filtered); [cryptFilter] from
     * its /Crypt filter, if any; [catalogMetadata]: it is the catalog's
     * /Metadata, stored in clear when EncryptMetadata is false.
     */
    fun decryptStream(s: PdfStream, num: Int, gen: Int, cryptFilter: String?, catalogMetadata: Boolean = false): ByteArray {
        if (s.dict.name("Type") == "XRef") return s.data // never encrypted
        if (keepsMetadata(s, catalogMetadata, cryptFilter)) return s.data
        val name = cryptFilter ?: if (s.dict.name("Type") == "EmbeddedFile" && v >= 4) eff else stmF
        return crypt(method(name), s.data, num, gen)
    }

    /** The catalog's metadata stream, stored unencrypted (dictionary and data). */
    fun keepsMetadata(s: PdfStream, catalogMetadata: Boolean, cryptFilter: String?) =
        catalogMetadata && !encryptMetadata && v >= 4 && cryptFilter == null && s.dict.name("Type") == "Metadata"

    private fun method(name: String): Method {
        if (v < 4) return Method.RC4
        if (name == "Identity") return Method.IDENTITY
        var m = filters[name] ?: return Method.IDENTITY // a /Crypt filter naming nothing: no decryption (as pdf.js)
        if (m == Method.UNSPECIFIED) m = if (unspecifiedIsRc4) Method.RC4 else Method.IDENTITY
        return if (v >= 5 && m != Method.IDENTITY) Method.AESV3 else m // V5 is AES-256 whatever the filter says
    }

    private fun crypt(m: Method, data: ByteArray, num: Int, gen: Int): ByteArray {
        val k = key ?: throw IllegalStateException("not authenticated")
        return when (m) {
            Method.IDENTITY, Method.UNSPECIFIED -> data
            Method.RC4 -> rc4(objectKey(k, num, gen, aes = false), data)
            Method.AESV2 -> aesDecrypt(objectKey(k, num, gen, aes = true), data)
            Method.AESV3 -> aesDecrypt(if (k.size == 32) k else k.copyOf(32), data)
        }
    }

    // --------------------------------------------------- revisions 2-4

    /** Algorithm 1: the key of one object; for AES the whole digest (an AES-128 key whatever the file key). */
    private fun objectKey(fileKey: ByteArray, num: Int, gen: Int, aes: Boolean): ByteArray {
        if (fileKey.size == 32) return fileKey // AES-256 (V5) uses the file key
        val base = if (padShortKey && v == 4 && fileKey.size < 16) fileKey.copyOf(16) else fileKey
        val md = md5()
        md.update(base)
        md.update(byteArrayOf(num.toByte(), (num shr 8).toByte(), (num shr 16).toByte(), gen.toByte(), (gen shr 8).toByte()))
        if (aes) md.update(SALT)
        val d = md.digest()
        return if (aes) d else d.copyOf(minOf(base.size + 5, 16))
    }

    /**
     * R2-R4: the user password, then (when not empty) the owner password,
     * for each key length, metadata tag and /O variant (spec first).
     */
    private fun keyR4(pw: ByteArray): ByteArray? {
        val spec = r >= 4 && !encryptMetadata
        val tags = if (r >= 3 && !encryptMetadata) listOf(spec, !spec) else listOf(false)
        val os = if (o.size > 32) listOf(o.copyOf(32), o) else listOf(o) // pdfium hashes the whole /O
        for (n in keyLengths) for (tag in tags) for (oo in os) {
            userKey(pw, n, tag, oo)?.let { return it }
            if (pw.isNotEmpty()) ownerKey(pw, n, tag, oo)?.let { byOwner = true; return it }
        }
        return null
    }

    /** Algorithm 2: the file key from a (padded) user password. */
    private fun fileKey(padded: ByteArray, n: Int, tag: Boolean, oo: ByteArray): ByteArray {
        val md = md5()
        md.update(padded, 0, 32)
        md.update(oo)
        md.update(byteArrayOf(p.toByte(), (p shr 8).toByte(), (p shr 16).toByte(), (p shr 24).toByte()))
        md.update(id0)
        if (tag) md.update(byteArrayOf(-1, -1, -1, -1))
        var h = md.digest()
        if (r >= 3) repeat(50) { h = md5().digest(h.copyOf(n)) }
        return h.copyOf(n)
    }

    /** Algorithms 4-6: the file key if [pw] is the user password. */
    private fun userKey(pw: ByteArray, n: Int, tag: Boolean, oo: ByteArray): ByteArray? {
        val k = fileKey(pad(pw), n, tag, oo)
        val ok = if (r == 2) {
            val x = rc4(k, PAD)
            x.contentEquals(u.copyOf(32)) || x.copyOf(16).contentEquals(u.copyOf(16)) // pdfium accepts 16 bytes too
        } else {
            val md = md5()
            md.update(PAD)
            md.update(id0)
            var x = rc4(k, md.digest())
            for (i in 1..19) x = rc4(xor(k, i), x)
            x.contentEquals(u.copyOf(16))
        }
        return if (ok) k else null
    }

    /** Algorithm 7: the owner password gives the user password, which gives the key. */
    private fun ownerKey(pw: ByteArray, n: Int, tag: Boolean, oo: ByteArray): ByteArray? {
        var h = md5().digest(pad(pw))
        if (r >= 3) repeat(50) { h = md5().digest(h) }
        val k = h.copyOf(n)
        var x = o.copyOf(32)
        if (r == 2) x = rc4(k, x) else for (i in 19 downTo 0) x = rc4(xor(k, i), x)
        return userKey(x, n, tag, oo)
    }

    // ---------------------------------------------------- revisions 5-6

    private fun userKeyV5(pw: ByteArray): ByteArray? {
        if (!hashV5(pw, u.copyOfRange(32, 40), EMPTY).contentEquals(u.copyOf(32))) return null
        return aesNoPad(hashV5(pw, u.copyOfRange(40, 48), EMPTY), ue.copyOf(32)).takeIf { permsOk(it) }
    }

    private fun ownerKeyV5(pw: ByteArray): ByteArray? {
        val udata = u.copyOf(48)
        if (!hashV5(pw, o.copyOfRange(32, 40), udata).contentEquals(o.copyOf(32))) return null
        return aesNoPad(hashV5(pw, o.copyOfRange(40, 48), udata), oe.copyOf(32)).takeIf { permsOk(it) }
    }

    /** /Perms, when there is one, decrypts with the right file key to "adb" at bytes 9-11 (pdfium checks it). */
    private fun permsOk(k: ByteArray): Boolean {
        if (perms.size < 16) return true
        val b = aesNoPad(k, perms.copyOf(16)) // one block with a zero IV: AES-ECB
        return b[9] == 'a'.code.toByte() && b[10] == 'd'.code.toByte() && b[11] == 'b'.code.toByte()
    }

    /** R5: SHA-256; R6: Algorithm 2.B. */
    private fun hashV5(pw: ByteArray, salt: ByteArray, udata: ByteArray): ByteArray {
        var k = sha("SHA-256", pw, salt, udata)
        if (r == 5) return k
        var round = 0
        while (true) {
            val one = pw.size + k.size + udata.size
            val k1 = ByteArray(one * 64)
            for (i in 0 until 64) {
                System.arraycopy(pw, 0, k1, i * one, pw.size)
                System.arraycopy(k, 0, k1, i * one + pw.size, k.size)
                System.arraycopy(udata, 0, k1, i * one + pw.size + k.size, udata.size)
            }
            val c = Cipher.getInstance("AES/CBC/NoPadding")
            c.init(Cipher.ENCRYPT_MODE, SecretKeySpec(k, 0, 16, "AES"), IvParameterSpec(k, 16, 16))
            val e = c.doFinal(k1)
            var sum = 0
            for (i in 0 until 16) sum += e[i].toInt() and 0xff
            k = when (sum % 3) {
                0 -> sha("SHA-256", e)
                1 -> sha("SHA-384", e)
                else -> sha("SHA-512", e)
            }
            round++
            if (round >= 64 && (e[e.size - 1].toInt() and 0xff) <= round - 32) break
        }
        return k.copyOf(32)
    }

    /** The UE/OE key: AES-256 without padding, zero IV. */
    private fun aesNoPad(k: ByteArray, data: ByteArray): ByteArray {
        val c = Cipher.getInstance("AES/CBC/NoPadding")
        c.init(Cipher.DECRYPT_MODE, SecretKeySpec(k, "AES"), IvParameterSpec(ByteArray(16)))
        return c.doFinal(data)
    }

    // ------------------------------------------------------------ helpers

    /**
     * The password as bytes, in the encodings writers use (the standard one
     * first): R2-R4 PDFDocEncoding, Latin-1, each character's low byte
     * (pdfium, pdf.js), Windows-1252, UTF-8 (Ghostscript); R5-R6 SASLprep'd
     * UTF-8 cut to 127 bytes, plain UTF-8, and both uncut (qpdf does not cut).
     */
    private fun candidates(password: String): List<ByteArray> {
        val list = ArrayList<ByteArray>()
        fun add(b: ByteArray?) { if (b != null && list.none { it.contentEquals(b) }) list.add(b) }
        if (r >= 5) {
            val prepped = saslPrep(password).toByteArray(Charsets.UTF_8)
            val utf8 = password.toByteArray(Charsets.UTF_8)
            add(prepped.truncated(127))
            add(utf8.truncated(127))
            add(prepped)
            add(utf8)
            add(String(utf8, Charsets.ISO_8859_1).toByteArray(Charsets.UTF_8).truncated(127)) // UTF-8 twice (pdfium's retry)
        } else {
            add(pdfDocEncoding(password))
            add(latin1(password))
            add(ByteArray(password.length) { password[it].code.toByte() })
            add(windows1252(password))
            add(password.toByteArray(Charsets.UTF_8))
        }
        return list
    }

    private fun ByteArray.truncated(n: Int) = if (size > n) copyOf(n) else this

    companion object {
        private val PAD = byteArrayOf(
            0x28, 0xBF.toByte(), 0x4E, 0x5E, 0x4E, 0x75, 0x8A.toByte(), 0x41, 0x64, 0x00, 0x4E, 0x56, 0xFF.toByte(),
            0xFA.toByte(), 0x01, 0x08, 0x2E, 0x2E, 0x00, 0xB6.toByte(), 0xD0.toByte(), 0x68, 0x3E, 0x80.toByte(),
            0x2F, 0x0C, 0xA9.toByte(), 0xFE.toByte(), 0x64, 0x53, 0x69, 0x7A)
        private val SALT = byteArrayOf(0x73, 0x41, 0x6C, 0x54) // "sAlT"
        private val EMPTY = ByteArray(0)

        /**
         * Reads an /Encrypt dictionary; [id0] is the first /ID string, [res]
         * resolves indirect values (never encrypted themselves). Throws
         * [UnsupportedEncryption].
         */
        fun read(d: PdfDict, id0: ByteArray, res: (PdfObject?) -> PdfObject?): StandardSecurity {
            fun g(k: String) = res(d[k])
            fun name(k: String) = (g(k) as? PdfName)?.value
            fun int(k: String) = (g(k) as? PdfNumber)?.int
            fun bytes(k: String) = (g(k) as? PdfString)?.bytes ?: ByteArray(0)
            val filter = name("Filter")
            if (filter != "Standard") throw UnsupportedEncryption(
                if (filter == "Adobe.PubSec" || name("SubFilter")?.startsWith("adbe.pkcs7") == true)
                    "This PDF is encrypted for certificate holders, not with a password; it cannot be opened here."
                else "This PDF uses the “${filter ?: "?"}” security handler, which is not supported.", true)
            val v = int("V") ?: 0 // 0 or none: 40-bit RC4, as pdfium reads it
            // (pdfium refuses every password without /R, and V3: no password helps)
            val r = int("R") ?: throw UnsupportedEncryption("The PDF's encryption has no revision number.", true)
            if (v !in listOf(0, 1, 2, 4, 5) || r !in 2..6)
                throw UnsupportedEncryption("This PDF's encryption (V$v R$r) is not supported.", v == 3)
            val encryptMetadata = (g("EncryptMetadata") as? PdfBool)?.value ?: true
            val filters = HashMap<String, Method>()
            val lengths = HashMap<String, Int>()
            val stmF = name("StmF") ?: "Identity"
            val strF = name("StrF") ?: "Identity"
            val effName = name("EFF")
            if (v >= 4) {
                (g("CF") as? PdfDict)?.map?.forEach { (fname, value) ->
                    val cf = res(value) as? PdfDict ?: return@forEach
                    filters[fname] = when (val cfm = (res(cf["CFM"]) as? PdfName)?.value) {
                        "V2" -> Method.RC4
                        "AESV2" -> Method.AESV2
                        "AESV3" -> Method.AESV3
                        "None" -> Method.IDENTITY
                        null -> Method.UNSPECIFIED
                        else -> throw UnsupportedEncryption("This PDF's crypt filter “$cfm” is not supported.", false)
                    }
                    (res(cf["Length"]) as? PdfNumber)?.int?.let { lengths[fname] = it }
                }
                // a default filter named but not defined: refuse, as pdfium and pdf.js do
                for (f in setOf(stmF, strF)) if (f != "Identity" && f !in filters)
                    throw UnsupportedEncryption("The PDF's encryption names a crypt filter (“$f”) it does not define.", true)
            }
            // /EFF only steers embedded files; one naming no filter means StmF (pdfium ignores /EFF)
            val eff = effName?.takeIf { it == "Identity" || it in filters } ?: stmF
            val lengthBits = int("Length")?.takeIf { it > 0 }
            val keyLengths = LinkedHashSet<Int>()
            when {
                v >= 5 -> keyLengths.add(32)
                v == 4 -> {
                    // a crypt filter's /Length is in bytes as Acrobat writes it (bits by the spec)
                    (lengths[stmF] ?: lengths[strF])?.takeIf { it > 0 }?.let { keyLengths.add(if (it < 40) it else it / 8) }
                    lengthBits?.let { keyLengths.add(it / 8) }
                    keyLengths.add(16)
                }
                v <= 1 -> keyLengths.add(5)
                else -> {
                    keyLengths.add((lengthBits ?: 40) / 8)
                    if (r == 2) keyLengths.add(5)
                }
            }
            val clamped = keyLengths.map { if (v >= 5) it else it.coerceIn(5, 16) }.distinct()
            val o = bytes("O")
            val u = bytes("U")
            // R2-R4 compare 16 bytes of /U (pdfium accepts a /U of 16)
            if (o.size < 32 || u.size < (if (r <= 4) 16 else 32))
                throw UnsupportedEncryption("The PDF's encryption data is damaged.", false)
            if (r >= 5 && (o.size < 48 || u.size < 48 || bytes("OE").size < 32 || bytes("UE").size < 32))
                throw UnsupportedEncryption("The PDF's encryption data is damaged.", false)
            val p = (g("P") as? PdfNumber)?.long?.toInt() ?: -1
            return StandardSecurity(v, r, o, u, bytes("OE"), bytes("UE"), bytes("Perms"), p, id0, encryptMetadata, clamped,
                filters, stmF, strF, eff)
        }

        private fun md5() = MessageDigest.getInstance("MD5")

        private fun sha(alg: String, vararg parts: ByteArray): ByteArray {
            val md = MessageDigest.getInstance(alg)
            for (x in parts) md.update(x)
            return md.digest()
        }

        private fun pad(pw: ByteArray): ByteArray {
            val out = ByteArray(32)
            val n = minOf(32, pw.size)
            System.arraycopy(pw, 0, out, 0, n)
            System.arraycopy(PAD, 0, out, n, 32 - n)
            return out
        }

        private fun xor(k: ByteArray, i: Int) = ByteArray(k.size) { (k[it].toInt() xor i).toByte() }

        fun rc4(key: ByteArray, data: ByteArray): ByteArray {
            val s = IntArray(256) { it }
            var j = 0
            for (i in 0 until 256) {
                j = (j + s[i] + (key[i % key.size].toInt() and 0xff)) and 0xff
                val t = s[i]; s[i] = s[j]; s[j] = t
            }
            val out = ByteArray(data.size)
            var i = 0
            j = 0
            for (n in data.indices) {
                i = (i + 1) and 0xff
                j = (j + s[i]) and 0xff
                val t = s[i]; s[i] = s[j]; s[j] = t
                out[n] = (data[n].toInt() xor s[(s[i] + s[j]) and 0xff]).toByte()
            }
            return out
        }

        /**
         * AES-CBC with the IV in the first 16 bytes (16 bytes or fewer: an empty
         * string) and PKCS#5 padding. As pdf.js does: an incomplete last block
         * is dropped, and padding is only removed when it is valid.
         */
        fun aesDecrypt(key: ByteArray, data: ByteArray): ByteArray {
            val n = (data.size - 16) / 16 * 16
            if (data.size <= 16 || n == 0) return ByteArray(0)
            val c = Cipher.getInstance("AES/CBC/NoPadding")
            c.init(Cipher.DECRYPT_MODE, SecretKeySpec(key, "AES"), IvParameterSpec(data, 0, 16))
            val plain = c.doFinal(data, 16, n)
            val padLen = plain[plain.size - 1].toInt() and 0xff
            if (padLen !in 1..16 || padLen > plain.size) return plain
            for (i in plain.size - padLen until plain.size) if ((plain[i].toInt() and 0xff) != padLen) return plain
            return plain.copyOf(plain.size - padLen)
        }

        // ---------------------------------------------- password encodings

        private fun latin1(s: String): ByteArray? =
            if (s.all { it.code <= 0xff }) s.toByteArray(Charsets.ISO_8859_1) else null

        private fun windows1252(s: String): ByteArray? = try {
            val e = java.nio.charset.Charset.forName("windows-1252").newEncoder()
                .onUnmappableCharacter(CodingErrorAction.REPORT).onMalformedInput(CodingErrorAction.REPORT)
            val b: ByteBuffer = e.encode(CharBuffer.wrap(s))
            ByteArray(b.remaining()).also { b.get(it) }
        } catch (_: Exception) {
            null
        }

        /** PDFDocEncoding (ISO 32000-2 annex D); null if a character is not in it. */
        private fun pdfDocEncoding(s: String): ByteArray? {
            val out = ByteArray(s.length)
            for ((i, ch) in s.withIndex()) {
                val c = ch.code
                out[i] = when {
                    c in 0x20..0x7e || c == 9 || c == 10 || c == 13 -> c
                    c in 0xa1..0xff && c != 0xad -> c
                    else -> PDFDOC_HIGH.indexOf(ch).let { k ->
                        if (k >= 0 && k != 0x1f) 0x80 + k
                        else PDFDOC_LOW.indexOf(ch).let { m -> if (m >= 0) 0x18 + m else return null }
                    }
                }.toByte()
            }
            return out
        }

        // 0x80-0xA0 (0x9F, shown as "?", is undefined) and 0x18-0x1F
        private const val PDFDOC_HIGH = "•†‡…—–ƒ⁄‹›−‰„“”‘’‚™ﬁﬂŁŒŠŸŽıłœšž?€"
        private const val PDFDOC_LOW = "˘ˇˆ˙˝˛˚˜"

        /** SASLprep (RFC 4013) as far as passwords need it: spaces mapped, invisibles removed, NFKC. */
        fun saslPrep(s: String): String {
            val sb = StringBuilder(s.length)
            for (ch in s) {
                val c = ch.code
                when {
                    c == 0x00AD || c == 0x034F || c == 0x1806 || c in 0x180B..0x180D || c in 0x200B..0x200D ||
                        c == 0x2060 || c in 0xFE00..0xFE0F || c == 0xFEFF -> {} // mapped to nothing
                    c == 0x00A0 || c == 0x1680 || c in 0x2000..0x200A || c == 0x202F || c == 0x205F ||
                        c == 0x3000 -> sb.append(' ')
                    else -> sb.append(ch)
                }
            }
            return Normalizer.normalize(sb, Normalizer.Form.NFKC)
        }
    }
}
