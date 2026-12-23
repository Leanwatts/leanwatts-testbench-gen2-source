"""Sends queued EoL reports one at a time from a QTimer on the GUI thread. No worker threads, no instrument access."""
from __future__ import annotations

import threading
import time

from PySide6.QtCore import QObject, QThread, QTimer, Signal

from .dashboard_client import DashboardError

RESULTS = {"PASS": "pass", "FAIL": "fail", "INCOMPLETE": "incomplete"}
DEAD_KINDS = ("rejected", "too_large", "not_found")


def report_body(report, html, *, station, generated_at):
    """Map the report JSON (spec 3.4) to the bench POST body (contract). html is sent as report_html."""
    if not isinstance(report, dict) or report.get("verdict") not in RESULTS:
        raise ValueError("Only a PASS, FAIL or INCOMPLETE report can be sent.")
    stages = report.get("stages") if isinstance(report.get("stages"), list) else []
    operator = report.get("operator") if isinstance(report.get("operator"), dict) else {}
    software = report.get("software") if isinstance(report.get("software"), dict) else {}
    identity = report.get("identity") if isinstance(report.get("identity"), dict) else {}
    name = str(operator.get("name", "")).strip()
    who = f"{name} ({operator.get('id', '')})" if name else str(operator.get("id", ""))
    return {
        "serial": report.get("serial", ""),
        "result": RESULTS[report["verdict"]],
        "tested_at": report.get("finished_at_utc", ""),
        "generated_at": generated_at,
        "station": report.get("station") or station,
        "operator": who,
        "tool_version": software.get("version", ""),
        "firmware_version": identity.get("charger_fw"),
        "summary": {"stages": len(stages), "failed": sum(1 for s in stages if isinstance(s, dict) and s.get("status") == "FAIL")},
        "report": report,
    }


class OutboxService(QObject):
    batch = None                  # how many items one tick may send; None is every due one
    changed = Signal()
    retry_message = Signal(str)   # after an explicit Retry: why nothing was sent ('' when it went through)
    _finished = Signal(object)    # worker thread -> GUI thread

    def __init__(self, outbox, client_provider, *, busy_check=lambda: False, clock=time.time,
                 interval_ms=10000, parent=None):
        super().__init__(parent)
        self.outbox = outbox
        self._client_provider = client_provider
        self._busy_check = busy_check
        self._clock = clock
        self.paused_message = ""
        self._sending = False
        self._finished.connect(self._on_finished)
        self._timer = QTimer(self)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self._on_timer)

    def start(self):
        self._timer.start()

    def stop(self):
        self._timer.stop()

    def resume(self):
        """Called after the operator saves the dashboard settings."""
        self.paused_message = ""
        self.changed.emit()

    def poll_now(self):
        """Explicit Retry: clear a pause, then send what is due on a worker thread (the GUI never waits on the network).
        Returns '' when a send started, else the plain reason nothing was sent (also emitted as retry_message)."""
        if self._sending:
            return self._say("Already sending to Ops...")
        self.paused_message = ""
        if self._busy_check():
            self.changed.emit()
            return self._say("A calibration session, test or PDI session is open on this station; "
                             "results are sent when it ends.")
        self._sending = True
        threading.Thread(target=self._work, name="outbox-retry", daemon=True).start()
        return ""

    def _say(self, text):
        self.retry_message.emit(text)
        return text

    def _work(self):
        try:
            summary = self.tick(self._clock(), busy=lambda: False)  # busy was checked on the GUI thread just before
        except Exception as exc:
            summary = {"sent": 0, "failed": 0, "dead": 0, "stopped": "error", "error": str(exc)}
        try:
            self._finished.emit(summary)
        except RuntimeError:
            pass  # the service was destroyed while sending

    def _on_finished(self, summary):
        self._sending = False
        if summary["sent"] or summary["failed"] or summary["dead"]:
            self.changed.emit()
        stopped = summary.get("stopped")
        if stopped == "paused":
            text = self.paused_message or "Sending is paused."
        elif stopped == "backoff":
            text = "Ops could not take the results just now; they will be sent again automatically."
        elif stopped == "error":
            text = "Sending failed: " + str(summary.get("error") or "unexpected error")
        else:
            text = ""
        self.retry_message.emit(text)

    def _on_timer(self):
        if self._sending:
            return
        summary = self.tick(self._clock())
        if summary["sent"] or summary["failed"] or summary["dead"]:
            self.changed.emit()

    def _send(self, client, item, body, html):
        """One network call for one queued item. Subclasses send other kinds of results."""
        return client.post_report(dict(body, report_html=html), client_report_id=item.client_report_id)

    def tick(self, now, busy=None):
        """Send each due item in order. Network and server errors and a busy Ops (429) back off and stop this tick;
        an auth error pauses the queue; a definitive refusal dead-letters that one item."""
        summary = {"sent": 0, "failed": 0, "dead": 0, "stopped": ""}
        busy = busy or self._busy_check
        if self.paused_message:
            summary["stopped"] = "paused"
            return summary
        if busy():
            summary["stopped"] = "busy"
            return summary
        due = self.outbox.due_items(now)[:self.batch]
        if not due:
            return summary
        try:
            client = self._client_provider()
        except ValueError as exc:
            self.paused_message = str(exc)
            summary["stopped"] = "paused"
            return summary
        for item in due:
            if busy():
                summary["stopped"] = "busy"
                break
            try:
                body, html = self.outbox.load_body(item)
            except ValueError as exc:
                self.outbox.mark_failed(item, str(exc), now)
                summary["failed"] += 1
                continue
            try:
                result = self._send(client, item, body, html)
            except DashboardError as exc:
                if exc.kind == "auth":
                    self.outbox.note_error(item, exc.message)
                    self.paused_message = exc.message
                    summary["stopped"] = "paused"
                    break
                if exc.kind in DEAD_KINDS:
                    self.outbox.mark_dead(item, exc.message, now)
                    summary["dead"] += 1
                    continue
                self.outbox.mark_failed(item, exc.message, now)
                summary["failed"] += 1
                summary["stopped"] = "backoff"
                break
            except Exception:
                self.outbox.mark_failed(item, "Unexpected error while sending; it will be retried.", now)
                summary["failed"] += 1
                summary["stopped"] = "backoff"
                break
            self.outbox.mark_sent(item, result, now)
            summary["sent"] += 1
        return summary


class PdiOutboxService(OutboxService):
    """The same queue behaviour (backoff, auth pause, dead letters) for PDI results; separate folder, separate endpoint."""

    def _send(self, client, item, body, html):
        return client.post_pdi_result(body, client_result_id=item.client_report_id)


class ArchiveOutboxService(OutboxService):
    """Report files for the long-term archive. They are large, so nothing here runs on the GUI thread: each timer step
    is one worker that queues one changed folder and sends one file. Whether the station is busy is asked on the GUI
    thread before every step, so a test waits for at most the one file already on its way."""
    batch = 1
    _check_station = Signal(object)
    REST_SECONDS = 60               # after a failed send
    REST_NOT_DEPLOYED = 900         # Ops is older than the archive: do not upload megabytes only to be refused

    def __init__(self, outbox, client_provider, archiver, **kwargs):
        super().__init__(outbox, client_provider, **kwargs)
        self.archiver = archiver
        self._rest_until = None
        self._check_station.connect(self._answer_busy)
        self._closed = False

    def start(self):
        self._closed = False
        super().start()

    def stop(self):
        self._closed = True
        super().stop()

    def _answer_busy(self, answer):
        if not self._closed and not self._busy_check():
            answer.set()

    def _busy_for_send(self):
        # A test may have started during the disk scan. Only the GUI may inspect widgets.
        if QThread.currentThread() == self.thread():
            return self._closed or self._busy_check()
        idle = threading.Event()
        self._check_station.emit(idle)
        return not idle.wait(1) or self._closed

    def request(self, folder):
        """A session ended: its folder is queued at the next step."""
        self.archiver.request(folder)

    def resume(self):
        self._rest_until = None
        super().resume()

    def _on_timer(self):
        if self._closed or self._sending or self._busy_check():
            return
        self._sending = True
        threading.Thread(target=self._work, name="report-archive", daemon=True).start()

    def _send(self, client, item, body, html):
        try:
            return client.post_archive_file(body, client_file_id=item.client_report_id)
        except DashboardError as exc:
            self._rest_until = self._clock() + (self.REST_NOT_DEPLOYED if exc.kind == "not_deployed" else self.REST_SECONDS)
            raise

    def _work(self):
        summary = {"sent": 0, "failed": 0, "dead": 0, "stopped": "error"}
        try:
            now = self._clock()
            queued = self.archiver.step(now)
            rest = self._rest_until is not None and 0 < self._rest_until - now <= self.REST_NOT_DEPLOYED
            summary = dict(summary, stopped="rest") if rest else self.tick(now, busy=self._busy_for_send)
            summary["queued"] = queued
        except Exception as exc:    # a full or locked disk: tried again at the next timer step
            summary["error"] = type(exc).__name__
        try:
            self._finished.emit(summary)
        except RuntimeError:
            pass

    def _on_finished(self, summary):
        self._sending = False
        moved = bool(summary["sent"] or summary["dead"] or summary.get("queued"))
        if moved or summary["failed"]:
            self.changed.emit()
        if moved and self._timer.isActive():
            QTimer.singleShot(0, self, self._on_timer)      # there may be more; the busy check comes first
