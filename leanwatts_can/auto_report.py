"""Queue a unit's EoL report for the Ops dashboard when the unit finishes (1.1.17).

Pure: no instrument, serial, CAN, GD-Link or network access. It only builds the report through
``eol_report`` and writes one file into the local outbox; ``OutboxService`` sends it later.
``maybe_queue_report`` never raises: any problem becomes a short status text, so the hook can
never block, delay or change a calibration/test result.

Rules (spec 2026-12-02-auto-report-upload.md):
* queued only when the report verdict is PASS or FAIL;
* not queued while any attempt of the serial is RUNNING, for simulation, diagnostic-only and
  Other-number (serial_override) serials, or when no station name is configured;
* dashboard address/key missing: the report IS queued (a local file) and goes out when the
  operator saves Settings > Dashboard, which resumes the paused outbox;
* idempotent: the client_report_id is the one the "Generate report" button uses.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

log = logging.getLogger(__name__)

QUEUED, EXISTING, SKIPPED, NOT_CONFIGURED, ERROR = "queued", "existing", "skipped", "not_configured", "error"


@dataclass(frozen=True)
class AutoReportResult:
    status: str
    message: str = ""
    client_report_id: str = ""

    @property
    def queued(self):
        return self.status == QUEUED


def _skip(message):
    return AutoReportResult(SKIPPED, message)


def maybe_queue_report(session, serial, station, now_utc, outbox, settings=None):
    """Apply the eligibility rules and queue the report. Returns an AutoReportResult; never raises."""
    try:
        return _maybe_queue(session, serial, station, now_utc, outbox, settings)
    except Exception as exc:  # the unit's result is already recorded; reporting must never disturb it
        log.warning("Automatic report failed for %s: %s", serial, exc)
        return AutoReportResult(ERROR, f"Report not queued: {exc}")


def _maybe_queue(session, serial, station, now_utc, outbox, settings):
    serial = str(serial or "").strip()
    if not isinstance(session, dict) or not serial:
        return _skip("")
    attempts = [u for u in session.get("units", []) if str(u.get("serial", "")).strip() == serial]
    if not attempts:
        return _skip("")
    if any(u.get("outcome") == "RUNNING" for u in attempts):
        return _skip("")
    if any(u.get("simulation") or u.get("diagnostic_only") or u.get("serial_override") for u in attempts):
        return _skip("Report not sent: simulation, diagnostic and Other-number runs are never sent to the dashboard.")
    station = str(station or "").strip()
    if not station:
        return AutoReportResult(NOT_CONFIGURED, "Report not queued: dashboard not set up (enter the station name in Settings > Dashboard).")
    if outbox is None:
        return AutoReportResult(ERROR, "Report not queued: the dashboard outbox is not available.")
    attempt_ids = [u.get("attempt_id") for u in attempts if u.get("attempt_id")]
    if not attempt_ids:
        return _skip("")

    # Lazy imports keep report building off the module-import path (same as the History button).
    from . import eol_report
    from .outbox import report_client_id
    from .outbox_service import report_body

    now = now_utc if now_utc is not None else datetime.now().astimezone()
    report = eol_report.build_report(session=session, serial=serial, station=station, now_utc=now)
    if report.get("verdict") not in ("PASS", "FAIL"):
        return _skip("")  # INCOMPLETE, SIMULATION: nothing to send yet
    html_text = eol_report.render_html(report)
    generated_at = now.astimezone().isoformat(timespec="seconds")
    body = report_body(report, html_text, station=station, generated_at=generated_at)
    client_id = report_client_id(station, session["session_id"], serial, attempt_ids[-1])
    item = outbox.write_pending(body, html_text, client_id, session_id=session["session_id"])
    if item.status == "sent":
        return AutoReportResult(EXISTING, f"{serial}: report already sent to the dashboard.", client_id)
    if item.status == "dead":
        return AutoReportResult(EXISTING, f"{serial}: the dashboard refused this report earlier. Use Generate report in History to send it again.", client_id)
    configured = bool(settings is not None and settings.is_configured())
    if not configured:
        return AutoReportResult(QUEUED, f"{serial}: {report['verdict']} report queued. It will be sent once the dashboard is set up (Settings > Dashboard).", client_id)
    return AutoReportResult(QUEUED if item.status == "pending" else EXISTING,
                            f"{serial}: {report['verdict']} report queued for the dashboard.", client_id)
