"""Independent operator and saved-variant selection for bench workspaces."""
from __future__ import annotations

import copy
from PySide6.QtCore import Signal
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QWidget
from .core import Recipe
from .current_operator import current_operator, current_operator_or_none


class WorkspaceIdentity(QWidget):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.records = []
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        variant_label = QLabel("Variant")
        variant_label.setObjectName("Caption")
        row.addWidget(variant_label)
        self.variant = QComboBox()
        self.variant.setMinimumContentsLength(17)
        self.variant.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.variant.setToolTip("Saved variant for this tab. Other tabs keep their own selection.")
        self.variant.currentIndexChanged.connect(lambda *_: self.changed.emit())
        row.addWidget(self.variant, 1)
        self.operator = QLabel("Not signed in")
        self.operator.setObjectName("Caption")
        row.addWidget(self.operator)
        self.set_profiles([])

    def set_profiles(self, records, selected=0):
        old = self.selected_record
        name = old["recipe"]["name"] if old else None
        self.records = copy.deepcopy(records)
        self.variant.blockSignals(True)
        self.variant.clear()
        chosen = 0
        for index, record in enumerate(self.records):
            title = record["recipe"]["name"]
            self.variant.addItem(title + (" · Draft" if record.get("production_ready") is False else ""))
            if title == name:
                chosen = index
        if not self.records:
            self.variant.addItem("Save a variant in Variant Recipes")
        self.variant.setCurrentIndex(chosen)
        self.variant.blockSignals(False)
        self.changed.emit()

    @property
    def selected_record(self):
        index = self.variant.currentIndex()
        return copy.deepcopy(self.records[index]) if 0 <= index < len(self.records) else None

    def set_operator(self, operator):
        operator = operator or current_operator_or_none()
        if not operator:
            self.operator.setText("Not signed in")
            self.operator.setToolTip("Sign in with your Ops login to start anything.")
            return
        self.operator.setText(str(operator.get("name") or operator.get("id")))
        self.operator.setToolTip("Operator ID: " + str(operator.get("id", "")))

    def set_locked(self, locked):
        self.variant.setEnabled(not locked)


def resolve_operator(window=None, preferred=None):
    """Every workspace runs as the person signed in with Ops (the station identity only when nobody has).
    Nothing is read from disk or asked."""
    return current_operator()


def workspace_context(window, page, preferred=None):
    operator = resolve_operator(window, preferred)
    record = page.identity.selected_record
    if record is None:
        raise ValueError("Choose a saved variant here. Create one in Variant Recipes if the list is empty.")
    return Recipe.from_dict(record["recipe"]), record, operator
