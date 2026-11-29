"""The print server: the queues it shares and its live status service.

A print server (server-setup.sh on the machine the printer is plugged into)
shares the printer's CUPS queue over IPP and runs ricoh-sp1xx-server, which
answers the ricoh-sp1xx tool's JSON over HTTP. Here a local CUPS queue with
this driver's PPD prints to the shared queue, so every application's print
dialog offers the driver's options: the local CUPS renders the job and the
driver's ricohnet backend (CUPS's ipp backend underneath) sends the finished
printer stream on as it is. No Qt in here.
"""
import errno
import http.client
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
import weakref

from .device import DeviceError

try:
    import cups  # pycups
except ImportError:  # pragma: no cover - optional
    cups = None

IPP_PORT = 631
STATUS_PORT = 6631
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 60  # the server waits for the printer (up to 45 s)
MAX_ANSWER = 4 << 20  # a longer answer is cut, so it is not JSON
PPD_DIR = "/usr/share/ppd/ricoh-sp1xx"
ADMIN_TIMEOUT = 300  # pkexec waits while the password is typed
SBIN = "/usr/sbin:/sbin"  # lpinfo and lpadmin on Debian and openSUSE: not
#                           on a user's PATH there

NO_SERVER = ("Cannot connect to the print server at %s. Is it on and on this "
             "network?")
NO_SERVICE = ("No live status from the print server at %s (port %d): run "
              "server-setup.sh there again to add it, or check that it is on.")


class RemoteError(DeviceError):
    """The print server failed us; `str(e)` is a user-presentable message."""


class Unavailable(RemoteError):
    """No live status service there (not set up, or an older server)."""


class Refused(RemoteError):
    """The service turned the request down. `code` says why: pin_required,
    pin_wrong, pin_locked, no_pin, writes_disabled, busy, forbidden_network,
    ..."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# -------------------------------------------------------------- addresses

def hostport(host, port):
    """"host:port", an IPv6 address in brackets."""
    return ("[%s]:%d" if ":" in host else "%s:%d") % (host, port)


def address_of(host, port):
    """What a print server is called: its host, and the port if not 631."""
    return host if port == IPP_PORT else hostport(host, port)


def printer_uri(host, port, queue, scheme="ipp"):
    return "%s://%s/printers/%s" % (scheme, hostport(host, port),
                                    urllib.parse.quote(queue, safe=""))


def _split(url):
    """(host, port, queue or None) of a URL; ValueError if it has no host."""
    u = urllib.parse.urlsplit(url)
    host, port = u.hostname, u.port  # .port: ValueError for a bad one
    if not host or not re.fullmatch(r"[\w.:%-]+", host):
        raise ValueError(url)
    path = u.path.strip("/").split("/")
    queue = urllib.parse.unquote(path[1]) \
        if len(path) == 2 and path[0] == "printers" else ""
    return host, port or IPP_PORT, (queue if "/" not in queue else "") or None


def parse_address(text):
    """(host, port, queue or None) of a print server's address as typed:
    host, host:port, [v6]:port, a bare IPv6 address, or a printer URI like
    ipp://host:631/printers/NAME."""
    text = (text or "").strip()
    if not text:
        raise RemoteError("Enter the print server's address.")
    if "://" in text:
        url = text
    elif text.count(":") > 1 and "[" not in text:
        url = "ipp://[%s]" % text  # a bare IPv6 address
    else:
        url = "ipp://" + text
    try:
        return _split(url)
    except ValueError:
        raise RemoteError('"%s" is not an address.' % text) from None


def server_of_uri(uri):
    """(host, port, queue) of a local queue's device URI that prints to a
    print server's queue, else None: ricohnet://H[:P]/printers/Q as
    create_queue makes it, or ipp(s):// as someone may have made by hand."""
    if not re.match(r"(ricohnet|ipps?)://", uri or "", re.I):
        return None
    try:
        host, port, queue = _split(uri)
    except ValueError:
        return None
    return (host, port, queue) if queue else None


# ----------------------------------------------------------------- models

def model_name(model):
    """"Ricoh SP 112SU" of "Ricoh SP 112SU DDST, ricoh-sp1xx 1.0.0"."""
    name = (model or "").split(",")[0].strip()
    if name.upper().endswith(" DDST"):
        name = name[:-5].rstrip()
    return name or "Ricoh SP 1xx"


def label(server, queue=False):
    """"Ricoh SP 112SU on 192.168.88.7 (print server)"; queue: with the
    server's queue, for a server that shares more than one."""
    return "%s on %s (print server%s)" % (
        model_name(server.get("model")),
        address_of(server["host"], server["port"]),
        ", queue " + server["queue"] if queue else "")


def model_ppd(model):
    """(CUPS model name, PPD file) of this driver's PPD for a server queue's
    printer-make-and-model ("Ricoh SP 112SU DDST, ricoh-sp1xx 1.0.0"); the
    SP 112's for an unknown model, as install.sh does."""
    m = re.search(r"\bSP[ _-]?(11[012])(SU|SF)?\b", (model or "").upper())
    ppd = "Ricoh-SP_%s%s.ppd" % m.groups("") if m else "Ricoh-SP_112.ppd"
    # cups-driverd lists the PPDs under /usr/share/ppd as lsb/usr/...
    return "lsb/usr/ricoh-sp1xx/" + ppd, os.path.join(PPD_DIR, ppd)


def _cups_name(text):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")[:127]


def local_queue_name(server, taken=()):
    """The local queue's name, "Ricoh_SP_112SU_on_192_168_88_7" (CUPS
    names have no spaces, / or #); with the server's queue in it when that
    name is `taken` (by a local queue for another printer: lpadmin would
    point that one here)."""
    text = "%s on %s" % (model_name(server.get("model")), server["host"])
    if server["port"] != IPP_PORT:
        text += " %d" % server["port"]
    name = _cups_name(text)
    if name.lower() in {t.lower() for t in taken if t}:  # CUPS ignores case
        name = _cups_name(text + " " + server["queue"])
    return name


# ------------------------------------------------------------- the queues

_ATTRS = ["printer-name", "printer-make-and-model", "printer-is-shared"]
_CUPS_ERRORS = (cups.IPPError, cups.HTTPError) if cups else ()
_IPP_NOT_FOUND, _IPP_SERVICE_UNAVAILABLE = 0x0406, 0x0502


def _connect(host, port, timeout):
    """A pycups connection to the print server's CUPS."""
    if cups is None:
        raise RemoteError("Printing through a print server needs pycups "
                          "(the python3-cups package).")
    # pycups gives a server that does not answer 30 s and takes no timeout:
    # a plain connection finds that out sooner.
    socket.create_connection((host, port), timeout).close()
    return cups.Connection(host=host, port=port)


def find_queues(address, timeout=5, connect=_connect):
    """The queues with this driver that the print server at `address` (as
    parse_address takes it) shares: [{host, port, queue, model, uri}].
    `connect(host, port, timeout)` gives a pycups Connection (tests pass a
    fake). Blocks: call it from a worker."""
    host, port, named = parse_address(address)
    where = hostport(host, port)
    try:
        conn = connect(host, port, timeout)
        if named:
            a = conn.getPrinterAttributes(named, requested_attributes=_ATTRS)
            found = {a.get("printer-name") or named: a}
        else:
            found = conn.getPrinters()
    except socket.gaierror:
        raise RemoteError("Unknown print server address: %s." % host) from None
    except (OSError, RuntimeError):  # pycups: "failed to connect to server"
        raise RemoteError(NO_SERVER % where) from None
    except _CUPS_ERRORS as e:
        status, text = (list(e.args) + [0, ""])[:2]
        if status == _IPP_SERVICE_UNAVAILABLE:  # it went away meanwhile
            raise RemoteError(NO_SERVER % where) from None
        if named and status == _IPP_NOT_FOUND:
            raise RemoteError("The print server at %s has no printer %s."
                              % (where, named)) from None
        raise RemoteError("%s is not a CUPS print server, or it refuses this "
                          "computer (%s)." % (where, text or status)) from None
    shared = {n: a.get("printer-make-and-model") or ""
              for n, a in found.items() if a.get("printer-is-shared", True)}
    if not shared:
        raise RemoteError("The print server at %s shares no printers. Run "
                          "server-setup.sh there." % where)
    ricoh = [{"host": host, "port": port, "queue": n, "model": model,
              "uri": printer_uri(host, port, n)}
             for n, model in sorted(shared.items())
             if "ricoh-sp1xx" in model.lower()]
    if not ricoh:
        raise RemoteError("The print server at %s shares no printer with the "
                          "Ricoh SP 1xx driver (found: %s)."
                          % (where, ", ".join(sorted(shared))))
    return ricoh


def _run(cmd, run, timeout=ADMIN_TIMEOUT):
    # The C locale, to read refusals. A session of its own: no password
    # prompt may wait on the terminal ricoh-monitor was started from (pkexec
    # asks through the desktop's polkit agent).
    env = dict(os.environ, LC_ALL="C", LANG="C")
    name = os.path.basename(cmd[0])
    try:
        return run(cmd, capture_output=True, text=True, errors="replace",
                   stdin=subprocess.DEVNULL, env=env, timeout=timeout,
                   start_new_session=True)
    except OSError as e:
        raise RemoteError("Cannot run %s (%s): install CUPS's command-line "
                          "tools (cups-client) to print through a print "
                          "server." % (name, e.strerror or e)) from None
    except subprocess.TimeoutExpired:
        raise RemoteError("%s did not finish within %d seconds."
                          % (name, timeout)) from None


def _error(r):
    lines = [l.strip() for l in (r.stderr or r.stdout or "").splitlines()]
    lines = [l for l in lines if l]
    return lines[-1] if lines else "exit status %d" % r.returncode


_DENIED = ("forbidden", "not authorized", "unauthorized", "authentic",
           "password")


def _tool(name):
    return shutil.which(name) or shutil.which(name, path=SBIN) or name


def _lpadmin(args, run, gone_ok=False):
    """Run lpadmin; through pkexec when CUPS wants an administrator (members
    of its SystemGroup, wheel on Fedora, need none). Never fails quietly:
    the RemoteError gives the command to run in a terminal."""
    lpadmin = _tool("lpadmin")
    r = _run([lpadmin] + args, run)
    denied = r.returncode != 0 and any(w in _error(r).lower() for w in _DENIED)
    if denied and shutil.which("pkexec"):
        r = _run(["pkexec", lpadmin] + args, run)
    if r.returncode == 0 or gone_ok and "does not exist" in _error(r):
        return
    if 'scheme "ricohnet"' in _error(r):  # installed before ricohnet came
        raise RemoteError("The driver on this computer has no ricohnet "
                          "backend yet: run ./install.sh again, then try "
                          "again.")
    command = shlex.join(["sudo", "lpadmin"] + args)
    if denied:
        raise RemoteError("Changing printers needs an administrator on this "
                          "computer (%s). Run this in a terminal:\n  %s"
                          % (_error(r), command))
    raise RemoteError("lpadmin failed (%s). Run this in a terminal to try "
                      "again:\n  %s" % (_error(r), command))


def create_queue(server, run=subprocess.run, taken=()):
    """Add the local queue that prints to `server` (a find_queues dict) with
    this driver's PPD, or update it; returns its name (local_queue_name:
    `taken` are the local queues for other printers). The local CUPS
    renders jobs and the ricohnet backend sends the result as a raw job:
    with an ipp:// device URI the ipp backend would name it CUPS raster
    (the format the driver reads), and the server would render it again."""
    name = local_queue_name(server, taken)
    model, ppd = model_ppd(server.get("model"))
    try:
        listed = (_run([_tool("lpinfo"), "-m"], run, 120).stdout or
                  "").splitlines()
    except RemoteError:
        listed = []
    # By model name, as install.sh does; the file while CUPS does not list
    # it yet (a CUPS that has not been restarted since the install).
    if any(line.split(" ", 1)[0] == model for line in listed):
        driver = ["-m", model]
    elif os.path.exists(ppd):
        driver = ["-P", ppd]
    else:
        raise RemoteError("The Ricoh SP 1xx driver is not installed on this "
                          "computer (there is no %s): run ./install.sh "
                          "first." % ppd)
    host, port = server["host"], server["port"]
    unique = name != local_queue_name(server)  # print dialogs show -D
    _lpadmin(["-p", name, "-E", "-v",
              printer_uri(host, port, server["queue"], "ricohnet"),
              *driver, "-D", label(server, unique),
              "-L", "Print server " + address_of(host, port),
              "-o", "printer-is-shared=false"], run)
    return name


def remove_queue(name, run=subprocess.run):
    """Remove a local queue create_queue made; one that is gone is fine."""
    _lpadmin(["-x", name], run, gone_ok=True)


# ---------------------------------------------------- the status service

# Connections waiting for an answer: abort() ends the wait.
_waiting = weakref.WeakSet()
_waiting_lock = threading.Lock()


def abort():
    """Stop waiting for every answer on its way (the app quits: a worker
    waiting up to READ_TIMEOUT would keep the process alive)."""
    with _waiting_lock:
        socks = list(_waiting)
    for sock in socks:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:  # closed already
            pass


class _Connection(http.client.HTTPConnection):
    """Connects within CONNECT_TIMEOUT, then waits up to READ_TIMEOUT for
    the answer (urllib has one timeout for both)."""

    def connect(self):
        self.timeout = CONNECT_TIMEOUT
        super().connect()
        self.sock.settimeout(READ_TIMEOUT)
        with _waiting_lock:
            _waiting.add(self.sock)


class _Handler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_Connection, req)


# Never through a proxy: the print server is on this network.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                      _Handler)


class StatusService:
    """The print server's live status service (ricoh-sp1xx-server): the
    printer's status, info, counters, job log and settings as the
    ricoh-sp1xx tool reports them over USB, and setting changes and the
    printer's own pages with the server's PIN. Calls block (use a worker);
    a write is never sent twice."""

    def __init__(self, host, port=STATUS_PORT):
        self.host, self.port = host, port
        self.where = hostport(host, port)

    def hello(self):
        """{"service", "api", "version", "writes", "writes_note"}."""
        return self._call("GET", "hello")

    def state(self):
        """{"busy": None|"printing"|"scanning", "status": the status JSON,
        "age", "writes"}."""
        return self._call("GET", "state")

    def read(self, kind, fresh=False):
        """The tool's JSON for `kind` (info, counters, joblog, schema,
        settings), or {"error": ...} as the tool gives it. fresh: not from
        the server's cache (which still reads at most every 2 s)."""
        path = kind + ("?fresh=1" if fresh else "")
        data = self._call("GET", path).get("data")
        return data if isinstance(data, dict) else \
            {"error": "The print server sent no data."}

    def set(self, values, pin):
        """Change settings ({name: value}): the tool's {"ok": true} or
        {"error": ...}."""
        return self._call("POST", "settings", {"values": values}, pin)

    def report(self, kind, pin):
        """Print the printer's own "test" or "config" page."""
        return self._call("POST", "report", {"kind": kind}, pin)

    def _call(self, method, path, body=None, pin=None):
        headers = {"Accept": "application/json"}
        if pin is not None:
            # A PIN is printable ASCII; http.client cannot send all else.
            if not (pin.isascii() and pin.isprintable()):
                raise Refused("pin_wrong", "Wrong PIN.")
            headers["X-Ricoh-PIN"] = pin
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        url = "http://%s/api/v1/%s" % (self.where, path)
        req = urllib.request.Request(url, data, headers, method=method)
        try:
            try:
                answer = _opener.open(req)
            except urllib.error.HTTPError as e:
                answer = e  # an answer all the same: its JSON says why
            with answer:
                status, text = answer.status, answer.read(MAX_ANSWER)
        except urllib.error.URLError as e:  # connecting failed
            raise self._unreachable(e.reason) from None
        except TimeoutError:
            raise RemoteError("The print server's status service at %s does "
                              "not answer." % self.where) from None
        except (OSError, http.client.HTTPException) as e:
            raise RemoteError("The print server's status service at %s did "
                              "not answer properly (%s)."
                              % (self.where, e)) from None
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            obj = None
        if not isinstance(obj, dict):
            if status == 404:  # something else answers on that port
                raise Unavailable("The print server's live status service is "
                                  "not there.")
            raise RemoteError("The print server's status service sent an "
                              "answer that is not JSON.")
        if not 200 <= status < 300:
            raise Refused(obj.get("code") or "",
                          obj.get("error") or "HTTP %d" % status)
        return obj

    def _unreachable(self, reason):
        if isinstance(reason, (ConnectionRefusedError, TimeoutError)):
            # Nothing listens there, or a firewall drops the port where
            # the service is not set up (postmarketOS's does).
            return Unavailable(NO_SERVICE % (self.host, self.port))
        if isinstance(reason, socket.gaierror):
            return RemoteError("Unknown print server address: %s." % self.host)
        if getattr(reason, "errno", None) in (errno.EHOSTUNREACH,
                                              errno.ENETUNREACH,
                                              errno.EHOSTDOWN):
            return RemoteError("No route to the print server at %s. Is this "
                               "computer on the same network?" % self.where)
        return RemoteError("Cannot reach the print server's status service "
                           "at %s (%s)." % (self.where,
                                            getattr(reason, "strerror", None)
                                            or reason))
