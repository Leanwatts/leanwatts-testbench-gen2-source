"""Read-only view of the BAXY station attempt."""
from datetime import datetime

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QHeaderView, QLabel, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget

from . import theme
from .pdi.aft import plan
from .pdi.baxy_report import verdict
from .pdi.summary import unity_estimate


def finished_local(stamp):
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone().strftime("%d %b %Y  %H:%M:%S")
    except (ValueError, OverflowError, OSError):
        return "—"


class AftLive(QWidget):
    def __init__(self):
        super().__init__()
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(3)
        self.title = QLabel()
        self.title.setWordWrap(True)
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.dc = QLabel()
        self.dc.setStyleSheet(f"color:{theme.TEXT}; font-size:20px; font-weight:700;")
        self.ac = QLabel()
        self.ac.setStyleSheet(f"color:{theme.TEXT2}; font-size:13px;")
        self.grid = grid = QTableWidget(0, 4)
        grid.setHorizontalHeaderLabels(["Test", "Specification", "Reading", "State"])
        grid.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        grid.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        grid.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        grid.setShowGrid(False)
        grid.setAlternatingRowColors(True)
        grid.setWordWrap(False)
        grid.setStyleSheet(f"QTableWidget {{ background:{theme.BG_CARD}; alternate-background-color:{theme.BG_ROW_ALT}; "
                           "font-size:13px; } QTableWidget::item { padding: 1px 4px; }")
        grid.verticalHeader().hide()
        grid.verticalHeader().setMinimumSectionSize(22)
        grid.verticalHeader().setDefaultSectionSize(26)
        grid.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        grid.horizontalHeader().setMinimumSectionSize(100)
        grid.setColumnWidth(0, 160)
        grid.setColumnWidth(1, 167)
        grid.setColumnWidth(3, 105)
        for widget in (self.title, self.dc, self.ac, grid):
            box.addWidget(widget, int(widget is grid))
        self.stale = QTimer(self)
        self.stale.setSingleShot(True)
        self.stale.timeout.connect(lambda: self.clear_live("Awaiting fresh DC data"))
        self.recipe = None
        self.reset()

    def banner(self, text, color):
        self.title.setText(text)
        self.title.setStyleSheet(f"color:{color}; font-size:14px; font-weight:700; padding:2px 0;")

    def clear_live(self, text):
        self.stale.stop()
        self.dc.setText(text)
        self.ac.setText("EIC   —     /     Estimated efficiency at PF 1.00")

    def reset(self, recipe=None):
        self.recipe = recipe
        self.clear_live("DC     — V        — A        — W")
        self.banner("AFT    /    Waiting for a scan", theme.ACCENT_SOFT)
        rows = plan(recipe) if recipe else []
        self.index = {}
        self.grid.setRowCount(len(rows))
        for i, (key, title, spec) in enumerate(rows):
            self.index[key] = i
            for col, value in enumerate((f"{i+1:02}   {title}", spec, "—", "WAITING")):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                if col == 3:
                    item.setForeground(QColor(theme.MUTED))
                self.grid.setItem(i, col, item)
            if getattr(recipe, "run_" + key, True) is False:
                self.update_step(key, "SKIPPED", "Disabled in recipe")
            if key in ("point1", "point2"):
                vl, vh, al, ah = recipe.bounds(int(key[-1]))
                self.grid.item(i, 1).setToolTip(f"{spec}   /   {vl:g}–{vh:g} V, {al:g}–{ah:g} A")
        self.grid.scrollToTop()

    def update_step(self, key, state, value):
        if key not in self.index:
            return
        i = self.index[key]
        color = {"RUNNING": theme.INFO, "PASS": theme.SUCCESS, "FAIL": theme.DANGER,
                 "REVIEW": theme.WARNING, "BLOCKED": theme.WARNING, "SKIPPED": theme.WARNING}.get(state, theme.MUTED)
        for col in range(4):
            item = self.grid.item(i, col)
            item.setBackground(QColor(theme.BORDER_INPUT if state == "RUNNING" else
                                      theme.BG_ROW_ALT if i % 2 else theme.BG_CARD))
            if col >= 2:
                item.setText((value or "—") if col == 2 else state)
                item.setToolTip(item.text())
                item.setForeground(QColor(color))
        if state == "RUNNING":
            self.grid.scrollToItem(self.grid.item(i, 0))
            self.banner(f"AFT    /    {self.grid.item(i, 0).text()}     ·     {value}", color)

    def preview(self, v, a):
        # The paired row follows separately. A preview never contributes to grading or storage.
        self.stale.start(3000)
        self.dc.setText(f"DC     {v:.3f} V        {a:.3f} A        {v*a:,.1f} W")

    def live(self, v, a, ac_v, ac_a):
        if v is None or a is None:
            self.clear_live("DC unavailable")
            return
        self.preview(v, a)
        watts, eff = unity_estimate(ac_v, ac_a, v, a)
        source = f"{ac_v:.1f} V    {ac_a:.3f} A" if watts is not None else "—"
        estimate = f"{eff:.2f}%" if eff is not None else "—"
        self.ac.setText(f"Last paired EIC    {source}        /        Est. efficiency    {estimate}    (PF 1.00)")

    def finish(self, result, error):
        self.clear_live("DC verification unavailable")
        if result is None:
            self.banner(error or "REVIEW    /    Check shutdown", theme.DANGER)
            return
        d = result.details or {}
        for key, step in d.get("aft_steps", {}).items():
            self.update_step(key, step["state"], step["value"])
        v = d.get("can", {}).get("final_v")
        if v is not None:
            self.dc.setText(f"Final DC     {v:.3f} V")
        state = verdict({"simulation": result.simulation, "result": result.result, "details": d})
        message = "AFT " + state
        if not result.shutdown_verified:
            message = "SHUTDOWN UNVERIFIED    /    Switch charger off and check station"
        elif state == "INCOMPLETE":
            message += "    /    Basic checks passed. Protection checks outstanding."
        elif result.reasons:
            message += "    /    " + str(result.reasons[0])
        self.banner(message, theme.DANGER if not result.shutdown_verified or state == "FAIL"
                    else theme.SUCCESS if state == "PASS" else theme.WARNING)
