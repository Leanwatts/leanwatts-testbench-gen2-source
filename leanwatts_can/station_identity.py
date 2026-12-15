"""The one built-in identity used by this station (1.1.17: there is no operator login).

The testbench is used by operators only, so nothing asks who is using it. Everything that
used to need a signed-in operator (session start, session and EoL reports, the Test and
Firmware tabs, work-order sign-off, firmware profile approval) uses this record. It is a
complete record in the shape ``SessionStore.start`` and the report writers index, so
those stay unchanged. Old ``operators.json`` files are never read.
"""
from __future__ import annotations

import copy

STATION_OPERATOR = {"id": "STATION", "name": "Station operator", "role": "operator", "enabled": True}
STATION_OPERATOR_ID = STATION_OPERATOR["id"]
# What the dashboard sign-off stores (1-120 characters): "name (ID)".
STATION_SIGN_OFF_TEXT = f"{STATION_OPERATOR['name']} ({STATION_OPERATOR['id']})"


def station_operator():
    """A fresh copy, so no caller can change the shared constant."""
    return copy.deepcopy(STATION_OPERATOR)


def is_station_session(session):
    operator = session.get("operator") if isinstance(session, dict) else None
    return isinstance(operator, dict) and operator.get("id") == STATION_OPERATOR_ID


def close_foreign_session(store):
    """Upgrade from 1.1.16: close an open session that a named operator started.

    Nobody can sign in as that operator any more, so the session must not block the
    station or be taken over silently. It is closed through the store's normal close path:
    every attempt keeps its real outcome (an attempt that was running is already recorded
    as INTERRUPTED when the store opens), nothing is created or changed, and the original
    operator stays in the closed record. Returns the closed record, or None when there was
    nothing to close. Raises whatever ``store.close`` raises; the caller reports it.
    """
    session = store.active()
    if session is None or is_station_session(session):
        return None
    return store.close()
