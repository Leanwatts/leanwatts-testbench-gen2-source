"""One-screen "Send debug report" dialog: a note, what will be sent, Send / Save to a file / Close."""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QDialog, QFileDialog, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout)

from . import debug_report
from .dashboard_client import NOT_DEPLOYED_MESSAGE

LOG = logging.getLogger("leanwatts.debug_report")
PRIVACY = ("Contains operator names, serial numbers and work order numbers. "
           "API keys and passwords are removed.")
NO_CONNECTION = "Ops is not set up on this station. Save the report to a file instead."


def open_for(parent, *, context=None, sources=None):
    """Open the dialog. `context` may pre-fill work_order / serial / session_id / attempt_id."""
    dialog = DebugReportDialog(sources or debug_report.default_sources() or debug_report.DebugSources(),
                               context=context, parent=parent)
    dialog.open()
    return dialog


def pdi_sources(page):
    """The registered sources, with the PDI page's own store, on-screen log and session filled in."""
    import dataclasses
    base = debug_report.default_sources() or debug_report.DebugSources()
    controller = page.controller

    def store():
        service = controller.service
        return service.store if service is not None else None

    def context():
        session = controller.session
        out = {}
        if session is not None:
            out["session_id"] = str(session.id)
            if session.work_order:
                out["work_order"] = str(session.work_order)
        return out

    def recipe():
        service = controller.service
        return service.recipe().to_dict() if service is not None else None

    def ports():
        service = controller.service
        load, eic = service.instrument_ports() if service is not None else (None, None)
        return {"load_port": load, "analyzer_port": eic}

    return dataclasses.replace(base, store=store, onscreen=page.log.toPlainText, context=context,
                               recipe=base.recipe or recipe, ports=base.ports or ports)


def open_from_pdi(page, context=None):
    return open_for(page, context=context, sources=pdi_sources(page))


class DebugReportDialog(QDialog):
    def __init__(self, sources, *, context=None, parent=None, now=datetime.now):
        super().__init__(parent)
        self.sources = sources
        self._context = dict(context or {})
        self._now = now
        self.choose_folder = self._ask_folder  # replaceable (tests)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="debug-report")
        self._future = None
        self.preview_dialog = None
        self.setWindowTitle("Report a problem")
        self.setMinimumWidth(640)
        self.setStyleSheet("QLabel, QPlainTextEdit { font-size: 16px; } QPushButton { font-size: 17px; min-height: 48px; padding: 0 18px; }")
        column = QVBoxLayout(self)
        column.setSpacing(12)
        title = QLabel("What went wrong?")
        title.setStyleSheet("font-size: 22px; font-weight: 600;")
        column.addWidget(title)
        self.note = QPlainTextEdit()
        self.note.setPlaceholderText("Write a few words about the problem")
        self.note.setMinimumHeight(110)
        column.addWidget(self.note)
        self.scope = QLabel(self._scope_text())
        self.scope.setWordWrap(True)
        column.addWidget(self.scope)
        self.summary = QLabel("")
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        column.addWidget(self.summary)
        self.privacy = QLabel(PRIVACY)
        self.privacy.setWordWrap(True)
        column.addWidget(self.privacy)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setStyleSheet("font-size: 18px; font-weight: 600;")
        column.addWidget(self.status)
        row = QHBoxLayout()
        self.preview_button = QPushButton("Preview")
        self.send_button = QPushButton("Send")
        self.send_button.setObjectName("Primary")
        self.save_button = QPushButton("Save to a file")
        self.close_button = QPushButton("Close")
        for button in (self.preview_button, self.send_button, self.save_button, self.close_button):
            row.addWidget(button)
        column.addLayout(row)
        self.preview_button.clicked.connect(self.show_preview)
        self.send_button.clicked.connect(self.send)
        self.save_button.clicked.connect(self.save)
        self.close_button.clicked.connect(self.close)
        self._timer = QTimer(self)
        self._timer.setInterval(150)
        self._timer.timeout.connect(self._poll)
        self.refresh_summary()

    # ---- content
    def _scope_text(self):
        bits = [f"{label}: {self._context[key]}" for key, label in
                (("serial", "Serial"), ("work_order", "Work order"), ("session_id", "Session")) if self._context.get(key)]
        return "About: " + ", ".join(bits) if bits else ""

    def build(self):
        context = dict(self._context)
        if self.sources.context is not None:
            try:
                for key, value in (self.sources.context() or {}).items():
                    context.setdefault(key, value)
            except Exception:
                pass
        return debug_report.build_bundle(self.note.toPlainText(), context, self._now().astimezone(), self.sources)

    def refresh_summary(self):
        try:
            self.bundle = self.build()
        except Exception as exc:
            LOG.exception("Could not build the debug report")
            self.bundle = None
            self.summary.setText("The report could not be prepared: " + type(exc).__name__)
            return
        self.summary.setText("Will be sent:\n" + debug_report.summary_text(self.bundle))

    def preview_text(self):
        bundle = self.build()
        parts = [f"NOTE: {bundle['note'] or '(none)'}", f"CONTEXT: {bundle['context']}"]
        for name, text in bundle["files"].items():
            parts.append(f"===== {name} =====\n{text}")
        return "\n\n".join(parts)

    def show_preview(self):
        box = QDialog(self)
        box.setWindowTitle("Preview of what will be sent")
        box.resize(820, 600)
        layout = QVBoxLayout(box)
        view = QPlainTextEdit(self.preview_text())
        view.setReadOnly(True)
        layout.addWidget(view)
        done = QPushButton("Close")
        done.clicked.connect(box.close)
        layout.addWidget(done)
        self.preview_dialog = box
        box.open()

    # ---- send
    def _busy(self, busy):
        for button in (self.send_button, self.save_button, self.preview_button):
            button.setEnabled(not busy)

    def send(self):
        if self._future is not None:
            return
        try:
            if self.sources.client is None:
                raise ValueError(NO_CONNECTION)
            client = self.sources.client()
            bundle = self.build()
        except ValueError as exc:
            self.status.setText(str(exc) or NO_CONNECTION)
            return
        except Exception as exc:
            LOG.exception("Could not prepare the debug report")
            self.status.setText("The report could not be prepared: " + type(exc).__name__)
            return
        self.status.setText("Sending…")
        self._busy(True)
        self._future = self._executor.submit(client.send_debug_report, bundle)
        self._timer.start()

    def _poll(self):
        if self._future is None or not self._future.done():
            return
        future, self._future = self._future, None
        self._timer.stop()
        self._busy(False)
        try:
            result = future.result()
        except Exception as exc:
            LOG.warning("Debug report not sent: %s", type(exc).__name__)
            if getattr(exc, "kind", "") == "not_deployed":
                self.status.setText(NOT_DEPLOYED_MESSAGE)
            else:
                self.status.setText("Not sent. " + (getattr(exc, "message", None) or str(exc) or "Try again or save it to a file."))
            return
        report_id = result.get("id") if isinstance(result, dict) else None
        LOG.info("Debug report sent, id %s", report_id)
        self.status.setText(f"Sent. Report number {report_id}." if report_id is not None else "Sent.")

    # ---- save
    def _ask_folder(self):
        return QFileDialog.getExistingDirectory(self, "Choose a folder for the report")

    def save(self):
        folder = self.choose_folder()
        if not folder:
            return
        try:
            path = debug_report.save_zip(self.build(), folder, self._now().astimezone())
        except OSError as exc:
            self.status.setText("Could not save the file: " + (exc.strerror or type(exc).__name__))
            return
        LOG.info("Debug report saved to a file")
        self.status.setText(f"Saved: {path}")
        self.saved_path = path

    def done(self, result):
        self._timer.stop()
        self._executor.shutdown(wait=False, cancel_futures=True)
        super().done(result)
