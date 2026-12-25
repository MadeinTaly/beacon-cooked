import errno
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'custom_components' / 'tuya_beacon'))
from beacon import radio as module
from beacon.radio import Radio, CommandError, advertisements

SENDER = bytes.fromhex('c20000000001')
LAMP = bytes.fromhex('dc2350000001')


def report(address, data, rssi=-60, extended=False):
    if extended:
        body = (b'\x10\0\x01' + address[::-1] + b'\x01\0\xff\x7f' + bytes([rssi & 255])
                + b'\0' * 9 + bytes([len(data)]) + data)
    else:
        body = b'\x03\x01' + address[::-1] + bytes([len(data)]) + data + bytes([rssi & 255])
    return b'\x04\x3e' + bytes([len(body) + 2, 13 if extended else 2, 1]) + body


class Adapter:
    """Controller model: rules that matter here, plus a log of accepted commands."""
    def __init__(self, extended=False, scanning=False):
        self.extended, self.scanning = extended, scanning
        self.advertising = False
        self.sets = {}
        self.log, self.heard, self.ioctls = [], [], []
        self.silent = 0  # Number of commands to leave unanswered.
        self.status = {}

    def execute(self, ocf, payload):
        reply = b''
        status = self.status.get(ocf, 0)
        legacy_only = ocf in (0x05, 0x06, 0x08, 0x09, 0x0a, 0x0b, 0x0c)
        if ocf == 0x03:
            reply = bytes([0, 0x10 if self.extended else 0]) + b'\0' * 6
        elif not status and legacy_only == self.extended:
            status = 0x0c if self.extended else 0x01
        elif not status and ocf in (0x05, 0x0b, 0x41) and (self.scanning or ocf == 5 and self.advertising):
            status = 0x0c
        elif not status and ocf in (0x0c, 0x42):
            self.scanning = bool(payload[0])
        elif not status and ocf == 0x0a:
            self.advertising = bool(payload[0])
        elif not status and ocf == 0x36:
            self.sets[payload[0]] = False
        elif not status and ocf in (0x35, 0x37, 0x3c) and payload[0] not in self.sets:
            status = 0x42
        elif not status and ocf == 0x3c:
            del self.sets[payload[0]]
        elif not status and ocf == 0x39:
            if payload[1] == 0:
                self.sets = dict.fromkeys(self.sets, False)
            elif payload[2] not in self.sets:
                status = 0x42
            else:
                self.sets[payload[2]] = bool(payload[0])
        if not status:
            self.log.append((ocf, payload.hex()))
        code = (0x2000 | ocf).to_bytes(2, 'little')
        return b'\x04\x0e' + bytes([4 + len(reply), 1]) + code + bytes([status]) + reply

    def socket(self, *args):
        return Channel(self)

    def ioctl(self, channel, request, value):
        self.ioctls.append(request)
        if request == module.HCIGETDEVINFO:
            value[10:16] = LAMP[::-1]
        else:
            self.silent, self.scanning, self.advertising, self.sets = 0, False, False, {}


class Channel:
    def __init__(self, adapter):
        self.adapter, self.queue, self.sent = adapter, [], False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def bind(self, address):
        assert address == (0,)

    def setsockopt(self, level, option, value):
        assert (level, option, len(value)) == (0, 2, 16)

    def settimeout(self, seconds):
        assert seconds > 0

    def send(self, packet):
        self.sent = True
        assert packet[0] == 1 and packet[3] == len(packet) - 4
        if self.adapter.silent:
            self.adapter.silent -= 1
            return
        self.queue.append(self.adapter.execute(packet[1], packet[4:]))

    def recv(self, size):
        queue = self.queue if self.sent else self.adapter.heard
        if not queue:
            raise TimeoutError('timed out')
        packet = queue.pop(0)
        if isinstance(packet, Exception):
            raise packet
        return packet() if callable(packet) else packet


class RadioTests(unittest.TestCase):
    def use(self, adapter):
        for target, name, value in ((module.socket, 'socket', adapter.socket),
                                    (module.fcntl, 'ioctl', adapter.ioctl)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, value in (('AF_BLUETOOTH', 31), ('BTPROTO_HCI', 1)):  # Absent from some Python builds.
            patcher = patch.object(module.socket, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(module.time, 'sleep')
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)
        return Radio('hci0')

    def test_legacy_sequence_is_the_one_verified_on_a_real_lamp(self):
        adapter = Adapter()
        radio = self.use(adapter)
        on_air = []
        self.sleep.side_effect = lambda seconds: on_air.append((seconds, adapter.advertising))
        radio.prepare(SENDER)
        radio.send(b'a' * 31)
        radio.send(b'b' * 31)
        self.assertTrue(radio.stop())
        self.assertEqual(adapter.log[0], (0x03, ''))  # Capability query, nothing on air.
        self.assertEqual(adapter.log[1:], [
            (0x0a, '00'),
            (0x05, '0100000000c2'),
            (0x06, '200020000001000000000000000700'),
            (0x09, '0000000000000000000000000000000000000000000000000000000000000000'),
            (0x08, '1f61616161616161616161616161616161616161616161616161616161616161'),
            (0x0a, '01'),
            (0x0a, '00'),
            (0x08, '1f62626262626262626262626262626262626262626262626262626262626262'),
            (0x0a, '01'),
            (0x0a, '00'),
            (0x0a, '00')])
        self.assertEqual(on_air, [(0.7, True), (0.7, True)])

    def test_running_scan_is_resumed_after_setting_the_address(self):
        adapter = Adapter(scanning=True)
        self.use(adapter).prepare(SENDER)
        self.assertTrue(adapter.scanning)
        self.assertEqual([x for x in adapter.log if x[0] in (0x05, 0x0c)],
                         [(0x0c, '0000'), (0x05, '0100000000c2'), (0x0c, '0100')])

    def test_connecting_adapter_does_not_start_a_scan(self):
        adapter = Adapter()
        adapter.status[0x05] = 0x0c
        with self.assertRaisesRegex(CommandError, 'adapter busy'):
            self.use(adapter).prepare(SENDER)
        self.assertFalse(adapter.scanning)

    def test_extended_touches_only_its_own_set(self):
        adapter = Adapter(extended=True, scanning=True)
        adapter.sets[1] = True
        radio = self.use(adapter)
        radio.prepare(SENDER)
        self.sleep.side_effect = lambda seconds: self.assertEqual(adapter.sets, {1: True, 0xef: True})
        radio.send(b'a' * 31)
        self.assertEqual(adapter.sets, {1: True, 0xef: False})
        radio.stop()
        self.assertEqual(adapter.sets, {1: True})
        self.assertTrue(adapter.scanning)
        self.assertEqual(adapter.log, [
            (0x03, ''), (0x36, 'ef1300200000200000070100000000000000007f0100010000'),
            (0x35, 'ef0100000000c2'), (0x37, 'ef03011f' + '61' * 31), (0x39, '0101ef5a0000'),
            (0x39, '0001ef000000'), (0x39, '0001ef000000'), (0x3c, 'ef')])

    def test_stop_in_a_new_process_keeps_other_users(self):
        adapter = Adapter(extended=True, scanning=True)
        adapter.sets[1] = True
        self.assertTrue(self.use(adapter).stop())
        self.assertEqual((adapter.sets, adapter.scanning), ({1: True}, True))

    def test_mode_follows_a_replaced_adapter(self):
        adapter = Adapter()
        radio = self.use(adapter)
        radio.prepare(SENDER)
        adapter.extended = True
        radio.prepare(SENDER)
        self.assertIn(0xef, adapter.sets)

    def test_stuck_adapter_is_restarted_once(self):
        adapter = Adapter()
        radio = self.use(adapter)
        radio.prepare(SENDER)
        adapter.silent = 1
        radio.send(b'a' * 31)
        self.assertEqual(adapter.ioctls, [module.HCIDEVDOWN, module.HCIDEVUP])
        # The restart lost address and parameters: they must be set again before the frame.
        self.assertEqual([x[0] for x in adapter.log[-7:]], [0x0a, 0x05, 0x06, 0x09, 0x08, 0x0a, 0x0a])
        self.assertFalse(adapter.advertising)

    def test_dead_adapter_reports_the_error_and_stop_does_not_hide_it(self):
        adapter = Adapter()
        radio = self.use(adapter)
        with patch.object(module.fcntl, 'ioctl', side_effect=PermissionError(errno.EPERM, 'no')):
            adapter.silent = 99
            with self.assertRaisesRegex(TimeoutError, 'does not answer.*CAP_NET_ADMIN'):
                try:
                    radio.prepare(SENDER)
                finally:
                    self.assertFalse(radio.stop())

    def test_adapter_down_keeps_the_os_error(self):
        radio = self.use(Adapter())
        with patch.object(Channel, 'send', side_effect=OSError(errno.ENETDOWN, 'x')):
            with self.assertRaisesRegex(OSError, 'hci0: adapter is down') as caught:
                radio.probe()
        self.assertEqual(caught.exception.errno, errno.ENETDOWN)

    def test_listen_uses_a_passive_scan_and_ends_it(self):
        for extended, parameters in ((False, (0x0b, '00100010000000')), (True, (0x41, '0000010010001000'))):
            adapter = Adapter(extended)
            adapter.heard = [report(LAMP, b'one', -70, extended), report(LAMP, b'two', -50, extended),
                             report(LAMP, b'one', -60, extended)]
            self.assertEqual(self.use(adapter).listen(8), [(LAMP, b'two', -50), (LAMP, b'one', -60)])
            self.assertIn(parameters, adapter.log)
            self.assertFalse(adapter.scanning)

    def test_listen_shares_a_running_scan(self):
        for extended in (False, True):
            adapter = Adapter(extended, scanning=True)
            adapter.heard = [report(LAMP, b'one')]
            self.assertEqual(len(self.use(adapter).listen(8)), 1)
            self.assertTrue(adapter.scanning)
            self.assertEqual(adapter.log, [(0x03, '')])

    def test_listen_leaves_a_scan_taken_over_by_somebody_else(self):
        adapter = Adapter()
        adapter.heard = [lambda: adapter.execute(0x0c, b'\x01\x01')]
        self.use(adapter).listen(8)
        self.assertTrue(adapter.scanning)

    def test_listen_can_end_early(self):
        adapter = Adapter()
        adapter.heard = [report(LAMP, b'one'), report(LAMP, b'two')]
        found = self.use(adapter).listen(3, lambda address, data, rssi: data == b'one')
        self.assertEqual(found, [(LAMP, b'one', -60)])
        self.assertFalse(adapter.scanning)

    def test_address(self):
        self.assertEqual(self.use(Adapter()).address(), 'DC:23:50:00:00:01')

    def test_reports(self):
        single = report(LAMP, b'x')
        double = single[:4] + b'\x02' + single[5:] * 2
        self.assertEqual(advertisements(double), [(LAMP, b'x', -60)] * 2)
        for extended in (False, True):
            packet = report(LAMP, b'xyz', -80, extended)
            self.assertEqual(advertisements(packet), [(LAMP, b'xyz', -80)])
            for length in range(len(packet)):
                self.assertEqual(advertisements(packet[:length]), [])

    def test_invalid_input(self):
        with self.assertRaises(ValueError):
            Radio('hci0; reboot')
        with self.assertRaises(ValueError):
            self.use(Adapter()).send(b'short')


if __name__ == '__main__':
    unittest.main()
