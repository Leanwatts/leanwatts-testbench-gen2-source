"""A Stop for windows that can lie over the main window while a test runs (asked by the owner, 2026-12-22).

Such a window covers the main window's Stop button and takes its Escape key. So it shows its own Stop for as long as a test
runs, and Escape in it stops the test. When nothing runs, Escape closes the window as usual.
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QPushButton

CHECK_MS = 200


class StopButton(QPushButton):
    """`is_busy()` tells whether a test runs, `stop()` is the main window's own stop. Only looks while the window is open."""

    def __init__(self, window, is_busy, stop):
        super().__init__("Stop", window)
        self._window, self._is_busy, self._stop = window, is_busy, stop
        self.setObjectName("AbortButton")
        self.setAutoDefault(False)      # a scanner's Enter must not press it
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.clicked.connect(lambda _checked=False: self._stop())
        self._shortcut = QShortcut(QKeySequence("Escape"), window, activated=self._escape)
        self._timer = QTimer(self)
        self._timer.setInterval(CHECK_MS)
        self._timer.timeout.connect(self.refresh)
        self.setVisible(False)

    def _escape(self):
        if self._is_busy():
            self._stop()
        else:
            self._window.close()

    def refresh(self):
        self.setVisible(bool(self._is_busy()))

    def window_shown(self):
        self.refresh()
        self._timer.start()

    def window_hidden(self):
        self._timer.stop()
