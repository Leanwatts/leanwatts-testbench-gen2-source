"""Serial handling: normalisation, ranges, scan assessment (handover section 1)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

SUFFIX = "SB50AL"
_RE = re.compile(r"^([A-Z0-9._/-]*?)([0-9]{4})(SB50AL)?$")


def normalise(text) -> str:
    return str(text or "").strip().upper()


@dataclass(frozen=True)
class Parsed:
    full: str
    prefix: str
    n: int
    suffix: str


def parse(text) -> Optional[Parsed]:
    full = normalise(text)
    m = _RE.match(full)
    if not m:
        return None
    return Parsed(full, m.group(1), int(m.group(2)), m.group(3) or "")


def pad(n: int) -> str:
    return f"{int(n):04d}"


def validate_range(first, last):
    """Return (first, last) ints; raises ValueError with an operator-facing message."""
    try:
        a, b = int(str(first).strip()), int(str(last).strip())
        if not (str(first).strip().isdigit() and str(last).strip().isdigit()):
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("Enter one to four digits in both boxes.") from None
    if not (0 <= a <= 9999 and 0 <= b <= 9999) or len(str(first).strip()) > 4 or len(str(last).strip()) > 4:
        raise ValueError("Enter one to four digits in both boxes.")
    if b < a:
        raise ValueError("End serial must be at least the start serial.")
    return a, b


def worklist_serials(worklist) -> Optional[set]:
    """Set of normalised OEM serials in a work-order list (accepts several shapes), or None."""
    if not worklist:
        return None
    if hasattr(worklist, "to_dict"):
        worklist = worklist.to_dict()
    items = worklist.get("serials") if isinstance(worklist, dict) else worklist
    if items is None:
        return None
    out = set()
    for it in items:
        if isinstance(it, str):
            out.add(normalise(it))
        elif isinstance(it, dict):
            for k in ("serial", "serial_no", "serial_number", "full_serial"):
                if it.get(k):
                    out.add(normalise(it[k]))
                    break
    return out


def pending_positions(first, last, tested_numbers) -> list:
    done = set(tested_numbers)
    return [n for n in range(first, last + 1) if n not in done]


def gaps(numbers: list) -> list:
    """Compress sorted pending numbers into ['0003', '0005-0007']."""
    out, i = [], 0
    while i < len(numbers):
        j = i
        while j + 1 < len(numbers) and numbers[j + 1] == numbers[j] + 1:
            j += 1
        out.append(pad(numbers[i]) if i == j else f"{pad(numbers[i])}-{pad(numbers[j])}")
        i = j + 1
    return out
