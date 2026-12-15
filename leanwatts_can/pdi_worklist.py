"""Work-order facts the PDI start screen derives from the Ops serial list. Pure Python, no Qt, no network.

Nothing here invents a serial: units, the first and last sequence, and the tested count all come from the
list Ops returned for the work order."""
from __future__ import annotations

from dataclasses import dataclass

from .serial_numbers import split_serial_parts


def unit_sequence(item):
    """The unit's sequence number from its Ops serial (WO-S00479-1-045 -> 45); the list's line_seq when the serial has none."""
    parts = split_serial_parts(item.serial)
    if parts is not None:
        return int(parts[2])
    return item.line_seq if isinstance(item.line_seq, int) and not isinstance(item.line_seq, bool) else None


@dataclass(frozen=True)
class WorklistFacts:
    units: int
    first: int | None
    last: int | None

    @property
    def usable(self):
        return self.units > 0 and self.first is not None and self.last is not None


def facts(worklist):
    seqs = [seq for seq in (unit_sequence(item) for item in worklist.serials) if seq is not None]
    return WorklistFacts(len(worklist.serials), min(seqs) if seqs else None, max(seqs) if seqs else None)


def bounds_of(worklist_dict):
    """(first, last) from a saved session's worklist dict, or None when it holds no usable sequences."""
    from .worklist import Worklist
    try:
        found = facts(Worklist.from_dict(worklist_dict))
    except (ValueError, TypeError, AttributeError):
        return None
    return (found.first, found.last) if found.usable else None


def pdi_tested_count(payload, worklist):
    """How many of the list's units Ops already holds a PDI result for, or None when the answer is not understood."""
    rows = payload.get("results") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return None
    known = {item.serial.upper() for item in worklist.serials}
    seen = {str(row.get("serial", "")).strip().upper() for row in rows if isinstance(row, dict)}
    return len(seen & known)
