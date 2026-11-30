"""Scanning through SANE's `scanimage` (the flatbed of the SU/SF models).

SANE's ricoh2 backend drives the scanner; this module only runs scanimage
and parses what it prints, so any SANE scanner works. No Qt in here: the
widget lives in scanpanel.py.
"""
import os
import re
import shutil
import subprocess

from .device import DeviceError
from .i18n import _

# What the ricoh2 backend offers (sane-ricoh2(5)), used when the device's
# option list cannot be read.
RICOH2_OPTIONS = {"mode": ([_("Color"), _("Gray")], _("Color")),
                  "resolution": (["300", "600"], "300")}

# Resolutions offered when a backend gives a range instead of a list.
_COMMON_DPI = (75, 100, 150, 200, 300, 400, 600, 1200)


class ScanError(DeviceError):
    """A scan failed; `str(e)` is a user-presentable message (the app's
    worker shows DeviceError messages as they are)."""


def scanimage_path():
    return os.environ.get("RICOH_SCANIMAGE") or shutil.which("scanimage")


def _net_hosts(value):
    """The hosts of a SANE_NET_HOSTS value (colon-separated, IPv6 ones in
    brackets)."""
    return re.findall(r"\[[^\]]*\]|[^:]+", value or "")


def sane_env(hosts, environ=None):
    """The environment for scanimage with SANE's net backend also asking
    `hosts` (print servers), so their scanners are listed without editing
    /etc/sane.d/net.conf; None when there is nothing to add."""
    environ = os.environ if environ is None else environ
    have = _net_hosts(environ.get("SANE_NET_HOSTS"))
    known = {h.strip("[]").lower() for h in have}
    add = []
    for h in hosts:
        key = h.strip("[]").lower()
        if key not in known:
            known.add(key)
            add.append("[%s]" % key if ":" in key else h)
    if not add:
        return None
    return dict(environ, SANE_NET_HOSTS=":".join(have + add))


def _run(args, timeout, env=None):
    exe = scanimage_path()
    if not exe:
        raise ScanError(_(
            "scanimage was not found. Install SANE (the sane-backends "
            "package) to scan."))
    try:
        return subprocess.run([exe] + args, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=timeout,
                              env=env)
    except OSError as e:
        raise ScanError(_("Cannot run scanimage: %s") % e)
    except subprocess.TimeoutExpired:
        raise ScanError(_("scanimage did not answer in time."))


# ------------------------------------------------------------- discovery

def split_net(device):
    """(host, remote device name) for a scanner reached through saned
    (net:HOST:ricoh2:libusb:004:005, net:[fd00::1]:...), else (None, device)."""
    if not device.startswith("net:"):
        return None, device
    rest = device[4:]
    if rest.startswith("["):
        end = rest.find("]:")
        return (rest[:end + 1], rest[end + 2:]) if end >= 0 else (rest, "")
    host, _, remote = rest.partition(":")
    return host, remote


def parse_device_list(text):
    """Parse `scanimage -f "%d\\t%v\\t%m\\t%t%n"` output. A scanner
    through saned has its `host` and no USB bus/address: those of its
    libusb name are the server's."""
    found = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 4 or not parts[0]:
            continue
        name, vendor, model, kind = parts[:4]
        host = split_net(name)[0]
        m = None if host else re.search(r"libusb:(\d+):(\d+)", name)
        found.append({"name": name, "vendor": vendor, "model": model,
                      "type": kind, "host": host,
                      "bus": int(m.group(1)) if m else None,
                      "address": int(m.group(2)) if m else None})
    return found


def list_scanners(timeout=60, env=None):
    r = _run(["-f", "%d\t%v\t%m\t%t%n"], timeout, env)
    found = parse_device_list(r.stdout)
    if r.returncode != 0 and not found:
        raise ScanError(error_message(r.stderr, r.returncode))
    return found


def label(s):
    text = ("%s %s" % (s.get("vendor", ""), s.get("model", ""))).strip()
    text = text or s["name"]
    return _("%s on %s") % (text, s["host"]) if s.get("host") else text


def same_host(a, b):
    """Host names as SANE writes them ([fd00::1]) and as typed."""
    return bool(a and b) and a.strip("[]").lower() == b.strip("[]").lower()


def match_printer(scanners, printer):
    """Index of the printer's scanner, or None: the one on its USB device;
    for a print server's printer, the (Ricoh) one through that server's
    saned."""
    server = (printer or {}).get("remote")
    if server:
        there = [i for i, s in enumerate(scanners)
                 if same_host(s.get("host"), server["host"])]
        ricoh = [i for i in there if is_ricoh2(scanners[i]["name"]) or
                 "ricoh" in scanners[i]["vendor"].lower()]
        return (ricoh + there + [None])[0]
    if not printer or printer.get("bus") is None:
        return None
    for i, s in enumerate(scanners):
        if (s["bus"], s["address"]) == (printer.get("bus"),
                                        printer.get("address")):
            return i
    return None


def preferred_index(scanners, printer):
    """The printer's own scanner, else the first Ricoh one on this machine,
    else the first Ricoh one through saned, else the first."""
    i = match_printer(scanners, printer)
    if i is not None:
        return i
    ricoh = [i for i, s in enumerate(scanners)
             if backend_of(s["name"]).startswith("ricoh") or
             "ricoh" in s["vendor"].lower()]
    for i in ricoh:
        if not scanners[i].get("host"):
            return i
    if ricoh:
        return ricoh[0]
    return 0 if scanners else None


# ---------------------------------------------------------------- options

def _strip_unit(v):
    """"600dpi" -> "600"; non-numeric values ("24bit Color") unchanged."""
    v = v.strip()
    m = re.match(r"^(-?[\d.]+)\s*(dpi|mm|%|us|bit)?$", v)
    return m.group(1) if m else v


# Tags scanimage -A appends after an option's value, possibly several.
_TAG = re.compile(r"\s\[(inactive|hardware|read-only|advanced)\]$")
_UNSETTABLE = {"inactive", "hardware", "read-only"}


def parse_options(text):
    """Parse `scanimage -d DEV -A`: {name: ([values], default or None)} for
    settable options with a list or a numeric range of values."""
    opts = {}
    for line in text.splitlines():
        m = re.match(r"^\s+--([\w-]+)\s+(\S.*)$", line)
        if not m:
            continue
        name, rest = m.group(1), m.group(2).rstrip()
        tags = set()
        while True:
            t = _TAG.search(rest)
            if not t:
                break
            tags.add(t.group(1))
            rest = rest[:t.start()].rstrip()
        if tags & _UNSETTABLE:
            continue  # scanimage refuses to set these
        default = None
        if rest.endswith("]") and " [" in rest:  # values may hold brackets
            rest, default = rest.rsplit(" [", 1)
            default = default[:-1]
        rest = re.sub(r"\s*\(in steps of [^)]*\)$", "", rest.strip())
        rest = re.sub(r"^auto\|+", "", rest)  # SANE_CAP_AUTOMATIC
        r = re.match(r"^(-?[\d.]+)\.\.(-?[\d.]+)[a-z%]*$", rest)
        if r:
            lo, hi = float(r.group(1)), float(r.group(2))
            values = [str(v) for v in _COMMON_DPI if lo <= v <= hi] \
                if name == "resolution" else []
        elif "|" in rest:
            values = [v for v in map(_strip_unit, rest.split("|"))
                      if v and v.lower() != "auto"]
        else:
            continue
        if default is not None:
            default = _strip_unit(default)
            if default not in values and r and name == "resolution":
                try:
                    values = sorted(set(values) | {default}, key=float)
                except ValueError:
                    pass
            if default not in values:
                default = None
        if values:
            opts[name] = (values, default)
    return opts


def fallback_options(device):
    return dict(RICOH2_OPTIONS) if is_ricoh2(device) else {}


def backend_of(device):
    """The SANE backend of a device name: "ricoh2" for ricoh2:libusb:001:007,
    also through saned (net:HOST:ricoh2:..., net:[v6addr]:ricoh2:...)."""
    return split_net(device)[1].split(":", 1)[0]


def is_ricoh2(device):
    return backend_of(device or "") == "ricoh2"


def device_options(device, timeout=30, env=None):
    r = _run(["-d", device, "-A"], timeout, env)
    if r.returncode != 0:
        raise ScanError(error_message(r.stderr, r.returncode))
    return parse_options(r.stdout)


def scan_args(device, mode=None, resolution=None, source=None):
    """scanimage arguments for one page as PNM on stdout, with progress."""
    args = ["-d", device, "--format=pnm", "--progress"]
    if source:
        args += ["--source", source]
    if mode:
        args += ["--mode", mode]
    if resolution:
        args += ["--resolution", str(resolution)]
    return args


_PROGRESS = re.compile(r"Progress:\s*([\d.]+)%")


def last_progress(text):
    """Last progress percentage in a chunk of scanimage's stderr, or None."""
    found = _PROGRESS.findall(text)
    return float(found[-1]) if found else None


def error_message(stderr, code):
    lines = [l.strip() for l in re.split(r"[\r\n]+", stderr or "")
             if l.strip() and not l.strip().startswith("Progress:")]
    msg = re.sub(r"^scanimage:\s*", "", lines[-1]) if lines else \
        _("scanimage stopped with status %s.") % code
    low = msg.lower()
    if "busy" in low:
        return _(
            "The scanner is busy (printing, copying or used by another "
            "program). Try again when the printer is idle. (%s)") % msg
    if low.startswith("open of device"):
        return _(
            "Cannot open the scanner (%s). Check that the printer is on, "
            "then press Find to look for it again.") % msg
    return msg


# -------------------------------------------------------------- the image

# SANE's ricoh2 backend hands out its read buffer before it has filled it
# (ricoh2_buffer_create starts with the buffer counted as full, in 1.4 and
# master): the first USB read's worth of every scan, 61200 bytes in every
# mode (24 lines at 300 dpi grey, 12 at 600), is leftover memory, nearly all
# zero (a black band; a few stray bytes from the allocator). The image
# follows it, so its last lines no longer fit the announced size.
RICOH2_CHUNK = 61200


def fix_ricoh2(rows, height, bpl, data):
    """Drop ricoh2's black first chunk from `rows` complete rows of `data`
    (a bytearray) and fill the lines it pushed out at the bottom with white,
    up to the announced `height`. Returns (rows, data); unchanged unless the
    chunk is there (at least 99 % zero bytes, so a fixed ricoh2's image is
    kept)."""
    if bpl <= 0 or RICOH2_CHUNK % bpl:
        return rows, data
    lead = RICOH2_CHUNK // bpl
    n = lead * bpl
    if rows <= lead or data.count(0, 0, n) < n * 99 // 100:
        return rows, data
    del data[:n]
    rows -= lead
    missing = height - rows
    if 0 < missing <= 3 * lead:  # the chunk, and what was lost at the end
        data.extend(b"\xff" * (missing * bpl))
        rows = height
    return rows, data


def read_pnm(path, device=None):
    """Read scanimage's PNM output (P4/P5/P6, 8 bit).

    Returns (magic, width, rows, bytes_per_line, data). The ricoh2 backend
    announces a few more lines than it sends (e.g. 3508 for 3504), so only
    the complete rows that arrived are returned; for a ricoh2 `device` its
    black first chunk is dropped and the image filled up to the announced
    size instead (fix_ricoh2).
    """
    with open(path, "rb") as f:
        head = f.read(4096)
        if len(head) < 2 or head[:1] != b"P" or head[1:2] not in b"456":
            raise ScanError(_("The scanner did not return an image."))
        magic = head[:2].decode()
        need = 3 if magic == "P4" else 4
        tokens, pos = [], 0
        while len(tokens) < need:
            while pos < len(head) and head[pos:pos + 1].isspace():
                pos += 1
            if head[pos:pos + 1] == b"#":
                end = head.find(b"\n", pos)
                if end < 0:
                    raise ScanError(_("Bad image header from the scanner."))
                pos = end + 1
                continue
            start = pos
            while pos < len(head) and not head[pos:pos + 1].isspace():
                pos += 1
            if start == pos:
                raise ScanError(_("Bad image header from the scanner."))
            tokens.append(head[start:pos])
        pos += 1  # the single whitespace byte before the data
        try:
            width, height = int(tokens[1]), int(tokens[2])
            maxval = int(tokens[3]) if need == 4 else 1
        except ValueError:
            raise ScanError(_("Bad image header from the scanner."))
        if width <= 0 or height <= 0 or maxval > 255:
            raise ScanError(_(
            "Unsupported image from the scanner (%dx%d, maxval %d).")
            % (width, height, maxval))
        bpl = (width + 7) // 8 if magic == "P4" else \
            width * (3 if magic == "P6" else 1)
        available = os.fstat(f.fileno()).st_size - pos
        rows = min(height, max(0, available) // bpl)
        if rows == 0:
            raise ScanError(_("The scanner returned no image data."))
        f.seek(pos)
        data = bytearray(rows * bpl)
        f.readinto(data)
    if magic != "P4" and is_ricoh2(device):
        rows, data = fix_ricoh2(rows, height, bpl, data)
    return magic, width, rows, bpl, data


# ----------------------------------------------------------------- files

# (extension, label); availability of the Qt writers is checked by the panel.
FORMATS = [("png", _("PNG image")), ("jpg", _("JPEG image")),
           ("tif", _("TIFF image")), ("pdf", _("PDF document"))]

_ALIASES = {"jpeg": "jpg", "tiff": "tif"}


def format_of(path):
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    return _ALIASES.get(ext, ext)


def clean_base(name):
    name = (name or "").strip().replace(os.sep, "_")
    return name or "scan"


def next_filename(folder, base, ext):
    """folder/base-NNN.ext with NNN one above any base-NNN.* already there."""
    base = clean_base(base)
    pat = re.compile(re.escape(base) + r"-(\d+)\.[A-Za-z0-9]+$")
    try:
        names = os.listdir(folder)
    except OSError:
        names = []
    n = max((int(m.group(1)) for m in map(pat.match, names) if m),
            default=0) + 1
    return os.path.join(folder, "%s-%03d.%s" % (base, n, ext))
