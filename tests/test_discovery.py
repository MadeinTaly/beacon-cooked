import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'gateway'))
from discovery import candidate, scan


class FakeRadio:
    def __init__(self, heard):
        self.heard = heard

    def listen(self, seconds, stop_when=None):
        return self.heard


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.mac = bytes.fromhex('dc2350000001')
        self.raw = b'\x1e\xff\x07\xd0\x01' + self.mac + b'\0' * 20

    def test_scan_keeps_the_latest_report_and_sorts_by_signal(self):
        other = bytes.fromhex('dc2350000002')
        idle = self.raw[:4] + b'\x04' + self.raw[5:]
        found = scan(FakeRadio([(self.mac, self.raw, -80), (b'\1' * 6, b'\x05\xff', -20),
                                (other, idle[:5] + other + idle[11:], -40), (self.mac, idle, -70)]), 8)
        self.assertEqual([(x['mac'], x['rssi'], x['pairing']) for x in found],
                         [('DC:23:50:00:00:02', -40, False), ('DC:23:50:00:00:01', -70, False)])

    def test_pairing_candidate(self):
        found = candidate(self.mac, self.raw, -80)
        self.assertTrue(found['pairing'])
        self.assertEqual(found['protocol'], 'p1_remote')

    def test_reject_mismatch_or_truncation(self):
        self.assertIsNone(candidate(b'\0' * 6, self.raw, -80))
        self.assertIsNone(candidate(self.mac, self.raw[:-1], -80))


if __name__ == '__main__':
    unittest.main()
