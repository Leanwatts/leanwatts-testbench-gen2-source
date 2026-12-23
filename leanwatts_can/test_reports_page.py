"""The Test reports tab: one work order from Ops with every serial, its result and its report (asked by the owner,
2026-12-22). The same view as Testing / QA on the dashboard.

Read only. It opens no instrument, never changes the open session, and keeps serial-level data in memory only. It stays
usable while a test runs: network and files are on workers, and no save window opens over the Stop button.
"""
from __future__ import annotations

import time
from datetime import datetime

from PySide6.QtCore import QAbstractTableModel, QEvent, QModelIndex, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QFrame, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPushButton, QSizePolicy,
    QStackedWidget, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QTableView, QVBoxLayout, QWidget,
)

from . import serial_detail_dialog, theme
from . import test_reports_data as trd
from . import work_order_list as wol
from .serial_report_dialog import SerialReportDialog
from .session_page import WorkOrderCombo, caption
from .test_reports_jobs import LatestJobs, choose_path

QUIET_SECONDS = 15      # results sent one after another refresh the page at most this often
STALE_SECONDS = 60      # coming back to the tab after this long asks Ops again
RESULT_COLUMN, VIEW_COLUMN = 6, 7
COLUMN_WEIGHTS = (200, 125, 115, 130, 100, 90, 150, 125)     # share of the width; the columns always fill the table
CHOOSE = "Choose a work order to see its test results."
LOCAL_ONLY = "Results of this charger stay on this bench. They are not in the Ops report. Only the report files are archived."
TEST_RUNNING = "A test is running. Open Drive when it has finished."


class RowsModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows, self._cells = [], []

    def set_rows(self, rows):
        self.beginResetModel()
        self.rows, self._cells = list(rows), [trd.cells(r) for r in rows]
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(trd.COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return trd.COLUMNS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return self._cells[index.row()][index.column()]
        if role == Qt.ItemDataRole.ToolTipRole:
            return trd.row_tip(row)
        if role == theme.STATUS_ROLE and index.column() == RESULT_COLUMN:
            return trd.STATUS_KEY[row.result]
        if role == Qt.ItemDataRole.BackgroundRole and row.result == "fail":
            colour = QColor(theme.DANGER)
            colour.setAlphaF(0.07)
            return colour
        if role == Qt.ItemDataRole.FontRole and index.column() == 0:
            return theme.ui_font(theme.FONT_LABEL, QFont.Weight.DemiBold)
        return None


class ViewDelegate(QStyledItemDelegate):
    """Draws the View report cell as a button. A work order can hold hundreds of serials: real buttons would be slow."""

    def paint(self, painter, option, index):
        base = QStyleOptionViewItem(option)
        self.initStyleOption(base, index)
        base.text = ""      # the row's own background first
        style = base.widget.style() if base.widget is not None else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, base, painter, base.widget)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = option.rect
        box = QRectF(r.x() + 4, r.y() + (r.height() - 28) / 2, r.width() - 12, 28)
        painter.setPen(QPen(QColor(theme.BORDER_INPUT), 1))
        painter.setBrush(QColor(theme.BG_CARD))
        painter.drawRoundedRect(box, 9, 9)
        painter.setPen(QColor(theme.ACCENT_SOFT))
        painter.setFont(theme.ui_font(14, QFont.Weight.DemiBold))
        painter.drawText(box, Qt.AlignmentFlag.AlignCenter, str(index.data() or ""))
        painter.restore()


class SerialTable(QTableView):
    open_row = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setShowGrid(False)
        self.setAlternatingRowColors(True)
        self.setWordWrap(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)   # so the columns never shift
        self.setStyleSheet("QTableView::item { padding: 0 5px; }")      # in line with the headings
        self.setAccessibleName("Serials of this work order")
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(38)
        self.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        bar = self.horizontalHeader()
        bar.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        bar.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        bar.setHighlightSections(False)
        bar.setSectionsClickable(True)
        bar.setStyleSheet("QHeaderView::section { font-size: 14px; font-weight: 600; }")
        self.setItemDelegateForColumn(RESULT_COLUMN, theme.PillDelegate(self))
        self.setItemDelegateForColumn(VIEW_COLUMN, ViewDelegate(self))
        self.clicked.connect(lambda index: self.open_row.emit(index.row()) if index.column() == VIEW_COLUMN else None)
        # The first click of a double-click on the button already opened it.
        self.doubleClicked.connect(lambda index: self.open_row.emit(index.row()) if index.column() != VIEW_COLUMN else None)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit_columns()

    def fit_columns(self):
        if self.model() is None:
            return
        width, total, used = self.viewport().width(), sum(COLUMN_WEIGHTS), 0
        for column, weight in enumerate(COLUMN_WEIGHTS[:-1]):
            share = width * weight // total
            self.setColumnWidth(column, share)
            used += share
        self.setColumnWidth(VIEW_COLUMN, max(0, width - used))

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.currentIndex().isValid():
            self.open_row.emit(self.currentIndex().row())
            return
        super().keyPressEvent(event)


class TestReportsPage(QWidget):
    __test__ = False    # not a test case, whatever its name says
    serial_report_requested = Signal(dict)      # "Report a problem" in the bench's own serial window

    def __init__(self, client_provider, data_dir=None, parent=None, *, clock=time.monotonic):
        super().__init__(parent)
        self.setObjectName("Root")
        self._client_provider, self._clock = client_provider, clock
        self._cache = wol.WorkOrderCache(data_dir) if data_dir is not None else None
        # Set by the app: the shared work-order loader's fetch; the open session's work order ("" when none);
        # (pending, refused) results in the outboxes; the PDI records of this bench; whether a test is running, and its Stop;
        # whether the selected charger's results stay on this bench.
        self.fetch_work_orders = None
        self.session_work_order = lambda: ""
        self.unsent_counts = lambda: (0, 0)
        self.unsent_files = lambda: (0, 0)      # the same for report files on their way to the archive
        self.open_url = lambda url: QDesktopServices.openUrl(QUrl(url))
        self.bench_service = lambda: None
        self.is_busy = lambda: False
        self.stop_run = lambda: None    # the main window's Stop, for the windows that can cover it
        self.local_only = lambda: False
        self.report = None
        self.reference = ""             # the work order asked for, which may not have loaded
        self._followed = ""             # the session's work order this page last switched to
        self._loaded_at = self._asked_at = None
        self._sort = (None, False)
        self._which = "all"
        self._pending = 0
        self._list_fresh = False
        self.jobs = LatestJobs(self)
        self._quiet = QTimer(self)
        self._quiet.setSingleShot(True)
        self._quiet.timeout.connect(self._quiet_refresh)
        self._build()
        self.dialog = SerialReportDialog(client_provider, self, serials=self.shown_serials, held_here=self._held_here,
                                         is_busy=lambda: self.is_busy(), stop=lambda: self.stop_run())
        self.dialog.bench_log_requested.connect(self._open_bench_log)
        self._show_report()

    # ------------------------------------------------------------------ build
    def _build(self):
        body = QVBoxLayout(self)
        body.setContentsMargins(0, 10, 0, 0)
        body.setSpacing(8)
        top = QHBoxLayout()
        top.setSpacing(8)
        label = QLabel("Work order")
        label.setStyleSheet(f"font-size: {theme.FONT_BODY}px; font-weight: 600;")
        top.addWidget(label)
        self.work_order = WorkOrderCombo()
        self.work_order.setPlaceholderText("WO-S00473")
        self.work_order.setAccessibleName("Work order")
        self.work_order.setMinimumWidth(220)
        self.work_order.activated.connect(lambda _index: self._chosen())
        self.work_order.lineEdit().returnPressed.connect(self._chosen)
        top.addWidget(self.work_order, 1)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(lambda _checked=False: self.refresh())
        self.pdf_button = QPushButton("Download PDF")
        self.pdf_button.clicked.connect(lambda _checked=False: self.save("pdf"))
        self.csv_button = QPushButton("Download CSV")
        self.csv_button.clicked.connect(lambda _checked=False: self.save("csv"))
        self.drive_button = QPushButton("Open in Drive")
        self.drive_button.clicked.connect(lambda _checked=False: self.open_drive())
        for button in (self.refresh_button, self.pdf_button, self.csv_button, self.drive_button):
            button.setFixedWidth(150)
            top.addWidget(button)
        for widget in (self.work_order, self.refresh_button, self.pdf_button, self.csv_button, self.drive_button):
            widget.setFixedHeight(40)
        body.addLayout(top)

        line = QHBoxLayout()
        self.headline = self._line()
        self.loaded = self._line()
        self.loaded.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.loaded.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.loaded.setWordWrap(False)
        line.addWidget(self.headline, 1)
        line.addWidget(self.loaded)
        body.addLayout(line)
        self.notice = theme.NoticeLabel("warning")
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        body.addWidget(self.notice)
        self.unsent = self._line()
        self.unsent.setStyleSheet(f"color: {theme.WARNING}; font-size: {theme.FONT_LABEL}px; font-weight: 600;")
        self.unsent.hide()
        body.addWidget(self.unsent)

        grid = QGridLayout()
        grid.setSpacing(8)
        self.tiles = {}
        for column, (key, text) in enumerate((("tested", "Tested"), ("passed", "Passed"), ("failed", "Failed"),
                                              ("review", "Needs review"), ("untested", "Not tested yet"),
                                              ("first", "First-time pass"))):
            tile = theme.Tile(text)
            tile.layout().setContentsMargins(12, 6, 8, 6)
            tile.setFixedHeight(72)
            tile.setStyleSheet(f"QFrame#Tile {{ background: {theme.BG_CARD}; border: 1px solid {theme.BORDER_CARD}; }}")
            tile.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            colour = {"passed": theme.SUCCESS, "failed": theme.DANGER, "review": theme.WARNING}.get(key, theme.TEXT)
            tile.value.setStyleSheet(f"font-size: 26px; font-weight: 600; color: {colour};")
            grid.addWidget(tile, 0, column)
            grid.setColumnStretch(column, 1)
            self.tiles[key] = tile
        body.addLayout(grid)

        card = theme.Card()
        card.body.setContentsMargins(12, 8, 12, 8)
        card.body.setSpacing(6)
        bar = QHBoxLayout()
        bar.setSpacing(10)
        frame = QFrame()
        frame.setObjectName("Segmented")
        segments = QHBoxLayout(frame)
        segments.setContentsMargins(4, 3, 4, 3)
        segments.setSpacing(2)
        self.filters = {}
        for key, text in trd.FILTERS:
            button = QPushButton(text)
            button.setObjectName("SegTab")
            button.setCheckable(True)
            button.setStyleSheet("padding: 6px 4px;")
            button.setFixedWidth(128)
            button.clicked.connect(lambda _checked=False, k=key: self.set_filter(k))
            segments.addWidget(button)
            self.filters[key] = button
        bar.addWidget(frame)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search or scan a serial")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(150)
        self.search.textChanged.connect(lambda _text: self._show_rows(from_top=True))
        self.search.returnPressed.connect(self._scanned)
        bar.addWidget(self.search, 1)
        card.body.addLayout(bar)
        self.model = RowsModel(self)
        self.table = SerialTable()
        self.table.setModel(self.model)
        self.table.open_row.connect(self._open_row)
        self.table.horizontalHeader().sectionClicked.connect(self._sort_by)
        self.empty = caption()
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setTextFormat(Qt.TextFormat.PlainText)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.table)
        self.stack.addWidget(self.empty)
        card.body.addWidget(self.stack, 1)
        self.footer = self._line()
        card.body.addWidget(self.footer)
        self.saved = self._line()       # where the last file went; stays until the next one or another work order
        self.saved.hide()
        card.body.addWidget(self.saved)
        body.addWidget(card, 1)

    @staticmethod
    def _line():
        label = caption()
        label.setTextFormat(Qt.TextFormat.PlainText)    # names from Ops are never read as markup
        return label

    # ------------------------------------------------------------------ when to ask Ops
    def showEvent(self, event):
        super().showEvent(event)
        if event.spontaneous():
            return      # the window came back from the taskbar; nothing was opened
        self.update_unsent()
        self.search.setFocus()      # a scan on this tab belongs here, never in the work-order field
        if not self._list_fresh:
            self._load_list()
        current = str(self.session_work_order() or "").strip()
        if current and current.upper() != self._followed:
            self._followed = current.upper()
            if current.upper() != self.reference.upper():
                self.open_work_order(current)
                return
        self._show_report()
        if self.reference and not self.jobs.running("report") and (
                self._loaded_at is None or self._clock() - self._loaded_at > STALE_SECONDS):
            self._load()

    def hideEvent(self, event):
        super().hideEvent(event)
        if not event.spontaneous():
            self.dialog.close()     # the scan field of another tab must not sit behind this window
            self._quiet.stop()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange and hasattr(self, "table"):
            self.table.viewport().update()

    def results_changed(self):
        """An outbox changed. When it got shorter Ops has new results: refresh quietly, and not for every one."""
        before = self._pending
        self.update_unsent()
        if self._pending >= before:
            return
        self._loaded_at = None      # what is on screen is old, also when the tab is opened later
        if self.isVisible() and self.reference and not self._quiet.isActive():
            waited = self._clock() - self._asked_at if self._asked_at is not None else QUIET_SECONDS
            self._quiet.start(int(max(0.0, QUIET_SECONDS - waited) * 1000))

    def _quiet_refresh(self):
        if self.isVisible() and self.reference:
            self._load()

    def update_unsent(self):
        try:
            pending, refused = self.unsent_counts()
            files = self.unsent_files()
        except (OSError, ValueError):
            return
        self._pending = pending
        text = " ".join(t for t in (trd.unsent_text(pending, refused), trd.unsent_files_text(*files)) if t)
        self.unsent.setText(text)
        self.unsent.setVisible(bool(text))

    # ------------------------------------------------------------------ load
    def _load_list(self):
        fetch, cache = self.fetch_work_orders, self._cache
        self.jobs.start("list", lambda: wol.load_work_orders(fetch, cache), self._list_done)

    def _list_done(self, value, failure):
        rows, note, fresh = value if value else ([], failure.text, False)
        self._list_fresh = fresh
        self.work_order.set_entries(wol.build_entries(list(rows), datetime.now().astimezone()), note)
        self.work_order.setToolTip(note)

    def _chosen(self):
        self.open_work_order(self.work_order.text())

    def open_work_order(self, reference):
        """Show one work order. The one place the shown work order changes."""
        reference = str(reference or "").strip()
        if not reference:
            return
        if not wol.valid_reference(reference):
            self.notice.setText("Enter a work order number, for example WO-S00473.")
            return
        if reference.upper() != self.reference.upper():
            self.report = None
            self._loaded_at = None
            self._sort, self._which = (None, False), "all"
            self.search.clear()
            self.dialog.close()
            if not self.jobs.running("save"):
                self._show_saved("")
        if reference.upper() != self.reference.upper():
            self.jobs.cancel("drive")       # the folder of the work order that was on screen
        self.reference = reference
        self.work_order.setText(reference)
        self._load()

    def refresh(self):
        self._load_list()
        typed = self.work_order.text().strip()
        if typed and typed.upper() != self.reference.upper():
            self.open_work_order(typed)
        elif self.reference:
            self._load()

    def _load(self):
        reference, provider = self.reference, self._client_provider
        self._quiet.stop()
        self._asked_at = self._clock()
        self.jobs.start("report", lambda: trd.parse_work_order_report(trd.client_from(provider).work_order_test_report(reference)),
                        self._loaded, subject="work order " + reference)
        self._show_report()

    def _loaded(self, report, failure):
        if failure is not None:
            old = f" Showing the report from {trd.when(self.report.as_of)}." if self.report else ""
            self.notice.setText(failure.text + old)
            self._show_report()
            return
        self.notice.clear()
        self.report = report
        self._loaded_at = self._clock()
        self._show_report()

    # ------------------------------------------------------------------ show
    def _show_report(self):
        report, loading = self.report, self.jobs.running("report")
        self.headline.setText(trd.headline(report) if report else self.reference)
        if report and self.local_only():
            self.headline.setText(self.headline.text() + "\n" + LOCAL_ONLY)
        self.loaded.setText("Loading…" if loading else "Loaded " + trd.when(report.as_of) if report else "")
        shown = {key: (value, small) for key, _caption, value, small in trd.tiles(report)} if report else {}
        for key, tile in self.tiles.items():
            value, small = shown.get(key, (trd.DASH, ""))
            tile.set(value)
            tile.unit.setText(small)
        self.tiles["first"].setToolTip(f"{report.first_passed} of {report.first_of} tested serials passed the first time."
                                       if report and report.first_of else "")
        self._show_save_buttons()
        self._show_rows()

    def _show_save_buttons(self):
        ready = self.report is not None and not self.jobs.running("save")
        self.pdf_button.setEnabled(ready)
        self.csv_button.setEnabled(ready)
        self.drive_button.setEnabled(bool(self.reference) and not self.jobs.running("drive"))

    def _show_rows(self, from_top=False):
        rows = self.report.rows if self.report else ()
        counts = trd.filter_counts(rows)
        for key, text in trd.FILTERS:
            self.filters[key].setText(f"{text} {counts[key]}" if self.report else text)
            self.filters[key].setChecked(key == self._which)
            self.filters[key].setEnabled(self.report is not None)
        shown = trd.visible_rows(rows, self._which, self.search.text(), *self._sort)
        chosen, scroll = self.selected_serial(), self.table.verticalScrollBar()
        position = 0 if from_top else scroll.value()    # a refresh leaves the list where the reader had it
        self.model.set_rows(shown)
        if chosen in (serials := [r.serial for r in shown]):
            self.table.selectRow(serials.index(chosen))
        scroll.setValue(position)
        bar = self.table.horizontalHeader()
        bar.setSortIndicatorShown(self._sort[0] is not None)
        if self._sort[0] is not None:
            bar.setSortIndicator(self._sort[0], Qt.SortOrder.DescendingOrder if self._sort[1] else Qt.SortOrder.AscendingOrder)
        self.stack.setCurrentWidget(self.table if shown else self.empty)
        if not shown:
            self.empty.setText("No serial matches." if rows else "This work order has no serials." if self.report else
                               "Loading…" if self.jobs.running("report") else "Nothing to show." if self.reference else CHOOSE)
        self.footer.setText(trd.footer(self.report, len(shown)) if self.report else "")
        if hasattr(self, "dialog"):
            self.dialog.update_neighbours()

    def selected_serial(self):
        index = self.table.currentIndex()
        return self.model.rows[index.row()].serial if index.isValid() and index.row() < len(self.model.rows) else ""

    def shown_serials(self):
        return [r.serial for r in self.model.rows]

    def set_filter(self, key):
        self._which = key
        self._show_rows(from_top=True)

    def _sort_by(self, column):
        """Up, down, then back to the order Ops sent."""
        if column not in trd.SORT_KEYS:
            return
        current, descending = self._sort
        self._sort = (column, False) if column != current else (column, True) if not descending else (None, False)
        self._show_rows(from_top=True)

    # ------------------------------------------------------------------ one serial
    def _open_row(self, row):
        if 0 <= row < len(self.model.rows):
            self.dialog.open_serial(self.model.rows[row].serial)

    def _scanned(self):
        serial = trd.serial_to_open(self.search.text(), self.report.rows if self.report else ())
        if not serial:
            return      # only a search; the list already shows what matches
        self.search.clear()     # ready for the next scan, and Previous / Next have the whole list again
        if serial not in self.shown_serials():
            self.set_filter("all")
        self.dialog.open_serial(serial)

    def _held_here(self, session_id, attempt_id):
        """True when this bench's own PDI records hold the attempt. Reads one row."""
        try:
            has = getattr(self.bench_service(), "has_attempt", None)
            return bool(callable(has) and has(session_id, attempt_id))
        except Exception:
            return False    # the records cannot be read just now; the note says where the readings are

    def _open_bench_log(self, serial, session_id, attempt_id):
        try:
            detail = self.bench_service().serial_history(session_id, serial)
        except Exception:
            detail = None
        if not detail or not detail.get("attempts"):
            self.dialog.notice.setText("The readings could not be opened on this bench.")
            return
        window = serial_detail_dialog.SerialDetailDialog(detail, self.dialog, is_busy=lambda: self.is_busy(),
                                                         stop=lambda: self.stop_run())
        window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        window.report_problem_requested.connect(self.serial_report_requested)
        for row, attempt in enumerate(detail["attempts"]):
            if attempt.get("id") == attempt_id:
                window.attempt_list.setCurrentRow(row)
        window.show()

    # ------------------------------------------------------------------ save
    def save(self, extension):
        if self.report is None or self.jobs.running("save"):
            return
        number, provider = self.report.wo_number, self._client_provider
        path = choose_path(self, trd.file_name(number, extension), self.is_busy())
        if path is None:
            return
        call = "work_order_test_report_" + extension

        def done(saved, failure):
            self._show_save_buttons()
            if failure is not None:
                self.notice.setText(f"The {extension.upper()} of {number} was not saved. {failure.text}")
            self._show_saved("" if failure is not None else f"Saved: {saved}")
        self.jobs.start_save(path, lambda: getattr(trd.client_from(provider), call)(number), done, subject="work order " + number)
        self._show_save_buttons()
        self._show_saved(f"Downloading the {extension.upper()} of {number}…")

    def _show_saved(self, text):
        self.saved.setText(text)
        self.saved.setVisible(bool(text))

    # ------------------------------------------------------------------ the archive
    def open_drive(self):
        """Ask Ops for the work order's Drive folder and open it in the browser. Not while a test runs: the browser would
        cover the Stop button."""
        if not self.reference or self.jobs.running("drive"):
            return
        if self.is_busy():
            self.notice.setText(TEST_RUNNING)
            return
        number, provider = self.reference, self._client_provider

        def done(url, failure):
            self._show_save_buttons()
            if failure is not None:
                self.notice.setText(failure.text)
            elif self.is_busy():
                self.notice.setText(TEST_RUNNING)
            elif not self.open_url(url):
                self.notice.setText("The browser could not be opened.")
            else:
                self.notice.clear()
        self.jobs.start("drive", lambda: trd.drive_folder(trd.client_from(provider).work_order_archive(number), number), done,
                        subject="work order " + number)
        self._show_save_buttons()

    # ------------------------------------------------------------------ end
    def reset(self):
        """After sign-out: nothing of the last person's work stays on screen."""
        for slot in ("report", "save", "drive"):
            self.jobs.cancel(slot)
        self._quiet.stop()
        self.report, self.reference, self._followed, self._loaded_at = None, "", "", None
        self._sort, self._which = (None, False), "all"
        self.work_order.setText("")
        self.search.clear()
        self.notice.clear()
        self._show_saved("")
        self.dialog.reset()
        self._show_report()

    def dispose(self):
        self._quiet.stop()
        self.jobs.close()
        self.dialog.dispose()
