"""
Makes the visible text of a PDF bolder, as synthetic bold: a port of the
Android app's pdf/PdfBold.kt (same operators, same output).

Filled text (text rendering mode 0) is drawn filled and stroked (mode 2),
the stroke in the fill colour, [strength] em wide, with round joins. The
layout does not change. Invisible text (OCR layers), outlined and clipping
text, translucent text (watermarks), pattern-filled text and everything that
is not text stay as they are. Pages, form XObjects and annotation appearances
are rewritten; the original bytes are kept and operators only inserted: q
before a text object and Q after it, and after the Q the state operators the
text object used, so the rest of the page sees the state it saw before. A
text object that also holds other operators (paths, images, q/Q, cm: allowed
by renderers, though not by the standard) or that outlines or clips some of
its text is left as it is.

    stats = make(src_path, strength, out_path)   # raises Encrypted, PdfError
    stats.shows, stats.unreadable, ...

An encrypted PDF raises Encrypted; decrypt() (pdfsecurity.decrypt) writes a
plain copy to make bold instead, or make(..., password=...) does both.

make() has no memory or time limit of its own beyond the caps on single
streams, so a crafted file can take a lot of both: the app calls
make_isolated(), which runs make() in a child process with a memory limit,
a time limit and a way to cancel it, and raises Limit when one is hit.
"""
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import weakref
import zlib
from collections import deque
from decimal import ROUND_HALF_UP, Context, Decimal

from . import pdfcopy, pdfsecurity
from .i18n import _
from .pdffile import MAX_INFLATED, MAX_OBJECTS, PdfFile, inflate_calls
from .pdfcopy import NoSpace  # noqa: F401 (for callers)
from .pdfsecurity import DECRYPTED, WRONG_PASSWORD, Unsupported, decrypt  # noqa: F401
from .pdfsyntax import (
    INT_MAX, PdfArray, PdfBool, PdfDict, PdfError, PdfName, PdfNull, PdfNumber,
    PdfParser, PdfRef, PdfStream, PdfString, _REF_TAIL, double_to_int, is_delimiter,
    is_space, normalize_number, serialize, to_int32, to_int64, _NAME_HEX, _hex_sub,
)

__all__ = ["make", "make_bytes", "make_isolated", "Stats", "Encrypted", "DecryptFailed",
           "PdfError", "Limit", "Cancelled", "NoSpace", "decrypt", "DECRYPTED",
           "WRONG_PASSWORD", "Unsupported", "BOLD_STRENGTHS", "BOLD_LABELS", "MAX_INPUT"]

# How much bolder text gets, in em (the stroke round each glyph): off, slightly, bold, extra bold.
BOLD_STRENGTHS = [0.0, 0.02, 0.035, 0.055]
BOLD_LABELS = [_("Off"), _("Slightly bolder"), _("Bold"), _("Extra bold")]
MAX_INPUT = pdfsecurity.MAX_INPUT


class Encrypted(Exception):
    """The PDF is encrypted: decrypt it first (see decrypt())."""

    def __init__(self, message="the PDF is encrypted"):
        super().__init__(message)


class DecryptFailed(Encrypted):
    """make(..., password=...) could not decrypt the PDF: [result] says why."""

    def __init__(self, result):
        super().__init__(result.reason if isinstance(result, Unsupported) else repr(result))
        self.result = result


class Stats:
    """What was done, for tests and messages."""

    def __init__(self):
        self.pages = 0
        self.streams = 0     # content streams rewritten (pages, forms, appearances)
        self.shows = 0       # text-showing operators made bold
        # content streams left as they were (a filter or syntax we cannot read)
        self.unreadable = 0

    def __repr__(self):
        return "pages=%d streams=%d shows=%d unreadable=%d" % (
            self.pages, self.streams, self.shows, self.unreadable)


def make(src_path, strength, out_path, password=None):
    """
    Writes the PDF [src_path] to [out_path] with its text [strength] em
    bolder. An encrypted PDF raises Encrypted, unless [password] (the user
    or owner password, "" for none) is given: then it is decrypted first,
    and DecryptFailed (an Encrypted) says when that fails. Raises PdfError
    (a damaged or too large file), NoSpace and OSError (reading, writing),
    and MemoryError when the file needs more memory than there is (there
    is no limit here: see make_isolated()).
    """
    if os.path.getsize(src_path) > MAX_INPUT:
        raise PdfError("the PDF is too large")
    with open(src_path, "rb") as f:
        buf = f.read()
    return make_bytes(buf, strength, out_path, password)


def make_bytes(buf, strength, out_path, password=None):
    """make() for a PDF in memory."""
    pdf = PdfFile(buf)
    if pdf.trailer.get("Encrypt") is not None:
        if password is None:
            raise Encrypted()
        plain = out_path + ".plain"
        try:
            r = pdfsecurity.decrypt_bytes(buf, password, plain)
            if r is not DECRYPTED:
                raise DecryptFailed(r)
            if os.path.getsize(plain) > MAX_INPUT:
                raise PdfError("the PDF is too large")
            with open(plain, "rb") as f:
                buf = f.read()
        finally:
            try:
                os.unlink(plain)
            except OSError:
                pass
        return make_bytes(buf, strength, out_path)
    pdf.open(None)
    job = _Job(pdf, strength)
    job.run()
    replaced = job.replaced
    pdfcopy.write(pdf, out_path, job.extra,
                  lambda num, gen, obj, compressed: replaced.get(num, obj))
    return job.stats


# --------------------------------------------------------------- helpers

# Kotlin's Char.isWhitespace() in Latin-1 (for trim() and trimEnd())
_KT_WS = "\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \xa0"
_FMT_CTX = Context(prec=400)
_FMT_Q = Decimal("0.0001")
_fmt_cache = {}


def fmt(v):
    """String.format(Locale.ROOT, "%.4f", v).trimEnd('0').trimEnd('.') as the JVM does it."""
    s = _fmt_cache.get(v)
    if s is not None and v != 0.0:  # (0.0 and -0.0 are one key)
        return s
    if v != v:
        s = "NaN"
    elif v == math.inf:
        s = "Infinity"
    elif v == -math.inf:
        s = "-Infinity"
    else:
        # the JVM rounds the shortest decimal form half up
        d = Decimal(repr(v)).quantize(_FMT_Q, rounding=ROUND_HALF_UP, context=_FMT_CTX)
        s = format(d, "f").rstrip("0").rstrip(".")
    if len(_fmt_cache) < 4096:
        _fmt_cache[v] = s
    return s


def _jmin(a, b):
    """Math.min for doubles (NaN wins, -0.0 is less than 0.0)."""
    if a != a:
        return a
    if b != b:
        return b
    if a == 0.0 and b == 0.0:
        return a if math.copysign(1.0, a) < 0 else b
    return a if a <= b else b


_STROKING = {"g": "G", "rg": "RG", "k": "K", "cs": "CS", "sc": "SC", "scn": "SCN"}


def _to_stroking(op):
    """"1 0 0 rg" -> "1 0 0 RG" (and g, k, cs, sc, scn)."""
    t = op.rstrip(_KT_WS)
    i = len(t)
    while i > 0:
        c = ord(t[i - 1])
        if c < 256 and (is_space(c) or is_delimiter(c)):
            break
        i -= 1
    s = _STROKING.get(t[i:])
    if s is None:
        return ""
    return t[:i] + s


class _GState:
    """
    The graphics state that matters here. Colours are kept as the operators
    that set them (fill_cs: the "cs" that chose a colour space, fill: the
    colour), so the fill can be repeated as a stroke.
    """
    __slots__ = ("fill_cs", "fill", "stroke_cs", "stroke", "width", "tr", "font_size",
                 "fill_alpha", "fill_pattern", "stroke_alpha", "blend", "type3",
                 "fill_unknown", "pending_cs", "pending_pattern", "pending_foreign",
                 "outer_alpha", "fill_device")

    def __init__(self, outer_alpha=1.0):
        self.fill_cs = None
        self.fill = "0 g"
        self.stroke_cs = None
        self.stroke = "0 G"
        self.width = "1 w"
        self.tr = 0
        self.font_size = 0.0
        self.fill_alpha = 1.0
        self.fill_pattern = False
        self.stroke_alpha = 1.0
        self.blend = False         # a blend mode other than Normal
        self.type3 = False         # the font is a Type 3 font
        self.fill_unknown = False  # the fill colour cannot be repeated (see _Job.form)
        # a "cs" not yet followed by "sc"/"scn": pdfium keeps drawing the colour before it
        self.pending_cs = None
        self.pending_pattern = False
        self.pending_foreign = False  # ... named in a caller's resources
        self.outer_alpha = outer_alpha  # of a group or annotation it is part of (as a whole)
        # the colour space g, rg or k chose (in which a bare sc works)
        self.fill_device = "/DeviceGray"

    def copy(self):
        c = _GState.__new__(_GState)
        c.fill_cs = self.fill_cs
        c.fill = self.fill
        c.stroke_cs = self.stroke_cs
        c.stroke = self.stroke
        c.width = self.width
        c.tr = self.tr
        c.font_size = self.font_size
        c.fill_alpha = self.fill_alpha
        c.fill_pattern = self.fill_pattern
        c.stroke_alpha = self.stroke_alpha
        c.blend = self.blend
        c.type3 = self.type3
        c.fill_unknown = self.fill_unknown
        c.pending_cs = self.pending_cs
        c.pending_pattern = self.pending_pattern
        c.pending_foreign = self.pending_foreign
        c.outer_alpha = self.outer_alpha
        c.fill_device = self.fill_device
        return c

    def key(self):
        """What a bold copy depends on (forms drawn in states of equal keys come out the same)."""
        return (self.fill_cs, self.fill, self.tr, repr(self.font_size), repr(self.fill_alpha),
                self.fill_pattern, repr(self.stroke_alpha), self.blend, self.type3,
                self.fill_unknown, self.pending_cs, self.pending_pattern, self.pending_foreign,
                repr(self.outer_alpha), self.fill_device)

    def fill_as_stroke(self, cache):
        """The operators that make the stroke colour the fill colour ([cache]: the job's)."""
        k = (self.fill_cs, self.fill, self.fill_device)
        s = cache.get(k)
        if s is None:
            s = self._fill_as_stroke()
            if len(cache) < 4096:  # (each under 2 * _MAX_COLOUR: see show())
                cache[k] = s
        return s

    def fill_repeatable(self):
        """
        The fill colour's operators are short enough to repeat as a stroke
        in every text object (Kotlin has no such limit: a colour with an
        absurdly long operand list, which no real file has, is left alone
        rather than copied into each text object).
        """
        return len(self.fill) <= _MAX_COLOUR and (
            self.fill_cs is None or len(self.fill_cs) <= _MAX_COLOUR)

    def _fill_as_stroke(self):
        colour = _to_stroking(self.fill)
        # an sc with no cs before it: in the device space g, rg or k chose (or the initial gray)
        if self.fill_cs is not None:
            space = _to_stroking(self.fill_cs)
        elif colour.endswith("SC") or colour.endswith("SCN"):
            space = self.fill_device + " CS"
        else:
            space = None
        parts = [space] if space is not None else []
        if colour.strip(_KT_WS):
            parts.append(colour)
        return " ".join(parts)


# The longest colour operator (operands and all) repeated as the stroke colour: a real one has
# at most 32 components and a colour space name (DeviceN), well under this.
_MAX_COLOUR = 1024
# A page's content streams together, decoded (each is limited to MAX_INFLATED; the same
# stream may be listed again and again): more is left as it is (unreadable).
MAX_PAGE_CONTENT = MAX_INFLATED
# Finding where inline images end, in one content stream: RunLength codes read, and inline
# Flate data inflated (a scan that would go beyond gives "unknown": found by "EI").
_MAX_RL_CODES = 1 << 20      # (plus one per byte of the content stream)
_MAX_INLINE_INFLATE = 1 << 30
_DEVICE_SPACES = {"DeviceGray", "DeviceRGB", "DeviceCMYK", "Pattern"}

# Operators a text object may hold for pdfium but that rule out wrapping it in q/Q.
_NOT_IN_TEXT = {"q", "Q", "cm", "Do", "BI", "sh", "BT", "d0", "d1", "m", "l", "c", "v", "y",
                "h", "re", "S", "s", "f", "F", "f*", "B", "B*", "b", "b*", "n", "W", "W*"}


# ------------------------------------------------------------------ job

class _Call:
    """How a form is drawn: the state, its resources (its own or its caller's) and the page's."""
    __slots__ = ("state", "res", "page_res")

    def __init__(self, state, res, page_res):
        self.state = state
        self.res = res
        self.page_res = page_res


class _Form:
    """A form XObject ([stream] None: some other XObject) and the ways it is drawn."""

    def __init__(self, ref, stream, own_res, depth):
        self.ref = ref
        self.stream = stream
        self.own_res = own_res
        self.depth = depth
        self.calls = {}
        self.queued = False
        self.fell_back = False  # its content takes resources from the page (as pdfium does)
        self.shows = 0
        self.unreadable = False


class _Job:
    def __init__(self, pdf, strength):
        self.pdf = pdf
        self.strength = strength
        self.replaced = {}
        self.extra = {}
        self.stats = Stats()
        self.forms = {}         # XObjects drawn, by object number
        self.pending = deque()  # forms drawn in a state not yet tried
        self.frozen = set()     # forms left as they are, whatever states they are drawn in
        # resource dictionaries' keys (_res_key), by identity: not keeping them alive (a page's
        # copy of large shared resources goes with the page)
        self.res_ids = weakref.WeakKeyDictionary()
        self.res_contents = {}  # digest of the written dictionary -> key
        self.res_count = 0      # dictionaries given a key so far
        self.strokes = {}       # _GState.fill_as_stroke's
        self.next_num = self._highest_number() + 1

    def run(self):
        pdf = self.pdf
        root = pdf.resolve(pdf.trailer.get("Root"))
        if type(root) is not PdfDict:
            raise PdfError("no document catalog")
        self._walk(root.get("Pages"), None, 0, set())
        while self.pending:
            f = self.pending.popleft()
            f.queued = False
            self._bold(f)
        for num in self.frozen:
            self.replaced.pop(num, None)
        for f in self.forms.values():
            if f.ref.num in self.replaced:
                self.stats.streams += 1
                self.stats.shows += f.shows
            if f.unreadable:
                self.stats.unreadable += 1

    def _highest_number(self):
        """
        The highest object number in use or referred to: a new object must
        not take the number of one that is referred to but missing (that
        reference is null, and must stay so).
        """
        pdf = self.pdf
        mx = pdfcopy.max_object_number(pdf)
        size = pdf.trailer.get("Size")
        sl = size.long if type(size) is PdfNumber else None
        if sl is not None and mx <= sl - 1 <= MAX_OBJECTS:
            mx = sl - 1

        def scan(o, depth):
            nonlocal mx
            if depth > 64:
                return
            t = type(o)
            if t is PdfRef:
                if mx < o.num <= MAX_OBJECTS:
                    mx = o.num
            elif t is PdfDict:
                for v in o.map.values():
                    if type(v) in _SCANNED:
                        scan(v, depth + 1)
            elif t is PdfArray:
                for v in o.items:
                    if type(v) in _SCANNED:
                        scan(v, depth + 1)
            elif t is PdfStream:
                scan(o.dict, depth + 1)

        for num in pdf._entry_order():
            try:
                o = pdf.load_shared(num)
            except MemoryError:
                raise
            except Exception:
                o = None
            scan(o, 0)
        scan(pdf.trailer, 0)
        return mx

    def _walk(self, node, inherited, depth, seen):
        """The page tree, with inherited /Resources."""
        if depth > 64:
            return
        ref = node if type(node) is PdfRef else None
        if ref is not None:
            if ref.num in seen:
                return  # a cycle
            seen.add(ref.num)
        pdf = self.pdf
        d = pdf.resolve(node)
        if type(d) is not PdfDict:
            return
        res = pdf.resolve(d.get("Resources"))
        if type(res) is not PdfDict:
            res = inherited
        kids = pdf.resolve(d.get("Kids"))
        if type(kids) is not PdfArray or d.name("Type") == "Page":
            if ref is not None:
                self._page(ref.num, d, res)
            return
        for k in kids.items:
            self._walk(k, res, depth + 1, seen)

    def _page(self, num, d, res):
        pdf = self.pdf
        stats = self.stats
        stats.pages += 1
        c = pdf.resolve(d.get("Contents"))
        if type(c) is PdfStream:
            streams = [c]
        elif type(c) is PdfArray:
            streams = [s for s in (pdf.resolve(it) for it in c.items) if type(s) is PdfStream]
        else:
            streams = []
        if streams:
            decoded = []
            total = 0
            for s in streams:
                b = pdf.decode(s)
                if b is not None:
                    total += len(b)
                    if total > MAX_PAGE_CONTENT:
                        decoded.append(None)  # too much in all: as it is
                        break
                decoded.append(b)
            if any(b is None for b in decoded):
                decoded = None
                stats.unreadable += 1
                # its forms are drawn in states not known
                self._freeze(None, [res] if res is not None else [])
            else:
                # one sequence, joined with a space as pdfium does: a text object may begin in
                # one stream and end in the next
                decoded.append(b"")
                joined = b" ".join(decoded)
                decoded = None
                content = _Content(self, res, res, 0)
                out = content.bold(joined, _GState())
                if content.failed:
                    stats.unreadable += 1
                    self._freeze(None, [res] if res is not None else [])
                if out is not None:
                    n = self.next_num
                    self.next_num += 1
                    self.extra[n] = self._flate(PdfDict(), out)
                    nd = PdfDict(dict(d.map))
                    nd.map["Contents"] = PdfRef(n, 0)
                    self.replaced[num] = nd
                    stats.streams += 1
                    stats.shows += content.shows
        # annotation appearances (filled-in form fields and the like), as they print
        annots = pdf.resolve(d.get("Annots"))
        if type(annots) is not PdfArray:
            return
        for a in annots.items:
            ad = pdf.resolve(a)
            if type(ad) is not PdfDict:
                continue
            ap = pdf.resolve(ad.get("AP"))
            if type(ap) is not PdfDict:
                continue
            # drawn at the annotation's opacity: a translucent one (a watermark) stays as it is
            ca = pdf.resolve(ad.get("CA"))
            alpha = ca.double if type(ca) is PdfNumber else None
            st = _GState(outer_alpha=1.0 if alpha is None else alpha)
            n = ap.get("N")
            if type(n) is PdfRef:
                self.form(n, st, res, res, 0)
            else:
                nd = pdf.resolve(n)
                if type(nd) is PdfDict:
                    for v in list(nd.map.values()):
                        if type(v) is PdfRef:
                            self.form(v, st, res, res, 0)

    def lookup(self, res, page_res, typ, name):
        """
        A resource as pdfium finds it: in [res], or in the page's [page_res]
        when [res] has no dictionary of that [typ]; and whether it came from
        the page.
        """
        pdf = self.pdf
        if res is not None:
            d = pdf.resolve(res.map.get(typ))
            if type(d) is PdfDict:
                return d.map.get(name), False
        if page_res is None or page_res is res:
            return None, False
        d = pdf.resolve(page_res.map.get(typ))
        if type(d) is not PdfDict:
            return None, False
        o = d.map.get(name)
        if o is None:
            return None, False
        return o, True

    def form(self, ref, state, caller_res, page_res, depth):
        """
        An XObject drawn in [state] from content with resources [caller_res]: forms are made bold
        later.
        """
        f = self.forms.get(ref.num)
        if f is None:
            pdf = self.pdf
            s = pdf.resolve(ref)
            if type(s) is not PdfStream or s.dict.name("Subtype") != "Form":
                s = None
            own = None
            if s is not None:
                own = pdf.resolve(s.dict.get("Resources"))
                if type(own) is not PdfDict:
                    own = None
            f = self.forms[ref.num] = _Form(ref, s, own, depth)
        if f.stream is None or ref.num in self.frozen:
            return
        res = f.own_res if f.own_res is not None else caller_res
        if depth > 32:
            self._freeze(f, self._res_of(f) + [x for x in (res, page_res) if x is not None])
            return
        st = state.copy()

        # a colour space inherited by its name: it may mean something else, or nothing, here
        def foreign(op):
            if op is None:
                return False
            cs = op.rstrip(_KT_WS)
            if cs.endswith("cs"):
                cs = cs[:-2]
            cs = cs.strip(_KT_WS)
            if cs.startswith("/"):
                cs = cs[1:]
            if res is caller_res or cs in _DEVICE_SPACES:
                return False
            mine = self.lookup(res, page_res, "ColorSpace", cs)[0]
            theirs = self.lookup(caller_res, page_res, "ColorSpace", cs)[0]
            return mine is None or not (mine is theirs or (
                type(mine) is PdfRef and type(theirs) is PdfRef and mine.num == theirs.num))

        if foreign(st.fill_cs):
            st.fill_unknown = True
        if foreign(st.pending_cs):
            st.pending_foreign = True
        # a transparency group: drawn at the caller's alpha as a whole
        if f.stream.dict.get("Group") is not None:
            st.outer_alpha *= _jmin(st.fill_alpha, st.stroke_alpha)
            st.fill_alpha = 1.0
            st.stroke_alpha = 1.0
        key = (st.key(), self._res_key(res), self._res_key(page_res))
        if key in f.calls:
            return
        if len(f.calls) >= 4096:
            self._freeze(f, self._res_of(f))
            return
        f.calls[key] = _Call(st, res, page_res)
        if not f.queued:
            f.queued = True
            self.pending.append(f)

    def _bold(self, f):
        """
        Form [f] made bold for each way it is drawn (every one is tried, so
        the forms it draws learn all theirs). Its text may take its colour
        from where it is drawn: if the copies differ, it is left as it is
        (one object cannot be both).
        """
        s = f.stream
        if s is None:
            return
        self.replaced.pop(f.ref.num, None)
        f.shows = 0
        if f.ref.num in self.frozen:
            return
        data = self.pdf.decode(s)
        if data is None:
            f.unreadable = True
            self._freeze(f, self._res_of(f))
            return
        while True:
            # calls that differ only in what the form does not use come out the same
            runs = {}
            for c in list(f.calls.values()):
                k = (c.state.key(), self._res_key(c.res),
                     self._res_key(c.page_res) if f.fell_back else "")
                if k not in runs:
                    runs[k] = c
            if len(runs) > 16:
                self._freeze(f, self._res_of(f))
                return
            out = None
            same = True
            restart = False
            for i, call in enumerate(list(runs.values())):
                c = _Content(self, call.res, call.page_res, f.depth)
                o = c.bold(data, call.state.copy())
                if c.failed:
                    f.unreadable = True
                    self._freeze(f, self._res_of(f))
                    return
                if c.fell_back and not f.fell_back:
                    f.fell_back = True
                    restart = True
                    break
                if i == 0:
                    out = o
                    f.shows = c.shows
                elif o != out:
                    same = False
            if restart:
                continue
            if not same:
                f.shows = 0
                return
            if out is None:
                return
            nd = PdfDict(dict(s.dict.map))
            nd.map.pop("DecodeParms", None)
            nd.map.pop("Filter", None)
            self.replaced[f.ref.num] = self._flate(nd, out)
            return

    def _res_of(self, f):
        """The resources form [f]'s names can come from."""
        out = []
        if f.own_res is not None:
            out.append(f.own_res)
        for c in f.calls.values():
            if f.own_res is None and c.res is not None:
                out.append(c.res)
            if (f.fell_back or f.own_res is None or f.own_res.map.get("XObject") is None) \
                    and c.page_res is not None:
                out.append(c.page_res)
        return out

    def _freeze(self, f, where):
        """
        Leaves form [f] (if any) and every form it can draw, through the
        resources [where], as they are: they may be drawn in states not known
        here (from content that could not be read, say).
        """
        pdf = self.pdf
        frozen = self.frozen
        todo = deque()
        first = f.ref.num if f is not None else None
        todo.append((first, where))
        # forms in [todo]: only the first time a form is queued counts (it is frozen when that
        # one is taken; later ones would be skipped), so it is queued once
        queued = {first}
        # resource dictionaries whose forms are queued: going through one again queues nothing
        # (many forms that have none of their own share their caller's)
        seen = {}
        while todo:
            num, frm = todo.popleft()
            if num is not None:
                if num in frozen:
                    continue
                frozen.add(num)
                self.replaced.pop(num, None)
            for r in frm:
                if id(r) in seen:
                    continue
                seen[id(r)] = r  # (kept, so that its id stays its own)
                xo = pdf.resolve_shared(r.map.get("XObject"))
                if type(xo) is not PdfDict:
                    continue
                for v in list(xo.map.values()):
                    if type(v) is not PdfRef or v.num in frozen or v.num in queued:
                        continue
                    st = pdf.resolve_shared(v)
                    if type(st) is not PdfStream or st.dict.name("Subtype") != "Form":
                        continue
                    own = pdf.resolve(st.dict.get("Resources"))
                    own = own if type(own) is PdfDict else None
                    nxt = ([own] if own is not None else []) + \
                        (list(frm) if own is None or own.map.get("XObject") is None else [])
                    queued.add(v.num)
                    todo.append((v.num, nxt))

    def _res_key(self, d):
        """
        The same number for resource dictionaries with the same entries (pages often share theirs).
        """
        if d is None:
            return -1
        ids = self.res_ids
        k = ids.get(d)
        if k is not None:
            return k
        text = serialize(d)
        if len(text) > (1 << 20):
            k = -2 - self.res_count  # too large to compare: its own number
        else:
            digest = hashlib.blake2b(text, digest_size=20).digest()
            k = self.res_contents.get(digest)
            if k is None:
                k = self.res_contents[digest] = len(self.res_contents)
        self.res_count += 1
        ids[d] = k
        return k

    @staticmethod
    def _flate(d, data):
        z = zlib.compress(data, 6)
        d.map["Filter"] = PdfName("FlateDecode")
        d.map["Length"] = PdfNumber.of(len(z))
        return PdfStream(d, z)


_SCANNED = (PdfRef, PdfDict, PdfArray, PdfStream)


# -------------------------------------------------------------- content

# a content-stream token after white space and comments: a number, a name, an
# operator, the start of a string, array or dictionary, or a stray delimiter.
# Strings and arrays of strings and numbers (as TJ has them) are matched whole where
# the parser would read them the same way (no nested parentheses or arrays, no
# comments, names or references): no operator looks at their values.
_LIT = rb"\((?:[^()\\]|\\.)*\)"
_HEXSTR = rb"<(?!<)[^>]*>"
_TOKEN = re.compile(rb"(?:[\x00\t\n\x0c\r ]+|%[^\r\n]*)*(?:"
                    rb"(?P<n>[0-9.+\-]+)|"
                    rb"(?P<name>/[^\x00\t\n\x0c\r ()<>\[\]{}/%]*)|"
                    rb"(?P<s>" + _LIT + rb"|" + _HEXSTR + rb")|"
                    rb"(?P<a>\[(?:[\x00\t\n\x0c\r ]*(?:" + _LIT + rb"|" + _HEXSTR +
                    rb"|[0-9.+\-]+(?![0-9.+\-])))*[\x00\t\n\x0c\r ]*\])|"
                    rb"(?P<w>[^\x00\t\n\x0c\r ()<>\[\]{}/%]+)|"
                    rb"(?P<o>[(<\[])|"
                    rb"(?P<d>[)>\]{}]))?", re.S)
_A_STRING = PdfString(b"")  # stands for a string operand (never changed)
_AN_ARRAY = PdfArray([])    # stands for an array operand (never changed)
_TEXT_RE = re.compile(rb"[\x00-\x08\x0e-\x1f\x7f-\xff]")

(_TJ, _TF, _TM, _BT, _ET, _QQ, _Q, _G, _CS, _SC, _GSTROKE, _CSSTROKE, _SCSTROKE,
 _W, _DJM, _JRI, _GS, _TC, _TDBIG, _TR, _DQUOTE, _DO, _BI) = range(1, 24)
_OPS = {
    "Tj": _TJ, "TJ": _TJ, "'": _TJ, "Tf": _TF, "Tm": _TM, "BT": _BT, "ET": _ET,
    "q": _QQ, "Q": _Q, "g": _G, "rg": _G, "k": _G, "cs": _CS, "sc": _SC, "scn": _SC,
    "G": _GSTROKE, "RG": _GSTROKE, "K": _GSTROKE, "CS": _CSSTROKE, "SC": _SCSTROKE,
    "SCN": _SCSTROKE, "w": _W, "d": _DJM, "j": _DJM, "M": _DJM, "J": _JRI, "ri": _JRI,
    "i": _JRI, "gs": _GS, "Tc": _TC, "Tw": _TC, "Tz": _TC, "TL": _TC, "Ts": _TC,
    "TD": _TDBIG, "Tr": _TR, '"': _DQUOTE, "Do": _DO, "BI": _BI,
}
_DEVICE = {"g": "/DeviceGray", "rg": "/DeviceRGB", "k": "/DeviceCMYK"}


def _num(o):
    """
    An operand's value, if it is a number (kept as its bytes by the tokenizer, or a PdfNumber).
    """
    if type(o) is bytes:
        o = _number(o)
    return o.double if type(o) is PdfNumber else None


def _number(o):
    """An operand as a PdfNumber (a number's bytes made one), or as it is."""
    return PdfNumber(normalize_number(o.decode("latin-1"))) if type(o) is bytes else o


class _Content:
    """One content stream: its operators, made bold where they show text."""

    def __init__(self, job, res, page_res, depth):
        self.job = job
        self.res = res
        self.page_res = page_res
        self.depth = depth
        self.insertions = []  # (offset, operators) in the order added
        self.shows = 0         # text-showing operators made bold
        self.failed = False    # it could not be read
        self.fell_back = False  # it took resources from the page's resources
        self._scan = None       # finds where inline images end (while it runs)

    def resource(self, typ, name):
        """Resource [name] of [typ], as pdfium finds it (see _Job.lookup)."""
        o, page = self.job.lookup(self.res, self.page_res, typ, name)
        if page:
            self.fell_back = True
        return o

    def bold(self, data, initial):
        """[data] with bold text, or None if nothing changed (or it cannot be read: failed)."""
        try:
            self._run(data, initial)
        except MemoryError:
            raise
        except Exception:
            self.failed = True
            return None
        ins = self.insertions
        if not ins:
            return None
        ins = sorted(ins, key=lambda x: x[0])  # (stable: in the order added at one offset)
        out = []
        last = 0
        for at, text in ins:
            out.append(data[last:at])
            out.append(("\n" + text + "\n").encode("latin-1"))
            last = at
        out.append(data[last:])
        return b"".join(out)

    def _is_type3(self, font):
        """Whether [font] (a font dictionary or a reference to one) is a Type 3 font."""
        d = self.job.pdf.resolve_shared(font)
        return type(d) is PdfDict and d.name("Subtype") == "Type3"

    def _is_pattern(self, o):
        """A fill colour space that is /Pattern (by name, or a resource that is one)."""
        if type(o) is not PdfName:
            return False
        n = o.value
        if n == "Pattern":
            return True
        cs = self.job.pdf.resolve_shared(self.resource("ColorSpace", n))
        if type(cs) is PdfName:
            return cs.value == "Pattern"
        if type(cs) is PdfArray and cs.items and type(cs.items[0]) is PdfName:
            return cs.items[0].value == "Pattern"
        return False

    def _run(self, data, initial):
        job = self.job
        pdf = job.pdf
        resolve = pdf.resolve_shared
        strength = job.strength
        insertions = self.insertions
        strokes = job.strokes
        self._scan = _ImageScan(data)
        st = initial
        stack = []
        p = PdfParser(data, 0)
        operands = []
        first = -1  # where the operands of the next operator begin
        size_data = len(data)

        # the text object being read
        in_text = False
        bt_at = -1
        first_insertion = 0  # its insertions begin here (dropped if it is left as it is)
        plain = True         # only text, colour and state operators, fill or invisible text
        obj_shows = 0        # its text made bold
        replay = []          # its state operators, for after the Q
        tm0, tm1, tm2, tm3 = 1.0, 0.0, 0.0, 1.0
        # in effect in the stream (after our insertions): mode; stroke, width and our solid round
        # joins, None/False = the document's own
        cur_tr = st.tr
        cur_stroke = None
        cur_width = None
        cur_join = False

        def show(at):
            nonlocal plain, cur_tr, cur_join, cur_stroke, cur_width, obj_shows
            if st.type3:
                # its glyphs are drawn by their own content (the mode does not apply), which
                # would take up the stroke set here
                if len(insertions) > first_insertion:
                    plain = False
                return
            tr = st.tr
            if tr == 3:
                return  # invisible (an OCR layer): stays invisible
            if tr != 0:
                plain = False  # outlined, or clipping (a Q would undo the clip)
                return
            size = abs(st.font_size) * math.sqrt(abs(tm0 * tm3 - tm1 * tm2))
            # translucent (a watermark), blended or pattern-filled text, or text of no size: as it
            # is (a stroke over a fill would show where they overlap)
            bold = st.fill_alpha >= 0.999 and st.stroke_alpha >= 0.999 and \
                st.outer_alpha >= 0.999 and not st.blend and not st.fill_pattern and \
                not st.fill_unknown and size > 0.0 and st.fill_repeatable()
            sb = ""
            if bold:
                if cur_tr != 2:
                    sb += "2 Tr "
                    cur_tr = 2
                if not cur_join:
                    sb += "[] 0 d 1 j "  # no dashes, no miter spikes
                    cur_join = True
                stroke = st.fill_as_stroke(strokes)
                if cur_stroke != stroke:
                    sb += stroke + " "
                    cur_stroke = stroke
                w = fmt(strength * size)
                if cur_width != w:
                    sb += w + " w "
                    cur_width = w
                obj_shows += 1
            elif cur_tr != 0:
                sb += "0 Tr "
                cur_tr = 0
            if sb:
                insertions.append((at, sb.rstrip(_KT_WS)))

        def end_text(at):
            nonlocal in_text
            if plain and obj_shows > 0:
                insertions.append((bt_at, "q"))
                insertions.append((at, ("Q\n" + "".join(replay)).rstrip(_KT_WS)))
                self.shows += obj_shows
            else:
                del insertions[first_insertion:]
            in_text = False

        def ext_gstate(name):
            nonlocal cur_width, cur_join
            if type(name) is not PdfName:
                return
            gs = resolve(self.resource("ExtGState", name.value))
            if type(gs) is not PdfDict:
                return
            v = _num(resolve(gs.map.get("ca")))
            if v is not None:
                st.fill_alpha = v
            v = _num(resolve(gs.map.get("CA")))
            if v is not None:
                st.stroke_alpha = v
            bm = resolve(gs.map.get("BM"))
            if bm is not None:
                first_bm = None
                if type(bm) is PdfArray and bm.items:
                    first_bm = resolve(bm.items[0])
                if first_bm is None:
                    first_bm = bm
                st.blend = not (type(first_bm) is PdfName and
                                first_bm.value in ("Normal", "Compatible"))
            v = _num(resolve(gs.map.get("LW")))
            if v is not None:
                st.width = fmt(v) + " w"
                cur_width = None
            font = resolve(gs.map.get("Font"))
            if type(font) is PdfArray:
                items = font.items
                if len(items) > 1:
                    v = _num(resolve(items[1]))
                    if v is not None:
                        st.font_size = v
                st.type3 = self._is_type3(items[0] if items else None)
            if gs.map.get("D") is not None or gs.map.get("LJ") is not None:
                cur_join = False

        match = _TOKEN.match
        ref_tail = _REF_TAIL.match
        pos = 0
        while True:
            m = match(data, pos)
            g = m.lastgroup
            if g is None:
                break  # the end
            if g == "n":
                start = m.start(g)
                text = m.group(g)
                pos = m.end()
                obj = None
                if text.isdigit():
                    r = ref_tail(data, pos)
                    if r is not None:
                        gen_text = r.group("gen").lstrip(b"0")
                        if len(gen_text) <= 10 and (int(gen_text) if gen_text else 0) <= INT_MAX:
                            pos = r.end()
                            stripped = text.lstrip(b"0")
                            obj = PdfNull
                            if len(stripped) <= 10:
                                v = int(stripped) if stripped else 0
                                if v <= INT_MAX:
                                    obj = PdfRef(v, int(gen_text) if gen_text else 0)
                if obj is None:
                    obj = text  # a number: its bytes (made a PdfNumber when an operator needs it)
                if not operands:
                    first = start
                operands.append(obj)
                continue
            if g == "name":
                start = m.start(g)
                raw = m.group(g)[1:]
                pos = m.end()
                if b"#" in raw:
                    raw = _NAME_HEX.sub(_hex_sub, raw)
                if not operands:
                    first = start
                operands.append(PdfName(raw.decode("latin-1")))
                continue
            if g == "s":
                start, pos = m.span(g)
                if not operands:
                    first = start
                operands.append(_A_STRING)
                continue
            if g == "a":
                start, end = m.span(g)
                if end - start < 1_000_000:  # (longer: the parser counts its items)
                    pos = end
                    if not operands:
                        first = start
                    operands.append(_AN_ARRAY)
                    continue
                g = "o"
            if g == "o":
                start = m.start(g)
                p.pos = start
                obj = p.read_object()
                pos = p.pos
                if not operands:
                    first = start
                operands.append(obj)
                continue
            if g == "d":
                pos = m.start(g) + 1  # a stray delimiter
                operands.clear()
                continue
            start = m.start(g)
            word = m.group(g).decode("latin-1")
            pos = m.end()
            if word == "true" or word == "false" or word == "null":
                if not operands:
                    first = start
                operands.append(PdfNull if word == "null" else PdfBool(word == "true"))
                continue
            frm = first if operands else start
            if in_text and word in _NOT_IN_TEXT:
                plain = False  # allowed by pdfium, not wrapped in q/Q here
            code = _OPS.get(word)
            if code is None:
                operands.clear()
                continue
            if code == _TJ:
                if in_text:
                    show(frm)
            elif code == _TM:
                if len(operands) >= 6:
                    v = _num(operands[0])
                    tm0 = 1.0 if v is None else v
                    v = _num(operands[1])
                    tm1 = 0.0 if v is None else v
                    v = _num(operands[2])
                    tm2 = 0.0 if v is None else v
                    v = _num(operands[3])
                    tm3 = 1.0 if v is None else v
            elif code == _TF:
                raw = data[frm:pos].decode("latin-1")
                v = _num(operands[1]) if len(operands) > 1 else None
                if v is not None:
                    st.font_size = v
                o0 = operands[0] if operands else None
                st.type3 = type(o0) is PdfName and self._is_type3(self.resource("Font", o0.value))
                if in_text:
                    replay.append(raw + "\n")
            elif code == _BT:
                if not in_text:
                    in_text = True
                    bt_at = frm
                    first_insertion = len(insertions)
                    plain = True
                    obj_shows = 0
                    replay = []
                    tm0, tm1, tm2, tm3 = 1.0, 0.0, 0.0, 1.0
                    cur_tr = st.tr
                    cur_stroke = None
                    cur_width = None
                    cur_join = False
            elif code == _ET:
                if in_text:
                    end_text(pos)
            elif code == _TC:
                if in_text:
                    replay.append(data[frm:pos].decode("latin-1") + "\n")
            elif code == _TDBIG:
                ty = _number(operands[1]) if len(operands) > 1 else None
                if type(ty) is PdfNumber:  # it sets the leading too
                    t = ty.text
                    if in_text:
                        lead = t[1:] if t.startswith("-") else \
                            "-" + (t[1:] if t.startswith("+") else t)
                        replay.append(lead + " TL\n")
            elif code == _G:
                raw = data[frm:pos].decode("latin-1")
                st.fill_cs = None
                st.fill = raw
                st.fill_device = _DEVICE[word]
                st.pending_cs = None
                st.fill_pattern = False
                st.fill_unknown = False
                if in_text:
                    replay.append(raw + "\n")
            elif code == _QQ:
                if len(stack) < 4096:
                    stack.append(st.copy())
            elif code == _Q:
                if stack:
                    st = stack.pop()
            elif code == _CS:  # the colour drawn stays the one before, until "sc"/"scn" (pdfium)
                raw = data[frm:pos].decode("latin-1")
                st.pending_cs = raw
                st.pending_foreign = False
                st.pending_pattern = self._is_pattern(operands[0] if operands else None)
                if st.pending_pattern:
                    st.fill_pattern = True
                if in_text:
                    replay.append(raw + "\n")
            elif code == _SC:
                raw = data[frm:pos].decode("latin-1")
                if st.pending_cs is not None:
                    st.fill_cs = st.pending_cs
                    st.fill_pattern = st.pending_pattern
                    st.fill_unknown = st.pending_foreign
                    st.pending_cs = None
                st.fill = raw
                if operands and type(operands[-1]) is PdfName:
                    st.fill_pattern = True
                if in_text:
                    replay.append(raw + "\n")
            elif code == _GSTROKE:
                raw = data[frm:pos].decode("latin-1")
                st.stroke_cs = None
                st.stroke = raw
                cur_stroke = None
                if in_text:
                    replay.append(raw + "\n")
            elif code == _CSSTROKE:
                raw = data[frm:pos].decode("latin-1")
                st.stroke_cs = raw
                st.stroke = ""
                cur_stroke = None
                if in_text:
                    replay.append(raw + "\n")
            elif code == _SCSTROKE:
                raw = data[frm:pos].decode("latin-1")
                st.stroke = raw
                cur_stroke = None
                if in_text:
                    replay.append(raw + "\n")
            elif code == _W:
                raw = data[frm:pos].decode("latin-1")
                st.width = raw
                cur_width = None
                if in_text:
                    replay.append(raw + "\n")
            elif code == _DJM:
                cur_join = False
                if in_text:
                    replay.append(data[frm:pos].decode("latin-1") + "\n")
            elif code == _JRI:
                if in_text:
                    replay.append(data[frm:pos].decode("latin-1") + "\n")
            elif code == _GS:
                ext_gstate(operands[0] if operands else None)
                if in_text:
                    replay.append(data[frm:pos].decode("latin-1") + "\n")
            elif code == _TR:
                v = _num(operands[0]) if operands else None
                if v is not None:
                    st.tr = double_to_int(v)
                    cur_tr = st.tr
                if in_text:
                    replay.append(data[frm:pos].decode("latin-1") + "\n")
            elif code == _DQUOTE:
                if in_text:
                    # it sets the word and character spacing too
                    a = _number(operands[0]) if operands else None
                    b = _number(operands[1]) if len(operands) > 1 else None
                    replay.append("%s Tw %s Tc\n" % (a.text if type(a) is PdfNumber else "0",
                                                     b.text if type(b) is PdfNumber else "0"))
                    show(frm)
            # (in a text object too: that object stays as it is, the form can be bold)
            elif code == _DO:
                o0 = operands[0] if operands else None
                if type(o0) is PdfName:
                    ref = self.resource("XObject", o0.value)
                    if type(ref) is PdfRef:
                        job.form(ref, st, self.res, self.page_res, self.depth + 1)
            elif code == _BI:
                p.pos = pos
                self._skip_inline_image(data, p)
                pos = p.pos
            operands.clear()
        if in_text:  # never ended: left as it is
            plain = False
            end_text(size_data)

    # ---------------------------------------------------- inline images

    def _skip_inline_image(self, data, p):
        """
        After "BI": the image dictionary, "ID", the data and "EI" (left as they are), skipped as
        pdfium does.
        """
        d = {}
        n = len(data)
        while True:
            p.skip_space()
            if p.pos >= n:
                return
            if data[p.pos] == 0x2F:
                key = p.read_object().value
                d[key] = p.read_object()
                continue
            w = p.read_word()
            if w == "ID":
                break
            if not w:
                p.pos += 1
        data_start = min(p.pos + 1, n)  # one white-space character after ID
        end = self._image_data_end(d, data, data_start)
        scan = self._scan
        if data_start <= end <= n:
            ei = scan.find_ei(end, False)
            if ei >= 0:
                p.pos = ei + 2
                return
        # unknown size: "EI" between white space, followed by text rather than binary data
        ei = scan.find_ei(data_start, True)
        p.pos = ei + 2 if ei >= 0 else n

    def _image_data_end(self, d, data, start):
        """
        Where an inline image's data ends, from its size or its first filter's data; -1 if unknown.
        """
        def get(*keys):
            for k in keys:
                v = d.get(k)
                if v is not None:
                    return v
            return None

        def int_(*keys):
            for k in keys:
                v = d.get(k)
                if type(v) is PdfNumber and v.long is not None:
                    return v.long
            return None

        f = get("F", "Filter")
        if type(f) is PdfName:
            flt = f.value
        elif type(f) is PdfArray:
            flt = f.items[0].value if f.items and type(f.items[0]) is PdfName else None
        else:
            flt = None
        n = len(data)
        if flt is None:
            w = int_("W", "Width")
            if w is None:
                return -1
            h = int_("H", "Height")
            if h is None:
                return -1
            im = get("IM", "ImageMask")
            mask = type(im) is PdfBool and im.value
            if mask:
                bpc = 1
                comps = 1
            else:
                bpc = int_("BPC", "BitsPerComponent")
                if bpc is None:
                    bpc = 1
                cs = get("CS", "ColorSpace")
                comps = self._components(cs if cs is not None else PdfName("G"), 0)
                if comps is None:
                    return -1
            if w <= 0 or h <= 0 or bpc <= 0:
                return -1
            t = to_int64(to_int64(to_int64(w * bpc) * comps) + 7)
            q = abs(t) // 8
            if t < 0:
                q = -q
            size = to_int64(h * q)
            end = to_int64(start + size)
            return to_int32(end) if end <= n else -1
        scan = self._scan
        if flt in ("Fl", "FlateDecode"):
            return scan.flate_end(start)
        if flt in ("A85", "ASCII85Decode"):
            i = scan.find(b"~>", start)
            return i + 2 if i >= 0 else -1
        if flt in ("AHx", "ASCIIHexDecode"):
            i = scan.find(b">", start)
            return i + 1 if i >= 0 else -1
        if flt in ("RL", "RunLengthDecode"):
            return scan.run_length_end(start)
        if flt in ("DCT", "DCTDecode"):
            return _jpeg_end(data, start)
        return -1  # CCITT, JBIG2, LZW...: found by "EI"

    def _components(self, o, depth):
        """The number of colour components of an (inline image's) colour space; None if unknown."""
        if depth > 4:
            return None
        cs = self.job.pdf.resolve_shared(o)
        if type(cs) is PdfName:
            v = cs.value
            if v in ("G", "DeviceGray", "CalGray", "I", "Indexed", "Separation"):
                return 1
            if v in ("RGB", "DeviceRGB", "CalRGB", "Lab"):
                return 3
            if v in ("CMYK", "DeviceCMYK"):
                return 4
            return self._components(self.resource("ColorSpace", v), depth + 1)
        if type(cs) is PdfArray:
            f0 = cs.items[0] if cs.items else None
            v = f0.value if type(f0) is PdfName else None
            if v in ("I", "Indexed", "Separation", "CalGray"):
                return 1
            if v in ("CalRGB", "Lab"):
                return 3
            if v == "DeviceN":
                a = self.job.pdf.resolve_shared(cs.items[1] if len(cs.items) > 1 else None)
                return len(a.items) if type(a) is PdfArray else None
            if v == "ICCBased":
                s = self.job.pdf.resolve_shared(cs.items[1] if len(cs.items) > 1 else None)
                if type(s) is PdfStream:
                    nn = s.dict.get("N")
                    return nn.long if type(nn) is PdfNumber else None
                return None
            return self._components(f0, depth + 1)
        return None


class _ImageScan:
    """
    Finding where the inline images of one content stream end, in time
    that grows with the stream rather than with the stream times its
    images (a crafted stream may hold many thousands, each of whose scans
    would run to its end): searches remember their last answer, which
    holds for any later start up to it, and RunLength codes and Flate data
    read have a budget for the whole stream (past it: "unknown", which real
    files, whose images do not overlap, never come near).
    """
    __slots__ = ("data", "n", "found", "codes", "inflate")

    def __init__(self, data):
        self.data = data
        self.n = len(data)
        self.found = {}  # what -> (from, at): the first at or after from (-1: none)
        self.codes = _MAX_RL_CODES + len(data)
        self.inflate = _MAX_INLINE_INFLATE

    def find(self, word, frm):
        """data.find(word, frm)."""
        memo = self.found.get(word)
        if memo is not None and memo[0] <= frm and (memo[1] < 0 or frm <= memo[1]):
            return memo[1]
        at = self.data.find(word, frm)
        self.found[word] = (frm, at)
        return at

    def find_ei(self, frm, require_text):
        """
        The next "EI" keyword at or after [frm] (preceded by white space
        unless right at [frm], followed by white space or a delimiter, and
        [require_text]: by text rather than binary data).
        """
        if self.data.startswith(b"EI", frm) and self._ei_ends(frm, require_text):
            return frm
        frm += 1
        memo = self.found.get(require_text)
        if memo is not None and memo[0] <= frm and (memo[1] < 0 or frm <= memo[1]):
            return memo[1]
        data = self.data
        i = data.find(b"EI", frm)
        while i >= 0 and not (is_space(data[i - 1]) and self._ei_ends(i, require_text)):
            i = data.find(b"EI", i + 1)
        self.found[require_text] = (frm, i)
        return i

    def _ei_ends(self, i, require_text):
        data = self.data
        n = self.n
        return (i + 2 >= n or is_space(data[i + 2]) or is_delimiter(data[i + 2])) and \
            (not require_text or not _TEXT_RE.search(data, i + 2, min(n, i + 2 + 64)))

    def run_length_end(self, start):
        """After RunLength data's end-of-data code; -1 if there is none (or past the budget)."""
        data = self.data
        n = self.n
        codes = self.codes
        i = start
        end = -1
        while i < n and codes > 0:
            codes -= 1
            ln = data[i]
            if ln == 128:
                end = i + 1
                break
            i += ln + 2 if ln < 128 else 2
        self.codes = codes
        return end

    def flate_end(self, start):
        """After Flate data, as java.util.zip's Inflater finds it; -1 if it is not that."""
        n = self.n
        left = self.inflate
        produced = 0
        end = -1
        try:
            for got, eof, at in inflate_calls(self.data, start, keep=False):
                # (as java.util.zip: nothing inflated and no input left, even at the end)
                if not got and (not eof or at >= n):
                    break
                produced += got
                if produced > (64 << 20) or produced > left:
                    break
                if eof:
                    end = at
                    break
        except zlib.error:
            pass
        self.inflate = left - produced
        return end


def _jpeg_end(data, start):
    """The end of a JPEG (after its EOI marker), walking its segments; -1 if it is not one."""
    n = len(data)
    if start + 2 > n or data[start] != 0xFF or data[start + 1] != 0xD8:
        return -1
    q = start + 2
    while q + 1 < n:
        if data[q] != 0xFF:
            return -1
        m = data[q + 1]
        while m == 0xFF and q + 2 < n:  # fill bytes
            q += 1
            m = data[q + 1]
        if m == 0xD9:
            return q + 2
        if 0xD0 <= m <= 0xD7 or m == 0x01:
            q += 2
        else:
            if q + 3 >= n:
                return -1
            q += 2 + ((data[q + 2] << 8) | data[q + 3])
            if m == 0xDA:  # entropy-coded data, up to the next marker
                while q + 1 < n and not (data[q] == 0xFF and data[q + 1] != 0 and
                                         not 0xD0 <= data[q + 1] <= 0xD7):
                    q += 1
    return -1


# ------------------------------------------------------------- isolated

class Limit(PdfError):
    """make_isolated(): the PDF needs more memory or time than allowed (str(e) is for the user)."""


class Cancelled(Exception):
    """make_isolated(): [stop] asked to stop."""


ISOLATED_MEMORY = 1536 << 20  # address space of the child process
ISOLATED_TIMEOUT = 60.0       # seconds
_POLL = 0.05


def make_isolated(src_path, strength, out_path, password=None, timeout=ISOLATED_TIMEOUT,
                  mem_limit=ISOLATED_MEMORY, stop=None):
    """
    make() in a child process, which gets [mem_limit] bytes of address
    space and [timeout] seconds, and is killed when [stop] (a callable,
    polled) returns True. Returns or raises what make() does, except that
    running out of memory or time raises Limit (a PdfError whose text says
    which, translated), and stopping raises Cancelled; then the files
    being written are removed. The child dies with the thread that waits
    for it.
    """
    src_path = os.fspath(src_path)
    out_path = os.fspath(out_path)
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    paths = [pkg_parent]
    try:  # the modules the app sees (`cryptography` may be a user install)
        import site
        if site.ENABLE_USER_SITE:
            paths.append(site.getusersitepackages())
    except Exception:  # noqa: BLE001
        pass
    request = json.dumps({"src": src_path, "strength": strength,
                          "out": out_path, "password": password,
                          "mem": int(mem_limit), "ppid": os.getpid(), "paths": paths})
    code = ("import sys, json; r = json.loads(sys.stdin.buffer.readline()); "
            "sys.path.insert(0, r['paths'][0]); import site; "
            "[site.addsitedir(p) for p in r['paths'][1:]]; "
            "from ricoh_monitor import pdfbold; pdfbold._child(r)")
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryFile() as res, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen([sys.executable or "python3", "-I", "-c", code],
                                stdin=subprocess.PIPE, stdout=res, stderr=err, close_fds=True)
        why = None
        try:
            try:
                proc.stdin.write(request.encode("utf-8") + b"\n")
                proc.stdin.close()
            except OSError:
                pass  # it ended already: its status says why
            while True:
                try:
                    proc.wait(_POLL)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if stop is not None and stop():
                    why = "stop"
                    break
                if time.monotonic() > deadline:
                    why = "time"
                    break
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            if proc.poll() is None:
                proc.kill()
                proc.wait()
                for p in (out_path, out_path + ".part", out_path + ".plain"):
                    try:
                        os.unlink(p)
                    except OSError:
                        pass
        if why == "stop":
            raise Cancelled()
        if why == "time":
            raise Limit(_("the PDF takes too long to process"))
        res.seek(0)
        text = res.read()
        err.seek(0, os.SEEK_END)
        err.seek(max(0, err.tell() - 4096))
        tail = err.read().decode("utf-8", "replace")
    try:
        r = json.loads(text.decode("utf-8"))
    except ValueError:
        r = None
    if not isinstance(r, dict):
        # it died: killed for its memory (the OOM killer), or Python gave up
        for p in (out_path, out_path + ".part", out_path + ".plain"):
            try:
                os.unlink(p)
            except OSError:
                pass
        if proc.returncode == -9 or "MemoryError" in tail or "memory" in tail.lower():
            raise Limit(_("the PDF needs too much memory"))
        raise Limit(_("the PDF could not be processed"))
    _raise_result(r)
    s = Stats()
    s.pages, s.streams, s.shows, s.unreadable = (int(v) for v in r["stats"])
    return s


def _raise_result(r):
    """Raises the exception the child's result [r] describes, if any."""
    e = r.get("error")
    if e is None:
        return
    msg = str(r.get("message", ""))
    if e == "memory":
        raise Limit(_("the PDF needs too much memory"))
    if e == "decrypt":
        d = r.get("result") or {}
        if d.get("wrong_password"):
            raise DecryptFailed(WRONG_PASSWORD)
        raise DecryptFailed(Unsupported(str(d.get("reason", "")), bool(d.get("no_password_helps")),
                                        bool(d.get("encrypted"))))
    if e == "encrypted":
        raise Encrypted(msg)
    if e == "nospace":
        raise NoSpace()
    if e == "pdf":
        raise PdfError(msg)
    if e == "os":
        if isinstance(r.get("errno"), int):
            raise OSError(r["errno"], str(r.get("strerror") or ""), *(
                (str(r["filename"]),) if r.get("filename") is not None else ()))
        raise OSError(msg)
    import builtins
    t = getattr(builtins, str(r.get("type", "")), None)
    if isinstance(t, type) and issubclass(t, Exception) and not issubclass(t, OSError):
        raise t(msg)
    raise PdfError(msg or str(r.get("type", "")))


def _child(r):
    """make_isolated()'s child: the request [r] (read by the caller), the result on stdout."""
    try:  # die with the parent's thread that waits (Linux)
        import ctypes
        import signal
        ctypes.CDLL(None).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
    except Exception:  # noqa: BLE001
        pass
    if os.getppid() != r["ppid"]:
        os._exit(1)  # the parent went already
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        limit = r["mem"] if hard == resource.RLIM_INFINITY else min(r["mem"], hard)
        resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    except (ImportError, ValueError, OSError):
        pass
    try:
        s = make(r["src"], r["strength"], r["out"], r["password"])
        out = {"stats": [s.pages, s.streams, s.shows, s.unreadable]}
    except MemoryError:
        out = {"error": "memory"}
    except DecryptFailed as e:
        res = e.result
        out = {"error": "decrypt", "result": {"wrong_password": True} if res is WRONG_PASSWORD else {
            "reason": getattr(res, "reason", repr(res)),
            "no_password_helps": bool(getattr(res, "no_password_helps", False)),
            "encrypted": bool(getattr(res, "encrypted", False))}}
    except Encrypted as e:
        out = {"error": "encrypted", "message": str(e)}
    except NoSpace:
        out = {"error": "nospace"}
    except PdfError as e:
        out = {"error": "pdf", "message": str(e)}
    except OSError as e:
        out = {"error": "os", "errno": e.errno, "strerror": e.strerror,
               "filename": None if e.filename is None else os.fsdecode(e.filename),
               "message": str(e)}
    except Exception as e:  # noqa: BLE001 - passed on as it is
        out = {"error": "other", "type": type(e).__name__, "message": str(e)}
    sys.stdout.buffer.write(json.dumps(out).encode("ascii"))
    sys.stdout.buffer.flush()
