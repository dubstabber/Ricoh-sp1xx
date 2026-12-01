"""
A PDF file in memory, a port of the Android app's pdf/PdfFile.kt: its
cross-reference (classic tables, xref streams, hybrid files and incremental
updates, or rebuilt by scanning the file when it is broken) and its objects,
also those in object streams. Strings and streams are returned as stored:
the decrypt function given to open() is applied to object streams (whose
contents are then plain) and nothing else.

Parsed objects are cached once the file is open; load() and resolve() hand
out copies (new containers), as the Kotlin, which parses an object anew
each time it is loaded, does: what is compared by identity there is
compared by identity here.
"""
import bisect
import re
import zlib
from array import array
from collections import OrderedDict

from .pdfsyntax import (
    IndirectObject, PdfArray, PdfDict, PdfError, PdfName, PdfNumber, PdfParser,
    PdfRef, PdfStream, INT_MAX, atomic_gap, fresh, is_space, or_none, to_int32, to_int64,
)

MAX_FILE = 256 << 20        # read into memory
MAX_OBJECTS = 8_000_000
MAX_SECTIONS = 1024         # xref sections in a /Prev chain
MAX_XREF_BYTES = 64 << 20   # decoded xref data of the whole chain
MAX_INFLATED = 64 << 20     # one xref or object stream, decompressed
MAX_OBJSTM_CACHE = 32 << 20
CACHE_BYTES = 128 << 20     # parsed objects kept (about), the most recently used
_PREDICTED = ("FlateDecode", "Fl", "LZWDecode", "LZW")


class Entry:
    """Where an object is: at [offset] in the file, or [index] in object stream [stream]."""
    __slots__ = ("num", "gen", "offset", "stream", "index")

    def __init__(self, num, gen, offset=-1, stream=-1, index=-1):
        self.num = num
        self.gen = gen
        self.offset = offset
        self.stream = stream
        self.index = index

    @property
    def compressed(self):
        return self.stream >= 0


FREE = Entry(0, 65535)


def java_order(keys, peak):
    """
    Integer keys in the order a java.util.HashMap that held at most [peak]
    of them iterates them ([keys] in insertion order; tree bins aside).
    """
    cap = 16
    while peak > cap * 3 // 4:
        cap <<= 1
    mask = cap - 1

    def bucket(k):
        h = k & 0xFFFFFFFF
        return (h ^ (h >> 16)) & mask

    return sorted(keys, key=bucket)


class _ObjStm:
    __slots__ = ("num", "pairs", "data", "first", "_index")

    def __init__(self, num, pairs, data, first):
        self.num = num
        self.pairs = pairs
        self.data = data
        self.first = first
        self._index = None

    def index_of(self, num, hint):
        """
        Where object [num] is in [pairs]: at [hint] (its xref entry's index)
        if it is there, else its first pair; -1 if it has none. (A table of
        first pairs is made once: a damaged file may ask for many numbers.)
        """
        pairs = self.pairs
        if 0 <= hint < len(pairs) and pairs[hint][0] == num:
            return hint
        idx = self._index
        if idx is None:
            idx = {}
            for k, pr in enumerate(pairs):
                idx.setdefault(pr[0], k)
            self._index = idx
        return idx.get(num, -1)


_WSC = rb"[\x00\t\n\x0c\r ]"
_REG_AFTER = rb"(?![^\x00\t\n\x0c\r ()<>\[\]{}/%])"
_HEADER = re.compile(rb"([0-9]+)" + _WSC + rb"+([0-9]+)" + _WSC + rb"+obj")
_HEADER_SCAN = re.compile(rb"(?<![0-9])[0-9]+" + _WSC + rb"+[0-9]+" + _WSC + rb"+obj" + _REG_AFTER)
_HEADER_OR_TRAILER = re.compile(rb"(?<![0-9])[0-9]+" + _WSC + rb"+[0-9]+" + _WSC + rb"+obj"
                                + _REG_AFTER + rb"|trailer")
_BOUNDARY_SCAN = re.compile(rb"endstream|endobj|(?<![0-9])[0-9]+" + _WSC + rb"+[0-9]+" + _WSC
                            + rb"+obj" + _REG_AFTER)
# a regular xref table row ("0000000017 00000 n "), read faster than token by token
_ROW = re.compile(atomic_gap("a") + rb"(?P<off>[0-9]{1,18})(?![0-9.+\-])" + atomic_gap("b") +
                  rb"(?P<gen>[0-9]{1,18})(?![0-9.+\-])" + atomic_gap("c") + rb"(?P<kind>[nf])")
_NOT_HEX = re.compile(rb"[^0-9A-Fa-f]")
_A85_SPACE = b"\x00\t\n\x0c\r "
_A85_BAD = re.compile(rb"[^!-uz]")


class PdfFile:
    def __init__(self, buf):
        buf = bytes(buf)
        self.buf = buf
        self.entries = {}
        self._entries_peak = 0
        self.trailer = PdfDict()
        self.repaired = False
        self._decrypt = None
        # Offset of "%PDF-": some files have junk before it, and offsets that count from it.
        self.header_offset = max(0, buf.find(b"%PDF-", 0, min(len(buf), 1024)))
        self._seen_sections = set()
        self._xref_budget = MAX_XREF_BYTES
        self._bounds = None
        self._bounds_failed = False
        self._last_header_map = None
        self._length_depth = 0
        self._lengths = {}
        self._objstm_cache = OrderedDict()
        self._objstm_cache_bytes = 0
        self._objstm_depth = 0
        self._bad_objstms = set()
        # num -> (loaded object or IndirectObject, cost): once open, recently used last
        self._cache = None
        self._cache_bytes = 0
        self._last_span = 0
        if len(buf) > MAX_FILE:
            raise PdfError("the file is too large")
        try:
            ok = self._read_xref()
        except MemoryError:
            raise  # the file is too large
        except Exception:
            ok = False
        if not ok or self.trailer.get("Root") is None:
            self._rebuild()

    # ------------------------------------------------------------ open

    def open(self, decrypt):
        """
        Makes the objects in object streams readable, with [decrypt]
        (stream, num, gen) -> bytes for encrypted files (an object stream is
        decrypted as a whole); after a rebuild, finds them and the catalog.
        Call it once, before load().
        """
        self._decrypt = decrypt
        self._cache = None
        self._clear_objstm_cache()
        self._lengths.clear()
        if self.repaired:
            entries = self.entries
            # object streams in file order: a later definition of an object (an incremental
            # update) wins over an earlier one, compressed or not
            streams = []
            stream_nums = set()
            for num in self._entry_order():
                e = entries[num]
                if e is FREE or e.compressed:
                    continue
                ind = or_none(self.object_at, e)
                o = ind.obj if ind is not None else None
                t = o.dict.name("Type") if type(o) is PdfStream else None
                if t is None:
                    continue
                if t == "ObjStm":
                    streams.append(e)
                if t == "ObjStm" or t == "XRef":
                    stream_nums.add(e.num)
            streams.sort(key=lambda s: s.offset)

            def position(e):
                if e.compressed:
                    s = entries.get(e.stream)
                    return s.offset if s is not None else -1
                return e.offset

            for s in streams:
                for i, (num, _) in enumerate(self.object_stream_pairs(s.num)):
                    if num <= 0 or num > MAX_OBJECTS or num in stream_nums:
                        continue
                    old = entries.get(num)
                    if old is None or old is FREE or position(old) < s.offset:
                        self._put(num, Entry(num, 0, stream=s.num, index=i))
            if self.trailer.get("Root") is None:
                for num in self._entry_order():
                    e = entries[num]
                    if e is FREE:
                        continue
                    o = or_none(self._load, e.num)
                    if type(o) is PdfDict and o.name("Type") == "Catalog":
                        self.trailer.map["Root"] = PdfRef(e.num, e.gen)
                        break
            if self.trailer.get("Root") is None:
                raise PdfError("no document catalog")
        self._cache = OrderedDict()
        self._cache_bytes = 0

    def _put(self, num, e):
        entries = self.entries
        entries[num] = e
        if len(entries) > self._entries_peak:
            self._entries_peak = len(entries)

    def _entry_order(self):
        """entries' keys in the order the Kotlin's HashMap iterates them."""
        peak = max(self._entries_peak, len(self.entries))
        return java_order(list(self.entries), peak)

    # ------------------------------------------------------------ xref

    def _read_xref(self):
        """
        Reads the newest xref section and its /Prev chain; False if that fails (then the file is
        rebuilt).
        """
        buf = self.buf
        sx = buf.rfind(b"startxref", max(0, len(buf) - 4096), len(buf))  # pdfium's window
        if sx < 0:
            return False
        p = PdfParser(buf, sx + 9)
        p.skip_space()
        o = p.read_object()
        offset = o.long if type(o) is PdfNumber else None
        if offset is None:
            return False
        first = True
        while offset >= 0:
            if offset in self._seen_sections:
                break  # a /Prev loop
            self._seen_sections.add(offset)
            if len(self._seen_sections) > MAX_SECTIONS:
                return False
            # any section that cannot be read: rebuild rather than lose objects
            section = self._read_section(to_int32(offset))
            if section is None:
                section = self._read_section(to_int32(offset + self.header_offset))
            if section is None:
                return False
            if first:
                self.trailer = section
            else:
                tm = self.trailer.map
                for k, v in section.map.items():  # missing keys from older trailers
                    if k not in tm:
                        tm[k] = v
            first = False
            prev = section.get("Prev")
            offset = prev.long if type(prev) is PdfNumber else None
            if offset is None:
                offset = -1
        # spot check: the catalog (or its object stream) must be where the xref says
        root = self.trailer.get("Root")
        if type(root) is not PdfRef:
            return False
        e = self.entries.get(root.num)
        if e is None or e is FREE:
            return False
        if e.compressed:
            s = self.entries.get(e.stream)
            if s is None:
                return False
            ind = self.object_at(s, strict=True)
            return ind is not None and type(ind.obj) is PdfStream
        return self.object_at(e, strict=True) is not None

    def _read_section(self, offset):
        """
        One xref section (table or stream) at [offset]: adds its entries (newer sections win),
        returns its trailer.
        """
        buf = self.buf
        if offset < 0 or offset >= len(buf):
            return None
        p = PdfParser(buf, offset)
        p.skip_space()
        if not p.starts_with(b"xref"):
            return self._read_xref_stream(offset)
        p.pos += 4
        table = {}
        trailer = self._read_table(p, table)
        if trailer is None:
            return None
        # the table must point at real objects (as pdfium checks): its lowest one
        used = [k for k, v in table.items() if v is not FREE]
        if used:
            if self.object_at(table[min(used)], strict=True) is None:
                return None
        # a hybrid file: the table's objects first; its xref stream adds the compressed
        # ones, which the table leaves out or marks free
        order = java_order(list(table), len(table))
        entries = self.entries
        for num in order:
            e = table[num]
            if e is not FREE and num not in entries:
                self._put(num, e)
        stm_o = trailer.get("XRefStm")
        stm = stm_o.long if type(stm_o) is PdfNumber else None
        if stm is not None:
            # its compressed objects would be lost: rebuild instead (_read_xref's caller)
            if stm > 0 and stm not in self._seen_sections:
                self._seen_sections.add(stm)
                if self._read_xref_stream(to_int32(stm)) is None and \
                        (self.header_offset == 0 or
                         self._read_xref_stream(to_int32(stm + self.header_offset)) is None):
                    raise PdfError("the /XRefStm cannot be read")
        for num in order:
            if num not in entries:
                self._put(num, table[num])
        return trailer

    def _read_table(self, p, table):
        """A classic table after "xref", into [table]; returns the trailer."""
        buf = self.buf
        n = len(buf)
        row_match = _ROW.match
        while True:
            p.skip_space()
            if p.starts_with(b"trailer"):
                p.pos += 7
                t = p.read_object()
                return t if type(t) is PdfDict else None
            o = p.read_object()
            start = o.long if type(o) is PdfNumber else None
            if start is None:
                return None
            p.skip_space()
            o = p.read_object()
            count = o.long if type(o) is PdfNumber else None
            if count is None:
                return None
            if start < 0 or count < 0 or start + count > MAX_OBJECTS:
                return None
            self._xref_budget -= count * 20
            if self._xref_budget < 0:
                raise PdfError("the cross-reference is too large")
            i = 0
            while i < count:
                m = row_match(buf, p.pos)
                if m is not None:  # the usual row: two plain numbers and n or f
                    off = int(m.group("off"))
                    gen = int(m.group("gen"))
                    kind = m.group("kind")
                    p.pos = m.end()
                else:
                    p.skip_space()
                    o = p.read_object()
                    off = o.long if type(o) is PdfNumber else None
                    if off is None:
                        return None
                    p.skip_space()
                    o = p.read_object()
                    gen = o.long if type(o) is PdfNumber else None
                    if gen is None:
                        return None
                    p.skip_space()
                    if p.pos >= n:
                        return None
                    kind = buf[p.pos:p.pos + 1]
                    p.pos += 1
                # "1 N" whose first entry is the free head of the list: a writer bug, the table
                # starts at 0
                if i == 0 and start == 1 and kind == b"f":
                    start = 0
                num = start + i
                i += 1
                if num == 0:
                    continue
                # 'f': deleted in this revision; an older section cannot bring it back. An 'n'
                # whose offset is past the file: found by its "num gen obj" (object_at)
                if kind == b"n" and off >= 1:
                    table[num] = Entry(num, to_int32(gen), offset=off if off < INT_MAX else -1)
                else:
                    table[num] = FREE

    def _read_xref_stream(self, offset):
        """An xref stream at [offset]; returns its dictionary (the trailer) or None."""
        buf = self.buf
        if offset < 0 or offset >= len(buf):
            return None
        ind = PdfParser(buf, offset, length=self._resolve_length,
                        boundary=self._boundary).read_indirect()
        if ind is None:
            return None
        s = ind.obj
        if type(s) is not PdfStream:
            return None
        d = s.dict
        wo = d.get("W")
        if type(wo) is not PdfArray:
            return None
        w = []
        for it in wo.items:
            v = it.int if type(it) is PdfNumber else None
            w.append(-1 if v is None else v)
        if len(w) < 3 or any(x < 0 or x > 8 for x in w):
            return None
        so = d.get("Size")
        size = so.long if type(so) is PdfNumber else None
        if size is None:
            return None
        io = d.get("Index")
        if type(io) is PdfArray:
            index = []
            for it in io.items:
                v = it.long if type(it) is PdfNumber else None
                index.append(-1 if v is None else v)
        else:
            index = [0, size]
        data = self.decode(s)
        if data is None:
            return None
        self._xref_budget -= len(data)
        if self._xref_budget < 0:
            raise PdfError("the cross-reference is too large")
        row_len = sum(w)
        if row_len == 0:
            return d
        w0, w1, w2 = w[0], w[1], w[2]
        entries = self.entries
        dlen = len(data)
        frombytes = int.from_bytes
        row = 0
        i = 0
        while i + 1 < len(index):
            start = index[i]
            count = index[i + 1]
            if start < 0 or count < 0 or start + count > MAX_OBJECTS:
                return None
            for k in range(count):
                if (row + 1) * row_len > dlen:
                    return d
                at = row * row_len
                if w0 == 0:
                    typ = 1
                else:
                    typ = to_int32(to_int64(frombytes(data[at:at + w0], "big")))
                at += w0
                f2 = to_int64(frombytes(data[at:at + w1], "big"))
                at += w1
                f3 = 0 if w2 == 0 else to_int64(frombytes(data[at:at + w2], "big"))
                row += 1
                num = to_int32(start + k)
                if num == 0 or num in entries:
                    continue
                if typ == 0:
                    self._put(num, FREE)
                elif typ == 1:
                    if f2 >= 1:
                        self._put(num, Entry(num, to_int32(f3), offset=f2 if f2 < INT_MAX else -1))
                elif typ == 2:
                    if 1 <= f2 < INT_MAX:
                        self._put(num, Entry(num, 0, stream=f2, index=to_int32(f3)))
                # other types: ignored (as the spec says)
            i += 2
        return d

    def _rebuild(self):
        """
        Rebuilds the cross-reference by scanning the file for "num gen obj" (the last one wins).
        """
        self.repaired = True
        self._entries_peak = max(self._entries_peak, len(self.entries))
        self.entries.clear()
        self.trailer = PdfDict()
        buf = self.buf
        n = len(buf)
        trailers = []  # (offset, dict)
        search = _HEADER_OR_TRAILER.search
        p = 0
        while p < n:
            m = search(buf, p)
            if m is None:
                break
            q = m.start()
            if buf[q] == 0x74:  # trailer
                parser = PdfParser(buf, q + 7)
                parser.skip_space()
                if parser.starts_with(b"<<"):
                    t = or_none(parser.read_object)
                    if type(t) is PdfDict:
                        trailers.append((q, t))
                    p = max(q + 7, parser.pos)  # past what was read: every byte is scanned once
                else:
                    p = q + 1
                continue
            header = self._object_header(q)
            if header is None:
                p = q + 1
                continue
            if len(self.entries) >= MAX_OBJECTS:
                raise PdfError("too many objects")
            self._put(header[0], Entry(header[0], header[1], offset=q))
            # continue after the object: stream data may contain "n g obj" too
            parser = PdfParser(buf, q, length=self._resolve_length, boundary=self._boundary)
            try:
                parser.read_indirect()
            except MemoryError:
                raise
            except Exception:
                pass
            after = parser.pos
            p = after if after > header[2] else header[2]
        # xref streams' dictionaries are trailers too
        for num in self._entry_order():
            e = self.entries[num]
            ind = or_none(self.object_at, e)
            o = ind.obj if ind is not None else None
            if type(o) is not PdfStream:
                continue
            if o.dict.name("Type") == "XRef":
                trailers.append((e.offset, o.dict))
        trailers.sort(key=lambda t: t[0])  # file order: the last is the newest
        # the newest one with a catalog first; missing keys from the others, newest first
        newest = None
        for t in reversed(trailers):
            if t[1].get("Root") is not None:
                newest = t
                break
        if newest is None and trailers:
            newest = trailers[-1]
        if newest is not None:
            self.trailer = PdfDict(dict(newest[1].map))
        tm = self.trailer.map
        for _, t in reversed(trailers):
            for k, v in t.map.items():
                if k not in tm:
                    tm[k] = v
        for k in ("Prev", "XRefStm", "Type", "W", "Index", "Filter", "DecodeParms", "Length"):
            tm.pop(k, None)

    def _object_header(self, p):
        """"num gen obj" at [p]: (num, gen, position after it), or None."""
        buf = self.buf
        m = _HEADER.match(buf, p)
        if m is None:
            return None
        a = m.group(1).lstrip(b"0")
        b = m.group(2).lstrip(b"0")
        if len(a) > 10 or len(b) > 10:
            return None
        num = int(a) if a else 0
        gen = int(b) if b else 0
        if num > INT_MAX or gen > INT_MAX:
            return None
        q = m.end()
        if q < len(buf) and not (is_space(buf[q]) or buf[q] in b"()<>[]{}/%"):
            return None
        if num == 0 or num > MAX_OBJECTS:
            return None
        return num, gen, q

    def _header_positions(self):
        """Positions of every "num gen obj" (where a digit run starts)."""
        buf = self.buf
        out = array("i")
        search = _HEADER_SCAN.search
        header = self._object_header
        p = 0
        while True:
            m = search(buf, p)
            if m is None:
                return out
            q = m.start()
            if header(q) is not None:
                out.append(q)
                p = m.end()
            else:
                p = q + 1

    # --------------------------------------------------------- boundaries

    def _get_bounds(self):
        """
        Sorted positions of "endstream", "endobj" and object headers; None without memory for them.
        """
        if self._bounds is None and not self._bounds_failed:
            try:
                self._bounds = (self._positions(b"endstream"), self._positions(b"endobj"),
                                self._header_positions())
            except MemoryError:
                self._bounds_failed = True
        return self._bounds

    def _positions(self, word):
        buf = self.buf
        out = array("i")
        find = buf.find
        p = find(word)
        step = len(word)
        while p >= 0:
            out.append(p)
            p = find(word, p + step)
        return out

    def _boundary(self, data_start):
        """
        Where the data of a stream starting at [data_start] ends at the latest
        when its /Length is wrong: the next "endstream", or the next "endobj"
        or object header if one comes first (as pdfium reads it), so a stream
        never runs into other objects; -1 if there is none.
        """
        b = self._get_bounds()
        if b is None:
            return self._scan_boundary(data_start)
        best = -1
        for a, frm in ((b[0], data_start), (b[1], data_start), (b[2], data_start + 1)):
            i = bisect.bisect_left(a, frm)
            if i < len(a):
                k = a[i]
                if best < 0 or k < best:
                    best = k
        return best

    def _scan_boundary(self, data_start):
        """
        _boundary without the index: a forward scan (only after running out of memory for it).
        """
        buf = self.buf
        p = data_start
        while True:
            m = _BOUNDARY_SCAN.search(buf, p)
            if m is None:
                return -1
            q = m.start()
            c = buf[q]
            if c == 0x65:  # endstream, endobj
                return q
            if q > data_start and self._object_header(q) is not None:
                return q
            p = q + 1

    # ---------------------------------------------------------- objects

    def object_at(self, e, strict=False, keep=True):
        """
        The indirect object an uncompressed [e] points at, checked against its
        number; if its offset is wrong, the last object of that number in the
        file (as a rebuild would find it), unless [strict]. [keep]: cache it
        (not for a last pass over every object, which would push out what the
        cache holds before it is used).
        """
        if e.compressed:
            return None
        cache = self._cache
        if cache is not None and not strict and self.entries.get(e.num) is e:
            hit = cache.get(e.num)
            if hit is not None:
                cache.move_to_end(e.num)
                return hit[0]
            r = self._object_at(e, False)
            if keep:
                self._store(e.num, r, self._last_span)
            return r
        return self._object_at(e, strict)

    def _object_at(self, e, strict):
        self._last_span = 0
        if e.offset >= 0:
            r = self._parse_at(e.offset, e.num)
            if r is not None:
                return r
            if self.header_offset != 0:
                r = self._parse_at(e.offset + self.header_offset, e.num)
                if r is not None:
                    return r
        if strict:
            return None
        lh = self._last_headers()
        if lh is None:
            return None
        at = lh.get(e.num)
        if at is None:
            return None
        if e.offset >= 0 and (at == e.offset or at == e.offset + self.header_offset):
            return None
        return self._parse_at(at, e.num)

    def _parse_at(self, off, num):
        if off < 0 or off >= len(self.buf):
            return None
        p = PdfParser(self.buf, off, length=self._resolve_length, boundary=self._boundary)
        o = or_none(p.read_indirect, num)
        self._last_span = p.pos - off
        return o if o is not None and o.num == num else None

    def _last_headers(self):
        """
        The position of the last "num gen obj" of each number (only built when an xref offset is
        wrong).
        """
        if self._last_header_map is not None:
            return self._last_header_map
        b = self._get_bounds()
        if b is None:
            return None
        m = {}
        header = self._object_header
        for p in b[2]:
            h = header(p)
            if h is not None:
                m[h[0]] = p  # file order: the last one wins
        self._last_header_map = m
        return m

    def _store(self, num, value, span):
        """Caches what object [num] is, the least recently used going when it is full."""
        o = value.obj if type(value) is IndirectObject else value
        data = len(o.data) if type(o) is PdfStream else 0
        # (Python objects take about 16 times the text)
        cost = data + 16 * max(0, span - data) + 200
        if cost > CACHE_BYTES // 8:
            return
        cache = self._cache
        cache[num] = (value, cost)
        self._cache_bytes += cost
        while self._cache_bytes > CACHE_BYTES:
            _, (_, c) = cache.popitem(last=False)
            self._cache_bytes -= c

    def load(self, num):
        """Object [num] as stored (its strings not decrypted), or None if missing; a copy."""
        o = self.load_shared(num)
        return fresh(o) if o is not None else None

    def load_shared(self, num, keep=True):
        """
        load() without the copy: for reading only (never changed, never
        compared by identity). [keep]: as for object_at().
        """
        cache = self._cache
        if cache is None:
            return self._load(num)
        e = self.entries.get(num)
        if e is None or e is FREE:
            return None
        if not e.compressed:
            ind = self.object_at(e, keep=keep)
            return ind.obj if ind is not None else None
        hit = cache.get(num)
        if hit is not None:
            cache.move_to_end(num)
            return hit[0]
        self._last_span = 0
        o = self._load(num)
        if keep:
            self._store(num, o, self._last_span)
        return o

    def _load(self, num):
        e = self.entries.get(num)
        if e is None or e is FREE:
            return None
        if not e.compressed:
            ind = self._object_at(e, False)
            return ind.obj if ind is not None else None
        s = self._objstm(e.stream)
        i = s.index_of(num, e.index) if s is not None else -1
        if i < 0:
            return None
        return self.object_in_stream(e.stream, i)

    def resolve(self, o, depth=0):
        """[o], or what the reference [o] points at (a copy)."""
        while type(o) is PdfRef and depth < 32:
            o = self.load(o.num)
            depth += 1
        return o

    def resolve_shared(self, o, depth=0):
        """resolve() without the copy (see load_shared)."""
        while type(o) is PdfRef and depth < 32:
            o = self.load_shared(o.num)
            depth += 1
        return o

    def _resolve_length(self, ref):
        """An indirect /Length (only plain integers: they are never encrypted), read once."""
        lengths = self._lengths
        if ref.num in lengths:
            return lengths[ref.num]
        v = self._length_of(ref.num)
        lengths[ref.num] = v
        return v

    def _length_of(self, num):
        """
        The integer object [num], read without parsing anything else (a stream or array there is no
        length).
        """
        e = self.entries.get(num)
        if e is None or e is FREE:
            return None
        buf = self.buf
        if not e.compressed:
            offs = (e.offset,) if self.header_offset == 0 else \
                (e.offset, e.offset + self.header_offset)
            for off in offs:
                if off < 0 or off >= len(buf):
                    continue
                p = PdfParser(buf, off)
                p.skip_space()
                h = self._object_header(p.pos) if p.pos < len(buf) else None
                if h is None:
                    continue
                if h[0] == num:
                    return _number_at(buf, h[2], len(buf))
            return None
        if self._length_depth > 1:
            return None  # an object stream whose /Length is in an object stream...
        self._length_depth += 1
        try:
            s = self._objstm(e.stream)
            if s is None:
                return None
            i = s.index_of(num, e.index)
            if i < 0:
                return None
            off = s.first + s.pairs[i][1]
            return _number_at(s.data, off, len(s.data)) if 0 <= off < len(s.data) else None
        finally:
            self._length_depth -= 1

    # ---------------------------------------------------- object streams

    def _clear_objstm_cache(self):
        self._objstm_cache.clear()
        self._objstm_cache_bytes = 0
        self._bad_objstms.clear()

    def _objstm(self, num):
        cache = self._objstm_cache
        o = cache.get(num)
        if o is not None:
            cache.move_to_end(num)
            return o
        if num in self._bad_objstms:
            return None
        if self._objstm_depth > 2:
            return None  # an object stream whose /Length is in another object stream...
        # (a failure caused by nesting is not final)
        outermost = self._objstm_depth == 0 and self._length_depth == 0
        self._objstm_depth += 1
        result = None
        try:
            e = self.entries.get(num)
            if e is None:
                return None
            ind = self._object_at(e, False)
            if ind is None:
                return None
            s = ind.obj
            if type(s) is not PdfStream or s.dict.name("Type") != "ObjStm":
                return None
            plain = PdfStream(s.dict, self._decrypt(s, ind.num, ind.gen)
                              if self._decrypt else s.data)
            data = self.decode(plain)
            if data is None:
                return None
            no = s.dict.get("N")
            n = no.int if type(no) is PdfNumber else None
            if n is None:
                return None
            fo = s.dict.get("First")
            first = fo.int if type(fo) is PdfNumber else None
            if first is None:
                return None
            if n < 0 or n > MAX_OBJECTS or first < 0 or first > len(data):
                return None
            p = PdfParser(data, 0, end=first)
            count = min(n, first // 4 + 1)  # each pair takes 4 bytes at least ("1 2 ")
            pairs = []
            for _ in range(count):
                a = or_none(p.read_object)
                obj_num = a.int if type(a) is PdfNumber else None
                if obj_num is None:
                    break
                b = or_none(p.read_object)
                off = b.int if type(b) is PdfNumber else None
                if off is None:
                    break
                pairs.append((obj_num, off))
            o = _ObjStm(num, pairs, data, first)
            cache[num] = o
            self._objstm_cache_bytes += len(data) + len(pairs) * 16
            # keep the newest
            while self._objstm_cache_bytes > MAX_OBJSTM_CACHE and len(cache) > 1:
                _, old = cache.popitem(last=False)
                self._objstm_cache_bytes -= len(old.data) + len(old.pairs) * 16
            result = o
            return o
        finally:
            self._objstm_depth -= 1
            if result is None and outermost:
                self._bad_objstms.add(num)

    def object_stream_pairs(self, num):
        """(object number, offset) pairs of object stream [num]."""
        s = self._objstm(num)
        return s.pairs if s is not None else []

    def object_in_stream(self, num, i):
        """The [i]th object of object stream [num]."""
        s = self._objstm(num)
        if s is None:
            return None
        off = s.first + s.pairs[i][1]
        if off < 0 or off >= len(s.data):
            return None
        p = PdfParser(s.data, off)
        o = or_none(p.read_object)
        self._last_span = p.pos - off
        return o

    # ------------------------------------------------------------ filters

    def decode(self, s):
        """
        Undoes a stream's filters (Flate and LZW with predictors, ASCIIHex,
        ASCII85, RunLength); None if it has another one, or cannot.
        """
        resolve = self.resolve_shared
        f = resolve(s.dict.get("Filter"))
        if f is None:
            filters = ()
        elif type(f) is PdfName:
            filters = (f.value,)
        elif type(f) is PdfArray:
            filters = []
            for it in f.items:
                r = resolve(it)
                if type(r) is not PdfName:
                    return None
                filters.append(r.value)
        else:
            return None
        dp = resolve(s.dict.get("DecodeParms"))
        if type(dp) is PdfDict:
            parms = [dp]
        elif type(dp) is PdfArray:
            parms = []
            for it in dp.items:
                r = resolve(it)
                parms.append(r if type(r) is PdfDict else None)
        else:
            parms = []
        data = s.data
        for i, name in enumerate(filters):
            parm = parms[i] if i < len(parms) else None
            if name == "FlateDecode" or name == "Fl":
                data = _inflate(data)
            elif name == "LZWDecode" or name == "LZW":
                ec = parm.get("EarlyChange") if parm is not None else None
                early = ec.int if type(ec) is PdfNumber else None
                data = _lzw(data, 1 if early is None else early)
            elif name == "ASCIIHexDecode" or name == "AHx":
                data = _ascii_hex(data)
            elif name == "ASCII85Decode" or name == "A85":
                data = _ascii85(data)
                if data is None:
                    return None
            elif name == "RunLengthDecode" or name == "RL":
                data = _run_length(data)
            elif name == "Crypt":
                pass  # handled by the decryption already
            else:
                return None
            if parm is not None and name in _PREDICTED:
                data = _unpredict(data, parm)
                if data is None:
                    return None
        return data


def _number_at(data, at, end):
    p = PdfParser(data, at, end)
    p.skip_space()
    if p.pos >= end:
        return None
    c = data[p.pos]
    if not (0x30 <= c <= 0x39 or c == 0x2B or c == 0x2D or c == 0x2E):
        return None
    o = or_none(p.read_object)
    return o.long if type(o) is PdfNumber else None


_IN_SLICE = 1 << 16  # input given to one zlib call (more when a call needs it)


def inflate_calls(data, start=0, keep=True):
    """
    Inflates data[start:] the way

        d = zlib.decompressobj()
        while ...:
            out = d.decompress(rest, 65536)
            rest = d.unconsumed_tail

    does (and java.util.zip's Inflater with a 64 KB buffer, which has all
    the input), call by call, each call as if it had all the input left,
    but without copying that input at each call (the zlib module copies
    what a call leaves over). Yields (out, eof, end) for each call: its
    output (bytes; only its length if not [keep]), whether the compressed
    data ended, and where it ended (else the input used so far). Raises
    zlib.error in the call that would (its output is lost, as there).
    """
    mv = memoryview(data)
    n = len(data)
    d = zlib.decompressobj()
    q = start
    while True:
        parts = []
        got = 0
        size = _IN_SLICE
        while True:  # slices of the input until the call's output is full, or it ends
            snap = d.copy()
            inp = mv[q:q + size]
            chunk = d.decompress(inp, 65536 - got)
            eof = d.eof
            left = len(d.unconsumed_tail) + (len(d.unused_data) if eof else 0)
            if not eof and got + len(chunk) >= 65536 and not left and q + len(inp) < n:
                # full right where the slice ran out: with all the input, zlib goes on to what
                # needs no room (an error, the end...): that slice again, with more after it
                d = snap
                size *= 4
                continue
            q += len(inp) - left
            if chunk:
                got += len(chunk)
                if keep:
                    parts.append(chunk)
            if eof or got >= 65536 or q >= n or left:
                break
        yield (b"".join(parts) if keep else got), eof, q
        if eof:
            return


def _inflate(data):
    out = bytearray()
    try:
        for chunk, eof, _end in inflate_calls(data):
            if not chunk:
                break
            out += chunk
            if len(out) > MAX_INFLATED:
                raise PdfError("a stream is too large when decompressed")
            if eof:
                break
    except zlib.error:
        pass  # keep what decoded
    return bytes(out)


def _lzw(data, early):
    """
    LZW as PDF has it: 9-12 bit codes, 256 clear, 257 end; [early] 1: the width grows one code
    early.
    """
    table = [bytes((c,)) for c in range(256)] + [b"", b""]
    out = bytearray()
    bit_buf = 0
    bit_count = 0
    p = 0
    n = len(data)
    width = 9
    nxt = 258
    prev = -1
    while True:
        while bit_count < width and p < n:
            bit_buf = ((bit_buf << 8) | data[p]) & 0xFFFFFFFF
            p += 1
            bit_count += 8
        if bit_count < width:
            break
        code = (bit_buf >> (bit_count - width)) & ((1 << width) - 1)
        bit_count -= width
        if code == 256:
            width = 9
            nxt = 258
            prev = -1
            del table[258:]
            continue
        if code == 257:
            break
        if prev < 0:
            if code > 255:
                break
            out += table[code]
            prev = code
            continue
        if code > nxt or (nxt >= 4096 and code == nxt):
            break  # damaged: keep what decoded
        if code < nxt:
            s = table[code]
            if nxt < 4096:
                table.append(table[prev] + s[:1])
                nxt += 1
        else:  # code == nxt: the entry being made
            pv = table[prev]
            s = pv + pv[:1]
            table.append(s)
            nxt += 1
        out += s
        if len(out) > MAX_INFLATED:
            raise PdfError("a stream is too large when decompressed")
        prev = code
        if nxt + early >= (1 << width) and width < 12:
            width += 1
    return bytes(out)


def _ascii_hex(data):
    k = data.find(b">")
    seg = data if k < 0 else data[:k]
    digits = _NOT_HEX.sub(b"", seg)
    if len(digits) & 1:
        digits += b"0"
    return bytes.fromhex(digits.decode("ascii"))


def _ascii85(data):
    k = data.find(b"~")
    if k >= 0:
        data = data[:k]
    s = data.translate(None, _A85_SPACE)
    if _A85_BAD.search(s):
        return None
    out = bytearray()
    i = 0
    n = len(s)
    while i < n:
        if s[i] == 0x7A:  # z: four zeros, at the start of a group only
            out += b"\0\0\0\0"
            i += 1
            continue
        grp = s[i:i + 5]
        if 0x7A in grp:
            return None
        if len(grp) == 5:
            v = (((grp[0] - 33) * 85 + grp[1] - 33) * 85 + grp[2] - 33) * 85 + grp[3] - 33
            v = v * 85 + grp[4] - 33
            out += (v & 0xFFFFFFFF).to_bytes(4, "big")
        else:
            m = len(grp)
            if m > 1:  # a last group of m characters: m - 1 bytes
                g = [c - 33 for c in grp] + [84] * (5 - m)
                v = 0
                for x in g:
                    v = v * 85 + x
                out += (v & 0xFFFFFFFF).to_bytes(4, "big")[:m - 1]
        i += 5
    return bytes(out)


def _run_length(data):
    out = bytearray()
    p = 0
    n = len(data)
    while p < n:
        ln = data[p]
        p += 1
        if ln == 128:
            break
        if ln < 128:
            k = min(ln + 1, n - p)
            out += data[p:p + k]
            p += k
        elif p < n:
            out += bytes((data[p],)) * (257 - ln)
            p += 1
        if len(out) > MAX_INFLATED:
            raise PdfError("a stream is too large when decompressed")
    return bytes(out)


def _unpredict(data, parms):
    """PNG predictors (10-15) and TIFF predictor 2, 8 bits per component."""
    def num(key, default):
        o = parms.get(key)
        v = o.int if type(o) is PdfNumber else None
        return default if v is None else v

    predictor = num("Predictor", 1)
    if predictor <= 1:
        return data
    colors = num("Colors", 1)
    bpc = num("BitsPerComponent", 8)
    columns = num("Columns", 1)
    if not 1 <= colors <= 32 or bpc not in (1, 2, 4, 8, 16) or not 1 <= columns <= 1_000_000:
        return None
    bpp = max(1, colors * bpc // 8)
    row_len = (colors * bpc * columns + 7) // 8
    if predictor == 2:
        if bpc != 8:
            return None
        out = bytearray(data)
        r = 0
        while r + row_len <= len(out):
            for i in range(bpp, row_len):
                out[r + i] = (out[r + i] + out[r + i - bpp]) & 0xFF
            r += row_len
        return bytes(out)
    out = bytearray()
    # only the last row can be shorter; its missing bytes are never used
    buf_len = min(row_len, len(data))
    prev = bytearray(buf_len)
    cur = bytearray(buf_len)
    p = 0
    n = len(data)
    while p < n:
        typ = data[p]
        p += 1
        k = min(row_len, n - p)
        cur[0:k] = data[p:p + k]
        p += k
        if typ == 0:
            pass
        elif typ == 2:
            for i in range(k):
                cur[i] = (cur[i] + prev[i]) & 0xFF
        elif typ == 1:
            for i in range(bpp, k):
                cur[i] = (cur[i] + cur[i - bpp]) & 0xFF
        elif typ == 3:
            for i in range(k):
                a = cur[i - bpp] if i >= bpp else 0
                cur[i] = (cur[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif typ == 4:
            for i in range(k):
                if i >= bpp:
                    a = cur[i - bpp]
                    c = prev[i - bpp]
                else:
                    a = c = 0
                b = prev[i]
                pa = abs(b - c)
                pb = abs(a - c)
                pc = abs(a + b - 2 * c)
                cur[i] = (cur[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 0xFF
        else:
            return None
        out += cur[0:k]
        prev[0:k] = cur[0:k]
    return bytes(out)
