"""Small widgets for the PDI live test screen: the stage rail cells, the hero reading tiles and the result chips.

Display only. Colours come from the theme tokens at the time a widget is styled; nothing here talks to an
instrument or runs on a worker thread.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout

from . import theme

# cell state -> (border colour token name, border width)
_CELL_LOOK = {"WAITING": ("BORDER_CARD", 1), "RUNNING": ("ACCENT", 2), "PASS": ("SUCCESS", 2),
              "FAIL": ("DANGER", 2), "REVIEW": ("WARNING", 2), "ERROR": ("HIGHLIGHT", 2)}


def _tabular(label, px, weight=QFont.Weight.DemiBold):
    font = theme.ui_font(px, weight)
    try:
        font.setFeature("tnum", 1)  # tabular figures where the font has them (Qt 6.7+)
    except Exception:
        pass
    label.setFont(font)


class StageCell(QFrame):
    """One cell of the stage rail: stage name, state text and the stage result under it."""

    def __init__(self, title):
        super().__init__()
        self.setObjectName("StageCell")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(theme.STAGE_CARD_H)  # every stage card is the same size, whatever it shows
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 6, 12, 6)
        lay.setSpacing(0)
        head = QHBoxLayout()
        head.setSpacing(6)
        self.title = QLabel(title)
        self.title.setStyleSheet(f"color: {theme.TEXT2}; font-size: {theme.FONT_LABEL}px; font-weight: 700; background: transparent;")
        self.value = QLabel("")  # the state text; tests and callers read it as the old phase tile value
        self.value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.title)
        head.addStretch(1)
        head.addWidget(self.value)
        lay.addLayout(head)
        self.result = QLabel("")
        _tabular(self.result, theme.FONT_RESULT)
        lay.addWidget(self.result)
        self.state = "WAITING"
        self.set_state("WAITING", theme.status_text("WAITING"))

    def set(self, text):
        self.value.setText(text)

    def set_state(self, state, text):
        """state is a theme.STATUS key; text is shown right of the name (state word, plus a timer while running)."""
        self.state = state
        token, width = _CELL_LOOK.get(state, _CELL_LOOK["WAITING"])
        border = getattr(theme, token)
        self.setStyleSheet(f"QFrame#StageCell {{ background: {theme.BG_INPUT}; border: {width}px solid {border}; "
                           f"border-radius: 12px; }} QFrame#StageCell QLabel {{ background: transparent; }}")
        colour = theme.status_color(state).name()
        self.value.setText(text)
        self.value.setStyleSheet(f"font-size: {theme.FONT_LABEL}px; font-weight: 800; color: {colour}; background: transparent;")
        result_colour = {"PASS": theme.SUCCESS, "FAIL": theme.DANGER}.get(state, theme.DATA)
        self.result.setStyleSheet(f"color: {result_colour}; font-size: {theme.FONT_RESULT}px; font-weight: 700; background: transparent;")

    def set_result(self, text):
        self.result.setText(text or "")


class HeroTile(QFrame):
    """A very large live reading: caption, a big tabular number, a smaller unit and a muted sub-caption."""

    def __init__(self, caption, unit="", sub="", px=84):
        super().__init__()
        self.setObjectName("Tile")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lay = QVBoxLayout(self)
        self.setMinimumHeight(theme.HERO_MIN_H)
        lay.setContentsMargins(14, 4, 14, 4)
        lay.setSpacing(0)
        head = QHBoxLayout()
        cap = QLabel(caption)
        cap.setObjectName("TileCaption")
        cap.setStyleSheet(f"font-size: 18px; font-weight: 600; color: {theme.TEXT2}; background: transparent;")
        head.addWidget(cap)
        head.addStretch(1)
        self.sub = QLabel(sub)
        self.sub.setStyleSheet(f"font-size: {theme.FONT_LABEL}px; color: {theme.MUTED}; background: transparent;")
        head.addWidget(self.sub)
        lay.addLayout(head)
        lay.addStretch(1)  # the number sits in the middle of the tile, however tall it is
        row = QHBoxLayout()
        row.setSpacing(8)
        self.value = QLabel("—")
        self.value.setObjectName("TileValue")
        _tabular(self.value, px)
        self.value.setStyleSheet(f"font-size: {px}px; font-weight: 600; color: {theme.TEXT}; background: transparent;")
        row.addWidget(self.value)
        self.unit = QLabel(unit)
        self.unit.setObjectName("TileUnit")
        self.unit.setStyleSheet(f"font-size: {max(14, px // 3)}px; color: {theme.TEXT2}; background: transparent;")
        row.addWidget(self.unit, 0, Qt.AlignmentFlag.AlignBottom)
        row.addStretch(1)
        lay.addLayout(row)
        lay.addStretch(1)

    def set(self, text):
        self.value.setText(text)

    def set_sub(self, text):
        self.sub.setText(text or "")


class Chip(QFrame):
    """A small final-value chip: caption, value, unit on one line."""

    def __init__(self, caption, unit=""):
        super().__init__()
        self.setObjectName("Tile")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(theme.CHIP_H)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 3, 6, 3)
        lay.setSpacing(8)
        cap = QLabel(caption)
        cap.setStyleSheet(f"font-size: {theme.FONT_LABEL}px; color: {theme.TEXT2}; background: transparent;")
        cap.setMinimumWidth(cap.sizeHint().width())  # a chip caption is never cut
        self.value = QLabel("—")
        _tabular(self.value, theme.FONT_RESULT - 2, QFont.Weight.Bold)
        self.value.setStyleSheet(f"font-size: {theme.FONT_RESULT - 2}px; font-weight: 800; background: transparent;")
        self.unit = QLabel(unit)
        self.unit.setStyleSheet(f"font-size: {theme.FONT_LABEL}px; color: {theme.TEXT2}; background: transparent;")
        lay.addWidget(cap)
        lay.addStretch(1)
        lay.addWidget(self.value)
        lay.addWidget(self.unit)

    def set(self, text):
        self.value.setText(text)
