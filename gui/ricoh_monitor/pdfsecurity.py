"""
Encrypted PDFs: a port of the Android app's pdf/PdfSecurity.kt (the
Standard security handler, ISO 32000-2 section 7.6.4: revisions 2-6, RC4
and AES-128/256, crypt filters) and pdf/PdfDecryptor.kt (a decrypted copy
of a password-protected PDF).

AES uses the `cryptography` module when it is installed, else the plain
Python implementation here (slower, the same results); RC4 likewise.
"""
import hashlib
import os
import struct
import unicodedata
import zlib

from .i18n import _
from . import pdfcopy
from .pdffile import FREE, PdfFile
from .pdfsyntax import (
    MAX_DEPTH, PdfArray, PdfBool, PdfDict, PdfError, PdfName, PdfNull,
    PdfNumber, PdfRef, PdfStream, PdfString, to_int32,
)

MAX_INPUT = 96 << 20


class CryptoError(Exception):
    """A key or cipher the AES implementation refuses (no password changes that)."""


# ------------------------------------------------------------------ AES

def _make_tables():
    def xtime(a):
        a <<= 1
        return a ^ 0x11B if a & 0x100 else a

    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x ^= xtime(x)
    for i in range(255, 512):
        exp[i] = exp[i - 255]

    def mul(a, b):
        return 0 if a == 0 or b == 0 else exp[log[a] + log[b]]

    sbox = [0] * 256
    inv = [0] * 256
    for i in range(256):
        y = 0 if i == 0 else exp[255 - log[i]]
        s = y
        for k in range(1, 5):
            s ^= ((y << k) | (y >> (8 - k))) & 0xFF
        s ^= 0x63
        sbox[i] = s
        inv[s] = i
    te = [[0] * 256 for _ in range(4)]
    td = [[0] * 256 for _ in range(4)]
    for i in range(256):
        s = sbox[i]
        w = (mul(s, 2) << 24) | (s << 16) | (s << 8) | mul(s, 3)
        si = inv[i]
        v = (mul(si, 14) << 24) | (mul(si, 9) << 16) | (mul(si, 13) << 8) | mul(si, 11)
        for k in range(4):
            te[k][i] = w
            td[k][i] = v
            w = ((w >> 8) | (w << 24)) & 0xFFFFFFFF
            v = ((v >> 8) | (v << 24)) & 0xFFFFFFFF
    return sbox, inv, te, td


_SBOX, _INV_SBOX, _TE, _TD = _make_tables()


class _PyAes:
    """AES (FIPS-197) in plain Python, for when `cryptography` is missing."""

    def __init__(self, key):
        nk = len(key) // 4
        if len(key) not in (16, 24, 32):
            raise CryptoError("bad AES key length")
        nr = nk + 6
        rk = list(struct.unpack(">%dI" % nk, key))
        rcon = 1
        sb = _SBOX
        for i in range(nk, 4 * (nr + 1)):
            t = rk[i - 1]
            if i % nk == 0:
                t = ((sb[(t >> 16) & 255] << 24) | (sb[(t >> 8) & 255] << 16) |
                     (sb[t & 255] << 8) | sb[t >> 24]) ^ (rcon << 24)
                rcon = (rcon << 1) ^ (0x11B if rcon & 0x80 else 0)
            elif nk > 6 and i % nk == 4:
                t = (sb[t >> 24] << 24) | (sb[(t >> 16) & 255] << 16) | \
                    (sb[(t >> 8) & 255] << 8) | sb[t & 255]
            rk.append(rk[i - nk] ^ t)
        self.nr = nr
        self.ek = rk
        # the equivalent inverse cipher's keys
        td0, td1, td2, td3 = _TD
        dk = []
        for r in range(nr, -1, -1):
            words = rk[4 * r:4 * r + 4]
            if 0 < r < nr:
                words = [td0[sb[w >> 24]] ^ td1[sb[(w >> 16) & 255]] ^
                         td2[sb[(w >> 8) & 255]] ^ td3[sb[w & 255]] for w in words]
            dk.extend(words)
        self.dk = dk

    def encrypt_cbc(self, iv, data):
        te0, te1, te2, te3 = _TE
        sb = _SBOX
        rk = self.ek
        nr = self.nr
        p0, p1, p2, p3 = struct.unpack(">4I", iv)
        out = []
        for b0, b1, b2, b3 in struct.iter_unpack(">4I", data):
            s0 = b0 ^ p0 ^ rk[0]
            s1 = b1 ^ p1 ^ rk[1]
            s2 = b2 ^ p2 ^ rk[2]
            s3 = b3 ^ p3 ^ rk[3]
            k = 4
            for _r in range(nr - 1):
                t0 = te0[s0 >> 24] ^ te1[(s1 >> 16) & 255] ^ \
                     te2[(s2 >> 8) & 255] ^ te3[s3 & 255] ^ rk[k]
                t1 = te0[s1 >> 24] ^ te1[(s2 >> 16) & 255] ^ \
                     te2[(s3 >> 8) & 255] ^ te3[s0 & 255] ^ rk[k + 1]
                t2 = te0[s2 >> 24] ^ te1[(s3 >> 16) & 255] ^ \
                     te2[(s0 >> 8) & 255] ^ te3[s1 & 255] ^ rk[k + 2]
                t3 = te0[s3 >> 24] ^ te1[(s0 >> 16) & 255] ^ \
                     te2[(s1 >> 8) & 255] ^ te3[s2 & 255] ^ rk[k + 3]
                s0, s1, s2, s3 = t0, t1, t2, t3
                k += 4
            p0 = ((sb[s0 >> 24] << 24) | (sb[(s1 >> 16) & 255] << 16) |
                  (sb[(s2 >> 8) & 255] << 8) | sb[s3 & 255]) ^ rk[k]
            p1 = ((sb[s1 >> 24] << 24) | (sb[(s2 >> 16) & 255] << 16) |
                  (sb[(s3 >> 8) & 255] << 8) | sb[s0 & 255]) ^ rk[k + 1]
            p2 = ((sb[s2 >> 24] << 24) | (sb[(s3 >> 16) & 255] << 16) |
                  (sb[(s0 >> 8) & 255] << 8) | sb[s1 & 255]) ^ rk[k + 2]
            p3 = ((sb[s3 >> 24] << 24) | (sb[(s0 >> 16) & 255] << 16) |
                  (sb[(s1 >> 8) & 255] << 8) | sb[s2 & 255]) ^ rk[k + 3]
            out.append(struct.pack(">4I", p0, p1, p2, p3))
        return b"".join(out)

    def decrypt_cbc(self, iv, data):
        td0, td1, td2, td3 = _TD
        isb = _INV_SBOX
        rk = self.dk
        nr = self.nr
        c0, c1, c2, c3 = struct.unpack(">4I", iv)
        out = []
        for b0, b1, b2, b3 in struct.iter_unpack(">4I", data):
            s0 = b0 ^ rk[0]
            s1 = b1 ^ rk[1]
            s2 = b2 ^ rk[2]
            s3 = b3 ^ rk[3]
            k = 4
            for _r in range(nr - 1):
                t0 = td0[s0 >> 24] ^ td1[(s3 >> 16) & 255] ^ \
                     td2[(s2 >> 8) & 255] ^ td3[s1 & 255] ^ rk[k]
                t1 = td0[s1 >> 24] ^ td1[(s0 >> 16) & 255] ^ \
                     td2[(s3 >> 8) & 255] ^ td3[s2 & 255] ^ rk[k + 1]
                t2 = td0[s2 >> 24] ^ td1[(s1 >> 16) & 255] ^ \
                     td2[(s0 >> 8) & 255] ^ td3[s3 & 255] ^ rk[k + 2]
                t3 = td0[s3 >> 24] ^ td1[(s2 >> 16) & 255] ^ \
                     td2[(s1 >> 8) & 255] ^ td3[s0 & 255] ^ rk[k + 3]
                s0, s1, s2, s3 = t0, t1, t2, t3
                k += 4
            o0 = ((isb[s0 >> 24] << 24) | (isb[(s3 >> 16) & 255] << 16) |
                  (isb[(s2 >> 8) & 255] << 8) | isb[s1 & 255]) ^ rk[k]
            o1 = ((isb[s1 >> 24] << 24) | (isb[(s0 >> 16) & 255] << 16) |
                  (isb[(s3 >> 8) & 255] << 8) | isb[s2 & 255]) ^ rk[k + 1]
            o2 = ((isb[s2 >> 24] << 24) | (isb[(s1 >> 16) & 255] << 16) |
                  (isb[(s0 >> 8) & 255] << 8) | isb[s3 & 255]) ^ rk[k + 2]
            o3 = ((isb[s3 >> 24] << 24) | (isb[(s2 >> 16) & 255] << 16) |
                  (isb[(s1 >> 8) & 255] << 8) | isb[s0 & 255]) ^ rk[k + 3]
            out.append(struct.pack(">4I", o0 ^ c0, o1 ^ c1, o2 ^ c2, o3 ^ c3))
            c0, c1, c2, c3 = b0, b1, b2, b3
        return b"".join(out)


try:  # the `cryptography` module, when it is there: much faster
    from cryptography.hazmat.primitives.ciphers import (
        Cipher as _Cipher, algorithms as _alg, modes as _modes)
except Exception:  # noqa: BLE001 (missing, or broken)
    _Cipher = None
try:
    from cryptography.hazmat.decrepit.ciphers.algorithms import ARC4 as _ARC4
except Exception:  # noqa: BLE001
    _ARC4 = None

# tests set this to False to try the plain Python implementations
use_cryptography = _Cipher is not None


def _aes_cbc(key, iv, data, encrypt):
    if len(key) not in (16, 24, 32) or len(iv) != 16 or len(data) % 16:
        raise CryptoError("bad AES key or data length")
    if use_cryptography and _Cipher is not None:
        try:
            c = _Cipher(_alg.AES(bytes(key)), _modes.CBC(bytes(iv)))
            x = c.encryptor() if encrypt else c.decryptor()
            return x.update(bytes(data)) + x.finalize()
        except ValueError as e:
            raise CryptoError(str(e))
    a = _PyAes(bytes(key))
    return a.encrypt_cbc(iv, data) if encrypt else a.decrypt_cbc(iv, data)


def rc4(key, data):
    if use_cryptography and _ARC4 is not None and len(data) >= 256 and \
            len(key) * 8 in (40, 56, 64, 80, 128, 160, 192, 256):
        try:
            x = _Cipher(_ARC4(bytes(key)), mode=None).decryptor()
            return x.update(bytes(data)) + x.finalize()
        except Exception:  # noqa: BLE001 (refused: done here instead)
            pass
    s = list(range(256))
    j = 0
    kl = len(key)
    for i in range(256):
        j = (j + s[i] + key[i % kl]) & 255
        s[i], s[j] = s[j], s[i]
    out = bytearray(len(data))
    i = j = 0
    for n, c in enumerate(data):
        i = (i + 1) & 255
        si = s[i]
        j = (j + si) & 255
        sj = s[j]
        s[i] = sj
        s[j] = si
        out[n] = c ^ s[(si + sj) & 255]
    return bytes(out)


def aes_decrypt(key, data):
    """
    AES-CBC with the IV in the first 16 bytes (16 bytes or fewer: an empty
    string) and PKCS#5 padding. As pdf.js does: an incomplete last block is
    dropped, and padding is only removed when it is valid.
    """
    if len(data) <= 16:
        return b""
    n = (len(data) - 16) // 16 * 16
    if n == 0:
        return b""
    plain = _aes_cbc(key, data[:16], data[16:16 + n], False)
    pad = plain[-1]
    if not 1 <= pad <= 16 or pad > len(plain):
        return plain
    if any(b != pad for b in plain[len(plain) - pad:]):
        return plain
    return plain[:len(plain) - pad]


def _md5(*parts):
    h = hashlib.md5(usedforsecurity=False)
    for p in parts:
        h.update(p)
    return h.digest()


def _copy_of(b, n):
    return b[:n] if len(b) >= n else b + bytes(n - len(b))


_PAD = bytes((
    0x28, 0xBF, 0x4E, 0x5E, 0x4E, 0x75, 0x8A, 0x41, 0x64, 0x00, 0x4E, 0x56, 0xFF,
    0xFA, 0x01, 0x08, 0x2E, 0x2E, 0x00, 0xB6, 0xD0, 0x68, 0x3E, 0x80,
    0x2F, 0x0C, 0xA9, 0xFE, 0x64, 0x53, 0x69, 0x7A))
_SALT = b"sAlT"


def _pad(pw):
    n = min(32, len(pw))
    return pw[:n] + _PAD[:32 - n]


def _xor(k, i):
    return bytes(b ^ i for b in k)


# ------------------------------------------------------- the handler

IDENTITY, RC4, AESV2, AESV3, UNSPECIFIED = "IDENTITY", "RC4", "AESV2", "AESV3", "UNSPECIFIED"


class UnsupportedEncryption(Exception):
    """Encryption we cannot undo; [no_password_helps]: whatever password the user types."""

    def __init__(self, message, no_password_helps):
        super().__init__(message)
        self.no_password_helps = no_password_helps


class StandardSecurity:
    """
    The Standard security handler. authenticate() checks a user or owner
    password; then strings and streams decrypt. Where writers and readers
    differ (key lengths, the metadata tag, password encodings), the variants
    pdfium and pdf.js accept are tried and the password check decides.
    """

    def __init__(self, v, r, o, u, oe, ue, perms, p, id0, encrypt_metadata, key_lengths,
                 filters, stm_f, str_f, eff):
        self.v = v
        self.r = r
        self.o = o
        self.u = u
        self.oe = oe
        self.ue = ue
        self.perms = perms
        self.p = p
        self.id0 = id0
        self.encrypt_metadata = encrypt_metadata
        self.key_lengths = key_lengths  # file key lengths to try (R2-R4), the likeliest first
        self.filters = filters
        self.stm_f = stm_f
        self.str_f = str_f
        self.eff = eff
        self.key = None
        self.by_owner = False  # opened with the owner password (not just the user password)
        # pad a short V4 key with zeros to 16 bytes for the object keys, as Acrobat and pdf.js do
        self.pad_short_key = False
        self.unspecified_is_rc4 = True  # how a filter without /CFM decrypts

    @property
    def short_v4_key(self):
        """V4 with a key shorter than 16 bytes: Acrobat pads it to 16 for the object keys."""
        return self.v == 4 and (len(self.key) if self.key is not None else 16) < 16

    @property
    def unspecified_default(self):
        """
        A default crypt filter has no /CFM: the spec says none, pdfium (Android 15) RC4; a trial
        decides.
        """
        f = self.filters
        return f.get(self.stm_f) == UNSPECIFIED or f.get(self.str_f) == UNSPECIFIED

    def authenticate(self, password):
        """Tries [password] as the user, then the owner password, in the encodings writers use."""
        for pw in self._candidates(password):
            if self.r >= 5:
                k = self._user_key_v5(pw)
                if k is None and pw:
                    k = self._owner_key_v5(pw)
                    if k is not None:
                        self.by_owner = True
            else:
                k = self._key_r4(pw)
            if k is not None:
                self.key = k
                return True
        return False

    def decrypt_string(self, data, num, gen):
        return self._crypt(self._method(self.str_f), data, num, gen)

    def decrypt_stream(self, s, num, gen, crypt_filter, catalog_metadata=False):
        """
        A stream's stored data decrypted (still filtered); [crypt_filter]
        from its /Crypt filter, if any; [catalog_metadata]: it is the
        catalog's /Metadata, stored in clear when EncryptMetadata is false.
        """
        if s.dict.name("Type") == "XRef":
            return s.data  # never encrypted
        if self.keeps_metadata(s, catalog_metadata, crypt_filter):
            return s.data
        if crypt_filter is not None:
            name = crypt_filter
        elif s.dict.name("Type") == "EmbeddedFile" and self.v >= 4:
            name = self.eff
        else:
            name = self.stm_f
        return self._crypt(self._method(name), s.data, num, gen)

    def keeps_metadata(self, s, catalog_metadata, crypt_filter):
        """The catalog's metadata stream, stored unencrypted (dictionary and data)."""
        return catalog_metadata and not self.encrypt_metadata and self.v >= 4 and \
            crypt_filter is None and s.dict.name("Type") == "Metadata"

    def _method(self, name):
        if self.v < 4:
            return RC4
        if name == "Identity":
            return IDENTITY
        m = self.filters.get(name)
        if m is None:
            return IDENTITY  # a /Crypt filter naming nothing: no decryption (as pdf.js)
        if m == UNSPECIFIED:
            m = RC4 if self.unspecified_is_rc4 else IDENTITY
        # V5 is AES-256 whatever the filter says
        return AESV3 if self.v >= 5 and m != IDENTITY else m

    def _crypt(self, m, data, num, gen):
        k = self.key
        if k is None:
            raise RuntimeError("not authenticated")
        if m == IDENTITY or m == UNSPECIFIED:
            return data
        if m == RC4:
            return rc4(self._object_key(k, num, gen, False), data)
        if m == AESV2:
            return aes_decrypt(self._object_key(k, num, gen, True), data)
        return aes_decrypt(k if len(k) == 32 else _copy_of(k, 32), data)

    # --------------------------------------------------- revisions 2-4

    def _object_key(self, file_key, num, gen, aes):
        """
        Algorithm 1: the key of one object; for AES the whole digest (an AES-128 key whatever the
        file key).
        """
        if len(file_key) == 32:
            return file_key  # AES-256 (V5) uses the file key
        short = self.pad_short_key and self.v == 4 and len(file_key) < 16
        base = _copy_of(file_key, 16) if short else file_key
        d = _md5(base, bytes((num & 255, (num >> 8) & 255, (num >> 16) & 255, gen & 255,
                              (gen >> 8) & 255)), _SALT if aes else b"")
        return d if aes else d[:min(len(base) + 5, 16)]

    def _key_r4(self, pw):
        """
        R2-R4: the user password, then (when not empty) the owner password,
        for each key length, metadata tag and /O variant (spec first).
        """
        spec = self.r >= 4 and not self.encrypt_metadata
        tags = (spec, not spec) if self.r >= 3 and not self.encrypt_metadata else (False,)
        # pdfium hashes the whole /O
        os_ = (self.o[:32], self.o) if len(self.o) > 32 else (self.o,)
        for n in self.key_lengths:
            for tag in tags:
                for oo in os_:
                    k = self._user_key(pw, n, tag, oo)
                    if k is not None:
                        return k
                    if pw:
                        k = self._owner_key(pw, n, tag, oo)
                        if k is not None:
                            self.by_owner = True
                            return k
        return None

    def _file_key(self, padded, n, tag, oo):
        """Algorithm 2: the file key from a (padded) user password."""
        p = self.p
        h = _md5(padded[:32], oo, (p & 0xFFFFFFFF).to_bytes(4, "little"),
                 self.id0, b"\xff\xff\xff\xff" if tag else b"")
        if self.r >= 3:
            for _ in range(50):
                h = _md5(_copy_of(h, n))
        return _copy_of(h, n)

    def _user_key(self, pw, n, tag, oo):
        """Algorithms 4-6: the file key if [pw] is the user password."""
        k = self._file_key(_pad(pw), n, tag, oo)
        u = self.u
        if self.r == 2:
            x = rc4(k, _PAD)
            ok = x == _copy_of(u, 32) or x[:16] == _copy_of(u, 16)  # pdfium accepts 16 bytes too
        else:
            x = rc4(k, _md5(_PAD, self.id0))
            for i in range(1, 20):
                x = rc4(_xor(k, i), x)
            ok = x == _copy_of(u, 16)
        return k if ok else None

    def _owner_key(self, pw, n, tag, oo):
        """Algorithm 7: the owner password gives the user password, which gives the key."""
        h = _md5(_pad(pw))
        if self.r >= 3:
            for _ in range(50):
                h = _md5(h)
        k = _copy_of(h, n)
        x = _copy_of(self.o, 32)
        if self.r == 2:
            x = rc4(k, x)
        else:
            for i in range(19, -1, -1):
                x = rc4(_xor(k, i), x)
        return self._user_key(x, n, tag, oo)

    # ---------------------------------------------------- revisions 5-6

    def _user_key_v5(self, pw):
        u = self.u
        if self._hash_v5(pw, u[32:40], b"") != u[:32]:
            return None
        k = _aes_no_pad(self._hash_v5(pw, u[40:48], b""), _copy_of(self.ue, 32))
        return k if self._perms_ok(k) else None

    def _owner_key_v5(self, pw):
        udata = _copy_of(self.u, 48)
        o = self.o
        if self._hash_v5(pw, o[32:40], udata) != o[:32]:
            return None
        k = _aes_no_pad(self._hash_v5(pw, o[40:48], udata), _copy_of(self.oe, 32))
        return k if self._perms_ok(k) else None

    def _perms_ok(self, k):
        """
        /Perms, when there is one, decrypts with the right file key to "adb" at bytes 9-11 (pdfium
        checks it).
        """
        if len(self.perms) < 16:
            return True
        b = _aes_no_pad(k, self.perms[:16])  # one block with a zero IV: AES-ECB
        return b[9:12] == b"adb"

    def _hash_v5(self, pw, salt, udata):
        """R5: SHA-256; R6: Algorithm 2.B."""
        k = hashlib.sha256(pw + salt + udata).digest()
        if self.r == 5:
            return k
        rnd = 0
        while True:
            k1 = (pw + k + udata) * 64
            e = _aes_cbc(k[:16], k[16:32], k1, True)
            sel = sum(e[:16]) % 3
            if sel == 0:
                k = hashlib.sha256(e).digest()
            elif sel == 1:
                k = hashlib.sha384(e).digest()
            else:
                k = hashlib.sha512(e).digest()
            rnd += 1
            if rnd >= 64 and e[-1] <= rnd - 32:
                break
        return k[:32]

    # ------------------------------------------------------------ helpers

    def _candidates(self, password):
        """
        The password as bytes, in the encodings writers use (the standard one
        first): R2-R4 PDFDocEncoding, Latin-1, each character's low byte
        (pdfium, pdf.js), Windows-1252, UTF-8 (Ghostscript); R5-R6 SASLprep'd
        UTF-8 cut to 127 bytes, plain UTF-8, and both uncut (qpdf does not cut).
        """
        out = []

        def add(b):
            if b is not None and b not in out:
                out.append(b)

        if self.r >= 5:
            prepped = _utf8(sasl_prep(password))
            utf8 = _utf8(password)
            add(prepped[:127])
            add(utf8[:127])
            add(prepped)
            add(utf8)
            add(utf8.decode("latin-1").encode("utf-8")[:127])  # UTF-8 twice (pdfium's retry)
        else:
            add(_pdf_doc_encoding(password))
            add(_latin1(password))
            add(bytes(password.encode("utf-16-le", "surrogatepass")[0::2]))
            add(_windows1252(password))
            add(_utf8(password))
        return out

    @staticmethod
    def read(d, id0, res):
        """
        Reads an /Encrypt dictionary; [id0] is the first /ID string, [res]
        resolves indirect values (never encrypted themselves). Raises
        UnsupportedEncryption.
        """
        def g(k):
            return res(d.get(k))

        def name(k):
            o = g(k)
            return o.value if type(o) is PdfName else None

        def int_(k):
            o = g(k)
            return o.int if type(o) is PdfNumber else None

        def bytes_(k):
            o = g(k)
            return o.bytes if type(o) is PdfString else b""

        flt = name("Filter")
        if flt != "Standard":
            sub = name("SubFilter")
            if flt == "Adobe.PubSec" or (sub is not None and sub.startswith("adbe.pkcs7")):
                msg = _("This PDF is encrypted for certificate holders, not with a password; "
                        "it cannot be opened here.")
            else:
                msg = _("This PDF uses the “%s” security handler, which is not supported.") % (
                    flt if flt is not None else "?")
            raise UnsupportedEncryption(msg, True)
        v = int_("V")
        if v is None:
            v = 0  # 0 or none: 40-bit RC4, as pdfium reads it
        # (pdfium refuses every password without /R, and V3: no password helps)
        r = int_("R")
        if r is None:
            raise UnsupportedEncryption(_("The PDF's encryption has no revision number."), True)
        if v not in (0, 1, 2, 4, 5) or not 2 <= r <= 6:
            raise UnsupportedEncryption(
                _("This PDF's encryption (V%d R%d) is not supported.") % (v, r), v == 3)
        em = g("EncryptMetadata")
        encrypt_metadata = em.value if type(em) is PdfBool else True
        filters = {}
        lengths = {}
        stm_f = name("StmF") if name("StmF") is not None else "Identity"
        str_f = name("StrF") if name("StrF") is not None else "Identity"
        eff_name = name("EFF")
        if v >= 4:
            cfd = g("CF")
            if type(cfd) is PdfDict:
                for fname, value in cfd.map.items():
                    cf = res(value)
                    if type(cf) is not PdfDict:
                        continue
                    cfm_o = res(cf.get("CFM"))
                    cfm = cfm_o.value if type(cfm_o) is PdfName else None
                    if cfm == "V2":
                        filters[fname] = RC4
                    elif cfm == "AESV2":
                        filters[fname] = AESV2
                    elif cfm == "AESV3":
                        filters[fname] = AESV3
                    elif cfm == "None":
                        filters[fname] = IDENTITY
                    elif cfm is None:
                        filters[fname] = UNSPECIFIED
                    else:
                        raise UnsupportedEncryption(
                            _("This PDF's crypt filter “%s” is not supported.") % cfm, False)
                    ln = res(cf.get("Length"))
                    if type(ln) is PdfNumber and ln.int is not None:
                        lengths[fname] = ln.int
            # a default filter named but not defined: refuse, as pdfium and pdf.js do
            for f in dict.fromkeys((stm_f, str_f)):
                if f != "Identity" and f not in filters:
                    raise UnsupportedEncryption(
                        _("The PDF's encryption names a crypt filter (“%s”) it does not "
                          "define.") % f,
                        True)
        # /EFF only steers embedded files; one naming no filter means StmF (pdfium ignores /EFF)
        known = eff_name is not None and (eff_name == "Identity" or eff_name in filters)
        eff = eff_name if known else stm_f
        length_bits = int_("Length")
        if length_bits is not None and length_bits <= 0:
            length_bits = None
        key_lengths = []

        def add(n):
            if n not in key_lengths:
                key_lengths.append(n)

        if v >= 5:
            add(32)
        elif v == 4:
            # a crypt filter's /Length is in bytes as Acrobat writes it (bits by the spec)
            cl = lengths.get(stm_f)
            if cl is None:
                cl = lengths.get(str_f)
            if cl is not None and cl > 0:
                add(cl if cl < 40 else cl // 8)
            if length_bits is not None:
                add(length_bits // 8)
            add(16)
        elif v <= 1:
            add(5)
        else:
            add((length_bits if length_bits is not None else 40) // 8)
            if r == 2:
                add(5)
        clamped = []
        for n in key_lengths:
            n = n if v >= 5 else min(max(n, 5), 16)
            if n not in clamped:
                clamped.append(n)
        o = bytes_("O")
        u = bytes_("U")
        # R2-R4 compare 16 bytes of /U (pdfium accepts a /U of 16)
        if len(o) < 32 or len(u) < (16 if r <= 4 else 32):
            raise UnsupportedEncryption(_("The PDF's encryption data is damaged."), False)
        if r >= 5 and (len(o) < 48 or len(u) < 48 or len(bytes_("OE")) < 32 or
                       len(bytes_("UE")) < 32):
            raise UnsupportedEncryption(_("The PDF's encryption data is damaged."), False)
        po = g("P")
        pl = po.long if type(po) is PdfNumber else None
        p = to_int32(pl) if pl is not None else -1
        return StandardSecurity(v, r, o, u, bytes_("OE"), bytes_("UE"), bytes_("Perms"), p, id0,
                                encrypt_metadata, clamped, filters, stm_f, str_f, eff)


def _aes_no_pad(k, data):
    """The UE/OE key: AES-256 without padding, zero IV."""
    return _aes_cbc(k, bytes(16), data, False)


def _utf8(s):
    return s.encode("utf-8", "replace")


def _latin1(s):
    try:
        return s.encode("latin-1")
    except UnicodeEncodeError:
        return None


def _windows1252(s):
    try:
        return s.encode("cp1252")
    except UnicodeEncodeError:
        return None


# 0x80-0xA0 (0x9F, shown as "?", is undefined) and 0x18-0x1F
_PDFDOC_HIGH = "•†‡…—–ƒ⁄‹›−‰„“”‘’‚™ﬁﬂŁŒŠŸŽıłœšž?€"
_PDFDOC_LOW = "˘ˇˆ˙˝˛˚˜"


def _pdf_doc_encoding(s):
    """PDFDocEncoding (ISO 32000-2 annex D); None if a character is not in it."""
    out = bytearray()
    for ch in s:
        c = ord(ch)
        if 0x20 <= c <= 0x7E or c in (9, 10, 13):
            out.append(c)
        elif 0xA1 <= c <= 0xFF and c != 0xAD:
            out.append(c)
        else:
            k = _PDFDOC_HIGH.find(ch)
            if k >= 0 and k != 0x1F:
                out.append(0x80 + k)
            else:
                m = _PDFDOC_LOW.find(ch)
                if m < 0:
                    return None
                out.append(0x18 + m)
    return bytes(out)


def sasl_prep(s):
    """SASLprep (RFC 4013) as far as passwords need it: spaces mapped, invisibles removed, NFKC."""
    out = []
    for ch in s:
        c = ord(ch)
        if c in (0x00AD, 0x034F, 0x1806, 0x2060, 0xFEFF) or 0x180B <= c <= 0x180D or \
                0x200B <= c <= 0x200D or 0xFE00 <= c <= 0xFE0F:
            continue  # mapped to nothing
        if c in (0x00A0, 0x1680, 0x202F, 0x205F, 0x3000) or 0x2000 <= c <= 0x200A:
            out.append(" ")
        else:
            out.append(ch)
    return unicodedata.normalize("NFKC", "".join(out))


# ------------------------------------------------------------ decryptor

class Result:
    """What decrypt() did: DECRYPTED, WRONG_PASSWORD or an Unsupported."""
    decrypted = False
    wrong_password = False


class _Decrypted(Result):
    decrypted = True

    def __repr__(self):
        return "Decrypted"


class _WrongPassword(Result):
    wrong_password = True

    def __repr__(self):
        return "WrongPassword"


DECRYPTED = _Decrypted()
WRONG_PASSWORD = _WrongPassword()


class Unsupported(Result):
    """
    [no_password_helps]: not a password matter (certificate encryption,
    say); [encrypted]: the file has an encryption dictionary (else it is
    damaged, too large, or not encrypted at all).
    """

    def __init__(self, reason, no_password_helps, encrypted=False):
        self.reason = reason
        self.no_password_helps = no_password_helps
        self.encrypted = encrypted

    def __repr__(self):
        return "Unsupported(noPasswordHelps=%s): %s" % (self.no_password_helps, self.reason)


def _no_space():
    return _("There is not enough free storage to decrypt this PDF. "
             "Free some space and try again.")


def decrypt(src_path, password, out_path):
    """
    Checks [password] (user or owner) and writes the decrypted [src_path]
    to [out_path]. Returns DECRYPTED, WRONG_PASSWORD or an Unsupported
    (also for a damaged, too large or unencrypted file, and a full disk);
    raises OSError when [src_path] cannot be read.
    """
    if os.path.getsize(src_path) > MAX_INPUT:
        # too large for us is not too large for the renderer: a password may still help there
        return Unsupported(_("The PDF is too large to decrypt here."), False)
    try:
        with open(src_path, "rb") as f:
            buf = f.read()
        return decrypt_bytes(buf, password, out_path)
    except MemoryError:
        return Unsupported(_("The PDF is too large to decrypt here."), False)


def decrypt_bytes(buf, password, out_path):
    """decrypt() for a PDF in memory (a MemoryError goes up)."""
    try:
        pdf = PdfFile(buf)
    except PdfError as e:
        return Unsupported(_("The PDF is damaged (%s).") % e, False)
    enc_ref = pdf.trailer.get("Encrypt")
    if enc_ref is None:
        return Unsupported(_("The PDF is not encrypted, but it cannot be opened."), True)
    try:
        # (they may be in an object stream that cannot be read: damaged, as below; the
        # Kotlin lets that exception out of decrypt())
        enc = pdf.resolve(enc_ref)
        if type(enc) is not PdfDict:
            return Unsupported(_("The PDF's encryption dictionary is missing."), False,
                               encrypted=True)
        ids = pdf.resolve(pdf.trailer.get("ID"))
        first = ids.items[0] if type(ids) is PdfArray and ids.items else None
        id0 = pdf.resolve(first)
        id0 = id0.bytes if type(id0) is PdfString else b""
    except PdfError as e:
        return Unsupported(_("The PDF is damaged (%s).") % e, False, encrypted=True)
    try:
        try:
            sec = StandardSecurity.read(enc, id0, pdf.resolve)  # never encrypted themselves
        except UnsupportedEncryption as e:
            return Unsupported(str(e), e.no_password_helps, encrypted=True)
        if not sec.authenticate(password):
            return WRONG_PASSWORD
        # what the password check cannot tell, a Flate stream decrypted both ways does
        if sec.short_v4_key:
            sec.pad_short_key = _inflates_with(pdf, sec, False,
                                               lambda b: setattr(sec, "pad_short_key", b))
        if sec.unspecified_default:
            sec.unspecified_is_rc4 = _inflates_with(
                pdf, sec, True, lambda b: setattr(sec, "unspecified_is_rc4", b))
        pdf.open(lambda s, num, gen: sec.decrypt_stream(s, num, gen, crypt_filter(s)))
        root = pdf.resolve(pdf.trailer.get("Root"))
        md = root.get("Metadata") if type(root) is PdfDict else None
        catalog_metadata = md.num if type(md) is PdfRef else None
        _write(pdf, sec, enc_ref.num if type(enc_ref) is PdfRef else None, catalog_metadata,
               out_path)
    except PdfError as e:
        return Unsupported(_("The PDF is damaged (%s).") % e, False, encrypted=True)
    except pdfcopy.NoSpace:
        return Unsupported(_no_space(), True, encrypted=True)
    except OSError as e:  # writing the copy (a full disk)
        return Unsupported("%s (%s)" % (_no_space(), e.strerror or e), True, encrypted=True)
    except CryptoError:  # a key or cipher refused: no password changes that
        return Unsupported(_("This PDF's encryption cannot be decrypted here."), True,
                           encrypted=True)
    return DECRYPTED


def _write(pdf, sec, encrypt_num, catalog_metadata, output):
    def transform(num, gen, obj, compressed):
        if num == encrypt_num:
            return None
        if compressed:
            return obj  # strings in object streams are not encrypted themselves (the stream was)
        return _decrypt_object(obj, num, gen, sec, 0, num == catalog_metadata)
    pdfcopy.write(pdf, output, None, transform)


def _decrypt_object(o, num, gen, sec, depth, catalog_metadata=False):
    """[o] (of object [num] [gen]) with its strings and stream data decrypted."""
    if depth > MAX_DEPTH:
        raise PdfError("objects nested too deeply")
    t = type(o)
    if t is PdfString:
        return PdfString(sec.decrypt_string(o.bytes, num, gen))
    if t is PdfArray:
        return PdfArray([_decrypt_object(x, num, gen, sec, depth + 1) for x in o.items])
    if t is PdfDict:
        return _decrypt_dict(o, num, gen, sec, depth)
    if t is PdfStream:
        cf = crypt_filter(o)
        # stored in clear, dictionary and all (as pdfium)
        if sec.keeps_metadata(o, catalog_metadata, cf):
            d = PdfDict(dict(o.dict.map))
            d.map["Length"] = PdfNumber.of(len(o.data))
            return PdfStream(d, o.data)
        data = sec.decrypt_stream(o, num, gen, cf)
        d = _decrypt_dict(o.dict, num, gen, sec, depth)
        if o.dict.name("Type") != "XRef":
            _remove_crypt_filter(d)
        d.map["Length"] = PdfNumber.of(len(data))
        return PdfStream(d, data)
    return o


def _decrypt_dict(d, num, gen, sec, depth):
    # a signature's /Contents is not encrypted (as pdfium reads it)
    signature = d.name("Type") in ("Sig", "DocTimeStamp") or (
        type(d.get("ByteRange")) is PdfArray and type(d.get("Contents")) is PdfString and
        type(d.get("Filter")) is PdfName)
    out = PdfDict()
    for k, v in d.map.items():
        out.map[k] = v if signature and k == "Contents" else \
            _decrypt_object(v, num, gen, sec, depth + 1)
    return out


def _inflates_with(pdf, sec, default, set_):
    """
    A choice the password check cannot make (a short V4 key zero-padded as
    Acrobat does, pdf.js issue 19484; a crypt filter without /CFM): [set_]
    it both ways and keep the one with which Flate streams inflate;
    [default] if they do not tell.
    """
    tried = 0
    for num in sorted(pdf.entries):
        e = pdf.entries.get(num)
        if e is None or e is FREE or e.compressed:
            continue
        ind = pdf.object_at(e)
        if ind is None:
            continue
        s = ind.obj
        if type(s) is not PdfStream:
            continue
        f = s.dict.get("Filter")
        if type(f) is PdfName:
            first = f.value
        elif type(f) is PdfArray and f.items and type(f.items[0]) is PdfName:
            first = f.items[0].value
        else:
            first = None
        if first != "FlateDecode" or len(s.data) < 16 or s.dict.name("Type") == "XRef":
            continue
        set_(False)
        off = _inflates(sec.decrypt_stream(s, ind.num, ind.gen, None))
        set_(True)
        on = _inflates(sec.decrypt_stream(s, ind.num, ind.gen, None))
        set_(default)
        if off != on:
            return on
        tried += 1
        if tried >= 20:
            break
    return default


def _inflates(data):
    """The data starts as a zlib stream would."""
    try:
        return len(zlib.decompressobj().decompress(data[:4096], 1024)) > 0
    except zlib.error:
        return False


def crypt_filter(s):
    """The crypt filter named by a stream's first filter /Crypt, if it has one."""
    f = s.dict.get("Filter")
    if type(f) is PdfName:
        first = f.value
    elif type(f) is PdfArray and f.items and type(f.items[0]) is PdfName:
        first = f.items[0].value
    else:
        first = None
    if first != "Crypt":
        return None
    p = s.dict.get("DecodeParms")
    if type(p) is PdfDict:
        parms = p
    elif type(p) is PdfArray and p.items and type(p.items[0]) is PdfDict:
        parms = p.items[0]
    else:
        parms = None
    n = parms.name("Name") if parms is not None else None
    return n if n is not None else "Identity"


def _remove_crypt_filter(d):
    """Drops a /Crypt filter (and its parameters) from a decrypted stream's dictionary."""
    f = d.get("Filter")
    if type(f) is PdfName:
        if f.value == "Crypt":
            d.map.pop("Filter", None)
            d.map.pop("DecodeParms", None)
    elif type(f) is PdfArray:
        i = -1
        for k, it in enumerate(f.items):
            if type(it) is PdfName and it.value == "Crypt":
                i = k
                break
        if i >= 0:
            parms = d.get("DecodeParms")
            parms = parms if type(parms) is PdfArray else None
            del f.items[i]
            if parms is not None and i < len(parms.items):
                del parms.items[i]
            if not f.items:
                d.map.pop("Filter", None)
                d.map.pop("DecodeParms", None)
            elif parms is not None and all(x is PdfNull for x in parms.items):
                d.map.pop("DecodeParms", None)
