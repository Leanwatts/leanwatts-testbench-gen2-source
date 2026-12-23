"""Worker coordination for the PDI tab. The engine (leanwatts_can.pdi) does the measuring; this class only
runs one attempt at a time on a worker thread and hands every event back to the GUI thread through signals.

Safety: nothing here starts by itself. An attempt starts only from an explicit call, the charger is switched
on only after the operator answers the prompt, and stop() is always available.
"""
from __future__ import annotations

import hashlib
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, Signal

from .pdi.service import Callbacks

PHASES = ("ocv", "v53", "v55", "cutoff")
PHASE_TITLES = {"ocv": "01  OCV", "v53": "02  53 V CV", "v55": "03  55 V CV", "cutoff": "04  CUTOFF"}


def phase_key(name):
    """Map whatever the engine calls a phase to one of the four tiles, or None."""
    text = str(name).lower().replace("_", "").replace(" ", "")
    if "ocv" in text or "startup" in text:
        return "ocv"
    if "53" in text:
        return "v53"
    if "55" in text:
        return "v55"
    if any(word in text for word in ("cutoff", "taper", "endpoint", "end")):
        return "cutoff"
    return None


def pdi_client_result_id(payload):
    """Stable UUID-shaped id for one attempt, used as the idempotency key and the outbox file name (the engine's
    attempt id holds characters the outbox refuses). The same attempt always maps to the same id."""
    attempt_id = payload.get("client_result_id")
    material = str(attempt_id) if attempt_id else "|".join(
        str(payload.get(key, "")) for key in ("work_order", "serial", "akasa_serial", "stage", "attempt", "recorded_at"))
    return str(uuid.UUID(hex=hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]))


class HandoverNeeded(ValueError):
    """The session was started by another operator; resuming it is a shift handover the operator must confirm."""

    def __init__(self, owner):
        self.owner = owner
        name = getattr(owner, "name", "") or "someone else"
        super().__init__(f"Started by {name}. Confirm the handover to carry on this session as yourself.")


class PdiController(QObject):
    active_changed = Signal(bool)
    phase = Signal(str, str)
    dc_preview = Signal(float, float)
    aft = Signal(str, str, str)
    final = Signal(str, float)  # stage key, accepted value (for example the open-circuit voltage)
    reading = Signal(dict)
    log = Signal(str)
    prompt = Signal(str, str)
    attempt_finished = Signal(object, str)  # AttemptResult or None, error text
    checked = Signal(object, str)           # InstrumentCheck or None, error text
    queue_changed = Signal()
    session_ended = Signal(str)            # the report folder of the session that just ended
    retry_requested = Signal()              # the app sends what is due now (wired to the PDI outbox service)
    _finished = Signal(object, str, object)  # worker -> GUI: result, error, session used

    def __init__(self, service_factory, *, outbox=None, station_name=lambda: "", guard=lambda: "",
                 clock=time.time, parent=None):
        super().__init__(parent)
        self._service_factory = service_factory
        self._service = None
        self._service_error = ""
        self.outbox = outbox
        self.station_name = station_name
        self.guard = guard  # returns a plain reason string when another workspace owns the instruments
        self._clock = clock
        self.session = None
        self.operator = None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pdi")
        self._future = None
        self._busy = False
        self._closing = False
        self._stop = threading.Event()
        self._prompt_lock = threading.Lock()
        self._prompt_done = threading.Event()
        self._prompt_answer = False
        self._finished.connect(self._on_finished)

    # ---- service
    @property
    def service(self):
        """Created on first use so opening the window never touches the PDI store. None when it cannot open."""
        if self._service is None and not self._service_error:
            try:
                self._service = self._service_factory()
            except Exception as exc:
                self._service_error = str(exc) or exc.__class__.__name__
        return self._service

    @property
    def service_error(self):
        _ = self.service
        return self._service_error

    @property
    def busy(self):
        return self._busy

    # ---- session
    def open_session(self, **kwargs):
        if self._busy:
            raise ValueError("Wait for the running test to finish.")
        service = self.service
        if service is None:
            raise ValueError("The PDI records could not be opened: " + self._service_error)
        self.session = service.open_session(**kwargs)
        return self.session

    def resume_session(self, session_id, take_over=False):
        if self._busy:
            raise ValueError("Wait for the running test to finish.")
        service = self.service
        if service is None:
            raise ValueError("The PDI records could not be opened: " + self._service_error)
        session = service.resume_session(session_id)
        owner = getattr(session, "operator", None)
        if self.operator is not None and owner is not None and (owner.employee_id or None) != (self.operator.employee_id or None):
            # A session is never taken silently: the next operator confirms the handover, which is then recorded with
            # both names. Attempts already run keep the operator who ran them.
            if not take_over:
                raise HandoverNeeded(owner)
            session.take_over(self.operator)
        self.session = session
        return self.session

    def switch_service(self, factory):
        """Switch only between sessions. SQLite keeps the paused session in its original store."""
        if self.busy or self.session is not None:
            raise RuntimeError("Save and exit before switching PDI variants.")
        if self._service is not None:
            self._service.close()
        self._service, self._service_error, self._service_factory = None, "", factory

    def pause_session(self):
        if self._busy or self.session is None:
            return
        self.session.pause()
        self.session = None

    def end_session(self):
        if self._busy or self.session is None:
            return
        session = self.session
        session.end()
        self.session = None
        try:
            folder = str(self.service.report_folder(session.id))
        except Exception:
            return      # no reports folder; the session itself has ended
        self.session_ended.emit(folder)

    # ---- instrument check (read-only; load input stays off)
    def check_instruments(self, load_port, eic_port):
        if self._busy:
            return
        reason = self.guard()
        if reason:
            self.checked.emit(None, reason)
            return
        service = self.service
        if service is None:
            self.checked.emit(None, "The PDI records could not be opened: " + self._service_error)
            return
        self._busy = True
        self.active_changed.emit(True)

        def work():
            try:
                self._finished.emit(service.check_instruments(load_port, eic_port), "", "check")
            except Exception as exc:
                self._finished.emit(None, str(exc) or exc.__class__.__name__, "check")
        self._future = self._executor.submit(work)

    # ---- attempt
    def start_attempt(self, akasa_serial, oem_serial, *, confirm_retest=False):
        """Run one test on the worker thread. Returns an error text, or '' when the attempt started."""
        if self._closing:
            return "The application is closing."
        if self._busy:
            return "A test is already running."
        if self.session is None:
            return "Start or resume a session first."
        reason = self.guard()
        if reason:
            return reason
        session = self.session
        self._stop.clear()
        self._prompt_done.clear()
        callbacks = Callbacks(on_phase=lambda name, state: self.phase.emit(str(name), str(state)),
                              on_reading=lambda values: self.reading.emit(dict(values)),
                              on_prompt=self._worker_prompt,
                              on_log=lambda text: self.log.emit(str(text)),
                              on_dc=self.dc_preview.emit,
                              on_aft=self.aft.emit,
                              on_final=lambda stage, value: self.final.emit(str(stage), float(value)))
        self._busy = True
        self.active_changed.emit(True)

        def work():
            try:
                result = session.start_attempt(akasa_serial, oem_serial, confirm_retest=confirm_retest,
                                               callbacks=callbacks, stop=self._stop)
                self._finished.emit(result, "", session)
            except Exception as exc:
                self._finished.emit(None, str(exc) or exc.__class__.__name__, session)
        self._future = self._executor.submit(work)
        return ""

    def _worker_prompt(self, kind, text):
        """Called on the worker thread: asks the GUI and blocks until the operator answers or presses Stop."""
        with self._prompt_lock:
            self._prompt_done.clear()
            self._prompt_answer = False
            self.prompt.emit(str(kind), str(text))
            while not self._prompt_done.wait(0.1):
                if self._stop.is_set():
                    return False
            return bool(self._prompt_answer) and not self._stop.is_set()

    def answer_prompt(self, accepted):
        self._prompt_answer = bool(accepted)
        self._prompt_done.set()

    def stop(self):
        """Always available. Releases a waiting prompt and asks the engine to stop and verify shutdown."""
        self._stop.set()
        self._prompt_done.set()

    # ---- GUI thread
    def _on_finished(self, result, error, session):
        self._busy = False
        self.active_changed.emit(False)
        if session == "check":
            self.checked.emit(result, error)
            return
        if result is not None:
            try:
                self._enqueue(result, session)
            except Exception as exc:
                self.log.emit("Could not queue the result for the dashboard: " + str(exc))
        self.attempt_finished.emit(result, error)

    def _enqueue(self, result, session):
        """Queue the dashboard payload (work-order mode, real runs only; the engine returns None otherwise)."""
        if self.outbox is None or getattr(result, "simulation", False):
            return
        payload = result.to_dashboard_payload()
        if not payload:
            return
        payload = dict(payload)
        if not payload.get("station"):
            payload["station"] = self.station_name() or None
        client_id = pdi_client_result_id(payload)
        payload["client_result_id"] = client_id
        self.outbox.write_pending(payload, None, client_id, session_id=str(getattr(session, "id", "")))
        self.queue_changed.emit()

    def queued_count(self):
        return len(self.outbox.pending_items()) if self.outbox is not None else 0

    def dead_count(self):
        return len(self.outbox.dead_items()) if self.outbox is not None else 0

    def sync_status(self):
        """Dashboard sync state of the open session's results: counts of queued, failed (retrying), refused and sent."""
        status = {"queued": 0, "failed": 0, "dead": 0, "sent": 0, "error": ""}
        if self.outbox is None or self.session is None:
            return status
        sid = str(getattr(self.session, "id", ""))
        for item in self.outbox.pending_items():
            if item.session_id == sid:
                status["failed" if item.attempts else "queued"] += 1
                status["error"] = item.last_error or status["error"]
        for item in self.outbox.dead_items():
            if item.session_id == sid:
                status["dead"] += 1
                status["error"] = item.last_error or status["error"]
        status["sent"] = sum(1 for item in self.outbox.sent_items() if item.session_id == sid)
        return status

    def retry_sync(self):
        """Operator pressed Retry: refused items go back to the queue, backed-off items become due, then the app sends."""
        if self.outbox is None or self.session is None:
            return
        sid = str(getattr(self.session, "id", ""))
        for item in self.outbox.dead_items():
            if item.session_id == sid:
                self.outbox.requeue(item.client_report_id)
        for item in self.outbox.pending_items():
            if item.session_id == sid:
                self.outbox.retry_now(item.client_report_id)
        self.queue_changed.emit()
        self.retry_requested.emit()

    def dispose(self):
        if self._closing:
            return
        self._closing = True
        self.stop()
        self._executor.shutdown(wait=False, cancel_futures=True)
        # Never create a service just to close it, or close the database
        # while the last attempt is checkpointing its shutdown result.
        close = getattr(self._service, "close", None)
        if callable(close):
            if self._future is not None and not self._future.done():
                self._future.add_done_callback(lambda _: close())
            else:
                close()
