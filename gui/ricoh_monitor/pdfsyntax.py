"""PDF objects and their syntax (ISO 32000-1 section 7.3), read from bytes.

A port of the Android app's pdf/PdfSyntax.kt: the same objects, the same
tolerance for damaged files and the same output when written back. Plain
Python, no Qt.
"""
import math
import re

__all__ = [
    "PdfError", "PdfNull", "PdfBool", "PdfNumber", "PdfName", "PdfString",
    "PdfArray", "PdfDict", "PdfRef", "PdfStream", "IndirectObject",
    "PdfParser", "write_object", "serialize", "or_none",
]

INT_MAX = 2**31 - 1
INT_MIN = -2**31
LONG_MAX = 2**63 - 1
LONG_MIN = -2**63


class PdfError(Exception):
    """A malformed file, or one beyond the limits we accept."""


def or_none(fn, *args):
    """fn(*args), or None if it raises an Exception (a MemoryError goes up)."""
    try:
        return fn(*args)
    except MemoryError:
        raise
    except Exception:
        return None


# --------------------------------------------------- JVM number semantics

def to_int32(v):
    """A Kotlin Long.toInt(): the low 32 bits, signed."""
    v &= 0xFFFFFFFF
    return v - 0x100000000 if v & 0x80000000 else v


def to_int64(v):
    """Kotlin Long arithmetic: the low 64 bits, signed."""
    v &= 0xFFFFFFFFFFFFFFFF
    return v - 0x10000000000000000 if v & 0x8000000000000000 else v


def double_to_int(d):
    """A Kotlin Double.toInt(): NaN is 0, out of range saturates, truncates."""
    if d != d:
        return 0
    if d >= INT_MAX:
        return INT_MAX
    if d <= INT_MIN:
        return INT_MIN
    return int(d)


_LONG_RE = re.compile(r"[+-]?[0-9]+\Z")


def to_long_or_none(text):
    """Kotlin String.toLongOrNull() for the texts numbers have here."""
    if not _LONG_RE.match(text):
        return None
    digits = text.lstrip("+-").lstrip("0")
    if len(digits) > 19:
        return None
    v = int(text)
    return v if LONG_MIN <= v <= LONG_MAX else None


def to_double_or_none(text):
    """Kotlin String.toDoubleOrNull() for the texts numbers have here."""
    try:
        return float(text)
    except (ValueError, OverflowError):
        return None


# ------------------------------------------------------------- objects

class _Null:
    __slots__ = ()

    def __repr__(self):
        return "PdfNull"


PdfNull = _Null()


class PdfBool:
    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value


class PdfNumber:
    """A number, kept as written (so it is written back unchanged)."""
    __slots__ = ("text", "_long", "_double")

    def __init__(self, text):
        self.text = text
        self._long = self._double = False  # not computed yet

    @property
    def long(self):
        v = self._long
        if v is False:
            v = to_long_or_none(self.text)
            if v is None:
                d = self.double
                if d is not None and math.isfinite(d) and d == math.floor(d) \
                        and abs(d) < 1e15:
                    v = int(d)
            self._long = v
        return v

    @property
    def int(self):
        v = self.long
        return v if v is not None and INT_MIN <= v <= INT_MAX else None

    @property
    def double(self):
        v = self._double
        if v is False:
            v = self._double = to_double_or_none(self.text)
        return v

    @staticmethod
    def of(v):
        return PdfNumber(str(v))

    def __repr__(self):
        return "PdfNumber(%s)" % self.text


class PdfName:
    """A name without its slash, its bytes (after #xx decoding) as Latin-1."""
    __slots__ = ("value",)

    def __init__(self, value):
        self.value = value

    def __eq__(self, other):
        return isinstance(other, PdfName) and other.value == self.value

    def __hash__(self):
        return hash(self.value)

    def __repr__(self):
        return "/" + self.value


class PdfString:
    __slots__ = ("bytes",)

    def __init__(self, data):
        self.bytes = data

    def __repr__(self):
        return "PdfString(%r)" % self.bytes


class PdfArray:
    __slots__ = ("items",)

    def __init__(self, items):
        self.items = items

    def __repr__(self):
        return "PdfArray(%r)" % self.items


class PdfDict:
    """Keys are names without their slash (as in PdfName.value)."""
    __slots__ = ("map", "__weakref__")  # (pdfbold keys resources by identity, weakly)

    def __init__(self, m=None):
        self.map = {} if m is None else m

    def get(self, key):
        return self.map.get(key)

    def __getitem__(self, key):
        return self.map.get(key)

    def name(self, key):
        v = self.map.get(key)
        return v.value if type(v) is PdfName else None

    def __repr__(self):
        return "PdfDict(%r)" % self.map


class PdfRef:
    __slots__ = ("num", "gen")

    def __init__(self, num, gen):
        self.num = num
        self.gen = gen

    def __repr__(self):
        return "%d %d R" % (self.num, self.gen)


class PdfStream:
    """A stream with its data as stored in the file (filtered, maybe encrypted)."""
    __slots__ = ("dict", "data")

    def __init__(self, d, data):
        self.dict = d
        self.data = data

    def __repr__(self):
        return "PdfStream(%r, %d bytes)" % (self.dict, len(self.data))


class IndirectObject:
    """An indirect object "num gen obj ... endobj"."""
    __slots__ = ("num", "gen", "obj")

    def __init__(self, num, gen, obj):
        self.num = num
        self.gen = gen
        self.obj = obj


def fresh(o):
    """
    A copy of [o] made of new objects, as parsing it again gives: the
    Kotlin compares some objects by identity (a colour space found through
    two lookups is the same one only if it is the same object).
    """
    t = type(o)
    if t is PdfDict:
        return PdfDict({k: fresh(v) for k, v in o.map.items()})
    if t is PdfArray:
        return PdfArray([fresh(v) for v in o.items])
    if t is PdfName:
        return PdfName(o.value)
    if t is PdfRef:
        return PdfRef(o.num, o.gen)
    if t is PdfNumber:
        return PdfNumber(o.text)
    if t is PdfString:
        return PdfString(o.bytes)
    if t is PdfBool:
        return PdfBool(o.value)
    if t is PdfStream:
        return PdfStream(fresh(o.dict), o.data)
    return o  # PdfNull, None


# -------------------------------------------------------------- parser

SPACE = b"\x00\t\n\x0c\r "
DELIM = b"()<>[]{}/%"
_IS_SPACE = [False] * 256
_IS_DELIM = [False] * 256
_IS_DIGIT = [False] * 256
_HEX = [-1] * 256
for _c in SPACE:
    _IS_SPACE[_c] = True
for _c in DELIM:
    _IS_DELIM[_c] = True
for _c in range(48, 58):
    _IS_DIGIT[_c] = True
    _HEX[_c] = _c - 48
for _c in range(97, 103):
    _HEX[_c] = _c - 87
for _c in range(65, 71):
    _HEX[_c] = _c - 55
_IS_REGULAR = [not (_IS_SPACE[c] or _IS_DELIM[c]) for c in range(256)]


def is_space(c):
    return _IS_SPACE[c]


def is_delimiter(c):
    return _IS_DELIM[c]


def is_digit(c):
    return _IS_DIGIT[c]


def hexval(c):
    return _HEX[c] if 0 <= c < 256 else -1


_WS = rb"[\x00\t\n\x0c\r ]"
_SKIP = re.compile(rb"(?:[\x00\t\n\x0c\r ]+|%[^\r\n]*)*")
_REGULAR = re.compile(rb"[^\x00\t\n\x0c\r ()<>\[\]{}/%]*")
_NUMTEXT = re.compile(rb"[0-9.+\-]*")
_NAME_HEX = re.compile(rb"#([0-9A-Fa-f]{2})")
_LIT_SPECIAL = re.compile(rb"[()\\]")
_NOT_HEX = re.compile(rb"[^0-9A-Fa-f]")
_NUM_OK = re.compile(rb"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)\Z")  # as normalize_number leaves it
_NUM_START = [False] * 257  # (index -1: past the end)
for _c in b"0123456789+-.":
    _NUM_START[_c] = True


def atomic_gap(name):
    """White space and comments as a regex that never backtracks (a lookahead is atomic)."""
    n = name.encode()
    return rb"(?=(?P<" + n + rb">(?:[\x00\t\n\x0c\r ]+|%[^\r\n]*)*))(?P=" + n + rb")"


_HEAD = re.compile(rb"(?P<num>[0-9]+)(?![0-9])" + atomic_gap("h1") +
                   rb"(?P<gen>[0-9]+)" + atomic_gap("h2") +
                   rb"(?P<kw>[^\x00\t\n\x0c\r ()<>\[\]{}/%]*)")
# "gen R" after an object number (white space may hold comments)
_REF_TAIL = re.compile(atomic_gap("g1") + rb"(?P<gen>[0-9]+)" + atomic_gap("g2") +
                       rb"R(?![^\x00\t\n\x0c\r ()<>\[\]{}/%])")
_ENDSTREAM = b"endstream"

MAX_DEPTH = 200
MAX_ARRAY = 1_000_000


def _hex_sub(m):
    return bytes((int(m.group(1), 16),))


def normalize_number(text):
    """
    "4." "-.5" "+3" are kept as they are; "--5" or "1.2.3" become what a
    reader makes of them.
    """
    n = len(text)
    i = 1 if text[:1] in ("+", "-") else 0
    digits = dots = 0
    while i < n:
        c = text[i]
        if "0" <= c <= "9":
            digits += 1
        elif c == "." and dots == 0:
            dots += 1
        else:
            break
        i += 1
    if i == n and digits > 0:
        return text
    # malformed: the sign of the leading run of signs, then the first digits[.digits]
    neg = text.lstrip("+").startswith("-")
    p = 0
    while p < n and text[p] in "+-":
        p += 1
    start = p
    while p < n and "0" <= text[p] <= "9":
        p += 1
    if p < n and text[p] == ".":
        p += 1
        while p < n and "0" <= text[p] <= "9":
            p += 1
    num = text[start:p]
    has_digit = any("0" <= ch <= "9" for ch in num)
    return ("-" if neg else "") + (num if has_digit else "0")


class PdfParser:
    """
    Reads objects from [buf] between [pos] and [end]. [length] resolves an
    indirect stream /Length (None: unknown). [boundary] gives, for a stream
    whose /Length is wrong, where its data must end at the latest (the next
    "endstream", "endobj" or object, as pdfium reads it; -1 if none):
    without it the parser searches for "endstream" itself.
    """
    __slots__ = ("buf", "pos", "end", "length", "boundary")

    def __init__(self, buf, pos, end=None, length=None, boundary=None):
        self.buf = buf
        self.pos = pos
        self.end = len(buf) if end is None else end
        self.length = length
        self.boundary = boundary

    def read_object(self, depth=0):
        """The object at pos; an unexpected token gives PdfNull (and is skipped)."""
        if depth > MAX_DEPTH:
            raise PdfError("objects nested too deeply")
        buf = self.buf
        end = self.end
        pos = _SKIP.match(buf, self.pos, end).end()
        self.pos = pos
        if pos >= end:
            raise PdfError("unexpected end of data")
        c = buf[pos]
        if c == 0x2F:  # /
            return self._read_name()
        if c == 0x28:  # (
            return self._read_literal_string()
        if c == 0x3C:  # <
            if pos + 1 < end and buf[pos + 1] == 0x3C:
                return self._read_dict(depth)
            return self._read_hex_string()
        if c == 0x5B:  # [
            return self._read_array(depth)
        if c == 0x2B or c == 0x2D or c == 0x2E or _IS_DIGIT[c]:
            return self._read_number_or_ref()
        word = self._read_keyword()
        if word == "true":
            return PdfBool(True)
        if word == "false":
            return PdfBool(False)
        if word == "":
            self.pos += 1  # a stray delimiter such as ')' or '>'
        return PdfNull  # null, or an unknown keyword: tolerated as null

    def read_indirect(self, expect=-1):
        """
        Reads "num gen obj <object> [stream ... endstream] endobj" at pos;
        None if there is no object header there, or not that of object
        [expect] (checked before the body is read).
        """
        buf = self.buf
        start = _SKIP.match(buf, self.pos, self.end).end()
        self.pos = start
        # num, gen, keyword (white space and comments between)
        m = _HEAD.match(buf, start, self.end)
        if m is None or m.group("kw") != b"obj":
            return None
        a = m.group("num").lstrip(b"0")
        b = m.group("gen").lstrip(b"0")
        if len(a) > 10 or len(b) > 10:
            return None
        num = int(a) if a else 0
        gen = int(b) if b else 0
        if num > INT_MAX or gen > INT_MAX or (expect >= 0 and num != expect):
            return None
        self.pos = m.end()
        obj = self.read_object()
        if type(obj) is PdfDict:
            save = self.pos
            self.skip_space()
            if self.starts_with(b"stream"):
                obj = self._read_stream(obj, self.pos + 6)
            else:
                self.pos = save
        return IndirectObject(min(num, INT_MAX), gen, obj)

    def _read_stream(self, d, after_keyword):
        """The data after "stream", its length from /Length or found by "endstream"."""
        buf = self.buf
        end = self.end
        p = after_keyword
        # "stream" ends with CRLF or LF (CR alone and spaces tolerated)
        while p < end and (buf[p] == 0x20 or buf[p] == 0x09):
            p += 1
        if p < end and buf[p] == 0x0D:
            p += 1
        if p < end and buf[p] == 0x0A:
            p += 1
        data_start = p
        ln = d.map.get("Length")
        declared = None
        if type(ln) is PdfNumber:
            declared = ln.long
        elif type(ln) is PdfRef:
            declared = self.length(ln) if self.length is not None else None
        data_end = -1
        if declared is not None and declared >= 0:
            s = to_int64(data_start + declared)  # (wraps as a Long does)
            if s <= end:
                e = to_int32(s)
                if self._endstream_at(e):
                    data_end = e
                    if data_end < data_start:
                        raise PdfError("bad stream length")
        # a wrong /Length: up to "endstream" (or the object's end), without the EOL before it
        if data_end < 0:
            if self.boundary is not None:
                k = self.boundary(data_start)
            else:
                k = buf.find(_ENDSTREAM, data_start, end)
            if k < 0:
                raise PdfError("stream without endstream")
            data_end = min(k, end)
            if data_end > data_start and buf[data_end - 1] == 0x0A:
                data_end -= 1
            if data_end > data_start and buf[data_end - 1] == 0x0D:
                data_end -= 1
        data = buf[data_start:data_end]
        self.pos = data_end
        self.skip_space()
        if self.starts_with(b"endstream"):
            self.pos += 9
        return PdfStream(d, data)

    def _endstream_at(self, e):
        buf = self.buf
        end = self.end
        p = e
        if p < 0:
            raise PdfError("bad stream length")  # (an index out of bounds in the Kotlin)
        while p < end and _IS_SPACE[buf[p]]:
            p += 1
        return p >= 0 and p + 9 <= end and buf.startswith(_ENDSTREAM, p)

    def _read_dict(self, depth):
        buf = self.buf
        end = self.end
        self.pos += 2
        m = {}
        while True:
            pos = _SKIP.match(buf, self.pos, end).end()
            self.pos = pos
            if pos >= end:
                raise PdfError("unterminated dictionary")
            if buf[pos] == 0x3E and pos + 1 < end and buf[pos + 1] == 0x3E:
                self.pos = pos + 2
                return PdfDict(m)
            if buf[pos] == 0x65 and self._at_keyword(b"endobj"):
                return PdfDict(m)  # a missing ">>" (left for the caller, as pdfium does)
            if buf[pos] == 0x2F and depth < MAX_DEPTH:  # (what read_object would do, faster)
                key = self._read_name()
            else:
                key = self.read_object(depth + 1)
                if type(key) is not PdfName:
                    continue  # garbage where a key belongs: skipped
            pos = _SKIP.match(buf, self.pos, end).end()
            self.pos = pos
            if pos < end and buf[pos] == 0x3E and pos + 1 < end and buf[pos + 1] == 0x3E:
                self.pos = pos + 2
                return PdfDict(m)  # key without value
            c = buf[pos] if pos < end else -1
            if c == 0x2F and depth < MAX_DEPTH:
                value = self._read_name()
            elif _NUM_START[c] and depth < MAX_DEPTH:
                value = self._read_number_or_ref()
            else:
                value = self.read_object(depth + 1)
            if value is not PdfNull:  # a null value is the same as no entry
                m[key.value] = value

    def _read_array(self, depth):
        buf = self.buf
        end = self.end
        self.pos += 1
        items = []
        while True:
            pos = _SKIP.match(buf, self.pos, end).end()
            self.pos = pos
            if pos >= end:
                raise PdfError("unterminated array")
            c = buf[pos]
            if c == 0x5D:
                self.pos = pos + 1
                return PdfArray(items)
            # a missing "]": the enclosing dictionary or object ends it (as pdfium reads it)
            if (c == 0x3E and pos + 1 < end and buf[pos + 1] == 0x3E) or \
                    (c == 0x65 and self._at_keyword(b"endobj")):
                return PdfArray(items)
            if len(items) >= MAX_ARRAY:
                raise PdfError("array too long")
            if _NUM_START[c] and depth < MAX_DEPTH:  # (what read_object would do, faster)
                items.append(self._read_number_or_ref())
            elif c == 0x2F and depth < MAX_DEPTH:
                items.append(self._read_name())
            else:
                items.append(self.read_object(depth + 1))

    def _read_name(self):
        pos = self.pos + 1
        m = _REGULAR.match(self.buf, pos, self.end)
        raw = m.group()
        self.pos = m.end()
        if b"#" in raw:
            raw = _NAME_HEX.sub(_hex_sub, raw)
        return PdfName(raw.decode("latin-1"))

    def _read_literal_string(self):
        """A literal string: balanced parentheses, escapes; raw line ends are kept as they are."""
        buf = self.buf
        end = self.end
        pos = self.pos + 1
        out = bytearray()
        nesting = 1
        search = _LIT_SPECIAL.search
        while pos < end:
            m = search(buf, pos, end)
            if m is None:
                out += buf[pos:end]
                pos = end
                break
            i = m.start()
            if i > pos:
                out += buf[pos:i]
            c = buf[i]
            pos = i + 1
            if c == 0x28:
                nesting += 1
            elif c == 0x29:
                nesting -= 1
                if nesting == 0:
                    self.pos = pos
                    return PdfString(bytes(out))
            else:  # backslash
                if pos >= end:
                    break
                c = buf[pos]
                pos += 1
                if c == 0x6E:
                    c = 0x0A
                elif c == 0x72:
                    c = 0x0D
                elif c == 0x74:
                    c = 0x09
                elif c == 0x62:
                    c = 8
                elif c == 0x66:
                    c = 12
                elif c == 0x0D:  # a line continuation: nothing
                    if pos < end and buf[pos] == 0x0A:
                        pos += 1
                    continue
                elif c == 0x0A:
                    continue
                elif 0x30 <= c <= 0x37:
                    v = c - 0x30
                    for _ in range(2):
                        if pos < end and 0x30 <= buf[pos] <= 0x37:
                            v = v * 8 + (buf[pos] - 0x30)
                            pos += 1
                        else:
                            break
                    c = v & 0xFF
                # \( \) \\ and unknown escapes: the character itself
            out.append(c)
        self.pos = pos
        return PdfString(bytes(out))  # unterminated: what there is

    def _read_hex_string(self):
        buf = self.buf
        end = self.end
        pos = self.pos + 1
        k = buf.find(b">", pos, end)
        seg = buf[pos:end if k < 0 else k]
        self.pos = end if k < 0 else k + 1
        digits = _NOT_HEX.sub(b"", seg)  # whitespace and garbage are skipped
        if len(digits) & 1:
            digits += b"0"  # an odd digit count: a final 0 is assumed
        return PdfString(bytes.fromhex(digits.decode("ascii")))

    def _read_number_or_ref(self):
        """A number, or "num gen R"."""
        buf = self.buf
        start = self.pos
        m = _NUMTEXT.match(buf, start, self.end)
        pos = m.end()
        self.pos = pos
        raw = m.group()
        if raw.isdigit():
            r = _REF_TAIL.match(buf, pos, self.end)
            if r is not None:
                gen_text = r.group("gen").lstrip(b"0")
                # (a generation beyond an Int is not read: then this is a number)
                if len(gen_text) <= 10 and (int(gen_text) if gen_text else 0) <= INT_MAX:
                    self.pos = r.end()
                    num_text = raw.lstrip(b"0")
                    if len(num_text) <= 10:
                        num = int(num_text) if num_text else 0
                        if num <= INT_MAX:
                            return PdfRef(num, int(gen_text) if gen_text else 0)
                    return PdfNull
            return PdfNumber(raw.decode("latin-1"))
        if not raw:
            self.pos = start + 1
            return PdfNull
        text = raw.decode("latin-1")
        if _NUM_OK.match(raw):
            return PdfNumber(text)  # as normalize_number leaves it
        return PdfNumber(normalize_number(text))

    def read_word(self):
        """A keyword (a content-stream operator, say) at pos; "" at a delimiter."""
        return self._read_keyword()

    def _read_keyword(self):
        m = _REGULAR.match(self.buf, self.pos, self.end)
        self.pos = m.end()
        return m.group().decode("latin-1")

    def skip_space(self):
        self.pos = _SKIP.match(self.buf, self.pos, self.end).end()

    def starts_with(self, word):
        p = self.pos
        return p >= 0 and p + len(word) <= self.end and self.buf.startswith(word, p)

    def _at_keyword(self, word):
        """[word] as a whole keyword at pos."""
        if not self.starts_with(word):
            return False
        k = self.pos + len(word)
        return k >= self.end or not _IS_REGULAR[self.buf[k]]


# ----------------------------------------------------------- writer

_NAME_OK = [0x21 <= c <= 0x7E and c != 0x23 and not _IS_DELIM[c] for c in range(256)]
_NAME_ESC = {c: ("#%02X" % c) for c in range(256)}


def _name_bytes(name):
    raw = name.encode("latin-1", "replace")
    if all(_NAME_OK[c] for c in raw):
        return b"/" + raw
    return ("/" + "".join(chr(c) if _NAME_OK[c] else _NAME_ESC[c] for c in raw)).encode("latin-1")


def write_object(obj, out):
    """Writes [obj] in PDF syntax to the bytearray [out]."""
    t = type(obj)
    if t is PdfNumber:
        out += obj.text.encode("latin-1")
    elif t is PdfName:
        out += _name_bytes(obj.value)
    elif t is PdfRef:
        out += b"%d %d R" % (obj.num, obj.gen)
    elif t is PdfDict:
        out += b"<<"
        for k, v in obj.map.items():
            out += _name_bytes(k)
            out += b" "
            write_object(v, out)
            out += b"\n"
        out += b">>"
    elif t is PdfArray:
        out += b"["
        first = True
        for o in obj.items:
            if not first:
                out += b" "
            first = False
            write_object(o, out)
        out += b"]"
    elif t is PdfString:  # hex: no escaping questions
        out += b"<"
        out += obj.bytes.hex().upper().encode("ascii")
        out += b">"
    elif t is PdfStream:
        write_object(obj.dict, out)
        out += b"\nstream\n"
        out += obj.data
        out += b"\nendstream"
    elif t is PdfBool:
        out += b"true" if obj.value else b"false"
    else:
        out += b"null"


def serialize(obj):
    out = bytearray()
    write_object(obj, out)
    return bytes(out)
