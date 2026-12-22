"""Read-only window with the Ops test report of ONE serial: readings with limits, attempts, suggested next step.

Large text, for reading at the bench. It shows what Ops says and touches neither an instrument nor the open session.
Readings and log lines stay on the bench that ran the test; when that is this bench, a button opens them.
"""
from __future__ import annotations

import html

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QFrame, QHBoxLayout, QHeaderView, QLabel, QListWidget, QListWidgetItem, QPushButton,
    QSizePolicy, QTableWidget, QTableWidgetItem, QTextBrowser, QVBoxLayout,
)

from . import test_reports_data as trd
from . import theme
from .serial_detail_dialog import BIG, _label
from .stop_in_window import StopButton
from .test_reports_jobs import LatestJobs, choose_path

SMALL = 15
ROW_HEIGHT = 37
NOT_TESTED = "No test result for this serial yet."
ONLY_EOL = "Ops has an EoL calibration report for this serial, and no PDI attempts."


def suggestion_html(attempt):
    """The Suggested next step box. Every text from Ops is escaped."""
    def para(text, size=BIG, bold=False, colour=""):
        inner = html.escape(text)
        style = f"font-size:{size}px;" + (f" color:{colour};" if colour else "")
        return f"<p style='{style}'>{'<b>' + inner + '</b>' if bold else inner}</p>"

    def bullets(items):
        return "<ul>" + "".join(f"<li style='font-size:{BIG}px'>{html.escape(i)}</li>" for i in items) + "</ul>"
    if attempt is None:
        return ""
    s = attempt.suggestion
    if s is None:
        return para("Nothing to do. This attempt passed." if attempt.result == "pass" else "No suggestion for this attempt.")
    parts = [para(s.title, BIG + 1, bold=True)] + ([para(s.meaning)] if s.meaning else [])
    if s.same_in_work_order:
        n = s.same_in_work_order
        parts.append(para(f"{n} other serial{'' if n == 1 else 's'} in this work order {'has' if n == 1 else 'have'} the same problem.",
                          colour=theme.WARNING))
    if s.steps:
        parts += [para("What to do", bold=True), bullets(s.steps)]
    if s.causes:
        parts += [para("Likely causes", bold=True), bullets(s.causes)]
    return "".join(parts)


class SerialReportDialog(QDialog):
    """One window, reused for every serial. `serials()` gives the list as the page shows it, for Previous and Next."""
    bench_log_requested = Signal(str, str, str)     # serial, session_id, attempt_id

    def __init__(self, client_provider, parent=None, *, serials=lambda: [], held_here=lambda session_id, attempt_id: False,
                 is_busy=lambda: False, stop=lambda: None):
        super().__init__(parent)
        self._client_provider, self._serials, self._held_here, self._is_busy = client_provider, serials, held_here, is_busy
        self.serial, self.report = "", None
        self.jobs = LatestJobs(self)
        self.setObjectName("SerialReportDialog")
        self.setModal(False)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 12, 18, 12)
        root.setSpacing(8)

        head = QHBoxLayout()
        names = QVBoxLayout()
        names.setSpacing(0)
        self.caption = _label(size=SMALL, color=theme.TEXT2)
        self.title = _label(size=28, bold=True)
        self.line = _label(size=SMALL, color=theme.TEXT2)
        for lab in (self.caption, self.title, self.line):
            lab.setTextFormat(Qt.TextFormat.PlainText)
            names.addWidget(lab)
        head.addLayout(names, 1)
        self.badge = QLabel()
        self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)
        self.stop_button = StopButton(self, is_busy, stop)
        head.addWidget(self.stop_button, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(head)
        self.notice = theme.NoticeLabel("warning")
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        root.addWidget(self.notice)
        self.attempt_line = _label(size=BIG, bold=True)     # only when the attempt on screen is not the whole story
        self.attempt_line.setTextFormat(Qt.TextFormat.PlainText)
        self.attempt_line.hide()
        root.addWidget(self.attempt_line)

        body = QHBoxLayout()
        body.setSpacing(14)
        root.addLayout(body, 1)
        left = QVBoxLayout()
        left.setSpacing(8)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Test", "Reading", "Limit", "Result"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.setShowGrid(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(ROW_HEIGHT)
        self.table.verticalHeader().setMinimumSectionSize(ROW_HEIGHT)
        self.table.setItemDelegateForColumn(3, theme.PillDelegate(self.table))
        self.table.setStyleSheet(f"QTableWidget {{ font-size: {BIG}px; }} QHeaderView::section {{ font-size: {SMALL}px; }}")
        bar = self.table.horizontalHeader()
        bar.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        bar.setFixedHeight(ROW_HEIGHT)
        bar.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        bar.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for column, width in ((0, 190), (2, 130), (3, 88)):
            self.table.setColumnWidth(column, width)
        left.addWidget(self.table)
        self.why = QTextBrowser()       # the rest of the column; a long list of reasons scrolls
        self.why.setOpenLinks(False)
        self.why.setStyleSheet(f"QTextBrowser {{ background: transparent; border: none; padding: 0; font-size: {BIG}px; }}")
        left.addWidget(self.why, 1)
        body.addLayout(left, 5)

        right = QVBoxLayout()
        right.setSpacing(6)
        self.suggestion_title = _label("Suggested next step", size=BIG, bold=True, color=theme.ACCENT_SOFT)
        right.addWidget(self.suggestion_title)
        self.suggestion = QTextBrowser()
        self.suggestion.setOpenLinks(False)
        self.suggestion.setFrameShape(QFrame.Shape.NoFrame)
        right.addWidget(self.suggestion, 3)
        self.history_title = _label("Attempts", size=BIG, bold=True)
        right.addWidget(self.history_title)
        self.history = QListWidget()
        self.history.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.history.setStyleSheet(f"QListWidget {{ font-size: {SMALL}px; }} QListWidget::item {{ padding: 5px; }} "
                                   f"QListWidget::item:selected {{ background: {theme.rgba(theme.ACCENT, 0.25)}; }}")
        self.history.currentRowChanged.connect(self._show_attempt)
        right.addWidget(self.history, 2)
        body.addLayout(right, 3)

        log_row = QHBoxLayout()
        self.log_note = _label(size=SMALL, color=theme.TEXT2)
        self.log_note.setTextFormat(Qt.TextFormat.PlainText)
        log_row.addWidget(self.log_note, 1)
        self.bench_log = self._button("Readings and log on this bench", self._open_bench_log)
        log_row.addWidget(self.bench_log)
        root.addLayout(log_row)
        self.saved = _label(size=SMALL, color=theme.TEXT2)      # where the last file went; stays until the next one
        self.saved.setTextFormat(Qt.TextFormat.PlainText)
        self.saved.hide()
        root.addWidget(self.saved)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.previous = self._button("‹ Previous serial", lambda: self.step(-1))
        self.next = self._button("Next serial ›", lambda: self.step(1))
        self.download = self._button("Download this serial's report", self.save_pdf)
        self.close_button = self._button("Close", self.close)
        for button in (self.previous, self.next):
            button.setFixedWidth(170)
            buttons.addWidget(button)
        buttons.addStretch(1)
        buttons.addWidget(self.download)
        self.close_button.setFixedWidth(110)
        buttons.addWidget(self.close_button)
        root.addLayout(buttons)

    def _button(self, text, action):
        button = QPushButton(text)
        # A scanner types the serial and presses Enter: no button here may answer to that.
        button.setAutoDefault(False)
        button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        button.setMinimumHeight(42)
        button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        button.setStyleSheet(f"font-size: {BIG}px; padding: 4px 14px;")
        button.clicked.connect(lambda _checked=False: action())
        return button

    # ------------------------------------------------------------------ open, previous, next
    def open_serial(self, serial):
        """Show the window for a serial the operator asked for. Its report is loaded in the background."""
        if not self.isVisible() and not self.jobs.running("save"):
            self._show_saved("")
        self._load(serial)
        if not self.isVisible():
            room = self.parentWidget().window().size() if self.parentWidget() else None
            self.resize(*((min(1180, room.width() - 40), min(780, room.height() - 40)) if room else (1180, 780)))
            self.show()
        self.raise_()
        self.activateWindow()

    def showEvent(self, event):
        super().showEvent(event)
        self.stop_button.window_shown()

    def hideEvent(self, event):
        super().hideEvent(event)
        self.stop_button.window_hidden()

    def _load(self, serial):
        if serial != self.serial:
            self.report = None
        self.serial = serial
        self.notice.clear()
        self.setWindowTitle("Test report: " + serial)
        self._render("Loading…")
        provider = self._client_provider
        self.jobs.start("serial", lambda: trd.parse_serial_report(trd.client_from(provider).serial_test_report(serial)),
                        self._loaded, subject="serial " + serial)

    def _loaded(self, report, failure):
        if failure is not None:
            self.notice.setText(failure.text)
            self._render("")
            return
        self.report = report
        self._render("")
        if report.skipped:
            self._say(f"{report.skipped} attempt{'' if report.skipped == 1 else 's'} left out: the data from Ops could not be read.")

    def neighbours(self):
        """(previous, next) serial in the list as shown; None at an end, or when this serial is not in the list."""
        order = self._serials()
        if self.serial not in order:
            return None, None
        at = order.index(self.serial)
        return (order[at - 1] if at else None), (order[at + 1] if at + 1 < len(order) else None)

    def update_neighbours(self):
        before, after = self.neighbours()
        self.previous.setEnabled(before is not None)
        self.next.setEnabled(after is not None)

    def step(self, direction):
        serial = self.neighbours()[0 if direction < 0 else 1]
        if serial is not None:
            self._load(serial)

    # ------------------------------------------------------------------ show
    @property
    def attempt(self):
        row = self.history.currentRow()
        attempts = self.report.attempts if self.report else ()
        return attempts[row] if 0 <= row < len(attempts) else None

    def _render(self, status):
        report = self.report
        self.title.setText(report.serial if report else self.serial)
        self.caption.setText("Test report" + (f" · {report.wo_number}" if report and report.wo_number else "")
                             + (f" · {report.customer}" if report and report.customer else ""))
        self.update_neighbours()
        self.download.setEnabled(report is not None and not self.jobs.running("save"))
        self.badge.setVisible(report is not None)
        if report is not None:
            colour = theme.status_color(trd.STATUS_KEY[report.result]).name()
            self.badge.setText(trd.result_text(report.result))
            self.badge.setStyleSheet(f"font-size: 24px; font-weight: 700; color: {colour}; background: {theme.rgba(colour, 0.16)}; "
                                     f"border-radius: 12px; padding: 8px 22px;")
        self.history.blockSignals(True)
        self.history.clear()
        for a in report.attempts if report else ():
            text = [f"Attempt {a.no} of {a.of}", a.stage, trd.when(a.recorded_at), trd.result_text(a.result)]
            item = QListWidgetItem(" · ".join(t for t in text if t))
            item.setForeground(theme.status_color(trd.STATUS_KEY[a.result]))
            self.history.addItem(item)
        self.history.setCurrentRow(0 if self.history.count() else -1)
        self.history.blockSignals(False)
        self._show_attempt()
        if self.attempt is None:
            self.line.setText(status or (self._about() if report else ""))
            text = "" if report is None else ONLY_EOL if report.has_eol_report else NOT_TESTED
            if report is not None and report.skipped:
                text = ""       # there are attempts; the notice says they could not be read
            self.why.setHtml(html.escape(text))

    def _about(self, attempt=None):
        """The line under the serial: when, where, what, who."""
        report = self.report
        parts = []
        if attempt is not None:
            parts += ["Tested " + trd.when(attempt.recorded_at), attempt.station, attempt.stage]
        parts += [report.product, "AKASA " + report.akasa_serial if report.akasa_serial else ""]
        if attempt is not None:
            parts += [f"attempt {attempt.no} of {attempt.of}", attempt.operator,
                      "Testbench " + attempt.tool_version if attempt.tool_version else ""]
        return " · ".join(p for p in parts + trd.flag_texts(report) if p)

    def _show_attempt_line(self, a):
        """The large result is the serial's, as on the dashboard. Say so when this attempt is older or had another result."""
        older = a is not None and self.history.currentRow() > 0
        differs = a is not None and a.result != self.report.result
        text = ""
        if older or differs:
            text = ("This is an earlier attempt. " if older else "") + f"{a.stage}, attempt {a.no}: {trd.result_text(a.result)}."
            if differs:
                text += f" This serial overall: {trd.result_text(self.report.result)}."
            self.attempt_line.setStyleSheet(f"font-size: {BIG}px; font-weight: 700; "
                                            f"color: {theme.status_color(trd.STATUS_KEY[a.result]).name()};")
        self.attempt_line.setText(text)
        self.attempt_line.setVisible(bool(text))

    def _show_attempt(self, *_):
        a = self.attempt
        self._show_attempt_line(a)
        self.table.setRowCount(len(a.readings) if a else 0)
        for widget in (self.table, self.suggestion_title, self.suggestion, self.history_title, self.history):
            widget.setVisible(a is not None)    # nothing tested: one plain line, no empty boxes
        self.table.setFixedHeight(ROW_HEIGHT * (min(self.table.rowCount(), 9) + 1) + 2)
        for row, reading in enumerate(a.readings if a else ()):
            texts = (reading.label, reading.text or "Not measured", reading.limit or trd.DASH,
                     trd.result_text(reading.result) if reading.result else trd.DASH)
            for column, text in enumerate(texts):
                item = QTableWidgetItem(text)
                if column == 1 and reading.text:
                    font = item.font()
                    font.setPixelSize(BIG)
                    font.setBold(True)
                    item.setFont(font)
                if reading.result == "fail" and column < 3:
                    item.setForeground(theme.status_color("FAIL"))
                if column == 3 and reading.result:
                    item.setData(theme.STATUS_ROLE, trd.STATUS_KEY[reading.result])
                item.setToolTip(text)
                self.table.setItem(row, column, item)
        self.suggestion.setHtml(suggestion_html(a))
        lines = []
        if a is not None:
            self.line.setText(self._about(a))
            for word, texts in (("Why", a.reasons), ("Note", a.info), ("Warning", a.warnings)):
                if texts:
                    lines.append(f"<b>{word}:</b> " + "; ".join(html.escape(t) for t in texts))
        self.why.setHtml("<br>".join(lines))
        here = bool(a and a.session_id and self._held_here(a.session_id, a.attempt_id))
        self.bench_log.setVisible(here)
        self.log_note.setText("" if here or a is None else self.report.log_note)

    def _open_bench_log(self):
        a = self.attempt
        if a is not None:
            self.bench_log_requested.emit(self.report.serial, a.session_id, a.attempt_id)

    # ------------------------------------------------------------------ save
    def _say(self, text):
        self.notice.setText(text)

    def save_pdf(self):
        if self.report is None or self.jobs.running("save"):
            return
        serial, provider = self.report.serial, self._client_provider
        path = choose_path(self, trd.file_name(serial, "pdf"), self._is_busy())
        if path is None or self.report is None:
            return
        self.download.setEnabled(False)
        self._show_saved(f"Downloading the report of {serial}…")
        # Moving on to another serial does not stop the download; its message names the file.
        self.jobs.start_save(path, lambda: trd.client_from(provider).serial_test_report_pdf(serial),
                             lambda saved, failure: self._saved(serial, saved, failure), subject="serial " + serial)

    def _show_saved(self, text):
        self.saved.setText(text)
        self.saved.setVisible(bool(text))

    def _saved(self, serial, path, failure):
        self.download.setEnabled(self.report is not None)
        self._show_saved("" if failure else f"Saved: {path}")
        if failure:
            self._say(f"{serial} was not saved. {failure.text}")

    # ------------------------------------------------------------------ end
    def reset(self):
        """After sign-out: close and forget the serial."""
        self.close()
        self.jobs.cancel("serial")
        self.jobs.cancel("save")
        self.serial, self.report = "", None
        self._show_saved("")
        self.notice.clear()
        self._render("")

    def dispose(self):
        self.jobs.close()
        self.close()
