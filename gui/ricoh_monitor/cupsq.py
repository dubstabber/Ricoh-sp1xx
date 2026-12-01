"""CUPS integration: Ricoh SP 1xx queues, their state, jobs and options."""
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from .i18n import _

try:
    import cups  # pycups
except ImportError:  # pragma: no cover - optional
    cups = None

STATE_NAMES = {3: _("Idle"), 4: _("Printing"), 5: _("Stopped")}

# Driver options the utility exposes as per-user defaults (lpoptions).
DRIVER_OPTIONS = ("PageSize", "MediaType", "InputSlot", "Resolution", "Duplex",
                  "Collate", "RicohToneCorrection",
                  "RicohTonerSave", "RicohBrightness", "RicohContrast",
                  "RicohHalftone", "RicohScanText", "RicohSkipBlankPages",
                  "RicohVendorScreens")


@dataclass
class Queue:
    name: str
    uri: str
    make_model: str
    info: str = ""
    state: int = 3
    state_message: str = ""
    reasons: list = field(default_factory=list)
    accepting: bool = True
    marker_levels: list = field(default_factory=list)
    marker_message: str = ""
    uses_new_driver: bool = False
    is_default: bool = False

    @property
    def state_text(self):
        return STATE_NAMES.get(self.state, str(self.state))

    @property
    def serial(self):
        if "serial=" not in self.uri:
            return ""
        return self.uri.split("serial=", 1)[1].split("&", 1)[0]


def available():
    if cups is None:
        return False
    try:
        cups.Connection()
        return True
    except RuntimeError:
        return False


def _is_ricoh(attrs, uri):
    mm = (attrs.get("printer-make-and-model") or "").lower()
    u = uri.lower()
    return (u.startswith("ricohsp:") or
            ("ricoh" in u and ("sp%2011" in u or "sp 11" in u)) or
            ("ricoh" in mm and ("sp 11" in mm or "sp-11" in mm)))


def queues():
    """Ricoh SP 1xx queues known to the local CUPS server."""
    if cups is None:
        return []
    conn = cups.Connection()
    default = conn.getDefault()
    result = []
    for name, attrs in conn.getPrinters().items():
        uri = attrs.get("device-uri", "")
        if not _is_ricoh(attrs, uri):
            continue
        q = Queue(name=name, uri=uri,
                  make_model=attrs.get("printer-make-and-model", ""),
                  info=attrs.get("printer-info", ""),
                  state=attrs.get("printer-state", 3),
                  state_message=attrs.get("printer-state-message", ""),
                  reasons=[r for r in attrs.get("printer-state-reasons", [])
                           if r != "none"],
                  accepting=attrs.get("printer-is-accepting-jobs", True),
                  is_default=name == default)
        q.uses_new_driver = "ricoh-sp1xx" in q.make_model.lower() or \
            uri.startswith("ricohsp:")
        try:
            more = conn.getPrinterAttributes(
                name, requested_attributes=["marker-levels", "marker-message"])
            q.marker_levels = list(more.get("marker-levels", []) or [])
            msg = more.get("marker-message", "")
            q.marker_message = msg[0] if isinstance(msg, list) and msg else str(msg or "")
        except cups.IPPError:
            pass
        result.append(q)
    return sorted(result, key=lambda q: (not q.is_default, q.name))


def jobs(queue, which="not-completed", limit=50):
    """Jobs of a queue. CUPS hides names/users of other people's jobs
    (JobPrivateValues), so details are merged from an owner query."""
    if cups is None:
        return []
    import getpass
    cups.setUser(getpass.getuser())
    conn = cups.Connection()
    attrs = ["job-id", "job-name", "job-originating-user-name", "job-state",
             "job-media-sheets-completed", "time-at-creation",
             "job-printer-uri", "job-impressions-completed"]
    js = conn.getJobs(which_jobs=which, my_jobs=False, limit=limit,
                      requested_attributes=attrs)
    try:
        mine = conn.getJobs(which_jobs=which, my_jobs=True, limit=limit,
                            requested_attributes=attrs)
    except cups.IPPError:
        mine = {}
    for jid, a in mine.items():
        js.setdefault(jid, {}).update(a)
    out = []
    for jid, a in js.items():
        if not a.get("job-printer-uri", "").endswith("/" + queue):
            continue
        a["job-id"] = jid
        out.append(a)
    return sorted(out, key=lambda a: -a["job-id"])


JOB_STATES = {3: _("Pending"), 4: _("Held"), 5: _("Printing"), 6: _("Stopped"),
              7: _("Cancelled"), 8: _("Aborted"), 9: _("Completed")}


def cancel_job(job_id):
    cups.Connection().cancelJob(job_id)


def print_file(queue, path, title, options=None):
    return cups.Connection().printFile(queue, path, title, options or {})


def unavailable_text():
    """Why the local CUPS queues cannot be read, once available() said so."""
    if cups is None:
        return _("The CUPS queues cannot be read: pycups (the python3-cups "
                 "package) is not installed.")
    return _("The CUPS queues cannot be read: CUPS (cupsd) is not running.")


def job_title(title):
    """A job title CUPS takes: UTF-8 (a file name that is not, kept by
    Python as surrogates, gets "?" for its stray bytes)."""
    return title.encode("utf-8", "replace").decode("utf-8")


def print_raw(queue, path, title):
    """Queues a finished printer stream as a raw job (CUPS runs no filters;
    the backend sends it as it is) and returns the job id. pycups, else
    lp -o raw. One copy, said explicitly: the stream has the copies, and
    the backend would repeat it for a copies default (lp adds the user's
    lpoptions). Raises cups.IPPError/RuntimeError or CalledProcessError."""
    title = job_title(title)
    if cups is not None:
        return cups.Connection().printFile(queue, path, title,
                                           {"raw": "true", "copies": "1"})
    env = dict(os.environ, LC_ALL="C")  # its "request id is ..." in English
    env.pop("LANGUAGE", None)
    r = subprocess.run(["lp", "-d", queue, "-t", title, "-n", "1", "-o", "raw",
                        os.path.abspath(path)],
                       capture_output=True, text=True, check=True, env=env)
    m = re.search(r"request id is .*-(\d+)", r.stdout)
    if m is None:
        raise RuntimeError(_("lp did not say the job's number: %s")
                           % (r.stdout.strip() or r.stderr.strip() or "?"))
    return int(m.group(1))


def cancel_raw(job_id):
    """Cancels a job queued by print_raw (pycups, else the cancel command)."""
    if cups is not None:
        cups.Connection().cancelJob(job_id)
    else:
        subprocess.run(["cancel", str(job_id)], capture_output=True, text=True,
                       check=True)


def error_text(e):
    """A short message for a pycups or lp/cancel failure."""
    if cups is not None and isinstance(e, cups.IPPError) and len(e.args) > 1:
        return str(e.args[1])
    if isinstance(e, subprocess.CalledProcessError):
        return (e.stderr or "").strip() or str(e)
    if isinstance(e, OSError):
        return e.strerror or str(e)
    return str(e) or type(e).__name__


def print_text_page(queue, title, text, options=None):
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write(text)
        path = f.name
    try:
        return print_file(queue, path, title, options)
    finally:
        os.unlink(path)


def printer_state(queue):
    """Live printer-state (3 idle, 4 processing, 5 stopped), or None."""
    if cups is None:
        return None
    try:
        a = cups.Connection().getPrinterAttributes(
            queue, requested_attributes=["printer-state"])
        return a.get("printer-state")
    except (RuntimeError, cups.IPPError):
        return None


def user_defaults(queue):
    """Per-user option defaults (~/.cups/lpoptions) merged over the queue's,
    parsed by libcups (handles quoting)."""
    if cups is not None:
        try:
            dest = cups.Connection().getDests().get((queue, None))
            if dest is not None:
                return dict(dest.options)
        except (RuntimeError, cups.IPPError):
            pass
    try:
        out = subprocess.run(["lpoptions", "-p", queue], capture_output=True,
                             text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return {}
    opts = {}
    for item in _split_options(out):
        if "=" in item:
            k, v = item.split("=", 1)
            if k in DRIVER_OPTIONS:  # values never contain quotes or spaces
                opts[k] = v
    return opts


def set_user_defaults(queue, options):
    args = ["lpoptions", "-p", queue]
    for k, v in options.items():
        args += ["-o", "%s=%s" % (k, v)]
    subprocess.run(args, check=True, capture_output=True)


def ppd_choices(queue):
    """{option: (label, [(choice, label)], default)} from the queue's PPD."""
    if cups is None:
        return {}
    conn = cups.Connection()
    try:
        path = conn.getPPD(queue)
    except cups.IPPError:
        return {}
    try:
        ppd = cups.PPD(path)
        result = {}
        for group in ppd.optionGroups:
            for opt in group.options:
                result[opt.keyword] = (opt.text, [(c["choice"], c["text"])
                                                  for c in opt.choices],
                                       opt.defchoice)
        return result
    finally:
        os.unlink(path)


def _split_options(text):
    """Split lpoptions output honouring quotes."""
    items, cur, quote = [], "", None
    for ch in text.strip():
        if quote:
            if ch == quote:
                quote = None
            else:
                cur += ch
        elif ch in "'\"":
            quote = ch
        elif ch.isspace():
            if cur:
                items.append(cur)
            cur = ""
        else:
            cur += ch
    if cur:
        items.append(cur)
    return items
