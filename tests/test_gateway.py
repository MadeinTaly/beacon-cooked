import json
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'gateway'))
from codec import PAIR_KEY, crc, decode, parse_key, reply_counter, xxtea
from beacon.controller import COUNTER_EPOCH, VERSION, Gateway, atomic_json

MAC = 'DC:23:50:00:00:01'
KEY = 'abcdefghijklmnop'
BEACON = '00112233445566778899aabbccddeeff'
P1 = {'name': 'Key', 'protocol': 'p1_key', 'mac': MAC, 'key': KEY}
P2 = {'name': 'Mesh', 'protocol': 'p2', 'local_key': KEY, 'beacon_key': BEACON, 'node': 2}


class FakeRadio:
    def __init__(self, fail=False):
        self.frames = []
        self.replies = []
        self.fail = fail
        self.stopped = False
    def prepare(self, sender):
        pass
    def send(self, frame):
        self.frames.append(frame)
        if self.fail:
            raise RuntimeError('radio unavailable')
    def stop(self):
        self.stopped = True
    def listen(self, seconds, stop_when=None):
        return self.replies


class BlockingRadio(FakeRadio):
    """Holds the first frame on air until the test releases it."""
    def __init__(self):
        super().__init__()
        self.sending = threading.Event()
        self.release = threading.Event()
    def send(self, frame):
        super().send(frame)
        self.sending.set()
        if not self.release.wait(5):
            raise AssertionError('never released')


def reply(counter, key=KEY.encode()):
    serial = b'\0\0\0\x07'
    cipher = xxtea(serial + b'\0' + counter.to_bytes(3, 'big') + b'\0' * 8, key)
    mac = bytes.fromhex(MAC.replace(':', ''))
    return mac, b'\x1e\xff\x07\xd0\x04' + mac + serial + cipher, -50


def join_repeats():
    for thread in threading.enumerate():
        if thread.name == 'beacon-repeat':
            thread.join(5)


def p2_fields(raw):
    data = raw[5:]
    cipher = bytes(a ^ b for a, b in zip(data[9:25], bytes.fromhex(BEACON)))
    plain = xxtea(cipher, KEY.encode(), decrypt=True)
    assert crc(plain) == data[8]
    return int.from_bytes(data[5:7], 'big'), plain.hex()


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'state.json'
        self.config_path = Path(self.directory.name) / 'config.json'
        self.config = {'gateway_id': 'test', 'repeat': 0, 'lights': [{'id': 'lamp', 'name': 'Lamp',
                       'sender': 'c2:00:00:00:00:01', 'salt': '6172'}]}
        self.key = xxtea(bytes.fromhex('617200000001') + b'TuyaIoT-OS', PAIR_KEY)
        clock = mock.patch('beacon.controller.time.time', return_value=COUNTER_EPOCH)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.radio = FakeRadio()

    def gateway(self, radio=None):
        return Gateway(self.config, self.path, radio or self.radio, self.config_path)

    def saved(self):
        return json.loads(self.path.read_text())

    def decoded(self, radio=None, key=None):
        return [decode(frame, key or self.key) for frame in (radio or self.radio).frames]

    def wait_for(self, condition):
        deadline = time.monotonic() + 5
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            threading.Event().wait(0.001)

    def start(self, gateway, body, results):
        def run():
            try:
                results.append(gateway.execute('lamp', body))
            except Exception as error:
                results.append(error)
        before = gateway.latest.get('lamp', 0)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.wait_for(lambda: gateway.latest.get('lamp', 0) > before)
        return thread

    def test_purple_and_counter_survive_restart(self):
        result = self.gateway().execute('lamp', {'on': True, 'effect': 'Purple'})
        frames = self.decoded()
        self.assertEqual([x['params'] for x in frames],
                         ['010101010000000000', '020401010000000000', '0b0004010e64640000'])
        self.assertEqual([x['sequence'] for x in frames], [20000, 20001, 20002])
        self.assertFalse(result['device_acknowledged'])
        self.clock.return_value += 3200
        second = FakeRadio()
        self.gateway(second).execute('lamp', {'on': False})
        self.assertEqual([x['sequence'] for x in self.decoded(second)], [20003])
        self.assertTrue(self.radio.stopped)

    def test_lost_state_starts_after_numbers_already_used(self):
        self.clock.return_value += 3200
        self.gateway().execute('lamp', {'on': True})
        self.assertEqual(self.decoded()[0]['sequence'], 20100)

    def test_failure_reserves_counter_without_changing_state(self):
        radio = FakeRadio(fail=True)
        with self.assertRaises(RuntimeError):
            self.gateway(radio).execute('lamp', {'on': True})
        self.assertEqual(self.saved()['lamp'], {'counter': 20003})
        self.assertTrue(radio.stopped)

    def test_stop_error_does_not_hide_the_original_one(self):
        radio = FakeRadio(fail=True)
        radio.stop = mock.Mock(side_effect=OSError('stop'))
        with self.assertLogs('beacon_cooked', 'WARNING'), self.assertRaisesRegex(RuntimeError, 'radio unavailable'):
            self.gateway(radio).execute('lamp', {'on': True})

    def test_invalid_requests_never_transmit(self):
        gateway = self.gateway()
        for body in ({'on': 'yes'}, {'effect': 'Unknown'}, {}, {'white': 50}):
            with self.assertRaises(ValueError):
                gateway.execute('lamp', body)
        for seconds in (float('nan'), float('inf'), 10 ** 400, True):
            with self.assertRaises(ValueError):
                gateway.execute('lamp', {'seconds': seconds}, pair=True)
            with self.assertRaises(ValueError):
                gateway.discover(seconds)
        with self.assertRaises(KeyError):
            gateway.execute('missing', {'on': True})
        self.assertEqual(self.radio.frames, [])
        self.assertFalse(self.path.exists())

    def test_remote_brightness_uses_dp19(self):
        self.gateway().execute('lamp', {'effect': 'Red', 'brightness': 40})
        self.assertEqual(self.decoded()[-1]['params'], '130003020190000000')

    def test_pairing_frames(self):
        self.gateway().execute('lamp', {'seconds': 1}, pair=True)
        frames = self.decoded(key=PAIR_KEY)
        self.assertEqual([(x['command'], x['sequence'], x['params']) for x in frames],
                         [(8, 20000, '030001617200000000'), (8, 20001, '030001617200000000')])

    def test_enrollment_separates_physical_and_remote_identities(self):
        gateway = self.gateway()
        gateway.discovered = [{'mac': MAC}, {'mac': 'DC:23:50:00:00:02'}]
        gateway.discovered_at = time.monotonic()
        first = gateway.enroll({'mac': MAC, 'name': 'First'})
        second = gateway.enroll({'mac': 'DC:23:50:00:00:02', 'name': 'Second'})
        self.assertEqual(gateway.enroll({'mac': MAC, 'name': 'Other'})['name'], 'First')
        lamps = gateway.config['lights'][-2:]
        self.assertNotEqual(first['id'], second['id'])
        self.assertNotEqual(lamps[0]['sender'], lamps[1]['sender'])
        self.assertEqual(lamps[0]['capabilities_verified'], [])
        self.assertEqual(len(json.loads(self.config_path.read_text())['lights']), 3)
        gateway.confirm(first['id'], {'confirmed': True, 'effect': 'Blue'})
        lamp = gateway.config['lights'][1]
        self.assertEqual((lamp['association'], lamp['profile'], lamp['capabilities_verified']),
                         ('user_confirmed', 'beacon_control_verified', ['color:blue']))

    def test_waiting_commands_merge_into_one(self):
        radio, results = BlockingRadio(), []
        gateway = self.gateway(radio)
        threads = [self.start(gateway, {'on': True}, results)]
        self.assertTrue(radio.sending.wait(5))
        threads += [self.start(gateway, body, results) for body in
                    ({'effect': 'Red'}, {'effect': 'Blue'}, {'brightness': 20})]
        self.assertEqual(gateway.info()['lights'][0]['state'], {})  # Answers while the radio is busy.
        radio.release.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual([x['params'][:14] for x in self.decoded(radio)],
                         ['01010101000000', '02040101000000', '0b000400f06464', '1300030200c800'])
        merged = [x for x in results if 'effect' in x['state']]
        self.assertEqual(len(merged), 3)
        self.assertTrue(all(x == merged[0] for x in merged))

    def test_every_merged_caller_gets_the_error(self):
        radio, results = BlockingRadio(), []
        gateway = self.gateway(radio)
        threads = [self.start(gateway, {'on': True}, results)]
        self.assertTrue(radio.sending.wait(5))
        threads += [self.start(gateway, body, results) for body in ({'effect': 'Red'}, {'on': False})]
        radio.fail = True
        radio.release.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(sum(isinstance(x, RuntimeError) for x in results), 2)
        self.assertEqual(self.saved()['lamp']['state'], {'on': True})

    def test_repeat_uses_fresh_numbers(self):
        self.config['repeat'] = 1
        self.gateway().execute('lamp', {'on': True})
        join_repeats()
        self.assertEqual([(x['sequence'], x['params'][:8]) for x in self.decoded()],
                         [(20000, '01010101'), (20003, '01010101')])

    def test_newer_command_cancels_the_repeat(self):
        self.config['repeat'] = 1
        gateway = self.gateway()
        with mock.patch('beacon.controller.threading.Thread') as thread:
            gateway.execute('lamp', {'on': True})
            old = thread.call_args.kwargs
            gateway.execute('lamp', {'on': False})
        old['target'](*old['args'])
        self.assertEqual([x['params'][:8] for x in self.decoded()], ['01010101', '01010100'])

    def test_failed_repeat_is_only_logged(self):
        self.config['repeat'] = 1
        gateway = self.gateway()
        with mock.patch('beacon.controller.threading.Thread') as thread:
            gateway.execute('lamp', {'on': True})
        self.radio.fail = True
        with self.assertLogs('beacon_cooked', 'WARNING'):
            thread.call_args.kwargs['target'](*thread.call_args.kwargs['args'])

    def test_p2_lights_share_one_counter(self):
        gateway = self.gateway()
        first = gateway.enroll(P2)
        second = gateway.enroll({**P2, 'node': 3, 'beacon_key': BEACON.upper()})
        self.assertEqual((first['id'], first['association']), ('p2-0002-8001', 'unverified'))
        gateway.execute(first['id'], {'on': True, 'hs': [120, 50], 'brightness': 30})
        gateway.execute(second['id'], {'on': False})
        self.assertEqual([p2_fields(x) for x in self.radio.frames],
                         [(1000, '0111010241010b040078321e00000000'), (1001, '011100' + '00' * 13)])
        self.gateway().execute(first['id'], {'on': False})
        self.assertEqual(p2_fields(self.radio.frames[-1])[0], 1002)

    def test_p2_counter_wraps_to_one(self):
        gateway = self.gateway()
        light = gateway.enroll(P2)['id']
        gateway.execute(light, {'on': True})
        name = next(x for x in gateway.saved if x.startswith('p2:'))
        gateway.saved[name]['counter'] = 0xffff
        gateway.execute(light, {'on': True})
        with self.assertLogs('beacon_cooked', 'WARNING'):
            gateway.execute(light, {'on': True})
        self.assertEqual([p2_fields(x)[0] for x in self.radio.frames], [1000, 0xffff, 1])

    def test_p1_counter_never_wraps(self):
        atomic_json(self.path, {'lamp': {'counter': (1 << 24) - 2}})
        with self.assertRaisesRegex(RuntimeError, 'exhausted'):
            self.gateway().execute('lamp', {'on': True})
        self.assertEqual(self.radio.frames, [])

    def test_key_light_checks_its_counter_once(self):
        gateway = self.gateway()
        light = gateway.enroll(P1)['id']
        self.radio.replies = [(b'', b'\xff', 0), reply(9, b'x' * 16), reply(500)]
        gateway.execute(light, {'hs': [240, 50]})
        gateway.execute(light, {'on': True})
        frames = self.decoded(key=KEY.encode())
        self.assertEqual([(x['command'], x['sequence']) for x in frames], [(3, 20000), (7, 501), (7, 502), (7, 504)])
        self.assertEqual((frames[0]['params'][:6], frames[0]['mac']), ('020000', MAC.lower()))
        self.assertEqual(frames[2]['params'][:14], '0b000400f03264')

    def test_check(self):
        gateway = self.gateway()
        light = gateway.enroll(P1)['id']
        self.assertEqual(gateway.check('lamp'), {'answered': None})
        self.assertEqual(gateway.check(light), {'answered': False})
        self.assertEqual(self.saved()[light]['counter'], 20001)
        self.radio.replies = [reply(70000)]
        self.assertEqual(gateway.check(light), {'answered': True})
        self.assertEqual(self.saved()[light]['counter'], 70001)

    def test_silent_key_light_still_gets_the_command(self):
        gateway = self.gateway()
        light = gateway.enroll(P1)['id']
        self.radio.listen = mock.Mock(side_effect=OSError('scan'))
        with self.assertLogs('beacon_cooked', 'WARNING'):
            gateway.execute(light, {'on': True})
        self.assertEqual([x['sequence'] for x in self.decoded(key=KEY.encode())], [20000, 20001])

    def test_remote_converted_to_key_checks_the_counter_again(self):
        self.config['lights'][0].update(id='dc2350000001', mac=MAC)
        gateway = self.gateway()
        gateway.execute('dc2350000001', {'on': True})
        gateway.enroll(P1)
        self.assertNotIn('salt', gateway.config['lights'][0])
        self.radio.replies = [reply(900000)]
        self.gateway().execute('dc2350000001', {'on': True})
        self.assertEqual([x['sequence'] for x in self.decoded(FakeFrames(self.radio.frames[1:]), KEY.encode())],
                         [20003, 900001])

    def test_removed_remote_enrolled_with_key_checks_the_counter(self):
        self.config['lights'][0].update(id='dc2350000001', mac=MAC)
        gateway = self.gateway()
        gateway.execute('dc2350000001', {'on': True})
        gateway.remove('dc2350000001')
        gateway.enroll(P1)
        self.radio.replies = [reply(900000)]
        gateway.execute('dc2350000001', {'on': True})
        self.assertEqual([x['sequence'] for x in self.decoded(FakeFrames(self.radio.frames[1:]), KEY.encode())],
                         [20003, 900001])

    def test_failed_ping_is_tried_again(self):
        gateway = self.gateway()
        light = gateway.enroll(P1)['id']
        with mock.patch.object(self.radio, 'listen', side_effect=OSError('scan')), \
                self.assertLogs('beacon_cooked', 'WARNING'):
            gateway.execute(light, {'on': True})
        self.assertTrue(self.saved()[light]['unsynced'])
        for _ in range(2):  # No answer counts as done: only the first one pings.
            self.gateway().execute(light, {'on': True})
        self.assertEqual([x['command'] for x in self.decoded(key=KEY.encode())], [3, 7, 3, 7, 7])
        self.assertNotIn('unsynced', self.saved()[light])

    def test_light_removed_while_transmitting_leaves_no_state(self):
        radio, results = BlockingRadio(), []
        gateway = self.gateway(radio)
        gateway.mqtt = mock.Mock()
        thread = self.start(gateway, {'on': True}, results)
        self.assertTrue(radio.sending.wait(5))
        gateway.remove('lamp')
        radio.release.set()
        thread.join(5)
        self.assertTrue(results[0]['transmitted'])
        self.assertEqual(self.saved()['lamp'], {'counter': 20003})
        gateway.mqtt.publish_state.assert_not_called()

    def test_reenroll_and_remove_keep_the_counter(self):
        gateway = self.gateway()
        light = gateway.enroll(P1)['id']
        gateway.execute(light, {'on': True})
        counter = self.saved()[light]['counter']
        gateway.enroll({**P1, 'key': BEACON})
        self.assertEqual(gateway.config['lights'][1]['key'], BEACON)
        self.assertEqual(len(gateway.config['lights']), 2)
        self.assertEqual(gateway.remove(light), {'removed': True})
        self.assertEqual(self.saved()[light], {'counter': counter})
        with self.assertRaises(KeyError):
            gateway.execute(light, {'on': True})
        self.assertEqual(len(json.loads(self.config_path.read_text())['lights']), 1)

    def test_info_has_no_secrets(self):
        gateway = self.gateway()
        gateway.enroll(P1)
        gateway.enroll(P2)
        info = gateway.info()
        self.assertEqual((info['version'], info['api_level']), ('0.4.0', 2))
        self.assertEqual([x['protocol'] for x in info['lights']], ['p1_remote', 'p1_key', 'p2'])
        self.assertEqual(info['lights'][0]['features'], ['color', 'brightness'])
        text = json.dumps(info).lower()
        for secret in [KEY, BEACON, '6172'] + [x['sender'] for x in gateway.config['lights']]:
            self.assertNotIn(secret, text)

    def test_bad_keys_are_rejected_without_quoting_them(self):
        gateway = self.gateway()
        for body in ({**P1, 'key': 'tooshortsecret'}, {**P1, 'key': 5}, {**P1, 'mac': 'x'}, {**P1, 'other': 1},
                     {**P2, 'node': 0}, {**P2, 'node': True}, {**P2, 'source': 65536}, {**P2, 'name': ' '},
                     {**P2, 'features': ['disco']}, {**P2, 'protocol': ['p2']}, {'name': 'x', 'protocol': 'p2'}):
            with self.subTest(body=body), self.assertRaises(ValueError) as caught:
                gateway.enroll(body)
            self.assertNotIn('tooshortsecret', str(caught.exception))
        self.assertEqual(len(gateway.config['lights']), 1)

    def test_update_and_mqtt_registration(self):
        gateway = self.gateway()
        calls = []
        gateway.mqtt = SimpleNamespace(register_light=lambda x: calls.append(('add', x['name'])),
                                       unregister_light=lambda x: calls.append(('del', x['name'])))
        result = gateway.update('lamp', {'name': ' New ', 'features': ['white']})
        self.assertEqual(result, {'id': 'lamp', 'name': 'New', 'features': ['white']})
        gateway.confirm('lamp', {'confirmed': True})
        gateway.confirm('lamp', {'confirmed': False})
        gateway.remove('lamp')
        self.assertEqual(calls, [('add', 'New'), ('add', 'New'), ('del', 'New'), ('del', 'New')])
        for body in ({}, {'key': 'x'}, {'features': 'white'}, {'name': 3}):
            with self.assertRaises(ValueError):
                gateway.update('lamp', body)

    def test_failed_save_leaves_memory_unchanged(self):
        gateway = self.gateway()
        with mock.patch('beacon.controller.atomic_json', side_effect=OSError('disk full')):
            for action in (lambda: gateway.update('lamp', {'name': 'New'}), lambda: gateway.remove('lamp'),
                           lambda: gateway.confirm('lamp', {'confirmed': True}), lambda: gateway.enroll(P2)):
                with self.assertRaises(OSError):
                    action()
        self.assertEqual(gateway.config['lights'], [{'id': 'lamp', 'name': 'Lamp',
                                                     'sender': 'c2:00:00:00:00:01', 'salt': '6172'}])

    def test_corrupt_state_is_kept_and_reported_every_time(self):
        for text in ('{"lamp": {"coun', '[]', '{"lamp": {"counter": "5"}}'):
            self.path.write_text(text)
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, 'corrupt'):
                    self.gateway()
            self.assertEqual(self.path.with_name('state.json.corrupt').read_text(), text)

    def test_old_state_is_loaded(self):
        atomic_json(self.path, {'lamp': {'counter': 30000, 'state': {'on': True, 'effect': 'Green'}}})
        gateway = self.gateway()
        self.assertEqual(gateway.info()['lights'][0]['state']['hs'], [120, 100])
        gateway.execute('lamp', {'brightness': 10})
        self.assertEqual([(x['sequence'], x['params'][:14]) for x in self.decoded()],
                         [(30000, '02040101000000'), (30001, '0b000400786464'), (30002, '13000302006400')])

    def test_invalid_configuration(self):
        lamp = self.config['lights'][0]
        for change in ({'sender': '02:00:00:00:00:01'}, {'sender': None}, {'salt': 'zz'}, {'id': 'a b'},
                       {'protocol': 'p3'}, {'features': 'color'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                Gateway({**self.config, 'lights': [{**lamp, **change}]}, self.path, self.radio)
        for config in ({**self.config, 'repeat': True}, {**self.config, 'lights': [lamp, lamp]}):
            with self.assertRaises(ValueError):
                Gateway(config, self.path, self.radio)

    def test_manifest_has_the_same_version(self):
        manifest = Path(__file__).resolve().parents[1] / 'custom_components' / 'tuya_beacon' / 'manifest.json'
        self.assertEqual(json.loads(manifest.read_text())['version'], VERSION)

    def test_files_are_private(self):
        self.path.with_suffix('.tmp').touch(0o644)
        atomic_json(self.path, {})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_key_formats_and_foreign_replies(self):
        self.assertEqual(parse_key(KEY.encode().hex()), parse_key(KEY))
        for value in (None, 'é' * 16, 'z' * 32, 'a' * 15):
            with self.assertRaises(ValueError):
                parse_key(value)
        address, data, _ = reply(5)
        self.assertEqual(reply_counter(data, address, KEY.encode()), 5)
        self.assertIsNone(reply_counter(data, b'\0' * 6, KEY.encode()))
        self.assertIsNone(reply_counter(data[:-1], address, KEY.encode()))


class FakeFrames:
    def __init__(self, frames):
        self.frames = frames


if __name__ == '__main__':
    unittest.main()
