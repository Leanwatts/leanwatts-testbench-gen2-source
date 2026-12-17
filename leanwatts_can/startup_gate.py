"""Start-up sign-in gate: nobody gets into the app without a person Ops has verified.

Shown by ``gui.main`` right after the main window is built (windows built by tests never show it) and
again after Sign out. It reuses the Ops sign-in dialog (employee number + password, or Google in the
browser) but cannot be dismissed into the app: the only ways out are a verified sign-in, Dashboard
settings (to set the address and API key, then try again) or Quit. If the dashboard is not set up or
Ops cannot be reached, it says so plainly. There is no local account or password anywhere.
"""
from __future__ import annotations

from PySide6.QtCore import QEventLoop, Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout

from . import current_operator
from .operator_signin import OperatorSignInDialog, SignIn

QUIT = 0x10
SETTINGS = 0x11
NOT_SET_UP = "Ops sign-in is not set up on this station. {reason}"
UNREACHABLE_HINT = ("If Ops cannot be reached, nobody can sign in. Check the network and press Sign in again, "
                    "open Dashboard settings, or Quit.")


class GateSignInDialog(OperatorSignInDialog):
    """The Ops sign-in dialog with Quit and Dashboard settings instead of Close; Esc and the window X do nothing."""

    def __init__(self, client_provider, parent=None, **kwargs):
        super().__init__(client_provider, parent, **kwargs)
        self.setWindowTitle("Sign in to start")
        self.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        self.setModal(True)
        self.close_button.clicked.disconnect()
        self.close_button.setText("Quit")
        self.close_button.clicked.connect(lambda: self.done(QUIT))
        self.settings_button = QPushButton("Dashboard settings")
        self.settings_button.setToolTip("Set the Ops address and API key for this station, then sign in.")
        self.settings_button.clicked.connect(lambda: self.done(SETTINGS))
        self.settings_button.setAutoDefault(False)  # Enter must never press it (see _no_default_buttons)
        # the button row is the last layout added to the dialog body
        body = self.layout()
        close_row = body.itemAt(body.count() - 1).layout()
        close_row.insertWidget(1, self.settings_button)
        self.hint = QLabel(UNREACHABLE_HINT)
        self.hint.setObjectName("Caption")
        self.hint.setWordWrap(True)
        body.insertWidget(body.count() - 1, self.hint)

    def reject(self):
        """Esc must not let anyone into the app (or out of the gate without choosing Quit)."""

    def closeEvent(self, event):
        event.ignore()


class _NoticeDialog(QDialog):
    """Plain statement of why nobody can sign in yet, with Retry / Dashboard settings / Quit."""

    def __init__(self, text, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Sign in to start")
        self.setModal(True)
        self.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        body = QVBoxLayout(self)
        label = QLabel(text)
        label.setWordWrap(True)
        body.addWidget(label)
        row = QHBoxLayout()
        row.addStretch(1)
        self.retry_button = QPushButton("Retry")
        self.settings_button = QPushButton("Open Settings > Dashboard")
        self.quit_button = QPushButton("Quit")
        self.retry_button.clicked.connect(lambda: self.done(1))
        self.settings_button.clicked.connect(lambda: self.done(SETTINGS))
        self.quit_button.clicked.connect(lambda: self.done(QUIT))
        for button in (self.retry_button, self.settings_button, self.quit_button):
            row.addWidget(button)
        body.addLayout(row)

    def reject(self):
        pass

    def closeEvent(self, event):
        event.ignore()


def _default_notice(window, text):
    return _NoticeDialog(text, window).exec()


def _default_settings_step(window):
    """Let the person set the dashboard address and key: only Settings > Dashboard is usable until they continue."""
    keep = window.settings_page
    previous = [window.tabs.isTabEnabled(i) for i in range(window.tabs.count())]
    for index in range(window.tabs.count()):
        window.tabs.setTabEnabled(index, window.tabs.widget(index) is keep)
    window.tabs.setCurrentWidget(keep)
    keep.setCurrentWidget(window.dashboard_page)
    for index in range(keep.count()):
        keep.setTabEnabled(index, keep.widget(index) is window.dashboard_page)
    window.show()
    window.raise_()
    step = QDialog(window)
    step.setWindowTitle("Dashboard settings")
    step.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
    column = QVBoxLayout(step)
    column.addWidget(QLabel("Enter the Ops address and API key in Settings > Dashboard and save them.\n"
                            "Then press Continue to sign in."))
    buttons = QHBoxLayout()
    buttons.addStretch(1)
    done_button, quit_button = QPushButton("Continue to sign in"), QPushButton("Quit")
    done_button.clicked.connect(lambda: step.done(1))
    quit_button.clicked.connect(lambda: step.done(QUIT))
    buttons.addWidget(done_button)
    buttons.addWidget(quit_button)
    column.addLayout(buttons)
    step.reject = lambda: None
    step.closeEvent = lambda event: event.ignore()
    step.setModal(False)
    loop = QEventLoop()
    step.finished.connect(loop.quit)
    step.show()
    loop.exec()
    result = step.result()
    for index in range(window.tabs.count()):
        window.tabs.setTabEnabled(index, previous[index])
    for index in range(keep.count()):
        keep.setTabEnabled(index, True)
    return result != QUIT


def run_startup_gate(window, *, dialog_factory=None, notice=None, settings_step=None):
    """Block until Ops verifies a person (returns True, and that person is now the app's operator) or the
    person chooses Quit (returns False). Never returns True otherwise."""
    dialog_factory = dialog_factory or (lambda provider, parent: GateSignInDialog(provider, parent))
    notice = notice or _default_notice
    settings_step = settings_step or _default_settings_step
    while True:
        try:
            window.dashboard_settings.client()  # raises ValueError when the address or key is missing
            problem = ""
        except Exception as exc:
            problem = NOT_SET_UP.format(reason=str(exc))
        if problem:
            choice = notice(window, problem)
        else:
            dialog = dialog_factory(window.dashboard_settings.client, window)
            result = dialog.exec()
            sign_in = getattr(dialog, "sign_in", None)
            if result == QDialog.DialogCode.Accepted and isinstance(sign_in, SignIn):
                current_operator.set_current(sign_in.operator)
                return True
            choice = SETTINGS if result == SETTINGS else QUIT if result == QUIT else 1
        if choice == QUIT:
            return False
        if choice == SETTINGS and settings_step(window) is False:
            return False
