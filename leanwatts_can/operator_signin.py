"""Person sign-in for the PDI tab: Ops sign-in (employee number + password, or Google in the browser),
with the station's own operator accounts as the offline fallback.

The dashboard is asked through the bench API key; the person is only recorded, never given a key.
Network calls run off the GUI thread. Nothing here opens an instrument.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QStackedWidget, QVBoxLayout, QWidget)

from . import theme
from .dashboard_client import DashboardError
from .pdi.service import Operator

POLL_MS = 2000
# Errors that mean "the dashboard answered and said no": never fall back to local accounts for these.
REFUSED_KINDS = ("credentials", "not_eligible", "throttled")


def operator_label(operator):
    """'Name (LW-131)', or just the name for a person without an employee number."""
    if operator is None:
        return ""
    return f"{operator.name} ({operator.employee_id})" if operator.employee_id else operator.name


@dataclass
class SignIn:
    operator: Operator
    offline: bool = False


class _Job(QRunnable):
    def __init__(self, work, deliver):
        super().__init__()
        self._work, self._deliver = work, deliver

    def run(self):
        try:
            result, error = self._work(), None
        except DashboardError as exc:
            result, error = None, exc
        except Exception as exc:  # never let a worker thread die silently
            result, error = None, exc
        try:
            self._deliver(result, error)
        except RuntimeError:
            pass  # the dialog was destroyed during the call


def threadpool_submit(work, deliver):
    QThreadPool.globalInstance().start(_Job(work, deliver))


class OfflineStationAccounts:
    """Offline identity when Ops cannot be reached. Since 1.1.17 the station has no operator accounts,
    so no password can be checked here: the typed employee number is recorded as given and the result
    is marked offline (method "local") so nobody mistakes it for a verified sign-in."""

    def authenticate(self, employee_id, password):
        number = (employee_id or "").strip().upper()
        if not number:
            raise ValueError("Enter your employee number.")
        return {"id": number, "name": f"{number} (offline, not verified)"}


def sign_in_with_password(client_provider, local_accounts, employee_id, password):
    """Ops first; the local operator accounts only when Ops cannot be reached or is not configured.
    Returns SignIn. Raises ValueError (message for the operator) when the person is refused."""
    employee_id = (employee_id or "").strip()
    if not employee_id or not password:
        raise ValueError("Enter your employee number and password.")
    try:
        client = client_provider()
        answer = client.operator_sign_in(employee_id, password)
        person = answer.get("person") if isinstance(answer, dict) else None
        if not isinstance(person, dict) or not str(person.get("name", "")).strip():
            raise DashboardError("server", None, "The dashboard answered without a person.")
        return SignIn(Operator(str(person["name"]).strip(), str(person.get("employee_id") or employee_id), "password"))
    except DashboardError as exc:
        if exc.kind not in ("network", "server"):
            raise ValueError(exc.message) from None
        reason = exc.message
    except ValueError:
        reason = "The dashboard is not set up on this station."
    # Offline: identified by this station's own accounts, and recorded as such.
    try:
        account = local_accounts.authenticate(employee_id, password)
    except ValueError as exc:
        raise ValueError(f"{reason} {exc}") from None
    return SignIn(Operator(str(account.get("name") or account["id"]), str(account["id"]), "local"), offline=True)


class OperatorSignInDialog(QDialog):
    """Employee number + password, or Sign in with Google (browser approve). Result in .sign_in after accept()."""
    _delivered = Signal(int, object, object)  # token, result, error

    def __init__(self, client_provider, local_accounts, parent=None, *, open_url=None, submit=None,
                 clock=time.time, poll_ms=POLL_MS):
        super().__init__(parent)
        self._client_provider = client_provider
        self._local = local_accounts
        self._open_url = open_url or (lambda url: QDesktopServices.openUrl(QUrl(url)))
        self._submit = submit or threadpool_submit
        self._clock = clock
        self.sign_in = None
        self._token = 0
        self._web = None  # the open Google request: {"id", "secret", "url", "expires"}
        self._busy = False
        self.setWindowTitle("Operator sign in")
        self.setMinimumWidth(440)
        self._delivered.connect(self._on_delivered)
        self._timer = QTimer(self)
        self._timer.setInterval(poll_ms)
        self._timer.timeout.connect(self._poll)

        body = QVBoxLayout(self)
        heading = QLabel("Operator sign in")
        heading.setStyleSheet("font-size: 23px; font-weight: 600;")
        body.addWidget(heading)
        self.stack = QStackedWidget()
        body.addWidget(self.stack)

        form_page = QWidget()
        form_box = QVBoxLayout(form_page)
        form_box.setContentsMargins(0, 0, 0, 0)
        note = QLabel("Use the same login as the Ops website.")
        note.setObjectName("Caption")
        note.setWordWrap(True)
        form_box.addWidget(note)
        form = QFormLayout()
        self.employee = QLineEdit()
        self.employee.setPlaceholderText("Employee number, for example LW-131")
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("Employee number", self.employee)
        form.addRow("Password", self.password)
        form_box.addLayout(form)
        self.sign_in_button = QPushButton("Sign in")
        self.sign_in_button.setObjectName("Primary")
        self.sign_in_button.clicked.connect(self._password_sign_in)
        self.password.returnPressed.connect(self._password_sign_in)
        self.employee.returnPressed.connect(self.password.setFocus)
        self.google_button = QPushButton("Sign in with Google")
        self.google_button.setToolTip("For people who sign in to Ops with a Google account. You press Allow in your browser.")
        self.google_button.clicked.connect(self._google_start)
        buttons = QHBoxLayout()
        buttons.addWidget(self.sign_in_button, 1)
        buttons.addWidget(self.google_button, 1)
        form_box.addLayout(buttons)
        self.stack.addWidget(form_page)

        wait_page = QWidget()
        wait_box = QVBoxLayout(wait_page)
        wait_box.setContentsMargins(0, 0, 0, 0)
        self.wait_text = QLabel("Your browser has opened the Ops sign-in page. Sign in there and press Allow, "
                                "only if you are at this testbench now.")
        self.wait_text.setWordWrap(True)
        wait_box.addWidget(self.wait_text)
        self.wait_state = QLabel("Waiting for you to press Allow...")
        self.wait_state.setObjectName("Caption")
        wait_box.addWidget(self.wait_state)
        wait_buttons = QHBoxLayout()
        self.reopen_button = QPushButton("Open the browser again")
        self.reopen_button.clicked.connect(self._reopen)
        self.cancel_web_button = QPushButton("Cancel")
        self.cancel_web_button.clicked.connect(self._cancel_web)
        wait_buttons.addWidget(self.reopen_button)
        wait_buttons.addWidget(self.cancel_web_button)
        wait_box.addLayout(wait_buttons)
        wait_box.addStretch(1)
        self.stack.addWidget(wait_page)

        self.error = QLabel("")
        self.error.setWordWrap(True)
        self.error.setStyleSheet(f"color: {theme.DANGER};")
        body.addWidget(self.error)
        close_row = QHBoxLayout()
        close_row.addStretch(1)
        self.close_button = QPushButton("Close")
        self.close_button.clicked.connect(self.reject)
        close_row.addWidget(self.close_button)
        body.addLayout(close_row)

    # ---- password
    def _set_busy(self, busy):
        self._busy = busy
        for widget in (self.sign_in_button, self.google_button, self.employee, self.password):
            widget.setEnabled(not busy)

    def _password_sign_in(self):
        if self._busy:
            return
        self.error.clear()
        employee, password = self.employee.text(), self.password.text()
        self._token += 1
        token = self._token
        self._set_busy(True)
        self.password.clear()
        self._submit(lambda: sign_in_with_password(self._client_provider, self._local, employee, password),
                     lambda result, error: self._delivered.emit(token, result, error))

    # ---- google
    def _google_start(self):
        if self._busy:
            return
        self.error.clear()
        self._token += 1
        token = self._token
        self._set_busy(True)
        self._submit(lambda: self._client_provider().web_sign_in_start(),
                     lambda result, error: self._delivered.emit(token, ("web_start", result), error))

    def _reopen(self):
        if self._web:
            self._open_url(self._web["url"])

    def _cancel_web(self):
        self._timer.stop()
        self._web = None
        self._token += 1  # an answer still in flight is ignored
        self.stack.setCurrentIndex(0)
        self._set_busy(False)

    def _poll(self):
        if not self._web or self._busy:
            return
        if self._clock() > self._web["expires"]:
            self._web_failed("The sign-in request expired. Start again.")
            return
        self._token += 1
        token = self._token
        self._busy = True  # one poll at a time
        web = self._web
        self._submit(lambda: self._client_provider().web_sign_in_poll(web["id"], web["secret"]),
                     lambda result, error: self._delivered.emit(token, ("web_poll", result), error))

    def _web_failed(self, message):
        self._cancel_web()
        self.error.setText(message)

    # ---- results (GUI thread)
    def _on_delivered(self, token, result, error):
        if token != self._token:
            return
        kind = result[0] if isinstance(result, tuple) else "password"
        payload = result[1] if isinstance(result, tuple) else result
        if kind == "web_poll":
            self._busy = False
            self._on_poll(payload, error)
            return
        self._set_busy(False)
        if error is not None:
            self.error.setText(self._message(error))
            self.password.setFocus()
            return
        if kind == "web_start":
            self._on_web_started(payload)
        else:
            self.sign_in = payload
            self.accept()

    @staticmethod
    def _message(error):
        if isinstance(error, DashboardError):
            return error.message
        if isinstance(error, ValueError):
            return str(error)
        return "Sign in failed: " + (str(error) or error.__class__.__name__)

    def _on_web_started(self, answer):
        try:
            expires = self._clock() + 300
            self._web = {"id": str(answer["request_id"]), "secret": str(answer["poll_secret"]),
                         "url": str(answer["url"]), "expires": expires}
        except (KeyError, TypeError):
            self.error.setText("The dashboard did not start a browser sign-in.")
            return
        from urllib.parse import urlparse
        link = urlparse(self._web["url"])
        if link.scheme != "https" and not (link.scheme == "http" and link.hostname in ("localhost", "127.0.0.1", "::1")):
            self._web = None
            self.error.setText("The dashboard gave an unsafe sign-in link; it was not opened.")
            return
        self.stack.setCurrentIndex(1)
        self.wait_state.setText("Waiting for you to press Allow...")
        self._reopen()
        self._timer.start()

    def _on_poll(self, answer, error):
        if error is not None:
            if isinstance(error, DashboardError) and error.kind in ("network", "server"):
                self.wait_state.setText("Could not reach the dashboard; still trying...")
                return
            self._web_failed(self._message(error))
            return
        state = answer.get("state") if isinstance(answer, dict) else None
        if state == "allowed":
            person = answer.get("person") if isinstance(answer.get("person"), dict) else {}
            name = str(person.get("name", "")).strip()
            if not name:
                self._web_failed("The dashboard answered without a person.")
                return
            self._timer.stop()
            self._web = None
            self.sign_in = SignIn(Operator(name, person.get("employee_id") or None, "web"))
            self.accept()
        elif state == "denied":
            self._web_failed("The sign-in was denied in the browser.")
        elif state == "expired":
            self._web_failed("The sign-in request expired. Start again.")
        else:
            self.wait_state.setText("Waiting for you to press Allow...")

    def done(self, result):
        self._timer.stop()
        self._token += 1
        self.password.clear()
        super().done(result)


class SignedInBar(QWidget):
    """One line: who is signed in (with an offline mark), and Sign in / Sign out."""
    changed = Signal()

    def __init__(self, client_provider, local_accounts_provider, parent=None):
        super().__init__(parent)
        self._client_provider = client_provider
        self._local_accounts_provider = local_accounts_provider
        self.sign_in = None
        self.locked = False
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        self.label = QLabel("Not signed in")
        self.label.setObjectName("Caption")
        row.addWidget(self.label)
        self.offline_pill = theme.pill("OFFLINE", theme.WARNING, 12)
        self.offline_pill.setToolTip("Ops could not be reached: your employee number is recorded but could not be verified.")
        self.offline_pill.hide()
        row.addWidget(self.offline_pill)
        row.addStretch(1)
        self.button = QPushButton("Sign in")
        self.button.clicked.connect(self._pressed)
        row.addWidget(self.button)

    @property
    def operator(self):
        return self.sign_in.operator if self.sign_in else None

    def set_locked(self, locked):
        self.locked = locked
        self.button.setEnabled(not locked)

    def set_sign_in(self, sign_in):
        self.sign_in = sign_in
        self.label.setText("Signed in as " + operator_label(sign_in.operator) if sign_in else "Not signed in")
        self.offline_pill.setVisible(bool(sign_in and sign_in.offline))
        self.button.setText("Sign out" if sign_in else "Sign in")
        self.changed.emit()

    def _pressed(self):
        if self.sign_in:
            self.set_sign_in(None)
            return
        self.ask()

    def ask(self):
        """Open the dialog; returns True when someone signed in."""
        dialog = OperatorSignInDialog(self._client_provider, self._local_accounts_provider(), self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.sign_in:
            self.set_sign_in(dialog.sign_in)
            return True
        return False
