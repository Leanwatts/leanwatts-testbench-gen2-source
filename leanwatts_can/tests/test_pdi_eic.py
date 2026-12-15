import struct
import unittest
from types import SimpleNamespace

from leanwatts_can.maynuo import crc16
from leanwatts_can.pdi import eic
from leanwatts_can.pdi.load import MaynuoPdiLoad
from leanwatts_can.tests.test_pdi_support import PdiTestCase


class EicTests(PdiTestCase):
    def test_request_frame_is_exact(self):
        self.assertEqual(eic.REQUEST, bytes.fromhex("01 03 00 00 00 14 45 C5"))
        self.assertEqual(eic.build_request(), eic.REQUEST)

    def test_decode_big_endian_and_kw_to_watts(self):
        vals = [230.5, 6.2, 1.42, 0.99, 50.0, 12.0, 55.0, 24.5, 1.35, 3.0]
        s = eic.decode_response(eic.encode_response([230.5, 6.2, 1420.0, 0.99, 50.0, 12.0, 55.0, 24.5, 1350.0, 3.0]), 5.0)
        self.assertAlmostEqual(s.ac_v, 230.5, 3)
        self.assertAlmostEqual(s.ac_w, 1420.0, 1)
        self.assertAlmostEqual(s.dc_w, 1350.0, 1)
        self.assertAlmostEqual(s.pf, 0.99, 5)
        self.assertEqual(s.t, 5.0)
        self.assertEqual(len(vals), 10)

    def test_signed_pf_is_preserved(self):
        s = eic.decode_response(eic.encode_response([230, 6, 1512, -1.0, 50, 0, 55, 24, 1300, 0]))
        self.assertEqual(s.pf, -1.0)
        self.assertAlmostEqual(s.ac_w, 1512, 1)

    def test_bad_frames_are_rejected(self):
        good = eic.encode_response([230, 6, 1400, 0.99, 50, 0, 55, 24, 1300, 0])
        bad_crc = good[:-1] + bytes([good[-1] ^ 1])
        for bad in (bad_crc, good[:-1], b"", bytes([2]) + good[1:], good[:1] + bytes([4]) + good[2:],
                    good[:2] + bytes([38]) + good[3:]):
            with self.assertRaises(eic.EicError):
                eic.decode_response(bad)

    def test_port_discovery_filters_by_vid_pid_without_opening(self):
        ports = [SimpleNamespace(device="COM3", description="EIC", vid=0x0403, pid=0x6001),
                 SimpleNamespace(device="COM4", description="Maynuo", vid=0x1A86, pid=0x55D3),
                 SimpleNamespace(device="COM5", description="x", vid=None, pid=None)]
        got = eic.find_eic_ports(lambda: ports)
        self.assertEqual([p["port"] for p in got], ["COM3"])
        self.assertEqual(len(eic.list_serial_ports(lambda: ports)), 3)

    def test_driver_reads_over_a_fake_serial_and_retries_once_on_silence(self):
        reply = eic.encode_response([230, 6, 1400, 0.99, 50, 0, 55, 24, 1300, 0])

        class Ser:
            opened = 0

            def __init__(self, **kw):
                Ser.opened += 1
                self.kw, self.writes, self.n = kw, [], 0

            def reset_input_buffer(self):
                pass

            def write(self, b):
                self.writes.append(b)

            def read(self, n):
                self.n += 1
                return b"" if Ser.opened == 1 else reply

            def close(self):
                pass

        d = eic.EicAnalyzer("COM9", serial_factory=Ser, clock=lambda: 1.0)
        self.assertEqual(Ser.opened, 0)  # no I/O at construction
        self.assertAlmostEqual(d.read().ac_v, 230, 3)
        self.assertEqual(Ser.opened, 2)

    def test_service_port_helpers_never_open_ports(self):
        b = self.bench()
        self.assertEqual(b.svc.find_eic_ports(), [])
        self.assertEqual(b.svc.find_load_ports(), [])

    def test_real_load_adapter_builds_without_io(self):
        MaynuoPdiLoad.for_port("COM9")  # serial.Serial is patched to fail the test if opened


if __name__ == "__main__":
    unittest.main()
