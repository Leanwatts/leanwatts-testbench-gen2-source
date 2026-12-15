"""EIC AC/DC power analyzer: read-only Modbus RTU driver, fake, port discovery. No Qt."""
from __future__ import annotations

import struct
import time
from dataclasses import dataclass
from typing import Callable, Optional

from ..maynuo import crc16

EIC_VID, EIC_PID = 0x0403, 0x6001
REQUEST = bytes.fromhex("01 03 00 00 00 14 45 C5")
NAMES = ("ac_v", "ac_a", "ac_w", "pf", "hz", "ac_kwh", "dc_v", "dc_a", "dc_w", "dc_kwh")


class EicError(RuntimeError):
    pass


@dataclass(frozen=True)
class EicSample:
    t: float
    ac_v: float
    ac_a: float
    ac_w: float
    pf: float
    hz: float
    ac_kwh: float
    dc_v: float
    dc_a: float
    dc_w: float
    dc_kwh: float

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in ("t",) + NAMES}


def build_request() -> bytes:
    """Read 20 holding registers at address 0 from unit 1 (CRC low byte first)."""
    body = bytes([1, 3, 0, 0, 0, 20])
    return body + struct.pack("<H", crc16(body))


def decode_response(data: bytes, t: float = 0.0) -> EicSample:
    """Validate address, function, byte count and CRC; ten big-endian float32; kW values x 1000."""
    if len(data) != 45:
        raise EicError("EIC reply has the wrong length")
    if data[0] != 1 or data[1] != 3 or data[2] != 40:
        raise EicError("EIC reply has the wrong address, function or byte count")
    if struct.unpack("<H", data[-2:])[0] != crc16(data[:-2]):
        raise EicError("EIC reply CRC mismatch")
    vals = list(struct.unpack(">10f", data[3:43]))
    for k in (2, 8):
        vals[k] *= 1000.0
    return EicSample(t, *vals)


def encode_response(values) -> bytes:
    """Build a valid reply from ten engineering values (kW fields given in watts). Used by tests."""
    v = list(values)
    v[2] /= 1000.0
    v[8] /= 1000.0
    body = bytes([1, 3, 40]) + struct.pack(">10f", *v)
    return body + struct.pack("<H", crc16(body))


def list_serial_ports(lister: Optional[Callable] = None) -> list:
    """Enumerate serial ports (pyserial list_ports only; never opens one)."""
    if lister is None:
        try:
            from serial.tools import list_ports
        except Exception:  # pragma: no cover
            return []
        lister = list_ports.comports
    out = []
    for p in lister():
        out.append({"port": getattr(p, "device", ""), "description": getattr(p, "description", "") or "",
                    "vid": getattr(p, "vid", None), "pid": getattr(p, "pid", None)})
    return out


def find_eic_ports(lister: Optional[Callable] = None) -> list:
    return [p for p in list_serial_ports(lister) if p["vid"] == EIC_VID and p["pid"] == EIC_PID]


class EicAnalyzer:
    """Real analyzer over pyserial (opened lazily; construction does no I/O)."""
    simulation = False

    def __init__(self, port: str, serial_factory: Optional[Callable] = None, clock=time.time):
        self.port, self._factory, self._clock, self._ser = port, serial_factory, clock, None

    def open(self):
        if self._ser is None:
            if self._factory is None:
                import serial
                self._factory = serial.Serial
            self._ser = self._factory(port=self.port, baudrate=9600, bytesize=8, parity="N", stopbits=1,
                                      timeout=2.0, xonxoff=False, rtscts=False)
        return self

    def read(self) -> EicSample:
        self.open()
        for attempt in (0, 1):
            self._ser.reset_input_buffer()
            self._ser.write(REQUEST)
            data = self._ser.read(45)
            if data:
                return decode_response(bytes(data), self._clock())
            if attempt == 0:  # initial no-byte timeout: one reopen/retry
                self.close()
                self.open()
        raise EicError("EIC analyzer did not answer")

    def close(self):
        if self._ser is not None:
            try:
                self._ser.close()
            finally:
                self._ser = None


class FakeEic:
    """Deterministic analyzer fed by a FakeLoad (or fixed values). `pf_sign`=-1 reproduces the PF sign question."""
    simulation = True

    def __init__(self, clock, load=None, *, efficiency=0.95, pf=0.99, ac_v=230.0, hz=50.0, skew=0.2,
                 pf_sign=1, fail=False, fixed=None):
        self._clock, self.load, self.efficiency = clock, load, efficiency
        self.pf, self.ac_v, self.hz, self.skew, self.pf_sign = pf, ac_v, hz, skew, pf_sign
        self.fail, self.fixed, self.closed = fail, fixed, False
        self.reads = 0

    def read(self) -> EicSample:
        self.reads += 1
        if self.fail:
            raise EicError("EIC analyzer did not answer")
        t = self._clock.now() + self.skew
        if self.fixed:
            return EicSample(**{**self.fixed, "t": t})
        s = self.load.peek() if self.load is not None else None
        dc_v = s.v if s else 0.0
        dc_a = s.i if s else 0.0
        dc_w = dc_v * dc_a
        ac_w = dc_w / self.efficiency if dc_w > 1 else 5.0
        pf = self.pf * self.pf_sign
        ac_a = ac_w / (self.ac_v * self.pf)
        return EicSample(t, self.ac_v, ac_a, ac_w * (1 if self.pf_sign > 0 else 1), pf, self.hz, 0.0,
                         dc_v, dc_a, dc_w, 0.0)

    def close(self):
        self.closed = True
