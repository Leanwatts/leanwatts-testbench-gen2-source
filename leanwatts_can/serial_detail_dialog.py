"""Read-only window with everything recorded for ONE serial: result, attempts, readings, log and suggestions.

Opened from the serial tables (double-click, or the Details button for the selected row). It never touches
an instrument. Data comes from `serial_detail.build_serial_detail`.
"""
from __future__ import annotations

import html
from types import SimpleNamespace

from PySide6.QtCore import QMetaMethod, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QListWidget,
    QListWidgetItem, QPlainTextEdit, QPushButton, QSizePolicy, QSplitter, QTabWidget, QTableWidget,
    QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget,
)

from . import serial_detail as sd
from . import theme
from .stop_in_window import StopButton

BIG = 17          # body text, px: operators read from a distance
HUGE = 34         # result banner, px
STAGE_KEYS = {"Open-circuit voltage": "ocv", "53 V point": "v53", "55 V point": "v55", "Cutoff (current taper)": "cutoff"}
STAGE_KEYS.update({"Point 1": "v53", "Point 2": "v55"})


def _label(text="", *, size=BIG, bold=False, color=None, wrap=True):
    lab = QLabel(text)
    lab.setWordWrap(wrap)
    lab.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    lab.setStyleSheet(f"font-size: {size}px;" + ("font-weight: 700;" if bold else "") + (f"color: {color};" if color else ""))
    return lab


def _result_key(result):
    key = str(result or "").upper()
    return key if key in ("PASS", "FAIL", "REVIEW", "SIMULATION") else "REVIEW"


def suggestions_html(suggestions, result, size=BIG) -> str:
    """The Suggestions box content."""
    if not suggestions:
        if str(result).upper() == "PASS":
            return f"<p style='font-size:{size + 2}px'>Nothing to do. This charger passed.</p>"
        return f"<p style='font-size:{size}px'>No suggestions for this attempt.</p>"
    parts = []
    for s in suggestions:
        parts.append(f"<p style='font-size:{size + 1}px'><b>{html.escape(s['title'])}</b></p>")
        if s.get("matched"):
            parts.append(f"<p style='font-size:{size - 2}px; color:{theme.MUTED}'>Because: {html.escape(s['matched'])}</p>")
        parts.append(f"<p style='font-size:{size}px'>{html.escape(s['meaning'])}</p>")
        if s["causes"]:
            parts.append(f"<p style='font-size:{size}px'><b>Likely causes to check</b></p><ul>"
                         + "".join(f"<li style='font-size:{size}px'>{html.escape(c)}</li>" for c in s["causes"]) + "</ul>")
        if s["steps"]:
            parts.append(f"<p style='font-size:{size}px'><b>Next step</b></p><ul>"
                         + "".join(f"<li style='font-size:{size}px'>{html.escape(c)}</li>" for c in s["steps"]) + "</ul>")
        parts.append("<hr>")
    return "".join(parts)


class SerialDetailDialog(QDialog):
    report_problem_requested = Signal(dict)   # {"work_order", "serial", "session_id", "attempt_id"}

    def __init__(self, detail, parent=None, *, is_busy=lambda: False, stop=lambda: None):
        super().__init__(parent)
        self.detail = detail
        self.setObjectName("SerialDetailDialog")
        self.setWindowTitle("Serial details: " + (detail.get("oem") or detail.get("serial") or "serial"))
        self.setModal(False)
        screen = QApplication.primaryScreen()
        room = screen.availableGeometry() if screen is not None else None
        self.resize(min(1320, room.width() - 40) if room else 1320, min(840, room.height() - 60) if room else 840)
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        # ---- header: banner first, plain words
        self.banner = QLabel()
        self.banner.setObjectName("SerialBanner")
        self.banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.banner.setMinimumHeight(70)
        self.stop_button = StopButton(self, is_busy, stop)
        top = QHBoxLayout()
        top.addWidget(self.banner, 1)
        top.addWidget(self.stop_button)
        root.addLayout(top)
        self.plain = _label(size=BIG + 1)
        root.addWidget(self.plain)
        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(2)
        self.header_labels = {}
        header = (("OEM serial", detail.get("oem") or detail.get("serial") or "-"),
                  (("ATF model", detail["atf_model"]) if detail.get("atf_model") else ("AKASA serial", detail.get("serial") or "-")),
                  ("Work order", detail.get("work_order") or "Individual test"),
                  ("Session", detail.get("session_id") or "-"),
                  ("Operator", detail.get("operator") or "-"),
                  ("Attempts", str(detail.get("attempt_count", 0))))
        for column, (name, value) in enumerate(header):
            cap = _label(name, size=13, color=theme.MUTED, wrap=False)
            val = _label(value, size=BIG, bold=True)
            grid.addWidget(cap, 0, column)
            grid.addWidget(val, 1, column)
            self.header_labels[name] = val
        root.addLayout(grid)

        # ---- body
        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        root.addWidget(split, 1)

        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.addWidget(_label("Attempts", size=BIG, bold=True))
        self.attempt_list = QListWidget()
        self.attempt_list.setWordWrap(True)
        self.attempt_list.setStyleSheet(f"QListWidget {{ font-size: {BIG}px; }} QListWidget::item {{ padding: 6px; }}")
        self.attempt_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        lv.addWidget(self.attempt_list, 1)
        left.setMinimumWidth(230)
        split.addWidget(left)

        center = QWidget()
        cv = QVBoxLayout(center)
        cv.setContentsMargins(0, 0, 0, 0)
        self.measure_label = _label(size=BIG)
        self.measure_label.setTextFormat(Qt.TextFormat.RichText)
        cv.addWidget(self.measure_label)
        self.reasons_label = _label(size=BIG)
        cv.addWidget(self.reasons_label)
        self.tabs = QTabWidget()
        self.tabs.setStyleSheet(f"QTabBar::tab {{ font-size: {BIG}px; padding: 6px 16px; }}")
        self.readings = QTableWidget(0, len(sd.READING_HEADERS))
        self.readings.setHorizontalHeaderLabels(list(sd.READING_HEADERS))
        self.readings.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.readings.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.readings.verticalHeader().hide()
        self.readings.setStyleSheet(f"QTableWidget {{ font-size: {BIG - 2}px; }}")
        self.readings.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.readings.horizontalHeader().setStretchLastSection(True)
        self.tabs.addTab(self.readings, "Readings")
        self.trace_holder = QWidget()
        QVBoxLayout(self.trace_holder).setContentsMargins(0, 0, 0, 0)
        self.trace = None
        self.tabs.addTab(self.trace_holder, "Graph")
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setStyleSheet(f"font-size: {BIG}px;")
        log_page = QWidget()
        lg = QVBoxLayout(log_page)
        lg.setContentsMargins(0, 0, 0, 0)
        lg.addWidget(self.log, 1)
        self.log_note = _label("Only what was stored with this attempt is shown. The on-screen log lines of a test are not saved per attempt.",
                               size=13, color=theme.MUTED)
        lg.addWidget(self.log_note)
        self.tabs.addTab(log_page, "Log")
        cv.addWidget(self.tabs, 1)
        split.addWidget(center)

        right = QFrame()
        right.setObjectName("SuggestionsBox")
        right.setFrameShape(QFrame.Shape.StyledPanel)
        rv = QVBoxLayout(right)
        rv.setContentsMargins(10, 8, 10, 8)
        self.suggest_title = _label("Suggestions", size=BIG + 3, bold=True, color=theme.ACCENT_SOFT)
        rv.addWidget(self.suggest_title)
        self.suggestions = QTextBrowser()
        self.suggestions.setObjectName("SuggestionsText")
        rv.addWidget(self.suggestions, 1)
        self.footer = _label(sd.FOOTER, size=14, color=theme.MUTED)
        rv.addWidget(self.footer)
        right.setMinimumWidth(320)
        split.addWidget(right)
        split.setStretchFactor(0, 2)
        split.setStretchFactor(1, 5)
        split.setStretchFactor(2, 3)

        # ---- buttons
        buttons = QHBoxLayout()
        self.status = _label(size=14, color=theme.MUTED)
        buttons.addWidget(self.status, 1)
        self.report_button = QPushButton("Report a problem about this serial")
        self.copy_button = QPushButton("Copy details")
        self.close_button = QPushButton("Close")
        for b in (self.report_button, self.copy_button, self.close_button):
            b.setMinimumHeight(44)
            b.setStyleSheet(f"font-size: {BIG}px; padding: 4px 18px;")
            buttons.addWidget(b)
        root.addLayout(buttons)
        self.report_button.clicked.connect(self._report)
        self.copy_button.clicked.connect(self.copy_details)
        self.close_button.clicked.connect(self.close)

        self._fill_header()
        self._fill_attempts()

    # ------------------------------------------------------------------ fill
    def _fill_header(self):
        key = _result_key(self.detail.get("result")) if self.detail.get("attempts") else None
        color = theme.status_color(key).name() if key else theme.MUTED
        self.banner.setText(self.detail.get("banner", ""))
        self.banner.setStyleSheet(f"font-size: {HUGE}px; font-weight: 800; color: {color}; border-radius: 10px; "
                                  f"background: {theme.rgba(color, 0.16)}; border: 2px solid {color}; padding: 6px;")
        self.plain.setText(self.detail.get("plain", ""))

    def _fill_attempts(self):
        self.attempt_list.clear()
        attempts = self.detail.get("attempts") or []
        for a in attempts:
            when = sd._clock(a.get("started_at"))
            lines = [f"Run {a['no']}  ·  {when}  ·  {sd.banner_text(a['result'])}"]
            if a["reasons"]:
                lines.append("; ".join(r for r in a["reasons"]))
            item = QListWidgetItem("\n".join(lines))
            item.setToolTip("\n".join(a["reasons"]) or "No reasons stored")
            item.setForeground(theme.status_color(_result_key(a["result"])))
            self.attempt_list.addItem(item)
        self.attempt_list.currentRowChanged.connect(self.select_attempt)
        if attempts:
            self.attempt_list.setCurrentRow(len(attempts) - 1)
        else:
            self.select_attempt(-1)

    @property
    def current_attempt(self):
        row = self.attempt_list.currentRow()
        attempts = self.detail.get("attempts") or []
        return attempts[row] if 0 <= row < len(attempts) else None

    def select_attempt(self, row):
        attempts = self.detail.get("attempts") or []
        a = attempts[row] if 0 <= row < len(attempts) else None
        self.report_button.setEnabled(True)
        if a is None:
            self.measure_label.setText(f"<span style='font-size:{BIG + 1}px'>{html.escape(self.detail.get('empty_note', ''))}</span>")
            self.reasons_label.setText("")
            self.readings.setRowCount(0)
            self.log.setPlainText("")
            self.suggestions.setHtml("<p>Nothing is recorded for this serial.</p>")
            self._set_trace(None)
            self.copy_button.setEnabled(True)
            return
        pairs = [f"<td style='padding-right:10px; color:{theme.MUTED}'>{html.escape(k)}</td>"
                 f"<td style='padding-right:4px'><b>{html.escape(v)}</b></td>" for k, v in a["key_values"]]
        rows = "".join("<tr>" + p + "</tr>" for p in pairs)
        limits = ""
        if a["limits"]:
            limits = ("<br><span style='color:%s'>Recipe: " % theme.MUTED
                      + ", ".join(f"{k.replace('_', ' ')} {v:g}" for k, v in a["limits"].items() if sd._num(v) is not None)
                      + (f" · source {html.escape(str(a['recipe_source']))}" if a.get("recipe_source") else "")
                      + (f" · version {html.escape(str(a['recipe_version']))}" if a.get("recipe_version") else "") + "</span>")
        self.measure_label.setText(f"<span style='font-size:{BIG + 1}px'><b>Run {a['no']}</b> · {sd.banner_text(a['result'])}</span>"
                                   f"<table style='font-size:{BIG}px'>{rows}</table>{limits}")
        parts = []
        if a["reasons"]:
            parts.append("Reasons: " + "  |  ".join(a["reasons"]))
        if a["warnings"]:
            parts.append("Warnings: " + "  |  ".join(a["warnings"]))
        self.reasons_label.setText("\n".join(parts))
        self._fill_readings(a)
        self.log.setPlainText("\n".join(a["events"]))
        self.suggestions.setHtml(suggestions_html(a["suggestions"], a["result"]))
        self._set_trace(a)

    def _fill_readings(self, a):
        items = a["reading_items"]
        table = self.readings
        table.clearSpans()
        table.setRowCount(len(items))
        stage_font = table.font()
        stage_font.setBold(True)
        for r, item in enumerate(items):
            if item["kind"] == "stage":
                cell = QTableWidgetItem("  " + item["title"])
                cell.setFont(stage_font)
                cell.setBackground(theme.status_color("PASS").darker(400))
                cell.setFlags(Qt.ItemFlag.ItemIsEnabled)
                table.setItem(r, 0, cell)
                table.setSpan(r, 0, 1, table.columnCount())
                continue
            for c, text in enumerate(item["cells"]):
                cell = QTableWidgetItem(text)
                if c >= 2 and c not in (4, 5, 10):
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if item["flag"] and c == 5:
                    cell.setForeground(theme.status_color("FAIL"))
                table.setItem(r, c, cell)
        if not items:
            table.setRowCount(1)
            table.setSpan(0, 0, 1, table.columnCount())
            table.setItem(0, 0, QTableWidgetItem("  No readings are stored for this attempt."))

    def _set_trace(self, a):
        holder = self.trace_holder.layout()
        if self.trace is not None:
            self.trace.stop()
            holder.removeWidget(self.trace)
            self.trace.deleteLater()
            self.trace = None
        if a is None or not a["readings"]:
            return
        try:
            from .pdi_trace import PdiTrace
            trace = PdiTrace()
        except Exception:  # pyqtgraph missing: the table is still complete
            return
        trace.set_recipe(SimpleNamespace(**{k: a["limits"].get(k) for k in ("peak_min", "low", "high")}))
        current = None
        for index, r in enumerate(a["readings"]):
            stage = sd.stage_of(r.get("step")) or current
            current = stage or current
            t = r.get("t")
            t = float(t) if isinstance(t, (int, float)) and not isinstance(t, bool) else float(index)
            trace.add_point(r.get("v"), r.get("i"), STAGE_KEYS.get(current), t=t)
        trace.stage_label.setText("Stored readings of this attempt")
        trace.stop()
        trace.buffer.end_open_segment((trace.buffer.points[-1][0] if trace.buffer.points else 0))
        trace.redraw()
        holder.addWidget(trace)
        self.trace = trace

    # --------------------------------------------------------------- actions
    def copy_details(self):
        QApplication.clipboard().setText(sd.copy_text(self.detail, self.current_attempt))
        self.status.setText("Copied. You can paste it into a message.")

    def _report(self):
        self.report_problem_requested.emit(sd.report_context(self.detail, self.current_attempt))

    def _report_connected(self) -> bool:
        return self.isSignalConnected(QMetaMethod.fromSignal(self.report_problem_requested))

    def showEvent(self, event):
        # Nothing listens yet (the integrator has not connected it): hide the button rather than show a dead one.
        self.report_button.setVisible(self._report_connected())
        self.stop_button.window_shown()
        super().showEvent(event)

    def hideEvent(self, event):
        super().hideEvent(event)
        self.stop_button.window_hidden()

    def closeEvent(self, event):
        if self.trace is not None:
            self.trace.stop()
        super().closeEvent(event)


# ---------------------------------------------------------------- hookup for the tables
def detail_for(service, session, serial) -> dict:
    """The window data for a serial of a session, from the service (live or earlier session)."""
    history = getattr(service, "serial_history", None)
    if callable(history):
        return history(session.id, serial)
    rows = session.rows() if session is not None else []
    return sd.detail_from_rows(session, rows, serial)


def open_for_page(page, row=None):
    """Open the window for the selected row of the PDI page's serial table (the click hookup)."""
    table = page.table
    row = table.currentRow() if row is None else row
    session = page.controller.session
    if row < 0 or table.item(row, 2) is None or session is None:
        page.set_banner("Select a serial in the list first, then press Details.")
        return None
    serial = table.item(row, 2).data(Qt.ItemDataRole.UserRole) or table.item(row, 2).text()
    akasa = table.item(row, 1).text() if table.item(row, 1) else ""
    if serial in ("", "—"):
        serial = akasa
    try:
        detail = detail_for(page.controller.service, session, serial)
    except Exception as exc:
        page.set_banner(f"Could not open the details: {exc}")
        return None
    dialog = SerialDetailDialog(detail, page, is_busy=lambda: page.controller.busy, stop=lambda: page.controller.stop())
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    forward = getattr(page, "serial_report_requested", None)
    if forward is not None and page.isSignalConnected(QMetaMethod.fromSignal(forward)):
        dialog.report_problem_requested.connect(forward)
    page._serial_dialog = dialog
    dialog.show()
    return dialog
