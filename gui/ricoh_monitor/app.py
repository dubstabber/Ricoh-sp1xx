"""Ricoh SP 1xx Monitor — Linux replacement for Smart Organizing Monitor."""
import os
import sys
import traceback

import shiboken6

from PySide6.QtCore import (QObject, QRunnable, QSize, Qt, QThreadPool,
                            QTimer, Signal, Slot)
from PySide6.QtGui import QAction, QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox,
                               QComboBox, QDialog, QDialogButtonBox,
                               QFormLayout, QFrame, QGridLayout, QGroupBox,
                               QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QMainWindow,
                               QMenu, QMessageBox, QProgressBar, QPushButton,
                               QSizePolicy, QSpinBox, QStyle, QSystemTrayIcon,
                               QTableWidget,
                               QTableWidgetItem, QTabWidget, QVBoxLayout,
                               QWidget)

from . import __version__, cupsq, device, scanpanel

REFRESH_MS = 5000

SEVERITY_COLORS = {
    "ok": "#2e7d32",
    "busy": "#1565c0",
    "info": "#1565c0",
    "warning": "#ef6c00",
    "error": "#c62828",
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
        text = toner.get("text", "") if toner else ""
        if pct is None or pct < 0:
            self.bar.setValue(0)
            self.bar.setFormat({"empty": "Empty", "low": "Almost empty"}
                               .get(state, "Unknown"))
        else:
            self.bar.setValue(pct)
            self.bar.setFormat(text or "%d %%" % pct)
        color = {"empty": "#c62828", "low": "#ef6c00"}.get(state, "#757575")
        self.bar.setStyleSheet(
            "QProgressBar { text-align: center; font-weight: bold; }"
            "QProgressBar::chunk { background-color: %s; }" % color)
        self.note.setText({"low": "Prepare a new print cartridge.",
                           "empty": "Replace the print cartridge."}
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
    """Connected entries that no queue names by serial."""
    return [p for p in printers if p.get("connected") and
            not any(q.serial and q.serial == p.get("serial") for q in queues)]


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

    def __init__(self, parent, schema, values, model):
        super().__init__(parent)
        self.setWindowTitle("Printer Configuration")
        self.schema = schema
        self.widgets = {}
        self.writable = schema.get("writes_enabled", False)
        cls = model_class(model)
        tabs = QTabWidget()
        groups = {}
        for s in schema.get("settings", []):
            if s.get("models") and cls not in s["models"]:
                continue
            groups.setdefault(s.get("group", "General"), []).append(s)
        for group, items in groups.items():
            page = QWidget()
            form = QFormLayout(page)
            for s in items:
                w = self._widget(s, values.get(s["name"]))
                if w is None:
                    continue
                self.widgets[s["name"]] = (s, w)
                label = s.get("label", s["name"])
                if s.get("unit"):
                    label += " (%s)" % s["unit"]
                form.addRow(label + ":", w)
                if s.get("help"):
                    hint = QLabel(s["help"])
                    hint.setWordWrap(True)
                    hint.setStyleSheet("color: palette(mid)")
                    form.addRow("", hint)
            tabs.addTab(page, group)
        if not groups:
            tabs.addTab(QLabel("No settings are available for this model."),
                        "Settings")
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
        if not self.writable:
            note = QLabel("Read-only: writing to the printer is disabled "
                          "(RICOH_DISABLE_WRITES=1). Use the printer's panel "
                          "to change settings.")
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
                w.addItem(label, v)
            idx = w.findData(value)
            if idx < 0 and value is not None:
                w.addItem("Unknown (%s)" % value, value)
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
# Main window


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Ricoh SP 1xx Monitor")
        self.setWindowIcon(QApplication.style().standardIcon(
            QStyle.SP_ComputerIcon))
        self.printers = []
        self.queues = []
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

        central = QWidget()
        root = QVBoxLayout(central)
        top = QHBoxLayout()
        top.addWidget(QLabel("Printer:"))
        self.selector = QComboBox()
        self.selector.setMinimumWidth(320)
        self.selector.currentIndexChanged.connect(self.refresh)
        top.addWidget(self.selector, 1)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.discover)
        top.addWidget(self.refresh_btn)
        root.addLayout(top)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._status_tab(), "Status")
        self.tabs.addTab(self._joblog_tab(), "Job Log")
        self.tabs.addTab(self._usertool_tab(), "User Tool")
        self.tabs.addTab(self._defaults_tab(), "Print Defaults")
        self.tabs.addTab(self._info_tab(), "System Info")
        self.scan_panel = scanpanel.ScanPanel()
        self.scan_panel.busy_changed.connect(self._scan_busy)
        self.tabs.addTab(self.scan_panel, "Scan")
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
        toner_box = QGroupBox("Toner")
        tl = QVBoxLayout(toner_box)
        self.toner = TonerGauge()
        tl.addWidget(self.toner)
        grid.addWidget(toner_box, 0, 0)
        paper_box = QGroupBox("Paper (tray setting)")
        pf = QFormLayout(paper_box)
        self.paper_size = QLabel("—")
        self.paper_type = QLabel("—")
        pf.addRow("Paper size:", self.paper_size)
        pf.addRow("Paper type:", self.paper_type)
        grid.addWidget(paper_box, 0, 1)
        counter_box = QGroupBox("Counter")
        cf = QFormLayout(counter_box)
        self.counter_total = QLabel("—")
        cf.addRow("Total:", self.counter_total)
        grid.addWidget(counter_box, 1, 0)
        queue_box = QGroupBox("Print queue (CUPS)")
        qf = QFormLayout(queue_box)
        self.queue_name = ElidedLabel("—")
        self.queue_state = ElidedLabel("—")
        self.queue_driver = ElidedLabel("—")
        qbtn = QHBoxLayout()
        self.pause_btn = QPushButton("Pause")
        self.pause_btn.clicked.connect(self.toggle_queue)
        qbtn.addWidget(self.pause_btn)
        qbtn.addStretch(1)
        qf.addRow("Queue:", self.queue_name)
        qf.addRow("State:", self.queue_state)
        qf.addRow("Driver:", self.queue_driver)
        qf.addRow(qbtn)
        grid.addWidget(queue_box, 1, 1)
        lay.addLayout(grid)
        lay.addWidget(QLabel("Active jobs:"))
        self.jobs_table = table(["Job", "Name", "User", "State"])
        lay.addWidget(self.jobs_table, 1)
        jb = QHBoxLayout()
        cancel = QPushButton("Cancel selected job")
        cancel.clicked.connect(self.cancel_job)
        jb.addStretch(1)
        jb.addWidget(cancel)
        lay.addLayout(jb)
        return w

    def _joblog_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.addWidget(QLabel("Print log stored in the printer:"))
        self.joblog_table = table(["No.", "User Name", "File Name", "Page(s)",
                                   "Start Date", "Status"])
        lay.addWidget(self.joblog_table, 2)
        lay.addWidget(QLabel("Recently completed CUPS jobs:"))
        self.done_table = table(["Job", "Name", "User", "State"])
        lay.addWidget(self.done_table, 1)
        b = QPushButton("Refresh log")
        b.clicked.connect(self.refresh_joblog)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(b)
        lay.addLayout(row)
        return w

    def _usertool_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lists = QGroupBox("List / Test Print")
        ll = QHBoxLayout(lists)
        self.report_kind = QComboBox()
        self.report_kind.addItem("Test Page", "test")
        self.report_kind.addItem("Configuration Page", "config")
        ll.addWidget(QLabel("List / Test:"))
        ll.addWidget(self.report_kind, 1)
        pr = QPushButton("Print")
        pr.clicked.connect(self.print_report)
        ll.addWidget(pr)
        lay.addWidget(lists)

        conf = QGroupBox("Printer Configuration")
        cl = QVBoxLayout(conf)
        cl.addWidget(QLabel(
            "Settings stored in the printer: energy saver, tray paper size "
            "and type, I/O timeout, copy and registration settings."))
        b = QPushButton("Printer Configuration…")
        b.clicked.connect(self.open_config)
        row = QHBoxLayout()
        row.addWidget(b)
        row.addStretch(1)
        cl.addLayout(row)
        lay.addWidget(conf)

        dup = QGroupBox("Two-sided printing")
        dl = QVBoxLayout(dup)
        txt = QLabel(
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
            "(Page Set: even, one-sided).")
        txt.setWordWrap(True)
        dl.addWidget(txt)
        lay.addWidget(dup)
        lay.addStretch(1)
        return w

    def _defaults_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        intro = QLabel("Your default print settings for the selected queue "
                       "(saved with lpoptions; applications can still "
                       "override them).")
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
        self.defaults_save = QPushButton("Save defaults")
        self.defaults_save.clicked.connect(self.save_defaults)
        row.addWidget(self.defaults_save)
        lay.addLayout(row)
        lay.addStretch(1)
        return w

    def _info_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        box = QGroupBox("System Information")
        self.info_form = QFormLayout(box)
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
        show = QAction("Show", self)
        show.triggered.connect(self.showNormal)
        quit_ = QAction("Quit", self)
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
        serial = p.get("serial")
        if p.get("queue"):  # an entry made for a specific queue
            for q in self.queues:
                if q.name == p["queue"]:
                    return q
            return None
        for q in self.queues:
            if serial and q.serial == serial:
                return q
        # A queue whose URI names no printer stands in only for the single
        # connected printer that has no queue of its own.
        loose = [q for q in self.queues if not q.serial]
        unbound = _unbound(self.printers, self.queues)
        if len(loose) == 1 and len(unbound) == 1 and unbound[0] is p:
            return loose[0]
        return None

    def error(self, message):
        self.statusBar().showMessage(message, 10000)

    def _fresh(self, gen):
        return gen == self.gen

    # --------------------------------------------------------- discovery

    def discover(self):
        def work():
            err = None
            try:
                found = device.list_printers()
            except device.DeviceError as e:
                found, err = [], str(e)
            qs = cupsq.queues() if cupsq.available() else []
            return found, qs, err
        self.refresh_btn.setEnabled(False)
        submit(work, self._discovered, self._discover_failed)

    def _discover_failed(self, msg):
        self.refresh_btn.setEnabled(True)
        self.error(msg)

    def _discovered(self, result):
        found, qs, err = result
        self.refresh_btn.setEnabled(True)
        self.discover_error = err
        if err:
            self.error(err)
        self.queues = qs
        printers = [dict(p, connected=True) for p in found]
        serials = {p.get("serial") for p in printers}
        loose = [q for q in qs if not q.serial]
        bind_loose = len(loose) == 1 and len(_unbound(printers, qs)) == 1
        for q in qs:  # queues whose printer is not connected
            if q.serial and q.serial in serials:
                continue
            if not q.serial and bind_loose:
                continue  # shown as the one unbound printer's queue
            printers.append({"make": "", "model": q.info or q.name,
                             "serial": q.serial, "queue": q.name,
                             "connected": False})
        cur = self.current()
        prev = (cur.get("serial"), cur.get("queue")) if cur else None
        self.printers = printers
        self.selector.blockSignals(True)
        self.selector.clear()
        for p in printers:
            label = ("%s %s" % (p.get("make", ""), p.get("model", "?"))).strip()
            if p.get("serial"):
                label += "  (serial %s)" % p["serial"]
            if not p.get("connected"):
                label += " — not connected"
            self.selector.addItem(dot_icon("#2e7d32" if p.get("connected")
                                           else "#9e9e9e"), label)
        self.selector.blockSignals(False)
        idx = 0
        if prev:  # same entry (serial and queue), else same printer
            idx = next((i for i, p in enumerate(printers)
                        if (p.get("serial"), p.get("queue")) == prev),
                       next((i for i, p in enumerate(printers)
                             if prev[0] and p.get("serial") == prev[0]), 0))
        if printers:
            self.selector.setCurrentIndex(idx)
        self.refresh()

    # ----------------------------------------------------------- refresh

    def refresh(self):
        """Selection changed (or rediscovered): drop everything shown."""
        self.gen += 1
        self.busy = None
        self.last_status = None
        self._show_offline("Reading printer status…")
        fill(self.joblog_table, [])
        self.refresh_status()
        self.refresh_queue()
        self._load_defaults()
        if self.tabs.currentIndex() == 1:
            self.refresh_joblog()
        if self.tabs.currentIndex() == 4:
            self.refresh_info()
        if self.scan_panel.scanning() and (self.current() or {}).get(
                "connected"):
            self.banner.show_status("busy", "Scanning…")
        self.scan_panel.set_printer(self.current())

    def _tick(self):
        self.refresh_status()
        if self.queue_busy:
            return
        self.queue_busy = True

        def work():  # cups.Connection() can block: keep it off the GUI thread
            return cupsq.queues() if cupsq.available() else []

        def done(qs):
            self.queue_busy = False
            self.queues = qs
            self.refresh_queue()
            q = self.current_queue()
            sig = (q.name, q.uses_new_driver) if q else None
            if sig != self.queue_sig:  # queue appeared/changed driver
                self._load_defaults()

        def fail(m):
            self.queue_busy = False
            self.error(m)
        submit(work, done, fail)

    def _tab_changed(self, index):
        if index == 1:
            self.refresh_joblog()
        elif index == 4:
            self.refresh_info()
        elif self.tabs.widget(index) is self.scan_panel:
            self.scan_panel.activate()

    def _scan_busy(self, busy):
        """No printer queries while the scanner runs (the firmware may well
        handle both, but there is no need to find out during a scan)."""
        if self.quitting:
            return
        if busy:
            self.banner.show_status("busy", "Scanning…")
            return
        self.refresh_status()
        if self.tabs.currentIndex() == 1:
            self.refresh_joblog()
        elif self.tabs.currentIndex() == 4:
            self.refresh_info()

    def quitting_now(self):
        """aboutToQuit: stop polling, then end a scan or save cleanly."""
        self.quitting = True
        self.timer.stop()
        self.scan_panel.shutdown()

    def _wait_for_scan(self, title):
        if self.scan_panel.scanning():
            QMessageBox.information(self, title,
                                    "Wait until the scan has finished.")
            return True
        return False

    def _show_offline(self, title, detail=""):
        """Clear per-printer values (title None: just clear)."""
        if title is not None:
            self.banner.show_status("offline", title, detail)
        self.toner.show_toner(None)
        self.paper_size.setText("—")
        self.paper_type.setText("—")
        self.counter_total.setText("—")
        if self.tray and title is not None:
            self.tray.setIcon(dot_icon(SEVERITY_COLORS["offline"], 32))
            self.tray.setToolTip("%s: %s" % (self.selector.currentText() or
                                             "Printer", title))

    def refresh_status(self):
        p = self.current()
        if not p:
            if self.discover_error:
                self._show_offline("Cannot look for printers",
                                   self.discover_error)
            else:
                self._show_offline("No printer found",
                                   "Connect the printer by USB and switch it "
                                   "on, then press Refresh.")
            return
        if not p.get("connected"):
            self.last_status = None
            if self.discover_error:
                self._show_offline("Cannot look for printers",
                                   self.discover_error)
            else:
                self._show_offline("Printer not connected",
                                   "Check that the printer is switched on "
                                   "and the USB cable is connected.")
            return
        if self.scan_panel.scanning():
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
            return  # keep "Scanning…"; polled again when the scan ends
        self.last_status = None
        self._show_offline("Cannot read printer status", msg)

    def _show_status(self, st, gen):
        if not self._fresh(gen):
            return
        self.busy = None
        if self.scan_panel.scanning():
            return  # a reply from before the scan: polled again afterwards
        sev = st.get("severity", "info")
        self.banner.show_status(sev, st.get("title", "?"),
                                st.get("detail", ""))
        # The printer waits for the stack to be turned over without an error
        # light, which is easy to miss: bring the instructions to the front.
        flip = st.get("code") == 102036
        if flip and not self.flip_shown:
            self.tabs.setCurrentIndex(0)
            self.showNormal()
            self.raise_()
            self.activateWindow()
        self.flip_shown = flip
        self.toner.show_toner(st.get("toner"))
        paper = st.get("paper") or {}
        self.paper_size.setText(paper.get("size") or "—")
        self.paper_type.setText(paper.get("type") or "—")
        counters = st.get("counters") or {}
        total = counters.get("total")
        self.counter_total.setText("—" if total is None else str(total))
        if self.tray:
            self.tray.setIcon(dot_icon(SEVERITY_COLORS.get(sev, "#616161"), 32))
            self.tray.setToolTip("%s: %s" % (self.selector.currentText(),
                                             st.get("title", "")))
            prev = self.last_status
            if prev and prev.get("code") != st.get("code") and \
                    sev in ("warning", "error", "service"):
                self.tray.showMessage(st.get("title", "Printer"),
                                      st.get("detail", "").replace("\\n", " "),
                                      QSystemTrayIcon.Warning, 8000)
        self.last_status = st

    def refresh_queue(self):
        q = self.current_queue()
        gen = self.gen
        if q is None:
            self.queue_name.setText("No CUPS queue for this printer")
            self.queue_state.setText("—")
            self.queue_driver.setText("—")
            self.pause_btn.setEnabled(False)
            fill(self.jobs_table, [])
            fill(self.done_table, [])
            return
        self.pause_btn.setEnabled(not self.toggling)
        self.queue_name.setText(q.name + (" (default)" if q.is_default else ""))
        reasons = ", ".join(q.reasons)
        self.queue_state.setText(q.state_text + (" — " + reasons if reasons
                                                 else ""))
        self.pause_btn.setText("Resume" if q.state == 5 else "Pause")
        if q.uses_new_driver:
            self.queue_driver.setText(q.make_model)
        else:
            self.queue_driver.setText(
                "Old driver: " + q.make_model,
                "%s\nReinstall the queue with the ricoh-sp1xx PPD to get all "
                "options." % q.make_model)

        def work():
            return (cupsq.jobs(q.name), cupsq.jobs(q.name, "completed", 20))
        submit(work, lambda r: self._show_jobs(r, gen), self.error)

    def _show_jobs(self, result, gen):
        if not self._fresh(gen):
            return
        active, done = result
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
                "The printer's job log is read after the scan.", 5000)
            return
        serial = p.get("serial")
        submit(lambda: device.job_log(serial),
               lambda log: self._show_joblog(log, gen), self.error)

    def _show_joblog(self, log, gen):
        if not self._fresh(gen):
            return
        rows = [(e.get("number"), e.get("user"), e.get("file"),
                 e.get("pages"), e.get("date"), e.get("status"))
                for e in (log or {}).get("jobs", [])]
        fill(self.joblog_table, rows)

    def refresh_info(self):
        p = self.current()
        gen = self.gen
        while self.info_form.rowCount():
            self.info_form.removeRow(0)
        if not p or not p.get("connected"):
            self.info_form.addRow(QLabel("Printer not connected."))
            return
        if self.scan_panel.scanning():
            self.info_form.addRow(QLabel("Read after the scan."))
            return
        serial = p.get("serial")
        submit(lambda: device.info(serial),
               lambda info: self._show_info(info, gen), self.error)

    def _show_info(self, info, gen):
        if not self._fresh(gen):
            return
        while self.info_form.rowCount():
            self.info_form.removeRow(0)
        for label, value in (info or {}).get("fields", []):
            v = QLabel(str(value))
            v.setTextInteractionFlags(Qt.TextSelectableByMouse)
            self.info_form.addRow(label + ":", v)

    # ----------------------------------------------------------- actions

    def toggle_queue(self):
        q = self.current_queue()
        if q is None:
            return
        name = q.name
        # Do what the button said (both commands are idempotent).
        resume = self.pause_btn.text() == "Resume"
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
                return (r.stderr.strip() or "Not permitted. You may need to "
                        "be in the printer administration group.")
            return None

        def done(err):
            self.toggling = False
            self.pause_btn.setEnabled(True)
            if err:
                QMessageBox.warning(self, "Print queue", err)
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
            QMessageBox.warning(self, "Cancel job", str(e))
        self.refresh_queue()

    def print_report(self):
        if self._wait_for_scan("Print"):
            return
        p = self.current()
        if not p or not p.get("connected"):
            QMessageBox.information(self, "Print", "Connect the printer first.")
            return
        kind = self.report_kind.currentData()
        text = self.report_kind.currentText()
        serial = p.get("serial")
        submit(lambda: device.print_report(kind, serial),
               lambda r: self.statusBar().showMessage(
                   "%s sent to the printer." % text, 8000),
               lambda m: QMessageBox.warning(self, "Print", m))

    def open_config(self):
        if self._wait_for_scan("Printer Configuration"):
            return
        p = self.current()
        if not p or not p.get("connected"):
            QMessageBox.information(self, "Printer Configuration",
                                    "Connect the printer first.")
            return
        serial = p.get("serial")
        model = p.get("model", "")

        def work():
            return device.schema(serial), device.get_settings(serial)
        submit(work, lambda r: self._config_loaded(r, serial, model),
               lambda m: QMessageBox.warning(self, "Printer Configuration", m))

    def _config_loaded(self, result, serial, model):
        schema, values = result
        dlg = ConfigDialog(self, schema, values.get("values", {}), model)

        def apply(close):
            changes = dlg.changed_values()
            if not changes:
                if close:
                    dlg.accept()
                return
            dlg.set_busy(True)

            def done(_):
                self.statusBar().showMessage("Printer settings updated.", 6000)
                if not shiboken6.isValid(dlg):
                    return
                dlg.set_busy(False)
                dlg.initial.update(changes)
                if close:
                    dlg.accept()
                self.refresh_status()

            def fail(m):
                alive = shiboken6.isValid(dlg) and dlg.isVisible()
                if alive:
                    dlg.set_busy(False)
                QMessageBox.warning(dlg if alive else self,
                                    "Printer Configuration", m)
            submit(lambda: device.set_settings(changes, serial), done, fail)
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
            self.defaults_note.setText("No CUPS queue for this printer.")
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
            self.defaults_note.setText(
                "This queue uses an older driver, so only its basic options "
                "are shown. Install the ricoh-sp1xx PPD to get toner saving, "
                "density, halftone and manual duplex options.")
        else:
            self.defaults_note.setText("Queue: %s" % q.name)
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
            QMessageBox.warning(self, "Print defaults", str(e))
            return
        self.statusBar().showMessage("Defaults saved for %s." % name, 6000)

    def closeEvent(self, event):
        if self.tray and self.tray.isVisible() and \
                getattr(self, "minimize_to_tray", False):
            self.hide()
            event.ignore()
        else:
            event.accept()


def main(argv=None):
    app = QApplication(argv or sys.argv)
    app.setApplicationName("Ricoh SP 1xx Monitor")
    app.setDesktopFileName("ricoh-monitor")
    win = MainWindow()
    app.aboutToQuit.connect(win.quitting_now)
    win.show()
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
