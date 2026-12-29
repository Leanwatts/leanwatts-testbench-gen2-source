"""The PDI tab: AKASA 57 V / 25 A inspection with a Maynuo load and an EIC analyzer.

Start screen (work order or individual test, instruments, recipe) and scan screen (four phase tiles,
live readings, result, results table, pending serials). All measuring runs in the engine on the controller's
worker thread; this page only shows state. Construction opens nothing.
"""
from __future__ import annotations

from pathlib import Path
import csv
import math
import re
from datetime import datetime

from PySide6.QtCore import QDate, QThreadPool, QTimer, Qt, Signal
import time
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDateEdit, QDialog, QGridLayout, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout, QFrame,
    QHBoxLayout, QHeaderView, QLabel, QInputDialog, QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QSizePolicy, QListWidget, QTabBar, QTabWidget, QSpinBox, QStyle, QStackedWidget, QTableWidget, QTableWidgetItem, QVBoxLayout,
    QWidget,
)

from . import applog, debug_report_dialog, theme
from .operator_signin import SignedInBar
from .pdi_controller import HandoverNeeded
from .pdi_live import Chip, HeroTile, StageCell
from .pdi_trace import PdiTrace
from .pdi.recipe import FIELDS as RECIPE_FIELDS
from .pdi_controller import PHASES, PHASE_TITLES, phase_key
from . import pdi_worklist, serial_detail_dialog
from . import work_order_list as wol
from .session_page import WorkOrderCombo, _FetchJob
from .worklist import Worklist
from .pdi import wo_recipe
from .pdi.summary import firmware_label

WORK_ORDER_TEXT = re.compile(r"WO-S[0-9]{5}", re.IGNORECASE)
AUTO_LOAD_MS = 450  # wait for the operator to stop typing before asking Ops for the serials

EFFICIENCY_NOTE = "PF = AC W / (V × A) · Efficiency uses measured AC watts"
TABLE_COLUMNS = ("Seq", "AKASA serial", "OEM serial", "OCV V", "55 V V", "55 V A", "Cutoff V", "Peak A", "Result", "Attempts")
MAX_PENDING_SHOWN = 30

_tint = theme.rgba  # theme colour with an alpha, for the banner and reason tints


def caption(value="", *, large=False):
    label = QLabel(value)
    label.setWordWrap(True)
    label.setMinimumWidth(0)
    label.setObjectName("Caption")
    if large:
        label.setStyleSheet("font-size: 23px; font-weight: 600;")
    return label


def fmt(value, decimals=3, unit=""):
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        return "—"
    return f"{value:.{decimals}f}" + (" " + unit if unit else "")


def pick(row, *keys):
    """First present value among keys, looking in the row and in its measurements."""
    for source in (row, row.get("measurements") if isinstance(row.get("measurements"), dict) else {}):
        for key in keys:
            if source.get(key) is not None:
                return source[key]
    return None


def nested(row, group, key):
    data = pick(row, group)
    return data.get(key) if isinstance(data, dict) else None


def verdict_key(result):
    key = str(result or "").upper()
    return key if key in ("PASS", "FAIL", "REVIEW", "SIMULATION") else "REVIEW"


def segmented(*buttons):
    frame = QFrame()
    frame.setObjectName("Segmented")
    row = QHBoxLayout(frame)
    row.setContentsMargins(4, 4, 4, 4)
    row.setSpacing(2)
    for button in buttons:
        button.setObjectName("SegTab")
        button.setCheckable(True)
        row.addWidget(button)
    return frame


class RecipeDialog(QDialog):
    """Edit the test recipe. Limits and ranges come from the engine; the engine validates on save."""

    def __init__(self, service, parent=None, *, new_model=False):
        super().__init__(parent)
        self.service = service
        self.fields = getattr(service, "fields", RECIPE_FIELDS)
        self.saved = None
        self.setWindowTitle("Test recipe")
        self.setMinimumWidth(460)
        body = QVBoxLayout(self)
        heading = QLabel("Test recipe")
        heading.setStyleSheet("font-size: 23px; font-weight: 600;")
        body.addWidget(heading)
        body.addWidget(caption(getattr(service, "description", "Changes apply to future tests only. Each test keeps the recipe it ran with. "
                               "The 53 V and 55 V set-points and the 0.1 A step are fixed.")))
        current = service.recipe().to_dict()
        form = QFormLayout()
        self.sections = getattr(service, "sections", ())
        self.forms = {}
        if self.sections:
            self.setMinimumWidth(690)
            self.setWindowTitle("BAXY 16S test recipe")
            heading.setText("BAXY 16S test recipe")
            self.tabs = QTabWidget()
            body.addWidget(self.tabs)
            for title, keys in self.sections:
                panel = QWidget()
                section = QFormLayout(panel)
                section.addRow(caption(service.instructions[self.tabs.count()]))
                self.tabs.addTab(panel, title)
                for k in keys:
                    self.forms[k] = section
            self.adapter = QComboBox()
            self.adapter.addItem("ZLG USBCAN-I", "zlg")
            self.adapter.addItem("Waveshare USB-CAN-B · CAN1", "waveshare")
            self.adapter.setCurrentIndex(self.adapter.findData(current.get("adapter", "zlg")))
            self.forms["index"].addRow("CAN adapter", self.adapter)
            from .pdi.variant import SCAN_MODES
            self.scan_mode = QComboBox()
            for code, label in SCAN_MODES.items():
                self.scan_mode.addItem(label, code)
            self.scan_mode.setCurrentIndex(self.scan_mode.findData(current.get("scan_mode", "shared")))
            self.forms["index"].addRow("Serial scans", self.scan_mode)
            self.import_button = QPushButton()
            self.import_button.clicked.connect(self._install_station)
            self.forms["index"].addRow(self.import_button)
            self._station_status()
            if getattr(service, "qualification_order", None):
                plan = QPushButton("AFT test sequence")
                def show_plan():
                    steps = "\n".join(f"{i}. {name}" for i, name in enumerate(service.qualification_order, 1))
                    QMessageBox.information(self, "AFT qualification plan",
                                            steps + "\n\nChoose optional tests in steps 3, 5, 7, 8 and 9. Skipped or blocked checks leave AFT incomplete. "
                                            "The live station retains its approved command and trip limits.")
                plan.clicked.connect(show_plan)
                def review_trace():
                    filename, _ = QFileDialog.getOpenFileName(self, "Recorded AFT observations", "", "Maynuo CSV or AFT JSON (*.csv *.json)")
                    if not filename:
                        return
                    from .pdi.protection import review_capture
                    try:
                        if Path(filename).suffix.lower() == ".csv":
                            from .pdi.short_trace import review_maynuo
                            message = review_maynuo(filename, service.recipe())
                        else:
                            message = review_capture(filename)
                    except (ValueError, OSError, OverflowError, RecursionError, csv.Error) as exc:
                        message = f"Capture could not be evaluated. {exc}"
                    box = QMessageBox(self)
                    box.setWindowTitle("Offline AFT review")
                    box.setTextFormat(Qt.TextFormat.PlainText)
                    box.setText(message)
                    box.exec()

                review = QPushButton("Review recorded protection data…")
                review.clicked.connect(review_trace)
                actions = QHBoxLayout()
                actions.addWidget(plan)
                actions.addWidget(review)
                body.addLayout(actions)
            self.power = caption()
            body.addWidget(self.power)
        self.model_name = None
        groups = getattr(service, "groups", ())
        if groups:
            self.setMinimumWidth(580)
            self.setWindowTitle("Standard ATF")
            heading.setText("Standard ATF · " + ("Add model" if new_model else current["model"]))
            if new_model:
                self.model_name = QLineEdit()
                self.model_name.setPlaceholderText("Customer and model")
                self.model_name.setMaxLength(40)
                body.addWidget(self.model_name)
                body.addWidget(caption("Starting from Ruchira 60-20. Check all four sections before saving."))
            self.tabs = QTabWidget()
            for title, keys in groups:
                panel = QWidget()
                group_form = QFormLayout(panel)
                self.tabs.addTab(panel, title)
                self.forms.update({key: group_form for key in keys})
            body.addWidget(self.tabs)
        self.spins = {}
        self.checks = {}
        for key, label, default, low, high, step in self.fields:
            if type(default) is bool:
                box = self.checks[key] = QCheckBox(label)
                box.setChecked(current.get(key, default))
                box.setToolTip("Clear to skip this test for future attempts. AFT will be incomplete.")
                self.forms.get(key, form).addRow(box)
                continue
            spin = QDoubleSpinBox()
            spin.setDecimals(0 if key == "count" else 3 if step < 0.01 else 2 if step < 0.1 else 1 if step < 1 else 0)
            spin.setRange(low, high)
            spin.setSingleStep(step)
            if key in getattr(service, "required_limits", ()):
                spin.setSpecialValueText("Set before testing")
            spin.setValue(float(current.get(key, default)))
            spin.setToolTip(f"{low} to {high}; default {default}")
            if key == "firmware" and self.sections:
                def show_firmware(value, field=spin):
                    field.setSuffix("   /   " + firmware_label(int(value)))
                spin.valueChanged.connect(show_firmware)
                show_firmware(spin.value())
                label = "Expected firmware byte (decimal)"
            self.spins[key] = spin
            self.forms.get(key, form).addRow(f"{label}  ({low} to {high})", spin)
        if self.sections:
            self.basic_stop = self.checks.pop("basic_stop")
            self.basic_stop.setToolTip("Send CAN STOP with the load connected after Point 2. Verify low output, then switch the load off. No restart.")
            self.basic_button = QPushButton("Basic tests only")
            self.basic_button.setToolTip("Keep identity, OCV, both operating points and verified STOP. No unload ramp or restart. Save to apply.")
            self.basic_button.clicked.connect(lambda: self.basic_stop.setChecked(True))
            options = QHBoxLayout()
            options.addWidget(self.basic_button)
            self.section_reset = QPushButton("Reset this section")
            self.section_reset.setToolTip("Restore defaults for this tab only, including its test switches. Review before saving.")
            self.section_reset.clicked.connect(self._section_defaults)
            options.addWidget(self.section_reset)
            self.optional_status = caption()
            options.addWidget(self.optional_status, 1)
            body.addLayout(options)
            def refresh_options():
                direct = self.basic_stop.isChecked()
                for box in self.checks.values():
                    box.setEnabled(not direct)
                    if direct:
                        box.setChecked(False)
                for name in ("down4", "unload_step_a", "down_s", "unload_dip_s", "off_wait_s"):
                    self.spins[name].setEnabled(not direct)
                for parent_key, child in (("run_soc", "run_lcd"), ("run_timeout", "run_restart")):
                    enabled = self.checks[parent_key].isChecked()
                    self.checks[child].setEnabled(enabled)
                    if not enabled:
                        self.checks[child].setChecked(False)
                count = sum(not box.isChecked() for box in self.checks.values())
                self.optional_status.setText(f"{count} skipped • AFT incomplete • Save to apply" if count else "All optional checks enabled")
                if direct:
                    self.optional_status.setText(f"STOP at Point 2 • {count} skipped • AFT incomplete • Save to apply")
            self.basic_stop.toggled.connect(refresh_options)
            for box in self.checks.values():
                box.toggled.connect(refresh_options)
            refresh_options()
            for key, fields in (("run_soc", ("soc1", "soc2", "soc_s")),
                                ("run_unload", ("down1", "down2", "down3")),
                                ("run_timeout", ("pause_s", "decay_s")), ("run_restart", ("restart_s",)),
                                ("run_short", ("short_s", "recovery_s", "short_zero_a", "short_can_s")),
                                ("run_clamp", ("clamp_min", "clamp_max")),
                                ("run_voltage", ("max_voltage",)), ("run_cutoff", ("cutoff_low", "cutoff_high"))):
                for name in fields:
                    self.spins[name].setEnabled(self.checks[key].isChecked())
                    self.checks[key].toggled.connect(self.spins[name].setEnabled)
            self.spins["current2"].setSpecialValueText("Same as setpoint 1")
            self.point_preset = QPushButton("Use setpoints    53 V, 55 A    /    57 V, 50 A")
            def apply_preset():
                from .pdi.variant import CanRecipe
                preset = CanRecipe.parse(service.operating_preset).to_dict()
                for field in service.operating_preset.keys() | {"v1_min", "v1_max", "a1_min", "a1_max",
                                                              "v2_min", "v2_max", "a2_min", "a2_max"}:
                    value = preset[field]
                    self.spins[field].setValue(value)
            self.point_preset.clicked.connect(apply_preset)
            self.forms["current"].addRow(self.point_preset)
            for key in ("cv1", "cv2", "current", "current2"):
                self.spins[key].valueChanged.connect(self._power_preview)
            self._power_preview()
            self.tabs.setCurrentIndex(0)
        elif groups:
            if not new_model and current["model"] == "Ruchira 60-20":
                for key in ("nominal", "rated"):
                    self.spins[key].setEnabled(False)
        else:
            body.addLayout(form)
        self.error = theme.NoticeLabel("danger")
        body.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
                                   | QDialogButtonBox.StandardButton.RestoreDefaults)
        buttons.button(QDialogButtonBox.StandardButton.Save).setObjectName("Primary")
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.StandardButton.RestoreDefaults).clicked.connect(self._defaults)
        body.addWidget(buttons)

    def _station_status(self):
        from .pdi.station import Profile
        try:
            if Profile.read().soc_id is None:
                self.import_button.setText("Upgrade to the 16S profile with SOC")
                return
            self.import_button.setText("Local 16S profile verified")
            self.import_button.setEnabled(False)
        except ValueError:
            self.import_button.setText("Install local CAN profile…")

    def _install_station(self):
        from .pdi.station import Profile
        code, ok = QInputDialog.getText(self, "This Windows account", "Paste approved station profile",
                                        QLineEdit.EchoMode.Password)
        if ok:
            try:
                profile = Profile(code)
                if profile.soc_id is None:
                    raise ValueError("The 16S profile must support SOC.")
                profile.install()
                self._station_status()
                self.error.clear()
            except (ValueError, OSError) as exc:
                self.error.setText(str(exc))

    def _power_preview(self, *_):
        a = self.spins["current"].value()
        b = self.spins["current2"].value() or a
        v, u = (self.spins[k].value() for k in ("cv1", "cv2"))
        self.power.setText(f"Setpoint 1  {v:g} V, {a:g} A  ({v*a:,.0f} W)   /   "
                           f"Setpoint 2  {u:g} V, {b:g} A  ({u*b:,.0f} W)")

    def values(self):
        values = {key: (int(round(spin.value())) if key == "count" else round(spin.value(), 6))
                  for key, spin in self.spins.items()}
        if self.sections:
            values["adapter"] = self.adapter.currentData()
            values["scan_mode"] = self.scan_mode.currentData()
            values["basic_stop"] = self.basic_stop.isChecked()
            values.update({k: box.isChecked() for k, box in self.checks.items()})
        return values

    def _section_defaults(self):
        index = self.tabs.currentIndex()
        self._restore_fields(set(self.sections[index][1]))
        self.error.setText("Section defaults restored. Review enabled tests and limits before saving.")

    def _defaults(self):
        self._restore_fields(None)

    def _restore_fields(self, keys):
        if self.sections and (keys is None or "basic_stop" in keys):
            self.basic_stop.setChecked(False)
        if self.sections and (keys is None or "index" in keys):
            self.adapter.setCurrentIndex(self.adapter.findData("waveshare"))
            self.scan_mode.setCurrentIndex(self.scan_mode.findData("shared"))
        for key, _label, default, *_ in self.fields:
            if keys is not None and key not in keys:
                continue
            if key == "basic_stop":
                continue
            if key in self.checks:
                self.checks[key].setChecked(default)
            else:
                self.spins[key].setValue(float(default))

    def _save(self):
        try:
            if self.model_name is not None:
                self.saved = self.service.create(self.model_name.text(), self.values())
            else:
                self.saved = self.service.save_recipe(self.values())
        except (ValueError, OSError) as exc:
            self.error.setText(str(exc))
            return
        self.accept()


class PdiRecipesPage(QWidget):
    """Show the persisted PDI recipe. Both entry points use the same validated editor."""

    def __init__(self, page):
        super().__init__()
        self.page = page
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        self.heading = caption("AKASA 57 V / 25 A", large=True)
        header.addWidget(self.heading, 1)
        self.edit = QPushButton("Edit recipe")
        self.edit.setObjectName("Primary")
        self.edit.clicked.connect(self._edit)
        header.addWidget(self.edit)
        layout.addLayout(header)
        self.note = caption()
        layout.addWidget(self.note)
        self.table = QTableWidget(len(RECIPE_FIELDS), 3)
        self.table.setHorizontalHeaderLabels(["Parameter", "Saved value", "Allowed range"])
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table, 1)
        self.categories = QTabBar()
        self.categories.setMaximumHeight(46)
        layout.insertWidget(layout.indexOf(self.table), self.categories)
        self.categories.hide()
        self.categories.currentChanged.connect(self._filter_fields)

    def _filter_fields(self, index):
        sections = getattr(self, "_sections", ())
        keys = sections[index][1] if 0 <= index < len(sections) else None
        if keys and hasattr(self, "_step_notes"):
            self.note.setText(self._step_notes[index])
        for row, (key, *_) in enumerate(getattr(self, "_fields", ())):
            self.table.setRowHidden(row, keys is not None and key not in keys)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def refresh(self):
        controller = self.page.controller
        service = controller.service
        self.edit.setEnabled(service is not None and not controller.busy)
        if service is None:
            self.table.clearContents()
            self.note.setText(controller.service_error)
            return
        self.heading.setText(self.page.variant_title)
        fields = getattr(service, "fields", RECIPE_FIELDS)
        self._fields = fields
        sections = getattr(service, "sections", ())
        if sections != getattr(self, "_sections", ()):
            self._sections = sections
            self.categories.blockSignals(True)
            while self.categories.count():
                self.categories.removeTab(0)
            for title, _ in sections:
                self.categories.addTab(title)
            self.categories.blockSignals(False)
        self.categories.setVisible(bool(sections))
        self.table.setRowCount(len(fields))
        self._filter_fields(self.categories.currentIndex())
        values = service.recipe().to_dict()
        self.note.setText("OCV  →  CV 53 V  →  CV 55 V  →  CC taper in 0.1 A steps. Changes apply to future tests.")
        if self.page.variant == "standard":
            self.note.setText(f"OCV {values['ocv_min']:g}–{values['ocv_max']:g} V   →   "
                              f"CV {values['cv1']:g} V   →   CV {values['cv2']:g} V   →   "
                              f"CC taper by {values['decrement']:g} A   →   Verify load OFF")
        if self.page.variant == "baxy":
            name = "Waveshare USB-CAN-B" if values["adapter"] == "waveshare" else "ZLG USBCAN-I"
            self._step_notes = [f"{name}   /   {note}" for note in service.instructions]
            from .pdi.variant import SCAN_MODES
            self._step_notes[0] = SCAN_MODES[values["scan_mode"]] + "  /  " + self._step_notes[0]
            self._filter_fields(self.categories.currentIndex())
        for row, (key, label, default, low, high, _) in enumerate(fields):
            saved = values.get(key, default)
            display = "Set before testing" if key in getattr(service, "required_limits", ()) and not saved else f"{saved:g}"
            if self.page.variant == "baxy" and key == "firmware":
                display = firmware_label(saved)
            if self.page.variant == "baxy" and key == "current2" and not saved:
                display = "Same as setpoint 1"
            limits = f"{low:g} – {high:g}"
            if type(default) is bool:
                display = "Enabled" if saved else "Skip"
                limits = "Run or skip"
            for column, value in enumerate((label, display, limits)):
                self.table.setItem(row, column, QTableWidgetItem(value))

    def _edit(self):
        if not self.page.controller.busy:
            self.page._edit_recipe()
            self.refresh()


class RangeDialog(QDialog):
    def __init__(self, first, last, parent=None, bounds=None):
        super().__init__(parent)
        self.setWindowTitle("Edit range")
        body = QVBoxLayout(self)
        body.addWidget(caption("Select the OEM serial positions for this work order. "
                               "Range changes are kept in the session history."))
        form = QFormLayout()
        self.bounds = bounds  # the first and last unit Ops lists; a hint only, any 1-9999 range may be chosen
        self.first = QSpinBox()
        self.first.setRange(1, 9999)
        self.first.setValue(first)
        self.last = QSpinBox()
        self.last.setRange(1, 9999)
        self.last.setValue(last)
        form.addRow("First", self.first)
        form.addRow("Last", self.last)
        body.addLayout(form)
        self.hint = theme.NoticeLabel("warning")
        body.addWidget(self.hint)
        self.first.valueChanged.connect(self._update_hint)
        self.last.valueChanged.connect(self._update_hint)
        self._update_hint()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        body.addWidget(buttons)


    def _update_hint(self, *_):
        self.hint.setText(range_hint(self.bounds, self.first.value(), self.last.value()))


def range_hint(bounds, first, last):
    """Visible warning when the chosen range reaches outside the units Ops lists ('' when inside or unknown)."""
    if not bounds:
        return ""
    low, high = bounds
    if first < low or last > high:
        return (f"Outside the units Ops lists for this work order ({int(low):04d}\u2013{int(high):04d}). "
                "Each OEM serial is still checked against the Ops list when scanned.")
    return ""


class DispatchDateDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("AKASA Excel")
        body = QVBoxLayout(self)
        body.addWidget(caption("Enter the dispatch date for the workbook header."))
        self.date = QDateEdit(QDate.currentDate())
        self.date.setCalendarPopup(True)
        self.date.setDisplayFormat("dd MMM yyyy")
        body.addWidget(self.date)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        body.addWidget(buttons)

    def value(self):
        return self.date.date().toString("yyyy-MM-dd")


class PdiReportsPage(QWidget):
    """Export historical reports without opening a session for testing."""
    def __init__(self, page):
        super().__init__()
        self.page = page
        self.records = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.addWidget(caption("All Sessions Reports", large=True))
        layout.addWidget(caption("Open and completed inspections saved on this station"))
        self.sessions = QComboBox()
        self.sessions.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        layout.addWidget(self.sessions)
        self.summary = caption()
        layout.addWidget(self.summary)
        row = QHBoxLayout()
        self.formats = QComboBox()
        self.download = QPushButton("Download report")
        self.download.setObjectName("Primary")
        row.addWidget(self.formats, 1)
        row.addWidget(self.download)
        layout.addLayout(row)
        self.location = caption()
        self.status = caption()
        for label in (self.location, self.status):
            label.setTextFormat(Qt.TextFormat.PlainText)
            layout.addWidget(label)
        layout.addStretch()
        self.sessions.currentIndexChanged.connect(self.selection)
        self.download.clicked.connect(self.save)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def refresh(self):
        previous = self.sessions.currentData()
        self.sessions.clear()
        self.records.clear()
        self.selection()
        service = self.page.controller.service
        if service is None:
            self.status.setText(self.page.controller.service_error)
            return
        try:
            for item in service.list_sessions():
                sid = item["id"]
                self.records[sid] = item
                label = item.get("work_order") or "Individual"
                state = "Closed" if item.get("ended") else "Open"
                when = str(item.get("created_at", sid))[:19].replace("T", " ")
                self.sessions.addItem(f"{label}  ·  {when} UTC  ·  {state}", sid)
            if previous in self.records:
                self.sessions.setCurrentIndex(self.sessions.findData(previous))
            if not self.records:
                self.status.setText("No saved inspections yet.")
        except Exception as exc:
            self.status.setText(str(exc))

    def selection(self, *_):
        self.formats.clear()
        self.summary.clear()
        self.location.clear()
        self.status.clear()
        item = self.records.get(self.sessions.currentData())
        self.download.setEnabled(bool(item))
        if not item:
            return
        kind = "Simulation" if item.get("simulation") else "Inspection"
        self.summary.setText(f"{kind}  ·  {item.get('tested', 0)} units  ·  {item.get('attempts', 0)} attempts")
        self.formats.addItem("LW PDI (.csv)" if self.page.variant == "baxy" else "Full results (.csv)", "full")
        if self.page.variant == "standard":
            self.formats.insertItem(0, "Standard ATF (.xlsx)", "summary")
            self.formats.setCurrentIndex(0)
        if self.page.variant == "baxy":
            self.formats.addItem("Leanwatts AFT batch report (.xlsx)", "summary")
        if self.page.variant == "akasa":
            self.formats.addItem("AKASA PDI (.xlsx)", "akasa")
        if item.get("mode") == "wo":
            self.formats.addItem("Work-order range (.csv)", "range")
        self.formats.addItem("Backup with all attempts (.json)", "backup")
        service = self.page.controller.service
        if getattr(service, "reports_dir", None):
            locate = getattr(service, "report_location", service.report_folder)
            self.location.setText(f"Report folder  ·  {locate(item['id'])}")

    def save(self):
        if self.page.controller.busy or self.sessions.currentData() not in self.records:
            return
        action = {"summary": self.page._export_summary, "full": self.page._export_full_csv, "akasa": self.page._export_akasa,
                  "range": self.page._export_range_csv, "backup": self.page._save_backup}
        self.status.setText(action[self.formats.currentData()](session_id=self.sessions.currentData()) or "")


class PdiPage(QWidget):
    _worklist_loaded = Signal(int, str, object, object, str)  # generation, reference, worklist, tested count, error
    _worklist_refreshed = Signal(object, str, str, str)  # new list, akasa serial, oem serial, error
    _orders_loaded = Signal(int, object, str)                 # generation, rows, note
    _recipe_loaded = Signal(int, str, object, str)            # generation, reference, WorkOrderRecipe or None, message
    _session_recipe_loaded = Signal(str, object, str, str)    # session id, WorkOrderRecipe or None, message, failure code
    serial_report_requested = Signal(dict)  # {"work_order","serial","session_id","attempt_id"} from the serial detail window
    work_order_report_requested = Signal(str)  # show this work order in the Test reports tab

    def __init__(self, controller, client_provider, parent=None, data_dir=None):
        super().__init__(parent)
        self.setObjectName("Root")
        self.controller = controller
        # Injected by the app: fetch_worklist(wo_ref) -> Ops serial list (raises ValueError with a plain message).
        self.fetch_worklist = None
        # fetch_work_orders() -> the dropdown list; fetch_pdi_results(wo_ref) -> Ops PDI results (optional, for the tested count).
        self.fetch_work_orders = None
        self.fetch_pdi_results = None
        # Work-order recipes from Ops (station setting `work_order_recipes`, off by default, set by the app):
        # work_order_recipes_enabled() -> bool; fetch_work_order_recipe(wo_ref) -> Ops JSON or raises wo_recipe.OpsRecipeError.
        self.work_order_recipes_enabled = lambda: False
        self.fetch_work_order_recipe = None
        self._wo_recipe = None
        self._wo_recipe_error = ""
        self._wo_recipe_loading = False
        self._records_ok = True  # False while the PDI records cannot be opened (set by refresh_start)
        self._recipe_generation = 0
        self._recipe_pool = QThreadPool(self)
        self._recipe_pool.setMaxThreadCount(1)
        self._wo_cache = wol.WorkOrderCache(data_dir) if data_dir is not None else None
        self._worklist = None
        self._worklist_ref = ""
        self._last_wo_text = ""
        self._sync_note = ""
        self._loading_ref = ""
        self._worklist_generation = 0
        self._orders_generation = 0
        self._orders_refreshing = False
        self._orders_shown = False
        self._closing = False
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._orders_pool = QThreadPool(self)
        self._orders_pool.setMaxThreadCount(1)
        self._auto_timer = QTimer(self)
        self._auto_timer.setSingleShot(True)
        self._auto_timer.setInterval(AUTO_LOAD_MS)
        self._auto_timer.timeout.connect(self._download)
        self._worklist_loaded.connect(self._worklist_done)
        self._worklist_refreshed.connect(self._refresh_done)
        self.variant = "akasa"
        self.refresh_pending = False
        self._refresh_tried = None
        self._orders_loaded.connect(self._orders_done)
        self._recipe_loaded.connect(self._recipe_done)
        self._session_recipe_loaded.connect(self._session_recipe_done)
        self._load_ports = []
        self._eic_ports = []
        self._last_result = None
        self._cur_stage = None       # the stage the engine reported as running
        self._stage_started = {}     # stage key -> time.monotonic() when it began
        self._stage_last = {}        # stage key -> last (volts, amps) seen while it ran
        self._peak_a = None
        self._recipe_limits = {}
        self._stage_timer = QTimer(self)  # runs only while a test is active
        self._stage_timer.setInterval(1000)
        self._stage_timer.timeout.connect(self._tick_stage)
        self._instruments_ok = False  # set by a passing Check connection; required before a test starts
        self._build(client_provider)
        controller.phase.connect(self._on_phase)
        controller.final.connect(self._on_final)
        self.serial_report_requested.connect(self._report_serial_problem)
        controller.reading.connect(self._on_reading)
        if hasattr(controller, "dc_preview"):
            controller.dc_preview.connect(self.aft_live.preview)
        if hasattr(controller, "aft"):
            controller.aft.connect(self.aft_live.update_step)
        controller.log.connect(self._on_log)
        controller.prompt.connect(self._on_prompt)
        controller.attempt_finished.connect(self._on_finished)
        controller.checked.connect(self._on_checked)
        controller.active_changed.connect(self._on_active)
        controller.queue_changed.connect(self._queue_status)
        self._set_mode("wo")
        self.stack.setCurrentIndex(0)  # the store is read on first show, not at construction

    # ------------------------------------------------------------------ build
    def _build(self, client_provider):
        body = QVBoxLayout(self)
        body.setContentsMargins(0, 10, 0, 0)
        body.setSpacing(10)
        header = QHBoxLayout()
        self.inspection_heading = caption("PDI inspection · AKASA", large=True)
        header.addWidget(self.inspection_heading)
        header.addStretch(1)
        self.signin = SignedInBar(client_provider)
        header.addWidget(self.signin, 2)
        self.report_button = QPushButton("Report a problem")
        self.report_button.clicked.connect(self._report_problem)
        header.addWidget(self.report_button)
        body.addLayout(header)
        self.banner = QLabel("")
        self.banner.setWordWrap(True)
        self.banner.setStyleSheet(theme.pill_css(theme.WARNING, 0.16, theme.FONT_NOTICE) + " border-radius: 14px; padding: 10px 14px; font-weight: 700;")
        self.banner.hide()
        body.addWidget(self.banner)
        self.stack = QStackedWidget()
        body.addWidget(self.stack, 1)
        for page in (self._build_start(), self._build_scan()):
            page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
            self.stack.addWidget(page)

    def _build_start(self):
        page = QWidget()
        page.setObjectName("Root")
        column = QVBoxLayout(page)
        column.setContentsMargins(0, 0, 8, 0)
        column.setSpacing(10)
        top = QHBoxLayout()
        top.setSpacing(10)

        session = theme.Card("Session", "Choose what to inspect")
        self.mode_wo = QPushButton("Work order")
        self.mode_individual = QPushButton("Individual test")
        self.mode_wo.clicked.connect(lambda: self._set_mode("wo"))
        self.mode_individual.clicked.connect(lambda: self._set_mode("individual"))
        mode_row = QHBoxLayout()
        mode_row.addWidget(segmented(self.mode_wo, self.mode_individual))
        mode_row.addStretch(1)
        session.body.addLayout(mode_row)
        self.mode_note = caption("")
        session.body.addWidget(self.mode_note)
        form = QFormLayout()
        wo_row = QHBoxLayout()
        self.work_order = WorkOrderCombo()
        self.work_order.setPlaceholderText("WO-S00479")
        self.work_order.setMinimumHeight(34)
        self.work_order.lineEdit().textChanged.connect(self._work_order_edited)
        wo_row.addWidget(self.work_order, 1)
        self.refresh_work_orders_button = QPushButton()
        self.refresh_work_orders_button.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_BrowserReload))
        self.refresh_work_orders_button.setFixedWidth(40)
        self.refresh_work_orders_button.setAccessibleName("Refresh work orders")
        self.refresh_work_orders_button.setMinimumHeight(34)
        self.refresh_work_orders_button.setToolTip("Reload the work-order list from the dashboard")
        self.refresh_work_orders_button.clicked.connect(self.refresh_work_orders)
        wo_row.addWidget(self.refresh_work_orders_button)
        self.download_button = QPushButton("Reload serials")
        self.download_button.setToolTip("Ask Ops for this work order's serial list again")
        self.download_button.clicked.connect(self._download)
        wo_row.addWidget(self.download_button)
        self.work_order_row = QWidget()
        self.work_order_row.setLayout(wo_row)
        wo_row.setContentsMargins(0, 0, 0, 0)
        self.work_order_label = QLabel("Work order")
        form.addRow(self.work_order_label, self.work_order_row)
        range_row = QHBoxLayout()
        self.first_spin = QSpinBox()
        self.first_spin.setRange(1, 100)
        self.first_spin.setValue(1)
        self.last_spin = QSpinBox()
        self.last_spin.setRange(1, 100)
        self.last_spin.setValue(100)
        self.first_spin.valueChanged.connect(self._update_range_hint)
        self.last_spin.valueChanged.connect(self._update_range_hint)
        range_row.addWidget(self.first_spin)
        range_row.addWidget(QLabel("to"))
        range_row.addWidget(self.last_spin)
        range_row.addStretch(1)
        form.addRow("OEM positions", range_row)
        self.range_hint = theme.NoticeLabel("warning")
        form.addRow("", self.range_hint)
        session.body.addLayout(form)
        self.worklist_status = caption("")
        session.body.addWidget(self.worklist_status)
        self.recipe_panel = QWidget()
        panel = QVBoxLayout(self.recipe_panel)
        panel.setContentsMargins(0, 0, 0, 0)
        panel.setSpacing(2)
        self.recipe_title = QLabel("Recipe from Ops")
        self.recipe_title.setStyleSheet("font-weight: 600;")
        self.recipe_status = theme.NoticeLabel("plain")
        self.recipe_grid_box = QWidget()
        self.recipe_grid = QGridLayout(self.recipe_grid_box)
        self.recipe_grid.setContentsMargins(0, 0, 0, 0)
        self.recipe_grid.setHorizontalSpacing(14)
        self.recipe_grid.setVerticalSpacing(1)
        panel.addWidget(self.recipe_title)
        panel.addWidget(self.recipe_status)
        panel.addWidget(self.recipe_grid_box)
        self.recipe_panel.hide()
        session.body.addWidget(self.recipe_panel)
        actions = QHBoxLayout()
        self.start_session_button = QPushButton("START SESSION")
        self.start_session_button.setObjectName("Primary")
        self.start_session_button.setMinimumHeight(46)
        self.start_session_button.clicked.connect(self._start_session)
        self.recipe_button = QPushButton("Test recipe")
        self.recipe_button.setMinimumHeight(46)
        self.recipe_button.clicked.connect(self._edit_recipe)
        actions.addWidget(self.start_session_button, 2)
        actions.addWidget(self.recipe_button, 1)
        session.body.addLayout(actions)
        self.start_error = theme.NoticeLabel("danger")
        session.body.addWidget(self.start_error)
        top.addWidget(session, 3)

        right = QVBoxLayout()
        right.setSpacing(10)
        self.instruments = instruments = theme.Card("Instruments", "Charger off")
        form2 = QFormLayout()
        form2.setVerticalSpacing(10)
        self.load_port = QComboBox()
        self.eic_port = QComboBox()
        for combo in (self.load_port, self.eic_port):
            combo.setMinimumContentsLength(18)
            combo.setMinimumHeight(36)
        form2.addRow("Maynuo load", self.load_port)
        form2.addRow("EIC analyzer", self.eic_port)
        instruments.body.addLayout(form2)
        row = QHBoxLayout()
        self.check_button = QPushButton("Check connection")
        self.check_button.setObjectName("Primary")
        self.check_button.clicked.connect(self._check_connection)
        for combo in (self.load_port, self.eic_port):
            combo.currentIndexChanged.connect(self._ports_changed)
        row.addWidget(self.check_button)
        instruments.body.addLayout(row)
        self.instrument_status = caption("Connect both instruments with the charger off, then press Check connection. "
                                         "The check only reads; the load input stays off.")
        instruments.body.addWidget(self.instrument_status)
        right.addWidget(instruments)
        self.can_note = caption()
        self.can_note.hide()
        right.addWidget(self.can_note)

        history = theme.Card("Earlier sessions", "Saved on this station")
        pick_row = QHBoxLayout()
        self.resume_combo = QComboBox()
        self.resume_combo.setMinimumContentsLength(24)
        pick_row.addWidget(self.resume_combo, 1)
        self.resume_button = QPushButton("Resume")
        self.resume_button.clicked.connect(self._resume)
        pick_row.addWidget(self.resume_button)
        history.body.addLayout(pick_row)
        self.import_button = QPushButton("Restore from backup")
        self.import_button.clicked.connect(self._import_backup)
        history.body.addWidget(self.import_button)
        self.resume_note = caption("Resuming never starts a test. Check the charger is off, then rescan any unit you are unsure of.")
        history.body.addWidget(self.resume_note)
        right.addWidget(history)
        right.addStretch(1)
        top.addLayout(right, 2)
        for panel in (session, instruments, history):
            panel.body.setContentsMargins(12, 8, 12, 8)
            panel.body.setSpacing(4)
        for combo in (self.load_port, self.eic_port, self.resume_combo):
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(10)
        form2.setVerticalSpacing(4)
        column.addLayout(top)
        column.addStretch(1)
        return page

    def _build_scan(self):
        page = QWidget()
        page.setObjectName("Root")
        column = QVBoxLayout(page)
        column.setContentsMargins(0, 0, 8, 0)
        column.setSpacing(10)

        session = theme.Card()
        session.body.setContentsMargins(18, 8, 18, 8)
        session.body.setSpacing(3)
        top = QHBoxLayout()
        self.session_title = caption("", large=True)
        self.session_title.setStyleSheet("font-size: 19px; font-weight: 600;")
        top.addWidget(self.session_title, 1)
        self.recipe_button_scan = QPushButton("Test recipe")
        self.recipe_button_scan.clicked.connect(self._edit_recipe)
        self.range_button = QPushButton("Edit range")
        self.range_button.clicked.connect(self._edit_range)
        self.export_button = QPushButton("Export")
        self.export_menu = QMenu(self.export_button)
        self.akasa_action = self.export_menu.addAction("AKASA Excel...", self._export_akasa)
        self.summary_action = self.export_menu.addAction("Leanwatts AFT batch report (.xlsx)...", lambda: self._export_summary())
        self.summary_action.setVisible(self.variant == "baxy")
        self.export_menu.addAction("Full CSV...", lambda: self._export_full_csv())
        self.export_menu.addAction("Range CSV...", self._export_range_csv)
        self.export_menu.addAction("Save backup (JSON)...", self._save_backup)
        self.export_button.setMenu(self.export_menu)
        self.save_exit_button = QPushButton("Save && exit")
        self.save_exit_button.setToolTip("Leave the work order open and come back later.")
        self.save_exit_button.clicked.connect(self._save_exit)
        self.end_button = QPushButton("End session")
        self.end_button.clicked.connect(self._end_session)
        for button in (self.recipe_button_scan, self.range_button, self.export_button, self.save_exit_button, self.end_button):
            top.addWidget(button)
        session.body.addLayout(top)
        self.scan_recipe_note = caption("")
        self.scan_recipe_note.hide()
        session.body.addWidget(self.scan_recipe_note)
        self.coverage_label = caption("")
        cover_row = QHBoxLayout()
        cover_row.addWidget(self.coverage_label, 1)
        self.send_status = caption("")
        cover_row.addWidget(self.send_status, 1)
        self.retry_button = QPushButton("Retry")
        self.retry_button.setToolTip("Send the results that did not reach Ops again")
        self.retry_button.clicked.connect(self.controller.retry_sync)
        self.retry_button.hide()
        cover_row.addWidget(self.retry_button)
        session.body.addLayout(cover_row)
        self.coverage_bar = QProgressBar()
        self.coverage_bar.setTextVisible(False)
        self.coverage_bar.setMaximumHeight(8)
        self.coverage_bar.setStyleSheet(f"QProgressBar {{ background: {theme.BORDER_CARD}; border: 0; border-radius: 3px; }} "
                                        f"QProgressBar::chunk {{ background: {theme.ACCENT}; border-radius: 3px; }}")
        session.body.addWidget(self.coverage_bar)
        column.addWidget(session)

        column.setSpacing(5)
        session.body.setContentsMargins(12, 5, 12, 5)
        session.body.setSpacing(3)
        split = QHBoxLayout()
        column.addLayout(split, 1)
        left = QVBoxLayout()
        left.setSpacing(5)
        split.addLayout(left, 3)  # 60 / 40 with the serial list

        scan = theme.Card()
        scan.body.setContentsMargins(10, 4, 10, 4)
        scan.body.setSpacing(2)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.akasa_serial = QLineEdit()
        self.akasa_serial.setPlaceholderText("Optional customer label")
        self.akasa_serial.returnPressed.connect(self._akasa_entered)
        self.oem_serial = QLineEdit()
        self.oem_serial.setPlaceholderText("WO-S00479-1-001")
        self.oem_serial.returnPressed.connect(self._start_attempt)
        self.akasa_label = QLabel("AKASA serial (optional)")
        self.oem_label = QLabel("OEM serial (required)")
        for title, field in ((self.oem_label, self.oem_serial), (self.akasa_label, self.akasa_serial)):
            title.setStyleSheet(f"font-size: {theme.FONT_LABEL}px;")
            field.setStyleSheet("font-size: 18px; font-weight: 600; padding: 3px 5px;")
            group = QVBoxLayout()
            group.setSpacing(1)
            group.addWidget(title)
            group.addWidget(field)
            row.addLayout(group, 3)
        self.start_button = QPushButton("START TEST")
        self.start_button.setObjectName("StartButton")
        self.start_button.clicked.connect(self._start_attempt)
        self.stop_button = QPushButton("STOP")
        self.stop_button.setObjectName("AbortButton")
        self.stop_button.setToolTip("Stops the test, switches the load off and checks the shutdown.")
        self.stop_button.clicked.connect(self.controller.stop)
        self.stop_button.setEnabled(False)
        self.start_button.setStyleSheet("min-height: 36px; min-width: 170px; padding: 2px; font-weight: 800;")
        self.stop_button.setStyleSheet("min-height: 36px; min-width: 90px; padding: 2px; font-weight: 800;")
        row.addWidget(self.start_button, 2, Qt.AlignmentFlag.AlignBottom)
        row.addWidget(self.stop_button, 2, Qt.AlignmentFlag.AlignBottom)
        self.start_row = row
        scan.body.addLayout(row)
        self.scan_status = caption("Scan OEM to start. If using an AKASA label, scan it first.")
        scan.body.addWidget(self.scan_status)
        left.addWidget(scan)
        from .pdi_aft import AftLive
        self.standard = QWidget()
        left.addWidget(self.standard, 1)
        self.aft_live = AftLive()
        self.aft_live.hide()
        left.addWidget(self.aft_live, 1)
        left = QVBoxLayout(self.standard)
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(5)

        def compact(tile):
            tile.layout().setContentsMargins(12, 6, 12, 6)
            tile.layout().setSpacing(0)
            tile.layout().itemAt(1).layout().setSpacing(4)
            tile.unit.setStyleSheet(f"font-size: {theme.FONT_LABEL}px;")
            tile.setMinimumHeight(theme.READING_TILE_MIN_H)
            tile.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        # 2. stage rail: four cells, each with its state and result
        rail = QHBoxLayout()
        rail.setSpacing(6)
        self.phase_tiles = {}
        for key in PHASES:
            cell = StageCell(PHASE_TITLES[key])
            self.phase_tiles[key] = cell
            rail.addWidget(cell, 1)
        left.addLayout(rail)

        # final values as chips under the rail; shown once a test has finished
        self.chips_row = QWidget()
        chips = QHBoxLayout(self.chips_row)
        chips.setContentsMargins(0, 0, 0, 0)
        chips.setSpacing(6)
        self.result_tiles = {}
        for key, caption_text, unit in (("ocv_v", "OCV", "V"), ("cutoff_v", "Cutoff", "V"),
                                        ("peak_a", "Peak", "A"), ("max_power_w", "Max power", "W"),
                                        ("efficiency_pct", "Efficiency", "%")):
            chip = Chip(caption_text, unit)
            self.result_tiles[key] = chip
            chips.addWidget(chip, 1)
        self.efficiency_note = caption(EFFICIENCY_NOTE)
        self.efficiency_note.setStyleSheet(f"font-size: 14px; color: {theme.MUTED};")
        left.addWidget(self.chips_row)
        left.addWidget(self.efficiency_note)

        # 5. verdict banner at the top of the hero area (shown when a test ends)
        self.result_banner = QLabel("No test yet")
        self.result_banner.setObjectName("StatusText")
        self.result_banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.result_banner.hide()
        left.addWidget(self.result_banner)

        # 3. hero tiles: load voltage and load current, very large
        hero = QHBoxLayout()
        hero.setSpacing(8)
        self.reading_tiles = {}
        self.reading_tiles["v"] = HeroTile("Load voltage", "V", "Waiting for a test", px=theme.HERO_PX)
        self.reading_tiles["a"] = HeroTile("Load current", "A", "Peak so far —", px=theme.HERO_PX)
        hero.addWidget(self.reading_tiles["v"], 1)
        hero.addWidget(self.reading_tiles["a"], 1)
        left.addLayout(hero, 3)

        readings = QHBoxLayout()
        readings.setSpacing(6)
        for key, caption_text, unit in (("ac_v", "AC voltage", "V"), ("ac_a", "AC current", "A"),
                                        ("pf", "Power factor", ""), ("ac_w", "Input power", "W")):
            tile = theme.Tile(caption_text, unit)
            compact(tile)
            tile.value.setStyleSheet(f"font-size: {theme.FONT_VALUE}px; font-weight: 600;")
            self.reading_tiles[key] = tile
            readings.addWidget(tile, 1)
        left.addLayout(readings, 2)

        # failing reasons and warnings: one compact block under the hero tiles
        self.reason_box = QFrame()
        self.reason_box.setObjectName("ReasonBox")
        reasons = QVBoxLayout(self.reason_box)
        reasons.setContentsMargins(12, 6, 12, 6)
        reasons.setSpacing(0)
        self.result_detail = caption("")
        reasons.addWidget(self.result_detail)
        self.reason_box.hide()
        left.addWidget(self.reason_box)

        # 4. live trace
        self.trace = PdiTrace()  # kept for the buffer and tests, but not shown: the operator wants the numbers only
        self.trace.hide()

        results = theme.Card()
        results.body.setContentsMargins(7, 6, 7, 6)
        results.body.setSpacing(4)
        self.serial_tabs = QTabWidget()
        results.body.addWidget(self.serial_tabs, 1)
        self.table = QTableWidget(0, len(TABLE_COLUMNS))
        self.table.setHorizontalHeaderLabels(list(TABLE_COLUMNS))
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        theme.style_table(self.table, row_h=38, pill_columns=(8,))
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.verticalHeader().hide()
        for i in (0, 3, 4, 5, 6, 7):
            self.table.hideColumn(i)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(8, 110)
        self.table.setColumnWidth(9, 48)
        self.table.horizontalHeaderItem(9).setText("Runs")
        self.serial_tabs.addTab(self.table, "Tested")
        self.pending_list = QListWidget()
        self.serial_tabs.addTab(self.pending_list, "Pending")
        self.pending_label = caption()
        under_list = QHBoxLayout()
        under_list.addWidget(self.pending_label, 1)
        self.work_order_report_button = QPushButton("Work order report")  # quiet link to the Test reports tab
        self.work_order_report_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.work_order_report_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # the scan field keeps the focus
        self.work_order_report_button.setStyleSheet(f"background: transparent; border: none; padding: 0 4px; font-size: {theme.FONT_LABEL}px; "
                                                    f"color: {theme.ACCENT_SOFT}; text-decoration: underline;")
        self.work_order_report_button.clicked.connect(self._open_work_order_report)
        self.work_order_report_button.hide()
        under_list.addWidget(self.work_order_report_button)
        results.body.addLayout(under_list)
        self.details_button = QPushButton("Details of selected serial")  # per-serial window; double-click does the same
        self.details_button.clicked.connect(lambda *_: serial_detail_dialog.open_for_page(self))
        self.table.cellDoubleClicked.connect(lambda row, _c: serial_detail_dialog.open_for_page(self, row))
        results.body.addWidget(self.details_button)
        results.setMinimumWidth(360)
        self.serial_tabs.tabBar().setUsesScrollButtons(False)
        split.addWidget(results, 2)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(500)
        self.serial_tabs.addTab(self.log, "Activity")
        return page

    # ------------------------------------------------------------------ helpers
    @property
    def mode(self):
        return "wo" if self.mode_wo.isChecked() else "individual"

    @property
    def variant_title(self):
        if self.variant == "standard":
            return "Standard ATF · " + self.atf_model
        return "BAXY/CE 16S · Gen2 4855 LCD + EIC" if self.variant == "baxy" else "AKASA 57 V / 25 A"

    def select_variant(self, variant):
        if self.controller.session is not None or self.controller.busy:
            raise RuntimeError("Pause the current work order before changing variant.")
        self.variant = variant
        can = variant == "baxy"
        standard = variant == "standard"
        self.reset_person_state()
        self._refresh_tried = None
        self._instruments_ok = False
        self._set_mode("wo")
        self.stack.setCurrentIndex(0)
        self.table.setRowCount(0)
        self.pending_list.clear()
        self.resume_combo.clear()
        self.log.clear()
        self.inspection_heading.setText(self.variant_title)
        self.akasa_label.setVisible(not standard)
        self.akasa_serial.setVisible(not standard)
        self.akasa_label.setText("AKASA serial (optional)")
        self.akasa_serial.setPlaceholderText("Optional customer label")
        self.akasa_serial.setEnabled(True)
        self.oem_serial.setEnabled(True)
        self.oem_label.setText("Final barcode serial number (required)" if can else "OEM serial (required)")
        self.oem_serial.setPlaceholderText("Scan final barcode" if can else "WO-S00479-1-001")
        self.akasa_action.setVisible(variant == "akasa")
        self.summary_action.setText("Standard ATF (.xlsx)..." if standard else "Leanwatts AFT batch report (.xlsx)...")
        self.summary_action.setVisible(can or standard)
        for key, label, normal in (("pf", "Assumed PF", "Power factor"), ("ac_w", "Est. input", "Input power")):
            self.reading_tiles[key].findChild(QLabel, "TileCaption").setText(label if can else normal)
        self.efficiency_note.setText("Estimated efficiency uses paired AC readings at assumed PF 1.00"
                                     if can else EFFICIENCY_NOTE)
        self.standard.setVisible(not can)
        self.aft_live.setVisible(can)
        self.table.horizontalHeaderItem(2).setText("Final barcode · Local time" if can else TABLE_COLUMNS[2])
        self.table.horizontalHeader().setStretchLastSection(not can)
        self.table.setColumnWidth(9, 58 if can else 48)
        self.table.setColumnWidth(8, 125 if can else 110)
        self.table.verticalHeader().setDefaultSectionSize(57 if can else 38)
        self.table.setWordWrap(not can)
        self.table.setColumnHidden(1, can or standard)
        self.table.setColumnHidden(6, can)
        self.result_tiles["cutoff_v"].setVisible(not can)
        for col, title in ((4, "Point 2 V"), (5, "Point 2 A")):
            self.table.horizontalHeaderItem(col).setText(title if can or standard else TABLE_COLUMNS[col])
        self.instrument_status.setText("Check the Maynuo and EIC with charger off.")
        self.can_note.setText("BAXY 16S requires Maynuo, EIC and CAN. Scan the exact OEM serial.")
        self.can_note.setVisible(can)
        for key in PHASES:
            self.phase_tiles[key].title.setText(PHASE_TITLES[key])
        self._load_recipe()
        self.refresh_start()
        self._refresh_owner = None

    def _set_mode(self, mode):
        self.mode_wo.setChecked(mode == "wo")
        self.mode_individual.setChecked(mode != "wo")
        wo = mode == "wo"
        for widget in (self.work_order_row, self.work_order_label):
            widget.setVisible(wo)
        self.worklist_status.setVisible(wo)
        self._apply_range_state()
        self._refresh_recipe_panel()
        self._apply_start_state()
        if self.variant == "standard":
            self.mode_note.setText("Scan the work-order serial. Standard ATF reports are saved locally." if wo
                                   else "Scan the unit serial. Standard ATF reports are saved locally.")
            return
        if self.variant == "baxy":
            self.mode_note.setText("Select serial scans in recipe step 1. Only work-order serials count toward the order.")
            return
        self.mode_note.setText("Results are sent to the dashboard against the work order. The OEM serial is required for each unit."
                               if wo else "A separate history with no work order. Results stay on this station and are not sent to the dashboard.")

    def _show_start(self):
        self.stack.setCurrentIndex(0)
        self.signin.set_locked(self.controller.busy)
        self.refresh_start()

    def _show_scan(self):
        self.log.clear()
        self.akasa_serial.clear()
        self.oem_serial.clear()
        self.stack.setCurrentIndex(1)
        self.signin.set_locked(True)
        self.signin.button.setToolTip("Save & exit or end the session to change operator.")
        session = self.controller.session
        wo = session.mode == "wo"
        self.serial_tabs.setTabVisible(1, wo)
        self.serial_tabs.setCurrentIndex(0)
        self.scan_status.setText("Scan the enabled labels." if self.variant == "baxy" else "Scan OEM to start. If using an AKASA label, scan it first.")
        if self.variant == "standard":
            self.scan_status.setText("Scan the OEM serial to start.")
        self.session_title.setText(self._title(session))
        self._show_scan_recipe(session)
        self._reset_result()
        self._reset_phases()
        self.refresh_session()
        (self.oem_serial if self.oem_serial.isEnabled() else self.akasa_serial).setFocus()

    @staticmethod
    def _title(session):
        head = session.work_order if session.mode == "wo" and session.work_order else "Individual test"
        if not session.range:
            return head
        first, last = session.range
        return f"{head} · {int(first):04d}–{int(last):04d}"

    def showEvent(self, event):
        super().showEvent(event)
        if not self._orders_shown:
            self._orders_shown = True
            self.refresh_work_orders()
        if self.stack.currentIndex() == 0:
            self.refresh_start()

    def set_banner(self, text):
        self.banner.setText(text)
        self.banner.setVisible(bool(text))

    def refresh_start(self):
        """Saved sessions and any attempt that was open when the app last closed. Reads only."""
        service = self.controller.service
        if service is None:
            self.set_banner("The PDI records could not be opened: " + self.controller.service_error)
            self._records_ok = False
            self.start_session_button.setEnabled(False)
            return
        self._records_ok = True
        self._apply_start_state()
        try:
            sessions = service.list_sessions()
            interrupted = service.interrupted_attempts()
        except Exception as exc:
            self.set_banner("The PDI records could not be read: " + str(exc))
            return
        self.resume_combo.clear()
        for item in sessions:
            if item.get("ended"):
                continue  # a closed session is read through exports and backups, not resumed
            head = item.get("work_order") if item.get("mode") == "wo" else "Individual test"
            when = str(item.get("created_at") or "")[:16].replace("T", " ")
            count = f"{item.get('tested', 0)} tested"
            self.resume_combo.addItem(" · ".join(part for part in (head, count, when) if part), item.get("id"))
        self.resume_button.setEnabled(self.resume_combo.count() > 0)
        if self.resume_combo.count() == 0:
            self.resume_combo.addItem("No saved sessions")
        self.set_banner(f"{len(interrupted)} test(s) were open when the app last closed and are marked REVIEW. "
                        "Check the charger is off and retest those serials." if interrupted else "")

    def _reset_result(self):
        self.result_banner.setText("No test yet")
        self.result_banner.setStyleSheet("")
        self.result_banner.hide()
        self.result_detail.setText("")
        self.result_detail.setToolTip("")
        self.reason_box.hide()
        self.send_status.setText("")
        for tile in self.result_tiles.values():
            tile.set("—")
        self.chips_row.hide()
        self.efficiency_note.setVisible(False)

    def _reset_phases(self):
        self.aft_live.reset(self.aft_live.recipe)
        self._cur_stage = None
        self._stage_started.clear()
        self._stage_last.clear()
        self._peak_a = None
        for key in PHASES:
            self._set_phase(key, "WAITING")
            self.phase_tiles[key].set_result("")
        for tile in self.reading_tiles.values():
            tile.set("—")
        self.reading_tiles["v"].set_sub("Waiting for a test")
        self.reading_tiles["a"].set_sub("Peak so far —")
        self.trace.clear()

    def _stage_target(self, key):
        limits = self._recipe_limits
        if self.variant == "standard" and key in ("v53", "v55") and key in limits:
            return f"Target {limits[key]:g} V"
        if self.variant == "baxy":
            if key in ("v53", "v55") and key in limits:
                return f"Target {limits[key]:g} V"
            if key == "cutoff":
                return "Timeout, restart and STOP"
        if key == "ocv":
            return "Open circuit"
        if key == "v53":
            return "Target 53 V"
        if key == "v55":
            return "Target 55 V"
        if key == "cutoff" and limits.get("low") is not None and limits.get("high") is not None:
            return f"Cutoff window {limits['low']:g} to {limits['high']:g} V"
        return "Cutoff"

    def _serial_fields(self, mode, active=False):
        wo, ak = mode != "akasa", mode in ("both", "akasa")
        if getattr(self, "_scan_mode", None) != mode:
            self.oem_serial.clear()
            self.akasa_serial.clear()
        self._scan_mode = mode
        self.oem_serial.setEnabled(wo and not active)
        self.akasa_serial.setEnabled(ak and not active)
        self.oem_label.setText("Shared serial (required)" if mode=="shared" else
                               "Work-order serial" + (" (required)" if wo else " (off)"))
        self.akasa_label.setText("AKASA serial" + (" (required)" if ak else " (shared)" if mode=="shared" else " (off)"))
        self.oem_serial.setPlaceholderText("Scan shared barcode" if mode=="shared" else "Scan work-order serial" if wo else "Disabled")
        self.akasa_serial.setPlaceholderText("Scan AKASA serial" if ak else "Uses shared barcode" if mode=="shared" else "Disabled")

    def _load_recipe(self):
        """Reference lines for the trace. Reads the saved recipe only; no instrument is touched."""
        recipe = None
        try:
            service = self.controller.service
            recipe = service.recipe() if service is not None else None
        except Exception:
            recipe = None
        self._recipe_limits = {"low": getattr(recipe, "low", None), "high": getattr(recipe, "high", None),
                               "peak_min": getattr(recipe, "peak_min", None)}
        if self.variant == "standard" and recipe is not None:
            self._recipe_limits.update(v53=recipe.cv1, v55=recipe.cv2)
            self.phase_tiles["v53"].title.setText(f"02  {recipe.cv1:g} V CV")
            self.phase_tiles["v55"].title.setText(f"03  {recipe.cv2:g} V CV")
        if self.variant == "baxy" and recipe is not None:
            self._serial_fields(recipe.scan_mode, self.controller.busy)
            self.aft_live.reset(recipe)
            self._recipe_limits.update(v53=recipe.cv1, v55=recipe.cv2)
            self.can_note.setText(f"Maynuo + EIC + CAN   /   {recipe.request_v:g} V OCV   /   "
                                  f"SOC {recipe.soc1}% then {recipe.soc2}%   /   {recipe.setpoints}   /   {recipe.pause_s} s pause, restart and STOP")
            for key, title in zip(PHASES, ("01  CAN / OCV / SOC", f"02  {recipe.cv1:g} V, {recipe.current:g} A", f"03  {recipe.cv2:g} V, {recipe.second_current:g} A", "04  Unload / STOP")):
                self.phase_tiles[key].title.setText(title)
        self.trace.set_recipe(recipe)

    def _set_phase(self, key, state):
        state = str(state).upper()
        mapped = {"RUN": "RUNNING", "ACTIVE": "RUNNING", "START": "RUNNING", "STARTED": "RUNNING", "OK": "PASS", "DONE": "PASS",
                  "PASSED": "PASS", "FAILED": "FAIL", "ERROR": "ERROR", "PENDING": "WAITING", "IDLE": "WAITING"}.get(state, state)
        if mapped not in theme.STATUS:
            mapped = "INFO"
        cell = self.phase_tiles[key]
        if mapped == "RUNNING":
            self._stage_started[key] = time.monotonic()
        text = self._running_text(key) if mapped == "RUNNING" else theme.status_text(mapped)
        cell.set_state(mapped, text)

    @staticmethod
    def _clock(seconds):
        seconds = max(0, int(seconds))
        return f"{seconds // 60}:{seconds % 60:02d}"

    def _running_text(self, key):
        started = self._stage_started.get(key)
        return f"{theme.STATUS['RUNNING'][0]} {self._clock(time.monotonic() - started) if started else '0:00'}"

    def _tick_stage(self):
        for key, cell in self.phase_tiles.items():
            if cell.state == "RUNNING":
                cell.set(self._running_text(key))

    def _stage_text(self, key):
        volts, amps = self._stage_last.get(key, (None, None))
        if key == "ocv":
            return fmt(volts, 3, "V") if volts is not None else ""
        if key == "cutoff":
            return fmt(volts, 3, "V") if volts is not None else ""
        if volts is None and amps is None:
            return ""
        return f"{fmt(amps, 2, 'A')} · {fmt(volts, 2, 'V')}"

    # ------------------------------------------------------------------ start screen actions
    def _work_order_edited(self, *_):
        text = self.work_order.text().strip().upper()
        if text == self._last_wo_text:
            return  # nothing actually changed (a list refresh must not restart the download)
        self._last_wo_text = text
        self._wo_recipe, self._wo_recipe_error, self._wo_recipe_loading = None, "", False
        self._recipe_generation += 1  # a recipe answer for the old text no longer applies
        self._refresh_recipe_panel()
        self._apply_start_state()
        if self._worklist is not None and text != self._worklist_ref:
            self._worklist = None
        self._worklist_generation += 1  # an answer for the old text no longer applies
        self._loading_ref = ""
        self._auto_timer.stop()
        if WORK_ORDER_TEXT.fullmatch(text):
            if self._worklist is None:
                self.worklist_status.setText(f"Asking Ops for the serials of {text}…")
                self._auto_timer.start()
        else:
            self.worklist_status.setText("Pick a work order, or type its number (for example WO-S00479). "
                                         "Its serials come from Ops." if text else "")
        self._apply_range_state()

    def _apply_range_state(self):
        """Work-order mode: the range is Ops's list and can only be narrowed inside it. Individual: free default range."""
        wo = self.mode == "wo"
        ready = self._worklist is not None
        if wo and ready:
            self.first_spin.setRange(1, 9999)  # prefilled from Ops, not clamped: a hint shows when it leaves Ops's units
            self.last_spin.setRange(1, 9999)
            self.first_spin.setEnabled(True)
            self.last_spin.setEnabled(True)
        elif wo:
            self.first_spin.setEnabled(False)
            self.last_spin.setEnabled(False)
        else:
            self.first_spin.setRange(1, 100)
            self.last_spin.setRange(1, 100)
            self.first_spin.setEnabled(True)
            self.last_spin.setEnabled(True)
        self._update_range_hint()

    def _update_range_hint(self, *_):
        bounds = None
        if self.mode == "wo" and self._worklist is not None:
            found = pdi_worklist.facts(self._worklist)
            bounds = (found.first, found.last)
        self.range_hint.setText(range_hint(bounds, self.first_spin.value(), self.last_spin.value()))

    def _download(self):
        """Ask Ops for the typed work order's serial list. Runs on a worker; the answer returns by signal."""
        self._auto_timer.stop()
        reference = self.work_order.text().strip().upper()
        if not reference:
            self.worklist_status.setText("Enter a work order number first.")
            return
        self._load_wo_recipe(reference)
        if self.fetch_worklist is None:
            self._worklist = None
            self.worklist_status.setText("Ops is not set up on this station (Settings > Dashboard), so a work-order "
                                         "session cannot start. Individual test is still available.")
            return
        self._worklist = None
        self._worklist_generation += 1
        generation, fetch, pdi_results = self._worklist_generation, self.fetch_worklist, self.fetch_pdi_results
        self._loading_ref = reference
        self.worklist_status.setText(f"Asking Ops for the serials of {reference}…")
        self._apply_range_state()

        def work():
            worklist = Worklist.from_contract(fetch(reference))
            tested = None
            if pdi_results is not None and worklist.serials:
                try:
                    tested = pdi_worklist.pdi_tested_count(pdi_results(reference), worklist)
                except Exception:
                    tested = None  # the count is extra information; the serial list is what matters
            return worklist, tested

        def deliver(result, error):
            worklist, tested = result if result else (None, None)
            self._worklist_loaded.emit(generation, reference, worklist, tested, error)

        self._pool.start(_FetchJob(work, deliver))

    def _worklist_done(self, generation, reference, worklist, tested, error):
        if generation != self._worklist_generation or self._closing:
            return
        self._loading_ref = ""
        if error or worklist is None:
            self._worklist = None
            self.worklist_status.setText(f"Ops could not be reached for {reference}: {error or 'no list returned'}. "
                                         "A work-order session needs its serials from Ops. Press Reload serials to try again, "
                                         "or use Individual test.")
            self._apply_range_state()
            return
        found = pdi_worklist.facts(worklist)
        if not found.usable:
            self._worklist = None
            self.worklist_status.setText(f"Ops lists no serials for {reference}, so a work-order session cannot start. "
                                         "Check the work order in Ops, or use Individual test.")
            self._apply_range_state()
            return
        self._worklist, self._worklist_ref = worklist, worklist.wo_number.upper()
        self._apply_range_state()
        if self.mode == "wo":
            self.first_spin.setValue(found.first)  # prefilled from Ops: lowest and highest unit sequence
            self.last_spin.setValue(found.last)
        tested_text = (f"{tested} already PDI-tested" if tested is not None else "PDI-tested count not available from Ops")
        self.worklist_status.setText(f"{worklist.wo_number}: Ops lists {found.units} unit{'s' if found.units != 1 else ''} "
                                     f"(positions {found.first:04d}–{found.last:04d}) · {tested_text}.")

    # --- work-order dropdown (same list, cache and widget as the Session tab) ---
    def refresh_work_orders(self):
        if self._closing or self._orders_refreshing:
            return
        self._orders_refreshing = True
        self._orders_generation += 1
        generation, fetch, cache = self._orders_generation, self.fetch_work_orders, self._wo_cache
        self.refresh_work_orders_button.setEnabled(False)

        def work():
            return wol.load_work_orders(fetch, cache)

        def deliver(result, error):
            rows, note, _fresh = result if result else ([], "Could not refresh the work-order list.", False)
            self._orders_loaded.emit(generation, rows, note)

        self._orders_pool.start(_FetchJob(work, deliver))

    def _orders_done(self, generation, rows, note):
        if generation != self._orders_generation:
            return
        self._orders_refreshing = False
        self.refresh_work_orders_button.setEnabled(True)
        if self._closing:
            return
        self.work_order.set_entries(wol.build_entries(list(rows), datetime.now().astimezone()), note)
        self.work_order.setToolTip(note)

    @staticmethod
    def _fill_ports(combo, ports):
        combo.clear()
        for item in ports:
            port = str(item.get("port") or item.get("device") or "")
            detail = str(item.get("description") or item.get("name") or "")
            combo.addItem((port + "  " + detail).strip(), port)
        if combo.count() == 0:
            combo.addItem("None found", "")

    def _ports_changed(self, *_):
        self._instruments_ok = False

    @staticmethod
    def _choose_port(candidates, current):
        """The port to use without asking: the one already selected if it is still listed, else the only one."""
        ports = [str(c.get("port") or c.get("device") or "") for c in candidates]
        if current and current in ports:
            return current
        return ports[0] if len(ports) == 1 else None

    @staticmethod
    def _select_port(combo, port):
        index = combo.findData(port)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _check_connection(self):
        """One button: find the analyzer, pair the load, then run the read-only check of both."""
        service = self.controller.service
        if service is None:
            self.instrument_status.setText(self.controller.service_error or "PDI is not ready.")
            return
        self.instrument_status.setText("Looking for the instruments...")
        try:
            eic_ports = list(service.find_eic_ports())
            all_ports = list(service.find_load_ports())
        except Exception as exc:
            self.instrument_status.setText("Could not list the ports: " + str(exc))
            return
        self._eic_ports = eic_ports
        previous_eic, previous_load = self.eic_port.currentData(), self.load_port.currentData()  # before refilling
        self._fill_ports(self.eic_port, eic_ports)
        eic = self._choose_port(eic_ports, previous_eic)
        if not eic_ports:
            self._fill_ports(self.load_port, [])
            self.instrument_status.setText("No EIC analyzer found. Windows must list a COM port under Ports (COM & LPT); "
                                           "a USB converter entry alone is not enough.")
            return
        if eic is None:
            self._fill_ports(self.load_port, [])
            self.instrument_status.setText(f"{len(eic_ports)} EIC adapters found. Pick the analyzer in its list, then press "
                                           "Check connection again.")
            return
        self._select_port(self.eic_port, eic)
        candidates = [p for p in all_ports if str(p.get("port") or p.get("device") or "") != eic]
        likely = [p for p in candidates if p.get("likely")]
        self._load_ports = likely or candidates
        self._fill_ports(self.load_port, self._load_ports)
        load = self._choose_port(self._load_ports, previous_load)
        if not self._load_ports:
            self.instrument_status.setText("No Maynuo load found. Check the USB cable and the port in Windows.")
            return
        if load is None:
            self.instrument_status.setText(f"{len(self._load_ports)} possible load ports found. Pick the Maynuo load in its "
                                           "list, then press Check connection again.")
            return
        self._select_port(self.load_port, load)
        self.instrument_status.setText("Checking CAN, Maynuo and EIC (read only)..." if self.variant == "baxy"
                                       else "Checking both instruments (read only)...")
        self.controller.check_instruments(load, eic)

    def _on_checked(self, check, error):
        self._instruments_ok = bool(check is not None and check.ok)
        if check is None:
            self.instrument_status.setText("Check failed: " + error)
            return
        lines = [f"Maynuo load: {'OK' if check.load_ok else 'NOT OK'} {check.load_identity}".strip(),
                 f"EIC analyzer: {'OK' if check.eic_ok else 'NOT OK'} {check.eic_identity}".strip()]
        lines += [str(message) for message in check.messages]
        self.instrument_status.setText("\n".join(lines))

    def _edit_recipe(self):
        service = self.controller.service
        if service is None:
            return
        if RecipeDialog(service, self).exec() == QDialog.DialogCode.Accepted:
            self._load_recipe()
            if self.variant == "standard" and self.controller.session is None:
                self._instruments_ok = False
                self.instrument_status.setText("Recipe saved. Recheck Maynuo and EIC with charger OFF.")
                self._apply_start_state()
            if self.variant == "baxy" and self.controller.session is None:
                self._instruments_ok = False
                self.instrument_status.setText("Recipe saved. Check CAN, Maynuo and EIC with the charger OFF.")

    def _start_session(self):
        self.start_error.clear()
        if self.signin.operator is None and not self.signin.ask():
            self.start_error.setText("Sign in to start a session.")
            return
        mode = self.mode
        reference = self.work_order.text().strip().upper() if mode == "wo" else None
        worklist = None
        if mode == "wo":
            if not reference:
                self.start_error.setText("Enter the work order number.")
                return
            if self._loading_ref:
                self.start_error.setText("Ops is still sending this work order's serials. Wait a moment.")
                return
            if self._worklist is None or self._worklist.wo_number.upper() != reference:
                self.start_error.setText("This work order's serials from Ops are not loaded, so a work-order session cannot "
                                         "start. Press Reload serials, or use Individual test.")
                return
            worklist = self._worklist.to_dict()
        extra = {}
        if self._wo_recipe_active():
            found = self._wo_recipe
            if found is None or found.work_order != reference:
                self.start_error.setText(self._recipe_block_text(reference))
                return
            extra["wo_recipe"] = found
        first, last = self.first_spin.value(), self.last_spin.value()
        if first > last:
            self.start_error.setText("The first position must not be above the last.")
            return
        try:
            self.controller.open_session(mode=mode, work_order=reference, first=first, last=last,
                                         operator=self.signin.operator, worklist=worklist, **extra)
        except ValueError as exc:
            self.start_error.setText(str(exc))
            return
        self._show_scan()

    def _resume(self):
        self.start_error.clear()
        session_id = self.resume_combo.currentData()
        if not session_id:
            return
        if self.signin.operator is None and not self.signin.ask():
            self.start_error.setText("Sign in to resume a session.")
            return
        self.controller.operator = self.signin.operator
        try:
            try:
                self.controller.resume_session(session_id)
            except HandoverNeeded as handover:
                who = getattr(handover.owner, "name", "") or "the previous operator"
                mine = self.signin.operator.name if self.signin.operator else "you"
                answer = QMessageBox.question(
                    self, "Shift handover?",
                    f"This session was started by {who}.\n\nTake it over as {mine}? The handover is written into the "
                    f"session history. Tests already run stay under {who}; new ones are recorded under {mine}.")
                if answer != QMessageBox.StandardButton.Yes:
                    self.start_error.setText("Handover cancelled.")
                    return
                self.controller.resume_session(session_id, take_over=True)
        except ValueError as exc:
            self.start_error.setText(str(exc))
            return
        session = self.controller.session
        service = self.controller.service
        if (session is not None and getattr(session, "mode", "") == "wo" and getattr(service, "work_order_recipes_enabled", None)
                and service.work_order_recipes_enabled()):
            self._refresh_session_recipe(session)
            return
        self._show_scan()

    # ------------------------------------------------------------------ work-order recipe from Ops
    def _wo_recipe_active(self):
        """True when this work-order run takes its recipe from Ops (station setting on, AKASA variant, work-order mode)."""
        try:
            on = bool(self.work_order_recipes_enabled())
        except Exception:
            on = False
        return on and self.variant == "akasa" and self.mode == "wo"

    @staticmethod
    def _when(stamp):
        try:
            moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            return moment.astimezone().strftime("%d-%m-%Y %H:%M")
        except ValueError:
            return str(stamp or "")

    def _recipe_block_text(self, reference=""):
        if self._wo_recipe_error:
            return self._wo_recipe_error
        if self._wo_recipe_loading:
            return "Ops is still sending this work order's recipe. Wait a moment."
        return "Pick a work order. Its recipe comes from Ops."

    def _load_wo_recipe(self, reference):
        """Ask Ops for the work order's recipe on a worker (or use the saved copy when Ops cannot be reached)."""
        if not self._wo_recipe_active():
            return
        service = self.controller.service
        self._recipe_generation += 1
        generation = self._recipe_generation
        self._wo_recipe, self._wo_recipe_error = None, ""
        if service is None or not hasattr(service, "resolve_work_order_recipe"):
            self._wo_recipe_error = "The PDI records could not be opened, so the recipe cannot be loaded."
            self._refresh_recipe_panel()
            self._apply_start_state()
            return
        self._wo_recipe_loading = True
        self._refresh_recipe_panel()
        self._apply_start_state()
        fetch = self.fetch_work_order_recipe or self._no_ops_recipe

        def work():
            return service.resolve_work_order_recipe(reference, fetch)

        def deliver(result, error):
            self._recipe_loaded.emit(generation, reference, result, error)

        self._recipe_pool.start(_FetchJob(work, deliver))

    @staticmethod
    def _no_ops_recipe(reference):
        raise wo_recipe.OpsRecipeError("unreachable", "Ops is not set up on this station.")

    def _recipe_done(self, generation, reference, found, error):
        if generation != self._recipe_generation or self._closing:
            return
        self._wo_recipe_loading = False
        self._wo_recipe, self._wo_recipe_error = (found, "") if found is not None else (None, error or "The recipe could not be loaded.")
        self._refresh_recipe_panel()
        self._apply_start_state()

    def _refresh_recipe_panel(self):
        active = self._wo_recipe_active()
        self.recipe_panel.setVisible(active)
        self.recipe_button.setVisible(not active)  # a work-order run has no recipe editing; Ops owns the recipe
        if not active:
            return
        found = self._wo_recipe
        self.recipe_grid_box.setVisible(found is not None)
        self.recipe_title.setText(found.label() if found is not None else "Recipe from Ops")
        self.recipe_status.set_kind("plain")
        if found is not None:
            note = f"Version {found.version} · uploaded {self._when(found.uploaded_at)}" if found.uploaded_at else f"Version {found.version}"
            self.recipe_status.setText(note + " · read only")
            while self.recipe_grid.count():
                item = self.recipe_grid.takeAt(0)
                if item.widget() is not None:
                    item.widget().deleteLater()
            for index, (label, value) in enumerate(found.rows()):
                row, col = divmod(index, 2)
                self.recipe_grid.addWidget(QLabel(label), row, col * 2)
                self.recipe_grid.addWidget(QLabel(value), row, col * 2 + 1)
        elif self._wo_recipe_loading:
            self.recipe_status.setText(f"Asking Ops for the recipe of {self.work_order.text().strip().upper()}…")
        elif self._wo_recipe_error:
            self.recipe_status.setText(self._wo_recipe_error)
            self.recipe_status.set_kind("danger")
        else:
            self.recipe_status.setText("Pick a work order. Its recipe comes from Ops.")

    def _apply_start_state(self):
        """START SESSION is off while a test runs, when the records cannot open, or when a work-order run has no usable
        recipe from Ops."""
        blocked = self._wo_recipe_active() and self._wo_recipe is None
        ready = self._records_ok and not self.controller.busy and not blocked
        self.start_session_button.setEnabled(ready)
        self.start_session_button.setToolTip(self._recipe_block_text() if blocked else "")

    def _show_scan_recipe(self, session):
        service = self.controller.service
        enabled = getattr(service, "work_order_recipes_enabled", None)
        ops_run = getattr(session, "mode", "") == "wo" and bool(enabled and enabled())
        found = session.wo_recipe if ops_run else None
        self.recipe_button_scan.setVisible(not ops_run)  # Ops owns a work-order run's recipe: no editing here
        self.scan_recipe_note.setVisible(found is not None)
        if found is not None:
            self.scan_recipe_note.setText(f"{found.label()} · version {found.version}")

    def _refresh_session_recipe(self, session):
        """A resumed work-order session: refresh its recipe from Ops, or keep the one saved with the session."""
        service = self.controller.service
        fetch = self.fetch_work_order_recipe or self._no_ops_recipe
        reference, session_id = session.work_order, session.id
        self.start_error.setText(f"Asking Ops for the recipe of {reference}…")
        self.resume_button.setEnabled(False)

        def work():
            try:
                return service.resolve_work_order_recipe(reference, fetch)
            except wo_recipe.RecipeUnavailable as exc:
                return exc  # keep the failure category: only "offline" may fall back to the pinned recipe

        def deliver(result, error):
            if isinstance(result, wo_recipe.RecipeUnavailable):
                self._session_recipe_loaded.emit(session_id, None, result.message, result.code)
            else:
                self._session_recipe_loaded.emit(session_id, result, error, "failed" if error else "")

        self._recipe_pool.start(_FetchJob(work, deliver))

    def _session_recipe_done(self, session_id, found, error, code=""):
        self.resume_button.setEnabled(not self.controller.busy)
        session = self.controller.session
        if self._closing or session is None or session.id != session_id:
            return
        self.start_error.clear()
        if found is not None:
            session.set_wo_recipe(found)
        elif code == "offline" and session.wo_recipe is not None:
            # Ops could not be reached (connectivity only): keep the recipe saved with this session.
            self._show_scan()
            self.scan_recipe_note.setVisible(True)
            self.scan_recipe_note.setText(
                f"Ops not reachable: using the recipe saved with this session · version {session.wo_recipe.version}")
            return
        else:
            # Ops answered "no recipe", sent a recipe that cannot be used, refused the request, or something
            # unexpected went wrong. Ops is the authority: do not carry on with the pinned recipe.
            self.controller.pause_session()
            self.start_error.setText(error or "The recipe could not be loaded.")
            return
        self._show_scan()

    def _import_backup(self):
        path, _ = QFileDialog.getOpenFileName(self, "Restore from backup", "", "PDI backup (*.json)")
        if not path:
            return
        try:
            self.controller.service.import_backup(path)
        except Exception as exc:
            self.start_error.setText("Restore failed: " + str(exc))
            return
        self.start_error.clear()
        self.refresh_start()
        self.set_banner("Backup restored. It appears in Earlier sessions.")

    # ------------------------------------------------------------------ scan screen
    def refresh_session(self):
        session = self.controller.session
        if session is None:
            return
        self.session_title.setText(self._title(session))
        coverage = session.coverage()
        total, tested = int(coverage.get("total", 0)), int(coverage.get("tested", 0))
        individual = session.mode != "wo"
        self.coverage_label.setText(f"{tested} serial numbers tested" if individual else f"{tested} of {total} serial positions tested")
        self.coverage_bar.setVisible(not individual)
        self.coverage_bar.setRange(0, max(total, 1))
        self.coverage_bar.setValue(tested)
        self.range_button.setVisible(not individual)
        pending = [str(item) for item in coverage.get("pending", [])]
        self.pending_label.setText(f"Pending ({len(pending)})" if not individual else "")
        self.work_order_report_button.setVisible(not individual and self.variant == "akasa")  # only these reach Ops
        self.pending_list.clear()
        from .pdi import serials as sr
        worklist = getattr(session, "worklist", None)
        labels = {}
        for code in sorted(sr.worklist_serials(worklist) or ()):
            n = sr.position({"oem": code}, worklist)
            if n is not None:
                labels[sr.pad(n)] = code
        self.pending_list.addItems([labels.get(n, n) for n in pending])
        rows = session.rows()
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            result = verdict_key(row.get("result"))
            if self.variant == "baxy":
                from .pdi.baxy_report import verdict
                result = verdict(row)
            values = (pick(row, "number", "seq", "sequence"), pick(row, "akasa_serial", "serial"), pick(row, "oem", "oem_serial"),
                      fmt(pick(row, "ocv_v")), fmt(nested(row, "v55", "v")), fmt(nested(row, "v55", "a")),
                      fmt(pick(row, "cutoff_v")), fmt(pick(row, "peak_a"), 2), theme.status_text(result),
                      pick(row, "attempts", "attempt_count"))
            for column, value in enumerate(values):
                item = QTableWidgetItem("—" if value is None else str(value))
                if column == 8:
                    item.setData(theme.STATUS_ROLE, result)
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                    item.setForeground(theme.status_color(result))
                if column == 2:
                    item.setText(str(value or values[1] or "—"))
                    if self.variant == "baxy":
                        from .pdi_aft import finished_local
                        item.setData(Qt.ItemDataRole.UserRole, item.text())
                        stamp = finished_local(row.get("finished_at"))
                        item.setText(item.text() + "\n" + stamp)
                        item.setFont(theme.ui_font(13))
                        can = (row.get("details") or {}).get("can", {})
                        item.setToolTip(f"OEM {value} · {stamp} · FW {firmware_label(can.get('firmware'))} · CAN {can.get('serial') or 'unverified'}")
                    elif self.variant == "standard":
                        item.setToolTip(f"OEM {value or '—'}\nPeak {values[7]} A  ·  Cutoff {values[6]} V")
                    else:
                        item.setToolTip(f"OEM {value or '—'}\nAKASA {values[1] or '—'}\nPeak {values[7]} A  ·  Cutoff {values[6]} V")
                self.table.setItem(index, column, item)
        self._queue_status()

    def reset_person_state(self):
        """After sign-out: nothing typed or shown for the last person stays (work order, serials, results, sync note)."""
        self._auto_timer.stop()
        self._worklist_generation += 1
        self._worklist, self._worklist_ref, self._loading_ref = None, "", ""
        self._sync_note = ""
        self.work_order.setText("")
        self._last_wo_text = ""
        self.worklist_status.setText("")
        self.start_error.clear()
        self.akasa_serial.clear()
        self.oem_serial.clear()
        self.scan_status.setText("")
        self.send_status.setText("")
        self._reset_result()
        self._reset_phases()
        self.first_spin.setValue(1)
        self.last_spin.setValue(100)
        self._apply_range_state()

    def show_sync_note(self, text):
        """Why the last Retry sent nothing (paused, busy...); cleared by the next Retry that goes through."""
        self._sync_note = str(text or "")
        self._queue_status()

    def _queue_status(self):
        if self.variant == "standard":
            self.send_status.setText("Standard ATF · saved locally")
            self.retry_button.hide()
            return
        if self.variant == "baxy":
            self.send_status.setText("LW PDI · saved locally")
            self.retry_button.hide()
            return
        session = self.controller.session
        if session is None or session.mode != "wo":
            self.send_status.setText("")
            self.retry_button.hide()
            return
        status = self.controller.sync_status()
        parts = []
        if status["dead"]:
            parts.append(f"{status['dead']} refused by Ops")
        if status["failed"]:
            parts.append(f"{status['failed']} failed to send, retrying")
        if status["queued"]:
            parts.append(f"{status['queued']} queued to send")
        if parts:
            text = "Ops sync: " + " · ".join(parts)
            if status["error"] and (status["dead"] or status["failed"]):
                text += f" ({status['error']})"
        elif status["sent"]:
            text = f"Ops sync: all {status['sent']} result{'s' if status['sent'] != 1 else ''} sent"
        else:
            text = "Ops sync: nothing sent yet"
        if self._sync_note:
            text += " · " + self._sync_note
        self.send_status.setText(text)
        self.retry_button.setVisible(bool(status["dead"] or status["failed"]))

    def _akasa_entered(self):
        if self.oem_serial.isEnabled() and not self.oem_serial.text().strip():
            self.oem_serial.setFocus()
        else:
            self._start_attempt()

    def _start_attempt(self):
        if self.controller.busy or self.refresh_pending:
            return
        session = self.controller.session
        akasa = self.akasa_serial.text().strip().upper()
        oem = self.oem_serial.text().strip().upper() or None
        if self.variant == "baxy":
            mode = self.controller.service.recipe().scan_mode
            if mode != getattr(self, "_scan_mode", None):
                self._serial_fields(mode)
                self.scan_status.setText("Scan settings changed. Scan the enabled labels again.")
                return
            if mode == "akasa":
                oem = None
            if mode in ("both", "akasa") and not akasa and (oem or mode == "akasa"):
                self.scan_status.setText("Scan the AKASA serial for CAN verification.")
                self.akasa_serial.setFocus()
                return
        if not oem and not (self.variant == "baxy" and mode == "akasa"):
            self.scan_status.setText("Scan the OEM serial first.")
            self.oem_serial.setFocus()
            return
        if self.variant == "baxy":
            service = self.controller.service
            try:
                service.validate_run()
            except ValueError as exc:
                self.scan_status.setText(str(exc))
                return
        if not self._instruments_ok:
            self.scan_status.setText("Check both instruments first (Start screen: Check connection).")
            return
        scan = session.scan(akasa, oem)
        if (scan.status in ("oem_not_in_work_order", "out_of_range") and session.mode == "wo" and session.work_order
                and self.fetch_worklist is not None and self._refresh_tried != (session.id, oem)):
            # The session holds the list Ops gave when it started. A unit added since (the replacement for a written-off
            # charger) is not on it, so ask Ops again before telling the operator the serial is wrong.
            self._refresh_tried = (session.id, oem)
            self.refresh_pending = True
            self._refresh_owner = session
            self._refresh_worklist(session, akasa, oem)
            return
        confirm = False
        if scan.status == "retest_needs_confirm":
            answer = QMessageBox.question(self, "Test again?", (scan.message or f"{oem} was already tested.")
                                          + "\n\nTest it again? Every earlier attempt is kept.")
            if answer != QMessageBox.StandardButton.Yes:
                self.scan_status.setText("Retest cancelled.")
                return
            confirm = True
        elif scan.status == "oem_required":
            self.scan_status.setText(scan.message or "Enter the OEM serial (the Leanwatts work-order serial).")
            self.oem_serial.setFocus()
            return
        elif scan.status != "ok":
            self.scan_status.setText(scan.message or scan.status)
            return
        self._reset_result()
        self._reset_phases()
        self._load_recipe()
        error = self.controller.start_attempt(akasa, oem, confirm_retest=confirm)
        if error:
            self.scan_status.setText(error)
            return
        self.scan_status.setText("Test running. Keep the charger off until asked.")

    def _refresh_worklist(self, session, akasa, oem):
        self.scan_status.setText(f"{oem} is not on this session's list. Asking Ops for the latest serials…")
        reference, fetch, emit = session.work_order, self.fetch_worklist, self._worklist_refreshed.emit

        def work():
            return Worklist.from_contract(fetch(reference))

        def deliver(result, error):
            emit(result, akasa, oem, error or "")

        self._pool.start(_FetchJob(work, deliver))

    def _refresh_done(self, worklist, akasa, oem, error):
        self.refresh_pending = False
        session = self.controller.session
        if (session is not getattr(self, "_refresh_owner", session) or self.oem_serial.text().strip().upper() != oem
                or self.akasa_serial.text().strip().upper() != akasa):
            return
        if self._closing or session is None:
            return
        if error or worklist is None:
            self.scan_status.setText(f"{oem} is not on this session's list, and Ops could not be reached for a newer one: "
                                     f"{error or 'no list returned'}.")
            return
        try:
            found = session.adopt_worklist(worklist, oem)
        except ValueError as exc:
            self.scan_status.setText(str(exc))
            return
        if found:
            self.scan_status.setText(f"{oem} was added on Ops after this session started. It is on the list now.")
        self._start_attempt()

    def _on_active(self, active):
        in_scan = self.stack.currentIndex() == 1
        self.stop_button.setEnabled(active and in_scan)
        self._style_stop(active and in_scan)
        if active:
            self._stage_timer.start()
        else:
            self._stage_timer.stop()
            self.trace.stop()
        for widget in (self.start_button, self.akasa_serial, self.oem_serial, self.range_button, self.export_button,
                       self.save_exit_button, self.end_button, self.recipe_button_scan):
            widget.setEnabled(not active)
        if self.variant == "baxy":
            self._serial_fields(self.controller.service.recipe().scan_mode, active)
        for widget in (self.resume_button, self.import_button, self.recipe_button, self.check_button, self.download_button):
            widget.setEnabled(not active)
        self._apply_start_state()
        if not active and self.stack.currentIndex() == 0:
            self.signin.set_locked(False)

    def _style_stop(self, running):
        """STOP is the loudest thing on screen while a test runs."""
        base = "min-height: 36px; min-width: 90px; padding: 2px; font-weight: 800;"
        self.stop_button.setStyleSheet(base + (" min-height: 46px; font-size: 22px;" if running else ""))
        self.start_row.setStretch(2, 2)
        self.start_row.setStretch(3, 3 if running else 2)

    def _on_phase(self, name, state):
        applog.phase(name, state)
        key = phase_key(name)
        if key:
            self._set_phase(key, state)
            if self.phase_tiles[key].state == "RUNNING":
                self._cur_stage = key
                self.reading_tiles["v"].set_sub(self._stage_target(key))
                self.trace.set_stage(key)
            elif self._cur_stage == key:
                self._cur_stage = None  # a finished stage keeps its value: later readings belong to the next stage
            self.phase_tiles[key].set_result(self._stage_text(key))

    def _on_final(self, name, value):
        """The accepted value of a stage (the stable average), which replaces the last live sample on its card."""
        key = phase_key(name)
        if key and value is not None and math.isfinite(value):
            self._stage_last[key] = (value, None)
            self.phase_tiles[key].set_result(self._stage_text(key))

    def _on_reading(self, values):
        def number(*keys):
            for key in keys:
                value = values.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                    return value
            return None
        volts, amps = number("v", "load_v", "volts"), number("a", "i", "load_a")
        from .pdi.summary import power_factor
        ac_v, ac_a = number("ac_v", "ac"), number("ac_a", "amps")
        watts = number("ac_w", "input", "watts")
        pf = power_factor(ac_v, ac_a, watts)  # absolute value
        if self.variant == "baxy":
            from .pdi.summary import unity_estimate
            self.aft_live.live(volts, amps, ac_v, ac_a)
            watts, _ = unity_estimate(ac_v, ac_a, volts, amps)
            pf = 1.0 if watts is not None else None
        elif pf is not None and ac_v is not None and ac_a is not None:
            watts = ac_v * ac_a * pf  # AC operating power = voltage x current x PF, always positive
        elif watts is not None:
            watts = abs(watts)
        for key, value, decimals in (("v", volts, 3), ("a", amps, 3), ("ac_v", ac_v, 1), ("ac_a", ac_a, 3), ("pf", pf, 3), ("ac_w", watts, 0)):
            self.reading_tiles[key].set(fmt(value, decimals) if value is not None else "—")
        if amps is not None and (self._peak_a is None or amps > self._peak_a):
            self._peak_a = amps
        self.reading_tiles["a"].set_sub("Peak so far " + fmt(self._peak_a, 3, "A"))
        stage = self._cur_stage
        if stage is not None and (volts is not None or amps is not None):
            self._stage_last[stage] = (volts, amps)
            self.phase_tiles[stage].set_result(self._stage_text(stage))
        self.trace.add_point(volts, amps, stage)

    def _report_problem(self):
        debug_report_dialog.open_from_pdi(self)

    def _report_serial_problem(self, context):
        """The per-serial window's \"Report a problem about this serial\": the debug report, scoped to that serial."""
        debug_report_dialog.open_from_pdi(self, context=dict(context or {}))

    def _open_work_order_report(self, *_):
        session = self.controller.session
        if session is not None and session.work_order:
            self.work_order_report_requested.emit(session.work_order)

    def _on_log(self, text):
        applog.onscreen(text)
        self.log.appendPlainText(datetime.now().strftime("%H:%M:%S  ") + text)

    def _on_prompt(self, kind, text):
        self.controller.answer_prompt(self._ask_prompt(kind, text))

    def _ask_prompt(self, kind, text):
        """Modal; the worker thread waits for the answer. Overridden in tests."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        if kind == "station_lcd":
            return QMessageBox.question(self, "Confirm the SOC display", text,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes
        current = kind == "station_current"
        box.setWindowTitle("Confirm recipe current" if current else "Switch the charger on")
        box.setText(text or "Switch the charger on now.")
        box.setInformativeText("Keep the charger OFF until prompted. Confirm only while supervising the bench."
                               if current else "Press the button only after the charger is on. Press Cancel to stop the test.")
        proceed = box.addButton("Confirm recipe" if current else "Charger is on", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("Cancel test", QMessageBox.ButtonRole.RejectRole)
        if current:
            box.setDefaultButton(cancel)
        box.exec()
        return box.clickedButton() is proceed

    @staticmethod
    def _banner_css(key):
        colour = theme.status_color(key).name()
        return (f"color: {colour}; font-size: {theme.FONT_BANNER}px; font-weight: 900; padding: 1px 12px; min-height: 32px; background: {_tint(colour, 0.14)}; "
                f"border: 2px solid {colour}; border-radius: 12px;")

    @staticmethod
    def _reason_css(key):
        colour = theme.status_color(key).name()
        return (f"QFrame#ReasonBox {{ background: {_tint(colour, 0.10)}; border: 1px solid {colour}; border-radius: 10px; }} "
                f"QFrame#ReasonBox QLabel {{ background: transparent; color: {theme.TEXT}; font-size: {theme.FONT_NOTICE}px; font-weight: 600; }}")

    def _fail_stage(self, result):
        """The stage a failed attempt is blamed on: the one still running, else the one the reasons name."""
        if self._cur_stage and self.phase_tiles[self._cur_stage].state == "RUNNING":
            return self._cur_stage
        text = " ".join(str(item) for item in result.reasons).lower()
        for key, words in (("ocv", ("open-circuit", "open circuit", "ocv")), ("v53", ("53 v",)), ("v55", ("55 v",))):
            if any(word in text for word in words):
                return key
        return "cutoff"

    def _finish_rail(self, result, error):
        measurements = (result.measurements or {}) if result is not None else {}
        finals = {"ocv": measurements.get("ocv_v"), "cutoff": measurements.get("cutoff_v")}
        for key in ("v53", "v55"):
            point = measurements.get(key)
            if isinstance(point, dict) and point.get("v") is not None:
                self._stage_last[key] = (point.get("v"), point.get("a"))
        for key in ("ocv", "cutoff"):
            if finals[key] is not None:
                self._stage_last[key] = (finals[key], None)
        for key in PHASES:
            if self._stage_last.get(key):
                self.phase_tiles[key].set_result(self._stage_text(key))
        if result is None:
            if self._cur_stage and self.phase_tiles[self._cur_stage].state == "RUNNING":
                self._set_phase(self._cur_stage, "ERROR")
            return
        verdict = "SIMULATION" if result.simulation else verdict_key(result.result)
        if verdict == "SIMULATION":
            for key in PHASES:
                if self.phase_tiles[key].state == "PASS":
                    self._set_phase(key, "SIMULATION")
        elif verdict in ("FAIL", "REVIEW"):
            self._set_phase(self._fail_stage(result), verdict)

    def _on_finished(self, result, error):
        self.stop_button.setEnabled(False)
        self.trace.stop()
        self.trace.buffer.end_open_segment((time.monotonic() - self.trace.buffer.t0) if self.trace.buffer.t0 is not None else 0)
        self.trace.redraw()
        self._finish_rail(result, error)
        if self.variant == "baxy":
            self.aft_live.finish(result, error)
        if result is None:
            self.result_banner.setText("Test did not complete")
            self.result_banner.setStyleSheet(self._banner_css("REVIEW"))
            self.result_banner.show()
            self.result_detail.setText(error or "The test stopped unexpectedly. Check the charger and the load input are off.")
            self.reason_box.setStyleSheet(self._reason_css("REVIEW"))
            self.reason_box.show()
            self.scan_status.setText("Check the charger is off before the next unit.")
            self.refresh_session()
            return
        key = "SIMULATION" if result.simulation else verdict_key(result.result)  # a simulation is never shown as a pass
        self.result_banner.setText(f"{theme.status_text(key)}  ·  attempt {result.attempt_no}")
        self.result_banner.setStyleSheet(self._banner_css(key))
        self.result_banner.show()
        lines = list(result.reasons) + [f"Warning: {item}" for item in result.warnings]
        if not result.shutdown_verified:
            lines.insert(0, "Shutdown was not verified. Switch the charger off and check the station before continuing.")
        if result.simulation:
            lines.append("Simulation: this run used fake instruments and is not a result.")
        if self.variant == "baxy":
            can = result.details.get("can", {})
            lines.append(f"CAN · FW {firmware_label(can.get('firmware'))} · OEM {can.get('serial') or 'unverified'} · {can.get('ids', '')}")
            if can.get("soc_echoes"):
                soc = " then ".join(f"{value}%" for value in can["soc_echoes"])
                lcd = "skipped" if result.details.get("aft_steps", {}).get("lcd", {}).get("state") == "SKIPPED" else (
                    "confirmed" if can.get("lcd_confirmed") else "unconfirmed")
                lines.append(f"SOC echo {soc}   /   LCD {lcd}")
            if "pause_elapsed_s" in can:
                restart = "skipped" if result.details.get("aft_steps", {}).get("restart", {}).get("state") == "SKIPPED" else (
                    "verified" if can.get("restart_verified") else "unverified")
                lines.append(f"CAN pause {can['pause_elapsed_s']:g} s   /   {can['timeout_v']:g} V   /   Restart {restart}")
            if "final_v" in can:
                lines.append(f"Final output {can['final_v']:g} V   /   STOP {'verified' if can.get('stopped') else 'unverified'}")
        self.result_detail.setText("\n".join(str(item) for item in lines))
        self.result_detail.setToolTip(self.result_detail.text())
        self.reason_box.setStyleSheet(self._reason_css(key))
        self.reason_box.setVisible(bool(lines))
        if lines:
            self._on_log(self.result_detail.text())
        measurements = result.measurements or {}
        for key_name, tile in self.result_tiles.items():
            decimals = 1 if key_name == "efficiency_pct" else 0 if key_name == "max_power_w" else 3
            tile.set(fmt(measurements.get(key_name), decimals))
        self.chips_row.show()
        self.efficiency_note.setVisible(measurements.get("efficiency_pct") is not None)
        self.akasa_serial.clear()
        self.oem_serial.clear()
        self.scan_status.setText("Verify the shutdown message, switch the charger off, then scan the next unit.")
        (self.oem_serial if self.oem_serial.isEnabled() else self.akasa_serial).setFocus()
        self.serial_tabs.setCurrentIndex(0)
        if getattr(self.controller.service, "report_error", ""):
            self.set_banner(self.controller.service.report_error)
        self.refresh_session()
        self.table.scrollToBottom()

    # ------------------------------------------------------------------ session actions
    def _save_exit(self):
        if self.controller.busy:
            return
        self.controller.pause_session()
        self._show_start()
        self.set_banner("Session saved. Resume it from Earlier sessions.")

    def _end_session(self):
        if self.controller.busy:
            return
        session = self.controller.session
        service = self.controller.service
        auto = getattr(service, "reports_dir", None)
        note = "Reports will be saved automatically." if auto else "Choose where to save the full CSV."
        answer = QMessageBox.question(self, "End session", f"End {self._title(session)}?\n\n{note}")
        if answer != QMessageBox.StandardButton.Yes:
            return
        session_id = session.id
        self.controller.end_session()
        self._show_start()
        if auto:
            self.set_banner(service.report_error or f"Reports saved to {service.report_folder(session_id)}")
        else:
            self._export_full_csv(session_id=session_id)

    def _edit_range(self):
        session = self.controller.session
        if session is None or self.controller.busy:
            return
        bounds = pdi_worklist.bounds_of(session.worklist) if getattr(session, "worklist", None) else None
        dialog = RangeDialog(int(session.range[0]), int(session.range[1]), self, bounds=bounds)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            session.edit_range(dialog.first.value(), dialog.last.value())
        except ValueError as exc:
            self.scan_status.setText(str(exc))
            return
        self.refresh_session()

    def _save_path(self, title, name, pattern):
        path, _ = QFileDialog.getSaveFileName(self, title, name, pattern)
        return path

    def _session_id(self):
        session = self.controller.session
        return session.id if session is not None else None

    def _export(self, what, name, pattern, call, session_id=None):
        session_id = session_id or self._session_id()
        if session_id is None:
            return
        service = self.controller.service
        try:
            name = f"{service.report_basename(session_id)}_{name}"
        except Exception:
            pass
        try:
            if getattr(service, "reports_dir", None):
                folder = service.report_folder(session_id)
                folder.mkdir(parents=True, exist_ok=True)
                name = str(folder / name)
            path = self._save_path(what, name, pattern)
            if not path:
                return
            call(session_id, path)
            message = f"{what} saved to {path}"
        except Exception as exc:
            message = f"{what} failed: {exc}"
        self.scan_status.setText(message)
        self.set_banner(message)
        return message

    def _export_akasa(self, *, session_id=None):
        dialog = DispatchDateDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        stamp = dialog.value()
        return self._export("AKASA Excel", f"AKASA_PDI_dispatch-{stamp}.xlsx", "Excel workbook (*.xlsx)",
                     lambda sid, path: self.controller.service.export_akasa_xlsx(sid, path, stamp), session_id)

    def _export_summary(self, *, session_id=None):
        session_id = session_id or self._session_id()
        if not session_id:
            return
        service = self.controller.service
        if self.variant == "standard":
            return self._export("Standard ATF", "ATF.xlsx", "Excel workbook (*.xlsx)",
                                service.export_summary, session_id)
        session = service.store.session(session_id) or {}
        dialog = QDialog(self)
        dialog.setWindowTitle("Leanwatts AFT batch report")
        layout = QFormLayout(dialog)
        fields = {}
        for k, label in (("work_order", "Work order no."), ("customer", "Customer name"),
                         ("lead", "Line lead"), ("inspector", "Customer PDI inspector")):
            fields[k] = QLineEdit()
            fields[k].setMaxLength(120)
            layout.addRow(label, fields[k])
        if session.get("work_order"):
            fields["work_order"].setText(session["work_order"])
            fields["work_order"].setReadOnly(True)
        process = QComboBox()
        process.addItems(["", "Physical", "Remote"])
        layout.addRow("Inspection process", process)
        date = QDateEdit()
        date.setCalendarPopup(True)
        date.setDisplayFormat("dd MMM yyyy")
        date.setSpecialValueText("Unspecified")
        date.setMinimumDate(QDate(2000, 1, 1))
        date.setDate(date.minimumDate())
        layout.addRow("Inspection date", date)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        if not dialog.exec():
            return
        data = {k: field.text().strip() for k, field in fields.items()}
        data["process"] = process.currentText()
        data["inspection_date"] = date.date().toString("dd MMM yyyy") if date.date() != date.minimumDate() else ""
        return self._export("Leanwatts AFT report", "AFT.xlsx", "Excel workbook (*.xlsx)",
                            lambda sid, path: service.export_summary(sid, path, **data), session_id)

    def _export_full_csv(self, *, session_id=None):
        return self._export("Full CSV", "pdi_full.csv", "CSV (*.csv)",
                     lambda sid, path: self.controller.service.export_full_csv(sid, path), session_id)

    def _export_range_csv(self, *, session_id=None):
        return self._export("Range CSV", "pdi_range.csv", "CSV (*.csv)",
                     lambda sid, path: self.controller.service.export_range_csv(sid, path), session_id)

    def _save_backup(self, *, session_id=None):
        return self._export("Backup", "pdi_backup.json", "PDI backup (*.json)",
                     lambda sid, path: self.controller.service.export_backup(sid, path), session_id)

    def dispose(self):
        self._closing = True
        self._auto_timer.stop()
        self._stage_timer.stop()
        self.trace.stop()
        self.controller.dispose()
