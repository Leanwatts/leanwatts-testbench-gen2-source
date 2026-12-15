"""The person signed in to this app (Ops sign-in at start-up), as the operator of record.

The start-up gate (``startup_gate.py``) calls ``set_current`` with the person Ops verified.
``current_operator()`` returns the same record shape as the station identity, so sessions,
reports, firmware and test programs are attributed to that person. Only when nobody has
signed in (tests, headless runs) does it fall back to the station identity. The holder is
in memory only: nothing is written to disk and no local account exists.
"""
from __future__ import annotations

import copy

from .station_identity import station_operator

_person = None  # pdi.service.Operator or None


def set_current(person):
    """Remember who is signed in (an ``Operator`` from the Ops sign-in), or None to sign out."""
    global _person
    _person = person


def clear():
    set_current(None)


def current_person():
    return _person


def is_signed_in():
    return _person is not None


def operator_record(person):
    """The session/report operator dict for an Ops person: id is the employee number."""
    return {"id": str(person.employee_id or person.name), "name": str(person.name),
            "role": "operator", "enabled": True}


def current_operator():
    """A fresh copy of the operator of record: the signed-in person, else the station identity."""
    if _person is None:
        return station_operator()
    return copy.deepcopy(operator_record(_person))


def sign_off_text():
    operator = current_operator()
    return f"{operator['name']} ({operator['id']})"
