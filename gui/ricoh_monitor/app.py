"""Ricoh SP 1xx Monitor — Linux replacement for Smart Organizing Monitor."""
import json
import os
import re
import sys
import time
import traceback

import shiboken6

from PySide6.QtCore import (QLibraryInfo, QLocale, QObject, QRunnable,
                            QSize, Qt, QThreadPool, QTranslator,
                            QTimer, Signal, Slot)
from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox,
                               QComboBox, QDialog, QDialogButtonBox,
                               QFormLayout, QFrame, QGridLayout, QGroupBox,
                               QHBoxLayout, QHeaderView, QInputDialog, QLabel,
                               QLineEdit, QListWidget, QMainWindow,
                               QMenu, QMessageBox, QProgressBar, QPushButton,
                               QSizePolicy, QSpinBox, QStyle, QSystemTrayIcon,
                               QTableWidget,
                               QTableWidgetItem, QTabWidget, QVBoxLayout,
                               QWidget)

from . import (__version__, cupsq, device, printpanel, remote, scanner,
               scanpanel)
from .i18n import _
from .printer_text import translate as printer_text

REFRESH_MS = 5000
SERVICE_RETRY_S = 60  # a print server without the status service: ask again

SEVERITY_COLORS = {
    "ok": "#2e7d32",
    "busy": "#1565c0",
    "info": "#1565c0",
    "warning": "#ef6c00",
    "error": "#c62828",
    "service": "#c62828",  # a service call: the printer needs repair
    "offline": "#616161",
}


# --------------------------------------------------------------------------
# Background work


class _Signals(QObject):
    done = Signal(object)
    failed = Signal(str)


# Signal objects of running tasks: kept alive until their result arrives
# (QThreadPool deletes the runnable as soon as run() returns).
_live_signals = set()


class Task(QRunnable):
    """Run `fn` on the thread pool; deliver result/failure on the GUI thread."""

    def __init__(self, fn, on_done=None, on_fail=None):
        super().__init__()
        self.fn = fn
        self.signals = _Signals()
        sig = self.signals
        _live_signals.add(sig)
        sig.done.connect(lambda _r: _live_signals.discard(sig))
        sig.failed.connect(lambda _m: _live_signals.discard(sig))
        if on_done:
            sig.done.connect(on_done)
        if on_fail:
            sig.failed.connect(on_fail)

    @Slot()
    def run(self):
        try:
            result = self.fn()
        except device.DeviceError as e:
            self._emit(self.signals.failed, str(e))
        except Exception as e:  # noqa: BLE001 - shown to the user
            traceback.print_exc()
            self._emit(self.signals.failed, "%s: %s" % (type(e).__name__, e))
        else:
            self._emit(self.signals.done, result)

    @staticmethod
    def _emit(signal, value):
        try:
            signal.emit(value)
        except RuntimeError:  # application is shutting down
            pass


def submit(fn, on_done=None, on_fail=None):
    QThreadPool.globalInstance().start(Task(fn, on_done, on_fail))


# --------------------------------------------------------------------------
# Widgets


def dot_icon(color, size=14):
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor(color))
    p.setPen(Qt.NoPen)
    p.drawEllipse(1, 1, size - 2, size - 2)
    p.end()
    return QIcon(pm)


class ElidedLabel(QLabel):
    """One line of text, shortened with "…" to the width it gets (the full
    text is in the tooltip). Word-wrapped labels in the status grid were
    clipped: the grid does not grow rows for wrapped text."""

    def __init__(self, text=""):
        super().__init__()
        self.full = ""
        self.tip = None
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.setText(text)

    def setText(self, text, tooltip=None):  # noqa: N802 - Qt naming
        self.full = text or ""
        self.tip = tooltip
        self.updateGeometry()
        self._elide()

    def sizeHint(self):  # noqa: N802
        return QSize(self.fontMetrics().horizontalAdvance(self.full) + 4,
                     super().sizeHint().height())

    def minimumSizeHint(self):  # noqa: N802
        return QSize(self.fontMetrics().horizontalAdvance("M…") + 4,
                     super().minimumSizeHint().height())

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self._elide()

    def _elide(self):
        shown = self.fontMetrics().elidedText(self.full, Qt.ElideRight,
                                              max(self.width(), 1))
        QLabel.setText(self, shown)
        if self.tip is not None:
            self.setToolTip(self.tip)
        else:
            self.setToolTip(self.full if shown != self.full else "")


class StatusBanner(QFrame):
    def __init__(self):
        super().__init__()
        self.setFrameShape(QFrame.StyledPanel)
        lay = QHBoxLayout(self)
        self.dot = QLabel()
        self.title = QLabel("—")
        f = self.title.font()
        f.setPointSize(f.pointSize() + 5)
        f.setBold(True)
        self.title.setFont(f)
        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        text = QVBoxLayout()
        text.addWidget(self.title)
        text.addWidget(self.detail)
        lay.addWidget(self.dot, 0, Qt.AlignTop)
        lay.addLayout(text, 1)

    def show_status(self, severity, title, detail=""):
        color = SEVERITY_COLORS.get(severity, "#616161")
        self.dot.setPixmap(dot_icon(color, 22).pixmap(22, 22))
        self.title.setText(title)
        self.title.setStyleSheet("color: %s" % color)
        self.detail.setText(detail.replace("\\n", "\n"))
        self.detail.setVisible(bool(detail))


class TonerGauge(QWidget):
    def __init__(self):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setTextVisible(True)
        self.bar.setMinimumHeight(26)
        self.note = QLabel("")
        self.note.setStyleSheet("color: palette(mid)")
        lay.addWidget(self.bar)
        lay.addWidget(self.note)

    def show_toner(self, toner):
        pct = toner.get("percent", -1) if toner else -1
        state = toner.get("state", "unknown") if toner else "unknown"
        text = printer_text(toner.get("text", "")) if toner else ""
        if pct is None or pct < 0:
            self.bar.setValue(0)
            self.bar.setFormat({"empty": _("Empty"), "low": _("Almost empty")}
                               .get(state, _("Unknown")))
        else:
            self.bar.setValue(pct)
            self.bar.setFormat(text or "%d %%" % pct)
        color = {"empty": "#c62828", "low": "#ef6c00"}.get(state, "#757575")
        self.bar.setStyleSheet(
            "QProgressBar { text-align: center; font-weight: bold; }"
            "QProgressBar::chunk { background-color: %s; }" % color)
        self.note.setText({"low": _("Prepare a new print cartridge."),
                           "empty": _("Replace the print cartridge.")}
                          .get(state, ""))


def table(headers):
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.setEditTriggers(QAbstractItemView.NoEditTriggers)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.verticalHeader().setVisible(False)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
    t.horizontalHeader().setStretchLastSection(True)
    return t


def fill(t, rows):
    t.setRowCount(len(rows))
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            item = QTableWidgetItem("" if value is None else str(value))
            t.setItem(r, c, item)


# --------------------------------------------------------------------------
# Printer configuration dialog (built from the tool's schema)


def _unbound(printers, queues):
    """Connected USB entries that no queue names by serial."""
    return [p for p in printers if p.get("connected") and not p.get("remote")
            and not any(q.serial and q.serial == p.get("serial")
                        for q in queues)]


def model_class(model):
    """Schema class name ("plain", "SU", "SF") for a model like "SP 112SU"
    (or the USB product name "SP 112SU DDST")."""
    m = (model or "").upper().strip()
    if m.endswith(" DDST"):
        m = m[:-5].rstrip()
    return "SF" if m.endswith("SF") else "SU" if m.endswith("SU") else "plain"


class ConfigDialog(QDialog):
    """Printer settings built from `ricoh-sp1xx schema`. The caller connects
    `ok_clicked` / `apply_clicked` and closes the dialog after writing."""

    ok_clicked = Signal()
    apply_clicked = Signal()

    def __init__(self, parent, schema, values, model, read_only=None):
        super().__init__(parent)
        self.setWindowTitle(_("Printer Configuration"))
        self.schema = schema
        self.widgets = {}
        self.writable = schema.get("writes_enabled", False)
        cls = model_class(model)
        tabs = QTabWidget()
        groups = {}
        for s in schema.get("settings", []):
            if s.get("models") and cls not in s["models"]:
                continue
            groups.setdefault(printer_text(s.get("group", _("General"))), []).append(s)
        for group, items in groups.items():
            page = QWidget()
            form = QFormLayout(page)
            for s in items:
                w = self._widget(s, values.get(s["name"]))
                if w is None:
                    continue
                self.widgets[s["name"]] = (s, w)
                label = printer_text(s.get("label", s["name"]))
                if s.get("unit"):
                    label += " (%s)" % printer_text(s["unit"])
                form.addRow(label + ":", w)
                if s.get("help"):
                    hint = QLabel(printer_text(s["help"]))
                    hint.setWordWrap(True)
                    hint.setStyleSheet("color: palette(mid)")
                    form.addRow("", hint)
            tabs.addTab(page, group)
        if not groups:
            tabs.addTab(QLabel(_("No settings are available for this model.")),
                        _("Settings"))
        # Baseline = what the widgets show now, so an untouched dialog has no
        # changes even if a value had to be clamped or was unknown.
        self.initial = {name: self._value(w)
                        for name, (s, w) in self.widgets.items()}
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel |
                                   QDialogButtonBox.Apply)
        buttons.accepted.connect(self.ok_clicked)
        buttons.rejected.connect(self.reject)
        self.apply_button = buttons.button(QDialogButtonBox.Apply)
        self.apply_button.clicked.connect(self.apply_clicked)
        self.buttons = buttons
        lay = QVBoxLayout(self)
        if not self.writable:  # read_only: why, from a print server
            note = QLabel(read_only or _(
                "Read-only: writing to the printer is disabled "
                "(RICOH_DISABLE_WRITES=1). Use the printer's panel to change "
                "settings."))
            note.setWordWrap(True)
            note.setStyleSheet("color: #ef6c00")
            lay.addWidget(note)
            self.apply_button.setEnabled(False)
        lay.addWidget(tabs)
        lay.addWidget(buttons)
        self.resize(560, 460)

    def set_busy(self, busy):
        self.buttons.setEnabled(not busy)

    def _widget(self, s, value):
        kind = s.get("type")
        read_only = s.get("readonly", False)
        if kind == "bool":
            w = QCheckBox()
            w.setChecked(bool(value))
        elif kind == "int":
            w = QSpinBox()
            lo, hi = s.get("min", 0), s.get("max", 999)
            if value is not None:  # never clamp what the printer reports
                lo, hi = min(lo, int(value)), max(hi, int(value))
            w.setRange(lo, hi)
            w.setValue(int(value) if value is not None else s.get("min", 0))
        elif kind == "enum":
            w = QComboBox()
            for v, label in s.get("choices", []):
                w.addItem(printer_text(label), v)
            idx = w.findData(value)
            if idx < 0 and value is not None:
                w.addItem(_("Unknown (%s)") % value, value)
                idx = w.count() - 1
            if idx >= 0:
                w.setCurrentIndex(idx)
        elif kind == "string":
            w = QLineEdit("" if value is None else str(value))
            w.setMaxLength(s.get("max", 20))
        else:
            return QLabel("" if value is None else str(value))
        w.setEnabled(not read_only and value is not None and self.writable)
        return w

    @staticmethod
    def _value(w):
        if isinstance(w, QCheckBox):
            return int(w.isChecked())
        if isinstance(w, QSpinBox):
            return w.value()
        if isinstance(w, QComboBox):
            return w.currentData()
        if isinstance(w, QLineEdit):
            return w.text()
        return None

    def changed_values(self):
        out = {}
        for name, (s, w) in self.widgets.items():
            if not w.isEnabled():
                continue
            v = self._value(w)
            if v is not None and v != self.initial.get(name):
                out[name] = v
        return out


# --------------------------------------------------------------------------
# Print servers: a local queue prints to a print server's queue (remote.py)

# Device URI schemes of printers on the network: such a queue never stands
# in for a printer on USB.
_NETWORK = ("ricohnet", "ipp", "ipps", "http", "https", "socket", "lpd",
            "dnssd", "implicitclass", "smb")


def _network(q):
    return q.uri.split(":", 1)[0].lower() in _NETWORK


def _loose(queues):
    """USB queues whose URI names no printer."""
    return [q for q in queues if not q.serial and not _network(q)]


def server_key(s):
    """(host, port, queue) of a print server's queue (CUPS names ignore
    case)."""
    return s["host"].lower(), s["port"], s["queue"].lower()


def _server_of(q):
    """server_key of the print server queue a local queue prints to."""
    found = remote.server_of_uri(q.uri)
    return server_key(dict(zip(("host", "port", "queue"), found))) \
        if found else None


def server_queue(server, queues):
    """The local queue that prints to `server`: the one made for it, else
    one whose URI names it (made by hand)."""
    mine = [q for q in queues if _server_of(q) == server_key(server)]
    return next((q for q in mine if q.name == server.get("local")),
                mine[0] if mine else None)


def entry_key(p):
    """What identifies a printer entry when the list is made again."""
    s = p.get("remote")
    if s:
        return ("remote",) + server_key(s)
    return (p.get("serial"), p.get("queue"))


def server_label(s, servers):
    """remote.label, with the queue there when `servers` has another queue
    of the same print server."""
    same = [x for x in servers if server_key(x)[:2] == server_key(s)[:2]]
    return remote.label(s, len(same) > 1)


def load_servers(prefs):
    """The print servers added with Print server…: [{host, port, queue,
    model, local}] (local: the queue made for it here)."""
    try:
        servers = json.loads(prefs.value("servers/list") or "[]")
    except (TypeError, ValueError):
        return []
    return [s for s in servers if isinstance(s, dict) and all(
        isinstance(s.get(k), t) and s[k] for k, t in
        (("host", str), ("port", int), ("queue", str)))] \
        if isinstance(servers, list) else []


# printer-state-reasons that the ipp backend shows on the local queue from
# the print server's queue while it sends a job
_REASONS = {
    "media-empty": _("Out of paper"),
    "media-jam": _("Paper jam"),
    "media-needed": _("Load the paper the job needs"),
    "cover-open": _("Cover open"),
    "toner-low": _("Toner low"),
    "toner-empty": _("Toner empty"),
    "marker-supply-missing": _("No toner cartridge"),
    "com.ricoh-flip-stack": _("Turn the printed stack over, then press Start"),
    "com.ricoh-service-call": _("Service call: the printer needs repair"),
    "connecting-to-device": _("Connecting to the print server"),
    "cups-waiting-for-job-completed": _(
        "Waiting for the print server to finish the job"),
    "paused": _("Print queue paused"),
    "offline": _("Printer offline"),
    "other": _("Printer error"),
}


def _rank(r):
    if r.endswith("-error") or r == "connecting-to-device":
        return 3
    return 2 if r.endswith("-warning") or r == "paused" else 1


def _reason_text(r):
    key = r if r in _REASONS else re.sub(r"-(error|warning|report)$", "", r)
    return _REASONS.get(key) or \
        key.rsplit(".", 1)[-1].replace("-", " ").capitalize()


def queue_status(q):
    """(severity, title, detail lines) of a local queue's CUPS state: what
    is known of a print server's printer without its status service."""
    reasons = [r for r in q.reasons if r in _REASONS or
               not r.startswith("cups-")]  # CUPS's own: not for people
    worst = max(reasons, key=_rank, default=None)
    if worst and _rank(worst) >= 2:
        title = _reason_text(worst)
        sev = "error" if _rank(worst) == 3 else "warning"
    elif not q.accepting:
        title, sev = _("Not accepting jobs"), "warning"
    elif q.state == 5:
        title, sev = _("Print queue paused"), "warning"
    elif q.state == 4:
        title, sev = _("Printing"), "busy"
    elif worst:
        title, sev = _reason_text(worst), "info"
    else:
        title, sev = _("Print queue ready"), "info"
    lines = []
    for text in [q.state_message] + list(map(_reason_text, reasons)):
        if text and text != title and text not in lines:
            lines.append(text)
    return sev, title, lines


# what the print server is busy with (its status service's "busy")
_BUSY_TITLE = {"printing": _("Printing on the print server"),
               "scanning": _("Scanning on the print server")}
_BUSY_LINE = {"printing": _("The print server is printing."),
              "scanning": _("The print server's scanner is in use.")}


def _data(d):
    """The tool's JSON from a print server; its {"error": ...} raised."""
    if "error" in d:
        raise remote.RemoteError(d["error"] or _(
            "The print server could not read the printer."))
    return d


class UsbSource:
    """The printer on USB, through the ricoh-sp1xx tool."""

    def __init__(self, serial):
        self.serial = serial

    def joblog(self):
        return device.job_log(self.serial)

    def info(self):
        return device.info(self.serial)

    def counters(self):
        return device.counters(self.serial)

    def config(self):
        """(schema, settings, why it is read-only or None)."""
        return (device.schema(self.serial), device.get_settings(self.serial),
                None)

    def set(self, values, _pin):
        return device.set_settings(values, self.serial)

    def report(self, kind, _pin):
        return device.print_report(kind, self.serial)


class ServerSource:
    """A print server's printer, through its status service: the tool's
    JSON as over USB; changes need the server's PIN."""

    def __init__(self, host):
        self.svc = remote.StatusService(host)

    def joblog(self):
        return _data(self.svc.read("joblog"))

    def info(self):
        return _data(self.svc.read("info"))

    def counters(self):
        return _data(self.svc.read("counters"))

    def config(self):
        try:  # why changes are refused there (no PIN set...)
            note = self.svc.hello().get("writes_note") or None
        except remote.RemoteError:
            note = None
        return (_data(self.svc.read("schema", fresh=True)),
                _data(self.svc.read("settings", fresh=True)), note)

    def set(self, values, pin):
        return _data(self.svc.set(values, pin))

    def report(self, kind, pin):
        return _data(self.svc.report(kind, pin))


class PinDialog(QDialog):
    """Asks for the print server's PIN, which it may remember."""

    def __init__(self, parent, host, problem=None):
        super().__init__(parent)
        self.setWindowTitle("PIN")
        self.setMinimumWidth(380)
        lay = QVBoxLayout(self)
        text = QLabel(" ".join(filter(None, [
            problem, _("The PIN of the print server at %s (set there with "
                       "server-setup.sh --pin).") % host])))
        text.setWordWrap(True)
        lay.addWidget(text)
        self.edit = QLineEdit()
        self.edit.setEchoMode(QLineEdit.Password)
        self.edit.setPlaceholderText("PIN")
        lay.addWidget(self.edit)
        self.remember = QCheckBox(_("Remember on this computer"))
        self.remember.setChecked(True)
        lay.addWidget(self.remember)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok |
                                   QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    @classmethod
    def ask(cls, parent, host, problem=None):
        """(pin, remember), or None if cancelled."""
        dlg = cls(parent, host, problem)
        try:
            if dlg.exec() != QDialog.Accepted or not dlg.edit.text():
                return None
            return dlg.edit.text(), dlg.remember.isChecked()
        finally:
            dlg.deleteLater()


class ServerDialog(QDialog):
    """Print server…: adds a print server's printer to this computer's
    CUPS, with the driver's PPD, so every application prints to it with
    all the driver's options; or removes it."""

    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self.setWindowTitle(_("Print server"))
        lay = QVBoxLayout(self)
        intro = QLabel(_(
            "Print through a computer or phone that has the printer and "
            "shares it (server-setup.sh of this driver). Enter its address, "
            "for example 192.168.88.7. A printer for it is added to this "
            "computer, so every application can print to it with all the "
            "driver's options."))
        intro.setWordWrap(True)
        lay.addWidget(intro)
        self.list = QListWidget()
        self.list.setMaximumHeight(self.list.fontMetrics().height() * 6)
        self.list.currentRowChanged.connect(self._picked)
        lay.addWidget(self.list)
        row = QHBoxLayout()
        row.addWidget(QLabel(_("Address:")))
        self.address = QLineEdit(win.server_address())
        self.address.setPlaceholderText("192.168.88.7")
        row.addWidget(self.address, 1)
        lay.addLayout(row)
        self.result = QLabel("")
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(self.result)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        self.connect_btn = buttons.addButton(_("Connect"),
                                             QDialogButtonBox.ActionRole)
        self.remove_btn = buttons.addButton(_("Remove"),
                                            QDialogButtonBox.ActionRole)
        self.connect_btn.setDefault(True)
        self.connect_btn.clicked.connect(self.connect_server)
        self.remove_btn.clicked.connect(self.remove_server)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        self.working = False
        self._fill()
        self.setMinimumWidth(480)

    def _fill(self):
        self.list.blockSignals(True)
        self.list.clear()
        for i, s in enumerate(self.win.servers):
            self.list.addItem(server_label(s, self.win.servers))
            self.list.item(i).setToolTip(_("Printer here: %s")
                                         % (s.get("local") or "?"))
        self.list.setVisible(bool(self.win.servers))
        cur = (self.win.current() or {}).get("remote")
        keys = [server_key(s) for s in self.win.servers]
        if cur and server_key(cur) in keys:
            self.list.setCurrentRow(keys.index(server_key(cur)))
        self.list.blockSignals(False)
        self._update()

    def _picked(self, row):
        if 0 <= row < len(self.win.servers):
            s = self.win.servers[row]
            self.address.setText(remote.address_of(s["host"], s["port"]))
        self._update()

    def _update(self):
        self.connect_btn.setEnabled(not self.working)
        self.address.setEnabled(not self.working)
        self.list.setEnabled(not self.working)
        self.remove_btn.setEnabled(not self.working and
                                   self.selected() is not None)

    def selected(self):
        row = self.list.currentRow()
        return self.win.servers[row] \
            if 0 <= row < len(self.win.servers) else None

    def _alive(self):
        return shiboken6.isValid(self) and self.isVisible()

    def _say(self, text, working=False):
        if self._alive():
            self.working = working
            self.result.setText(text)
            self._update()

    def connect_server(self):
        if self.working:
            return
        address = self.address.text()
        self._say(_("Connecting…"), True)
        submit(lambda: remote.find_queues(address), self._found, self._say)

    def _found(self, found):
        if not self._alive():
            return  # closed meanwhile: nothing is added
        if len(found) > 1:
            items = ["%s (%s)" % (s["queue"], remote.model_name(s["model"]))
                     for s in found]
            item, ok = QInputDialog.getItem(
                self, _("Which printer?"),
                _("The print server shares these printers:"), items, 0, False)
            if not ok or item not in items:
                self._say("")
                return
            found = [found[items.index(item)]]
        s = found[0]
        self._say(_("Adding the printer for %s…") % remote.label(s), True)
        # The local queues of other printers keep their names: one of
        # another queue on this server would otherwise be pointed here.
        taken = [q.name for q in self.win.queues
                 if _server_of(q) != server_key(s)] + \
            [x.get("local") for x in self.win.servers
             if server_key(x) != server_key(s)]
        # Kept even if the dialog is closed meanwhile: the queue is made.
        submit(lambda: remote.create_queue(s, taken=taken),
               lambda name: self._added(dict(s, local=name)), self._say)

    def _added(self, s):
        self.win.add_server(s)
        if self._alive():
            self.accept()

    def remove_server(self):
        s = self.selected()
        if s is None or self.working:
            return
        name = s.get("local")
        if QMessageBox.question(
                self, _("Print server"), _("Remove the printer %s from this "
                "computer? Applications can then no longer print through "
                "the print server at %s.") % (name, remote.address_of(
                    s["host"], s["port"]))) != QMessageBox.Yes:
            return
        self._say(_("Removing %s…") % name, True)

        def removed(_result):
            self.win.forget_server(s)
            if self._alive():
                self._fill()
                self._say(_("Removed the printer %s.") % name)
        if name:
            submit(lambda: remote.remove_queue(name), removed, self._say)
        else:
            removed(None)


# --------------------------------------------------------------------------
# Main window


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Ricoh SP 1xx Monitor")
        self.setWindowIcon(QApplication.style().standardIcon(
            QStyle.SP_ComputerIcon))
        self.printers = []
        self.queues = []
        self.cups_problem = None  # why the CUPS queues cannot be read
        self.last_status = None
        self.busy = None          # serial whose status request is running
        self.gen = 0              # bumped on every selection change
        self.queue_busy = False
        self.discover_error = None
        self.defaults_queue = None
        self.toggling = False     # a cupsenable/cupsdisable is running
        self.queue_sig = None     # (name, uses_new_driver) shown in Defaults
        self.quitting = False
        self.flip_shown = False   # the turn-the-stack prompt was presented
        self.prefs = scanpanel.settings()
        self.servers = load_servers(self.prefs)
        self.select_next = None   # entry_key to select once rediscovered
        self.missing = {}         # host -> (why no status service, when)
        self.asking = {}          # host -> its running status request
        self.server_info = {}     # host -> its printer's info, once read
        self.reporting = False    # a List / Test print is on its way

        central = QWidget()
        root = QVBoxLayout(central)
        top = QHBoxLayout()
        top.addWidget(QLabel(_("Printer:")))
        self.selector = QComboBox()
        self.selector.setMinimumWidth(320)
        self.selector.currentIndexChanged.connect(self.refresh)
        top.addWidget(self.selector, 1)
        self.refresh_btn = QPushButton(_("Refresh"))
        self.refresh_btn.clicked.connect(self.discover)
        top.addWidget(self.refresh_btn)
        server_btn = QPushButton(_("Print server…"))
        server_btn.setToolTip(_(
            "Print and scan through a print server on the network"))
        server_btn.clicked.connect(self.open_servers)
        top.addWidget(server_btn)
        root.addLayout(top)

        self.tabs = QTabWidget()
        self.status_page = self._status_tab()
        self.joblog_page = self._joblog_tab()
        self.info_page = self._info_tab()
        self.tabs.addTab(self.status_page, _("Status"))
        self.tabs.addTab(self.joblog_page, _("Job Log"))
        self.tabs.addTab(self._usertool_tab(), _("User Tool"))
        self.tabs.addTab(self._defaults_tab(), _("Print Defaults"))
        self.tabs.addTab(self.info_page, _("System Info"))
        self.scan_panel = scanpanel.ScanPanel()
        self.scan_panel.busy_changed.connect(self._scan_busy)
        self.scan_panel.server_busy = self._busy_on
        self.scan_panel.printing_on = self.printing_on
        self.tabs.addTab(self.scan_panel, _("Scan"))
        self.print_panel = printpanel.PrintPanel()
        self.print_panel.scanning_on = self.scanning_on
        self.print_panel.server_busy = self._busy_on
        self.print_panel.queue_changed.connect(self.refresh_queue)
        self.tabs.addTab(self.print_panel, _("Print"))
        self.tabs.currentChanged.connect(self._tab_changed)
        root.addWidget(self.tabs, 1)
        self.setCentralWidget(central)
        self.statusBar().showMessage("Ricoh SP 1xx Monitor %s" % __version__)

        self._tray()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(REFRESH_MS)
        self.resize(820, 640)
        QTimer.singleShot(0, self.discover)

    # ---------------------------------------------------------------- tabs

    def _status_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        self.banner = StatusBanner()
        lay.addWidget(self.banner)
        grid = QGridLayout()
        toner_box = QGroupBox(_("Toner"))
        tl = QVBoxLayout(toner_box)
        self.toner = TonerGauge()
        tl.addWidget(self.toner)
        grid.addWidget(toner_box, 0, 0)
        paper_box = QGroupBox(_("Paper (tray setting)"))
        pf = QFormLayout(paper_box)
        self.paper_size = QLabel("—")
        self.paper_type = QLabel("—")
        pf.addRow(_("Paper size:"), self.paper_size)
        pf.addRow(_("Paper type:"), self.paper_type)
        grid.addWidget(paper_box, 0, 1)
        counter_box = QGroupBox(_("Counter"))
        cf = QFormLayout(counter_box)
        self.counter_total = QLabel("—")
        cf.addRow(_("Total:"), self.counter_total)
        grid.addWidget(counter_box, 1, 0)
        queue_box = QGroupBox(_("Print queue (CUPS)"))
        qf = QFormLayout(queue_box)
        self.queue_name = ElidedLabel("—")
        self.queue_state = ElidedLabel("—")
        self.queue_driver = ElidedLabel("—")
        qbtn = QHBoxLayout()
        self.pause_btn = QPushButton(_("Pause"))
        self.pause_btn.clicked.connect(self.toggle_queue)
        qbtn.addWidget(self.pause_btn)
        qbtn.addStretch(1)
        qf.addRow(_("Queue:"), self.queue_name)
        qf.addRow(_("State:"), self.queue_state)
        qf.addRow(_("Driver:"), self.queue_driver)
        qf.addRow(qbtn)
        grid.addWidget(queue_box, 1, 1)
        lay.addLayout(grid)
        lay.addWidget(QLabel(_("Active jobs:")))
        self.jobs_table = table([_("Job"), _("Name"), _("User"), _("State")])
        lay.addWidget(self.jobs_table, 1)
        jb = QHBoxLayout()
        cancel = QPushButton(_("Cancel selected job"))
        cancel.clicked.connect(self.cancel_job)
        jb.addStretch(1)
        jb.addWidget(cancel)
        lay.addLayout(jb)
        return w

    def _joblog_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.addWidget(QLabel(_("Print log stored in the printer:")))
        self.joblog_table = table([_("No."), _("User Name"), _("File Name"), _("Page(s)"),
                                   _("Start Date"), _("Status")])
        lay.addWidget(self.joblog_table, 2)
        lay.addWidget(QLabel(_("Recently completed CUPS jobs:")))
        self.done_table = table([_("Job"), _("Name"), _("User"), _("State")])
        lay.addWidget(self.done_table, 1)
        b = QPushButton(_("Refresh log"))
        b.clicked.connect(self.refresh_joblog)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(b)
        lay.addLayout(row)
        return w

    def _usertool_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lists = QGroupBox(_("List / Test Print"))
        ll = QHBoxLayout(lists)
        self.report_kind = QComboBox()
        self.report_kind.addItem(_("Test Page"), "test")
        self.report_kind.addItem(_("Configuration Page"), "config")
        ll.addWidget(QLabel(_("List / Test:")))
        ll.addWidget(self.report_kind, 1)
        self.report_btn = QPushButton(_("Print"))
        self.report_btn.clicked.connect(self.print_report)
        ll.addWidget(self.report_btn)
        lay.addWidget(lists)

        conf = QGroupBox(_("Printer Configuration"))
        cl = QVBoxLayout(conf)
        cl.addWidget(QLabel(_(
            "Settings stored in the printer: energy saver, tray paper size "
            "and type, I/O timeout, copy and registration settings.")))
        b = QPushButton(_("Printer Configuration…"))
        b.clicked.connect(self.open_config)
        row = QHBoxLayout()
        row.addWidget(b)
        row.addStretch(1)
        cl.addLayout(row)
        lay.addWidget(conf)

        dup = QGroupBox(_("Two-sided printing"))
        dl = QVBoxLayout(dup)
        txt = QLabel(_(
            "Choose “2-Sided Printing (manual)” in the print dialog. The "
            "printer prints all front sides and then waits (without an error "
            "light; this window comes to the front). Then:\n"
            "1. Take out all printed sheets in the order they came out, "
            "including the last one, and remove any other paper from the "
            "tray.\n"
            "2. Turn the stack over like a page of a book, so the blank "
            "sides face up, and flatten it if it is curled.\n"
            "3. Push it all the way into the paper tray with the edge that "
            "came out first going in first.\n"
            "4. Press Start. The back sides print in order.\n"
            "If a sheet is not picked up, the printer may cancel the job. "
            "Put the stack back the same way and print only the even pages "
            "(Page Set: even, one-sided)."))
        txt.setWordWrap(True)
        dl.addWidget(txt)
        lay.addWidget(dup)
        lay.addStretch(1)
        return w

    def _defaults_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        intro = QLabel(_(
            "Your default print settings for the selected queue (saved with "
            "lpoptions; applications can still override them)."))
        intro.setWordWrap(True)
        lay.addWidget(intro)
        self.defaults_form = QFormLayout()
        lay.addLayout(self.defaults_form)
        self.defaults_widgets = {}
        self.defaults_note = QLabel("")
        self.defaults_note.setWordWrap(True)
        lay.addWidget(self.defaults_note)
        row = QHBoxLayout()
        row.addStretch(1)
        self.defaults_save = QPushButton(_("Save defaults"))
        self.defaults_save.clicked.connect(self.save_defaults)
        row.addWidget(self.defaults_save)
        lay.addLayout(row)
        lay.addStretch(1)
        return w

    def _info_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        box = QGroupBox(_("System Information"))
        self.info_form = QFormLayout(box)
        lay.addWidget(box)
        box = QGroupBox(_("Counters"))
        self.counters_form = QFormLayout(box)
        lay.addWidget(box)
        lay.addStretch(1)
        return w

    # ---------------------------------------------------------------- tray

    def _tray(self):
        self.tray = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QSystemTrayIcon(dot_icon("#616161", 32), self)
        menu = QMenu()
        show = QAction(_("Show"), self)
        show.triggered.connect(self.showNormal)
        quit_ = QAction(_("Quit"), self)
        quit_.triggered.connect(QApplication.quit)
        menu.addAction(show)
        menu.addAction(quit_)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda reason: self.showNormal()
                                    if reason == QSystemTrayIcon.Trigger
                                    else None)
        self.tray.show()

    # ------------------------------------------------------------- helpers

    def current(self):
        i = self.selector.currentIndex()
        if i < 0 or i >= len(self.printers):
            return None
        return self.printers[i]

    def current_serial(self):
        p = self.current()
        return p.get("serial") if p else None

    def current_queue(self):
        p = self.current()
        if not p:
            return None
        if p.get("remote"):  # the local queue that prints to the server
            return server_queue(p["remote"], self.queues)
        serial = p.get("serial")
        if p.get("queue"):  # an entry made for a specific queue
            for q in self.queues:
                if q.name == p["queue"]:
                    return q
            return None
        for q in self.queues:
            if serial and q.serial == serial:
                return q
        # A USB queue whose URI names no printer stands in only for the
        # single connected printer that has no queue of its own.
        loose = _loose(self.queues)
        unbound = _unbound(self.printers, self.queues)
        if len(loose) == 1 and len(unbound) == 1 and unbound[0] is p:
            return loose[0]
        return None

    def source(self, p):
        """Where entry p's readings and changes go."""
        if p.get("remote"):
            return ServerSource(p["remote"]["host"])
        return UsbSource(p.get("serial"))

    def error(self, message):
        self.statusBar().showMessage(message, 10000)

    def _fresh(self, gen):
        return gen == self.gen

    # ------------------------------------------------------ print servers

    def open_servers(self):
        dlg = ServerDialog(self)
        dlg.exec()
        dlg.deleteLater()

    def server_address(self):
        """The address to offer in Print server…: the selected one's."""
        s = (self.current() or {}).get("remote") or \
            (self.servers[0] if self.servers else None)
        return remote.address_of(s["host"], s["port"]) if s else ""

    def _save_servers(self):
        self.prefs.setValue("servers/list", json.dumps(self.servers))

    def add_server(self, s):
        """A print server's printer was added here: remember and select it."""
        s = {k: s.get(k) for k in ("host", "port", "queue", "model", "local")}
        self.servers = [x for x in self.servers
                        if server_key(x) != server_key(s)] + [s]
        self._save_servers()
        self.select_next = entry_key({"remote": s})
        self.statusBar().showMessage(
            _("Added the printer %s: print to it from any application.")
            % s["local"], 10000)
        self.discover()

    def forget_server(self, s):
        self.servers = [x for x in self.servers
                        if server_key(x) != server_key(s)]
        self._save_servers()
        if not any(x["host"] == s["host"] for x in self.servers):
            self._set_pin(s["host"], None)
        self.discover()

    def _servers_of(self, queues):
        """The print servers added here, then those that other local queues
        print to (made by hand)."""
        servers = list(self.servers)
        keys = {server_key(s) for s in servers}
        for q in queues:
            found = remote.server_of_uri(q.uri)
            if found:
                s = dict(zip(("host", "port", "queue"), found),
                         model=q.make_model, local=q.name)
                if server_key(s) not in keys:
                    keys.add(server_key(s))
                    servers.append(s)
        return servers

    def _server_entry(self, s):
        info = self.server_info.get(s["host"]) or {}
        model = remote.model_name(s.get("model"))  # none in a hand-made one
        return {"remote": s, "connected": True, "make": "",
                "model": info.get("model") or model,
                "serial": info.get("serial") or ""}

    def _missing(self, p):
        """Why a print server's printer has no live status, while it is not
        asked again (once a minute; Refresh asks at once)."""
        m = self.missing.get(p["remote"]["host"])
        return m[0] if m and time.monotonic() - m[1] < SERVICE_RETRY_S \
            else None

    def _busy_on(self, host):
        """What the print server at `host` is busy with now: its status
        service's "busy", else "printing" while a local queue sends it a
        job. Blocks: the Scan tab asks on a worker before it scans there
        (the last reading may be old, or there is none: only the selected
        printer is polled)."""
        host = host.strip("[]")
        try:
            busy = remote.StatusService(host).state().get("busy")
        except remote.RemoteError:
            busy = None  # no service there: what the local queue knows
        if busy:
            return busy
        for q in self.queues:  # replaced, never changed: fine from here
            s = _server_of(q)
            if s and s[0] == host.lower() and q.state == 4:
                return "printing"
        return None

    def _pins(self):
        try:
            pins = json.loads(self.prefs.value("servers/pins") or "{}")
        except (TypeError, ValueError):
            return {}
        return pins if isinstance(pins, dict) else {}

    def _set_pin(self, host, pin):
        """Remember (None: forget) a print server's PIN, per host."""
        pins = self._pins()
        if pin is None:
            pins.pop(host, None)
        else:
            pins[host] = pin
        self.prefs.setValue("servers/pins", json.dumps(pins))
        if pin is not None:  # only this user may read it (a home folder
            self.prefs.sync()  # may let others in; Qt keeps the mode)
            try:
                os.chmod(self.prefs.fileName(), 0o600)
            except OSError:
                pass

    def _write(self, p, call, done, fail, parent):
        """Run the change call(pin) once on a worker; for a print server's
        printer with its PIN: the remembered one, else asked (if the server
        takes changes at all), and asked again (the remembered one
        forgotten) when the server finds it wrong. Nothing is sent again
        without the user. fail(None): the user cancelled."""
        if not p.get("remote"):
            submit(lambda: call(None), done, fail)
            return
        host = p["remote"]["host"]

        def send(pin, remember):
            def work():
                try:
                    return call(pin), None
                except remote.Refused as e:
                    if e.code not in ("pin_wrong", "pin_required"):
                        raise
                    return None, e
            submit(work, lambda r: answered(pin, remember, *r), fail)

        def gone():  # its dialog was closed meanwhile
            return parent is not self and not (shiboken6.isValid(parent) and
                                               parent.isVisible())

        def answered(pin, remember, result, refused):
            if refused is None:
                if remember:
                    self._set_pin(host, pin)
                done(result)
                return
            self._set_pin(host, None)
            if gone():
                fail(str(refused))
                return
            ask(_("Wrong PIN.") if refused.code == "pin_wrong" else None)

        def ask(problem):
            got = PinDialog.ask(parent, host, problem)
            if got is None:
                fail(None)
            else:
                send(*got)

        def checked(hello):
            if not hello.get("writes"):  # no PIN set there, or disabled
                fail(hello.get("writes_note") or _(
                "Changes need a PIN on the print server: run server-setup.sh "
                "--pin there."))
            elif gone():
                fail(None)
            else:
                ask(None)

        pin = self._pins().get(host)
        if pin:
            send(pin, False)
        else:  # first whether a PIN would do anything there
            submit(remote.StatusService(host).hello, checked, fail)

    # --------------------------------------------------------- discovery

    def discover(self):
        def work():
            err = None
            try:
                found = device.list_printers()
            except device.DeviceError as e:
                found, err = [], str(e)
            ok = cupsq.available()
            qs = cupsq.queues() if ok else []
            return found, qs, err, None if ok else cupsq.unavailable_text()
        self.refresh_btn.setEnabled(False)
        submit(work, self._discovered, self._discover_failed)

    def _discover_failed(self, msg):
        self.refresh_btn.setEnabled(True)
        self.error(msg)

    def _discovered(self, result):
        found, qs, err, self.cups_problem = result
        self.refresh_btn.setEnabled(True)
        self.discover_error = err
        if err:
            self.error(err)
        self.queues = qs
        printers = [dict(p, connected=True) for p in found]
        serials = {p.get("serial") for p in printers}
        # Print servers come from the settings and the queues: no network
        # here, so they never hold up or break finding printers on USB.
        servers = self._servers_of(qs)
        keys = {server_key(s) for s in servers}
        bind_loose = len(_loose(qs)) == 1 and \
            len(_unbound(printers, qs)) == 1
        others = []
        for q in qs:  # queues whose printer is not connected
            if q.serial and q.serial in serials:
                continue
            if _server_of(q) in keys:
                continue  # shown as its print server's printer
            if not q.serial and not _network(q) and bind_loose:
                continue  # shown as the one unbound printer's queue
            others.append({"make": "", "model": q.info or q.name,
                           "serial": q.serial, "queue": q.name,
                           "connected": False})
        printers += [self._server_entry(s) for s in servers] + others
        cur = self.current()
        prev = self.select_next or (entry_key(cur) if cur else None)
        self.select_next = None
        self.printers = printers
        self.selector.blockSignals(True)
        self.selector.clear()
        for p in printers:
            label = ("%s %s" % (p.get("make", ""), p.get("model", "?"))).strip()
            if p.get("remote"):
                label = server_label(p["remote"], servers)
            elif p.get("serial"):
                label += _("  (serial %s)") % p["serial"]
            if not p.get("connected"):
                label += _(" — not connected")
            self.selector.addItem(dot_icon("#2e7d32" if p.get("connected")
                                           else "#9e9e9e"), label)
        self.selector.blockSignals(False)
        idx = 0
        if prev:  # same entry, else the same printer on USB
            keys = [entry_key(p) for p in printers]
            idx = keys.index(prev) if prev in keys else next(
                (i for i, p in enumerate(printers) if prev[0] and
                 not p.get("remote") and p.get("serial") == prev[0]), 0)
        if printers:
            self.selector.setCurrentIndex(idx)
        # Their scanners, through saned, without editing SANE's net.conf.
        self.scan_panel.set_net_hosts(dict.fromkeys(s["host"]
                                                    for s in servers))
        # Refresh asks a print server's status service again at once (here,
        # not in discover(): an answer on its way there is older).
        self.missing.clear()
        self.asking.clear()
        self.refresh()

    # ----------------------------------------------------------- refresh

    def refresh(self):
        """Selection changed (or rediscovered): drop everything shown."""
        self.gen += 1
        self.busy = None
        self.last_status = None
        self._show_offline(_("Reading printer status…"))
        fill(self.joblog_table, [])
        self.refresh_status()
        self.refresh_queue()
        self._load_defaults()
        if self.tabs.currentWidget() is self.joblog_page:
            self.refresh_joblog()
        if self.tabs.currentWidget() is self.info_page:
            self.refresh_info()
        if self.scan_panel.scanning() and (self.current() or {}).get(
                "connected"):
            self.banner.show_status("busy", _("Scanning…"))
        self.scan_panel.set_printer(self.current())
        self.print_panel.set_printer(self.current(), self.current_queue(),
                                     self.cups_problem)

    def _tick(self):
        self.refresh_status()
        if self.queue_busy:
            return
        self.queue_busy = True

        def work():  # cups.Connection() can block: keep it off the GUI thread
            if cupsq.available():
                return cupsq.queues(), None
            return [], cupsq.unavailable_text()

        def done(result):
            self.queue_busy = False
            self.queues, self.cups_problem = result
            self.refresh_queue()
            q = self.current_queue()
            self.print_panel.set_printer(self.current(), q, self.cups_problem)
            sig = (q.name, q.uses_new_driver) if q else None
            if sig != self.queue_sig:  # queue appeared/changed driver
                self._load_defaults()

        def fail(m):
            self.queue_busy = False
            self.error(m)
        submit(work, done, fail)

    def _tab_changed(self, index):
        page = self.tabs.widget(index)
        if page is self.joblog_page:
            self.refresh_joblog()
        elif page is self.info_page:
            self.refresh_info()
        elif page is self.scan_panel:
            self.scan_panel.activate()
        elif page is self.print_panel:
            self.print_panel.activate()

    def _scan_busy(self, busy):
        """No printer queries while the scanner runs (the firmware may well
        handle both, but there is no need to find out during a scan)."""
        if self.quitting:
            return
        self.print_panel.scan_changed()  # no printing there meanwhile
        if busy:
            self.banner.show_status("busy", _("Scanning…"))
            return
        self.refresh_status()
        if self.tabs.currentWidget() is self.joblog_page:
            self.refresh_joblog()
        elif self.tabs.currentWidget() is self.info_page:
            self.refresh_info()

    def _scans_on(self, p, dev):
        """SANE device `dev` is the scanner of printer entry `p`: through
        its print server's saned, or the USB printer's own scanner (a local
        Ricoh scanner when it cannot be told which printer it is)."""
        dev = dev or ""
        host = scanner.split_net(dev)[0]
        if p.get("remote"):
            return scanner.same_host(host, p["remote"]["host"])
        if host or not p.get("connected"):
            return False
        sp = self.scan_panel
        i = scanner.match_printer(sp.scanners or [], p)
        if i is not None:
            return sp.scanners[i]["name"] == dev
        return scanner.is_ricoh2(dev)

    def scanning_on(self, p):
        """This app's Scan tab scans on printer entry `p` now."""
        sp = self.scan_panel
        return bool(p) and sp.scanning() and self._scans_on(p, sp.scan_device)

    def printing_on(self, dev):
        """The Print tab prepares or sends a job for the printer whose
        scanner SANE device `dev` is."""
        p = self.print_panel.printing_to()
        return bool(p) and bool(dev) and self._scans_on(p, dev)

    def open_files(self, paths):
        """`ricoh-monitor FILE...`: the Print tab with the files."""
        self.tabs.setCurrentWidget(self.print_panel)
        self.print_panel.open_paths(paths)

    def quitting_now(self):
        """aboutToQuit: stop polling, then end a scan, a save or a print
        job cleanly."""
        self.quitting = True
        self.timer.stop()
        remote.abort()  # a print server's answer is not waited for
        # The print job first: the scan's end below may wait for workers,
        # and a job rendering meanwhile would then go to CUPS.
        self.print_panel.shutdown(wait=False)
        self.scan_panel.shutdown()
        self.print_panel.shutdown()

    def _wait_for_scan(self, title):
        if self.scan_panel.scanning():
            QMessageBox.information(self, title,
                                    _("Wait until the scan has finished."))
            return True
        return False

    def _show_offline(self, title, detail="", severity="offline"):
        """Clear per-printer values (title None: just clear)."""
        if title is not None:
            self.banner.show_status(severity, title, detail)
        self.toner.show_toner(None)
        self.paper_size.setText("—")
        self.paper_type.setText("—")
        self.counter_total.setText("—")
        if self.tray and title is not None:
            self.tray.setIcon(dot_icon(SEVERITY_COLORS[severity], 32))
            self.tray.setToolTip("%s: %s" % (self.selector.currentText() or
                                             _("Printer"), title))

    def refresh_status(self):
        p = self.current()
        if not p:
            if self.discover_error:
                self._show_offline(_("Cannot look for printers"),
                                   self.discover_error)
            else:
                self._show_offline(_("No printer found"), _(
                "Connect the printer by USB and switch it on, then press "
                "Refresh, or print through a print server (Print server…)."))
            return
        if not p.get("connected"):
            self.last_status = None
            if self.discover_error:
                self._show_offline(_("Cannot look for printers"),
                                   self.discover_error)
            else:
                self._show_offline(_("Printer not connected"), _(
                "Check that the printer is switched on and the USB cable is "
                "connected."))
            return
        if self.scan_panel.scanning():
            return
        if p.get("remote"):
            self._refresh_server(p)
            return
        serial = p.get("serial")
        if self.busy == serial:
            return
        self.busy = serial
        gen = self.gen
        submit(lambda: device.status(serial),
               lambda st: self._show_status(st, gen),
               lambda m: self._status_failed(m, gen))

    def _status_failed(self, msg, gen):
        if not self._fresh(gen):
            return
        self.busy = None
        if self.scan_panel.scanning():
            return  # keep _("Scanning…"); polled again when the scan ends
        self.last_status = None
        self._show_offline(_("Cannot read printer status"), msg)

    def _refresh_server(self, p):
        """A print server's printer: its status service's reading, which it
        caches (so asking every few seconds costs the printer nothing)."""
        host = p["remote"]["host"]
        note = self._missing(p)
        if note:
            self._show_queue_state(note)
            return
        if host in self.asking:
            return  # one request at a time: a slow server holds one thread
        token = self.asking[host] = object()

        def work():
            try:
                return remote.StatusService(host).state()
            except remote.RemoteError as e:
                return e
        submit(work, lambda r: self._server_status(host, token, r),
               lambda m: self._server_status(host, token,
                                             remote.RemoteError(m)))

    def _server_status(self, host, token, state):
        """The print server at `host` answered: shown while one of its
        queues is selected (its status service has the one printer)."""
        if self.asking.get(host) is not token:
            return  # Refresh asked again
        del self.asking[host]
        p = self.current()
        if not p or (p.get("remote") or {}).get("host") != host or \
                self.scan_panel.scanning():
            return  # another printer is selected now
        if isinstance(state, remote.Unavailable):
            # an older print server, or the service is off
            self.missing[host] = (str(state), time.monotonic())
            self._show_queue_state(str(state))
            return
        if isinstance(state, remote.Refused):  # it answered, not with this
            self._show_queue_state(str(state))
            return
        if isinstance(state, remote.RemoteError):
            self.last_status = None
            self._show_offline(_("Cannot reach the print server"), str(state))
            return
        s = p["remote"]
        self.missing.pop(host, None)
        busy = state.get("busy")
        st = state.get("status")
        lines = [_BUSY_LINE.get(busy), _("Through the print server at %s")
                 % remote.address_of(host, s["port"])]
        if not isinstance(st, dict) or not st or "error" in st:
            self.last_status = None
            error = st.get("error") if isinstance(st, dict) else None
            self._show_offline(
                _BUSY_TITLE.get(busy, _("Cannot read printer status")),
                "\n".join(filter(None, [error] + lines)),
                "busy" if busy in _BUSY_TITLE else "offline")
            return
        detail = "\n".join(filter(None, [printer_text(st.get("detail", ""))] + lines))
        self._show_status(dict(st, detail=detail), self.gen)

    def _show_queue_state(self, note):
        """No live status from the print server: the state of the local
        queue that prints to it, which CUPS's ipp backend fills in from the
        server's queue while it sends a job."""
        self.last_status = None
        q = self.current_queue()
        if q is None:
            self._show_offline(_("No live status"), note + "\n" + _(
                "No printer on this computer prints to it: add it with Print "
                "server…."))
            return
        sev, title, lines = queue_status(q)
        self._show_offline(title, "\n".join(lines + [note]), sev)
        level = q.marker_levels[0] if q.marker_levels else -1
        if isinstance(level, int) and level >= 0:
            def has(what):
                return any(r.startswith(what) for r in q.reasons)
            self.toner.show_toner({"percent": level, "state": (
                "empty" if has("toner-empty") else
                "low" if has("toner-low") else "ok")})

    def _show_status(self, st, gen):
        if not self._fresh(gen):
            return
        self.busy = None
        if self.scan_panel.scanning():
            return  # a reply from before the scan: polled again afterwards
        sev = st.get("severity", "info")
        title = printer_text(st.get("title", "?"))
        detail = printer_text(st.get("detail", ""))
        self.banner.show_status(sev, title, detail)
        # The printer waits for the stack to be turned over without an error
        # light, which is easy to miss: bring the instructions to the front.
        flip = st.get("code") == 102036
        if flip and not self.flip_shown:
            self.tabs.setCurrentWidget(self.status_page)
            self.showNormal()
            self.raise_()
            self.activateWindow()
        self.flip_shown = flip
        self.toner.show_toner(st.get("toner"))
        paper = st.get("paper") or {}
        self.paper_size.setText(printer_text(paper.get("size", "")) or "—")
        self.paper_type.setText(printer_text(paper.get("type", "")) or "—")
        counters = st.get("counters") or {}
        total = counters.get("total")
        self.counter_total.setText("—" if total is None else str(total))
        if self.tray:
            self.tray.setIcon(dot_icon(SEVERITY_COLORS.get(sev, "#616161"), 32))
            self.tray.setToolTip("%s: %s" % (self.selector.currentText(),
                                             title))
            prev = self.last_status
            if prev and prev.get("code") != st.get("code") and \
                    sev in ("warning", "error", "service"):
                self.tray.showMessage(title,
                                      detail.replace("\\n", " "),
                                      QSystemTrayIcon.Warning, 8000)
        self.last_status = st

    def refresh_queue(self):
        q = self.current_queue()
        gen = self.gen
        if q is None:
            self.queue_name.setText(_("No CUPS queue for this printer"))
            self.queue_state.setText("—")
            self.queue_driver.setText("—")
            self.pause_btn.setEnabled(False)
            fill(self.jobs_table, [])
            fill(self.done_table, [])
            return
        self.pause_btn.setEnabled(not self.toggling)
        self.queue_name.setText(q.name + (_(" (default)") if q.is_default else ""))
        reasons = ", ".join(q.reasons)
        self.queue_state.setText(q.state_text + (" — " + reasons if reasons
                                                 else ""))
        self.pause_btn.setText(_("Resume") if q.state == 5 else _("Pause"))
        if q.uses_new_driver:
            self.queue_driver.setText(q.make_model)
        else:
            self.queue_driver.setText(
                _("Old driver: ") + q.make_model,
                _("%s\nReinstall the queue with the ricoh-sp1xx PPD to get all "
                  "options.") % q.make_model)

        def work():
            return (cupsq.jobs(q.name), cupsq.jobs(q.name, "completed", 20))
        submit(work, lambda r: self._show_jobs(r, gen, q.name), self.error)

    def _show_jobs(self, result, gen, queue=None):
        if not self._fresh(gen):
            return
        active, done = result
        if queue:  # the Print tab's job stays cancellable while listed
            self.print_panel.jobs_listed(queue, {j.get("job-id")
                                                 for j in active})
        rows = [(j["job-id"], j.get("job-name", ""),
                 j.get("job-originating-user-name", ""),
                 cupsq.JOB_STATES.get(j.get("job-state"), "?"))
                for j in active]
        fill(self.jobs_table, rows)
        rows = [(j["job-id"], j.get("job-name", ""),
                 j.get("job-originating-user-name", ""),
                 cupsq.JOB_STATES.get(j.get("job-state"), "?"))
                for j in done]
        fill(self.done_table, rows)

    def refresh_joblog(self):
        p = self.current()
        gen = self.gen
        self.refresh_queue()
        if not p or not p.get("connected"):
            fill(self.joblog_table, [])
            return
        if self.scan_panel.scanning():
            self.statusBar().showMessage(
                _("The printer's job log is read after the scan."), 5000)
            return
        if p.get("remote") and self._missing(p):
            fill(self.joblog_table, [])
            self.error(self._missing(p))
            return
        submit(self.source(p).joblog,
               lambda log: self._show_joblog(log, gen), self.error)

    def _show_joblog(self, log, gen):
        if not self._fresh(gen):
            return
        rows = [(e.get("number"), e.get("user"), e.get("file"),
                 e.get("pages"), e.get("date"), printer_text(e.get("status", "")))
                for e in (log or {}).get("jobs", [])]
        fill(self.joblog_table, rows)

    def _info_rows(self, p, rows=()):
        """System Info: a print server's own lines first, then `rows`."""
        for form in (self.info_form, self.counters_form):
            while form.rowCount():
                form.removeRow(0)
        s = (p or {}).get("remote")
        if s:
            q = self.current_queue()
            rows = [(_("Print server"), remote.address_of(s["host"], s["port"])),
                    (_("Queue there"), s["queue"]),
                    (_("Printer here"), q.name if q else
                     _("none: add it with Print server…"))] + list(rows)
        for label, value in rows:
            v = QLabel(str(value))
            v.setTextInteractionFlags(Qt.TextSelectableByMouse)
            self.info_form.addRow(printer_text(label) + ":", v)

    def refresh_info(self):
        p = self.current()
        gen = self.gen
        self._info_rows(p)
        if not p or not p.get("connected"):
            self.info_form.addRow(QLabel(_("Printer not connected.")))
            return
        if self.scan_panel.scanning():
            self.info_form.addRow(QLabel(_("Read after the scan.")))
            return
        if p.get("remote") and self._missing(p):
            note = QLabel(self._missing(p))
            note.setWordWrap(True)
            self.info_form.addRow(note)
            return
        src = self.source(p)

        def work():
            info = src.info()
            try:
                counters = src.counters()
            except device.DeviceError as e:
                counters = {"error": str(e)}
            return info, counters
        submit(work, lambda r: self._show_info(r, gen, p), self.error)

    def _show_info(self, result, gen, p):
        if not self._fresh(gen):
            return
        info, counters = result
        info = info or {}
        if p.get("remote"):  # the printer's serial, now it is known
            self.server_info[p["remote"]["host"]] = info
            p["serial"] = info.get("serial") or ""
        self._info_rows(p, info.get("fields", []))
        for c in counters.get("counters", []):
            self.counters_form.addRow("%s:" % printer_text(c.get("label", "")),
                                      QLabel(str(c.get("value"))))
        if counters.get("error"):
            self.counters_form.addRow(QLabel(counters["error"]))

    # ----------------------------------------------------------- actions

    def toggle_queue(self):
        q = self.current_queue()
        if q is None:
            return
        name = q.name
        # Do what the button said (both commands are idempotent).
        resume = self.pause_btn.text() == _("Resume")
        tool = "cupsenable" if resume else "cupsdisable"
        self.toggling = True
        self.pause_btn.setEnabled(False)

        def work():
            import shutil
            import subprocess
            exe = (shutil.which(tool) or
                   shutil.which(tool, path="/usr/sbin:/sbin") or tool)
            try:
                r = subprocess.run([exe, name], capture_output=True, text=True,
                                   stdin=subprocess.DEVNULL, timeout=30,
                                   start_new_session=True)
            except (OSError, subprocess.TimeoutExpired) as e:
                return str(e)
            if r.returncode != 0:
                return (r.stderr.strip() or _(
                    "Not permitted. You may need to be in the printer "
                    "administration group."))
            return None

        def done(err):
            self.toggling = False
            self.pause_btn.setEnabled(True)
            if err:
                QMessageBox.warning(self, _("Print queue"), err)
            self._tick()
        submit(work, done, lambda m: done(m))

    def cancel_job(self):
        row = self.jobs_table.currentRow()
        if row < 0:
            return
        job = int(self.jobs_table.item(row, 0).text())
        try:
            cupsq.cancel_job(job)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, _("Cancel job"), str(e))
        self.refresh_queue()

    def print_report(self):
        if self.reporting or self._wait_for_scan(_("Print")):
            return  # a second click would print it twice
        p = self.current()
        if not p or not p.get("connected"):
            QMessageBox.information(self, _("Print"), _("Connect the printer first."))
            return
        if p.get("remote") and self._missing(p):
            QMessageBox.warning(self, _("Print"), self._missing(p))
            return
        kind = self.report_kind.currentData()
        text = self.report_kind.currentText()
        src = self.source(p)
        self.reporting = True
        self.report_btn.setEnabled(False)

        def ended(message, warn):
            self.reporting = False
            self.report_btn.setEnabled(True)
            if warn and message:
                QMessageBox.warning(self, _("Print"), message)
            elif message:
                self.statusBar().showMessage(message, 8000)
        self._write(p, lambda pin: src.report(kind, pin),
                    lambda r: ended(_("%s sent to the printer.") % text, False),
                    lambda m: ended(m, True), self)

    def open_config(self):
        if self._wait_for_scan(_("Printer Configuration")):
            return
        p = self.current()
        if not p or not p.get("connected"):
            QMessageBox.information(self, _("Printer Configuration"),
                                    _("Connect the printer first."))
            return
        src = self.source(p)
        submit(src.config, lambda r: self._config_loaded(r, p, src),
               lambda m: QMessageBox.warning(self, _("Printer Configuration"), m))

    def _config_loaded(self, result, p, src):
        schema, values, note = result
        dlg = ConfigDialog(self, schema, values.get("values", {}),
                           p.get("model", ""), note)
        if p.get("remote"):
            dlg.setWindowTitle(_("Printer Configuration (print server)"))

        def apply(close):
            changes = dlg.changed_values()
            if not changes:
                if close:
                    dlg.accept()
                return
            dlg.set_busy(True)

            def done(_result):
                self.statusBar().showMessage(_("Printer settings updated."), 6000)
                if not shiboken6.isValid(dlg):
                    return
                dlg.set_busy(False)
                dlg.initial.update(changes)
                if close:
                    dlg.accept()
                self.refresh_status()

            def fail(m):  # m None: the PIN was not given
                alive = shiboken6.isValid(dlg) and dlg.isVisible()
                if alive:
                    dlg.set_busy(False)
                if m:
                    QMessageBox.warning(dlg if alive else self,
                                        _("Printer Configuration"), m)
            self._write(p, lambda pin: src.set(changes, pin), done, fail, dlg)
        dlg.ok_clicked.connect(lambda: apply(True))
        dlg.apply_clicked.connect(lambda: apply(False))
        dlg.exec()
        dlg.deleteLater()

    # --------------------------------------------------------- defaults

    def _load_defaults(self):
        q = self.current_queue()
        gen = self.gen
        self.defaults_queue = None
        self.defaults_save.setEnabled(False)
        while self.defaults_form.rowCount():
            self.defaults_form.removeRow(0)
        self.defaults_widgets = {}
        self.queue_sig = (q.name, q.uses_new_driver) if q else None
        if q is None:
            self.defaults_note.setText(_("No CUPS queue for this printer."))
            return

        def work():
            return cupsq.ppd_choices(q.name), cupsq.user_defaults(q.name)
        submit(work, lambda r: self._show_defaults(q, r, gen),
               lambda m: self.error(m) if self._fresh(gen) else None)

    def _show_defaults(self, q, result, gen):
        if not self._fresh(gen):
            return
        choices, current = result
        while self.defaults_form.rowCount():
            self.defaults_form.removeRow(0)
        self.defaults_widgets = {}
        for key in cupsq.DRIVER_OPTIONS:
            if key not in choices:
                continue
            label, opts, default = choices[key]
            box = QComboBox()
            for value, text in opts:
                box.addItem(text, value)
            sel = current.get(key, default)
            i = box.findData(sel)
            box.setCurrentIndex(i if i >= 0 else 0)
            self.defaults_widgets[key] = box
            self.defaults_form.addRow(label + ":", box)
        if not q.uses_new_driver:
            self.defaults_note.setText(_(
                "This queue uses an older driver, so only its basic options "
                "are shown. Install the ricoh-sp1xx PPD to get toner saving, "
                "density, halftone and manual duplex options."))
        else:
            self.defaults_note.setText(_("Queue: %s") % q.name)
        self.defaults_queue = q.name  # Save writes to the queue shown here
        self.queue_sig = (q.name, q.uses_new_driver)
        self.defaults_save.setEnabled(bool(self.defaults_widgets))

    def save_defaults(self):
        name = self.defaults_queue
        if not name:
            return
        values = {k: w.currentData() for k, w in self.defaults_widgets.items()}
        try:
            cupsq.set_user_defaults(name, values)
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, _("Print defaults"), str(e))
            return
        self.statusBar().showMessage(_("Defaults saved for %s.") % name, 6000)

    def closeEvent(self, event):
        if self.tray and self.tray.isVisible() and \
                getattr(self, "minimize_to_tray", False):
            self.hide()
            event.ignore()
        else:
            event.accept()


def file_args(args):
    """The files named on the command line (after Qt took its options):
    paths or file: URLs (of this computer); "--" ends the options."""
    files, options = [], True
    for a in args:
        if options and a == "--":
            options = False
        elif options and a.startswith("-"):
            continue  # an option this program does not have
        elif a.startswith("file:"):
            files.append(printpanel.local_file(a))
        else:
            files.append(os.path.abspath(a))
    return [f for f in files if f]


def qt_argv(argv):
    """`argv` for QApplication: PySide crashes on an argument that is not
    UTF-8 (a file name: Python keeps its bytes as surrogates), so their
    stray bytes are replaced."""
    return [a.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
            for a in argv]


def kept_args(argv, safe, remaining):
    """The arguments of `argv` that Qt left (`remaining`, of `safe` =
    qt_argv(argv)): Qt only takes its own options out, so the others come
    in the same order."""
    out, i = [], 0
    for a, s in zip(argv, safe):
        if i < len(remaining) and remaining[i] == s:
            out.append(a)
            i += 1
    return out if i == len(remaining) else list(remaining)


def main(argv=None):
    argv = list(argv or sys.argv)
    safe = qt_argv(argv)
    app = QApplication(safe)
    app.setApplicationName("Ricoh SP 1xx Monitor")
    app.setDesktopFileName("ricoh-monitor")
    qt_translator = QTranslator(app)
    if qt_translator.load(QLocale(), "qtbase", "_",
                          QLibraryInfo.path(QLibraryInfo.TranslationsPath)):
        app.installTranslator(qt_translator)
    # ricoh-monitor FILE...: print
    files = file_args(kept_args(argv, safe, app.arguments())[1:])
    win = MainWindow()
    app.aboutToQuit.connect(win.quitting_now)
    win.show()
    if files:
        win.open_files(files)
    shot = os.environ.get("RICOH_MONITOR_SCREENSHOT")
    if shot:  # testing aid: save a screenshot of each tab, then quit
        delay = int(os.environ.get("RICOH_MONITOR_DELAY", "3000"))

        def capture(i):
            if i > 0:
                win.grab().save(shot.replace(".png", "-%d.png" % (i - 1)))
            if i >= win.tabs.count():
                QThreadPool.globalInstance().waitForDone(10000)
                app.quit()
                return
            win.tabs.setCurrentIndex(i)
            QTimer.singleShot(delay, lambda: capture(i + 1))
        QTimer.singleShot(delay, lambda: capture(0))
    return app.exec()
