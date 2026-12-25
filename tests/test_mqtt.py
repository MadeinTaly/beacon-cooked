import json
import logging
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'gateway'))
from mqtt_bridge import MQTTBridge


class FakeClient:
    def __init__(self, client_id=None):
        self.published = []
        self.logger = None

    def enable_logger(self, logger):
        self.logger = logger

    def will_set(self, *args, **kwargs):
        pass

    def subscribe(self, topic):
        pass

    def publish(self, topic, payload, retain=False):
        if '+' in topic:
            raise ValueError('Publish topic cannot contain wildcards.')
        self.published.append((topic, payload))


class MQTTTests(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.executed = []
        self.gateway = SimpleNamespace(
            config={'gateway_id': 'host', 'lights': [{'id': 'lamp', 'name': 'Lamp'}]}, saved={},
            execute=lambda *args: self.executed.append(args))
        paho = types.ModuleType('paho.mqtt.client')
        paho.Client = FakeClient
        mqtt = types.ModuleType('paho.mqtt')
        mqtt.client = paho
        with mock.patch.dict(sys.modules, {'paho': types.ModuleType('paho'), 'paho.mqtt': mqtt,
                                           'paho.mqtt.client': paho}):
            self.bridge = MQTTBridge(self.gateway, {'host': 'broker', 'discovery': True})
        self.published = self.bridge.client.published

    def send(self, body, light='lamp', retain=False):
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.bridge.on_message(None, None, SimpleNamespace(
            topic=f'beacon_cooked/{light}/set', payload=payload, retain=retain))

    def last(self, topic):
        return next(payload for name, payload in reversed(self.published) if name == topic)

    def test_standard_light_command(self):
        self.send({'state': 'ON', 'effect': 'Purple'})
        self.assertEqual(self.bridge.next_command(), ('lamp', {'on': True, 'effect': 'Purple'}))

    def test_unknown_keys_are_ignored(self):
        self.send({'state': 'OFF', 'transition': 2, 'flash': 10})
        self.assertEqual(self.bridge.pending, {'lamp': {'on': False}})

    def test_invalid_commands_not_queued(self):
        for body in ({'state': 'invalid'}, {'brightness': 100}, ['ON'], {'effect': ['Red']},
                     {'effect': 'Unknown'}, b'{', b'\xff', b'{"state":"ON"}' + b' ' * 1100):
            self.send(body)
        self.send({'state': 'ON'}, light='other')
        self.assertEqual(self.bridge.pending, {})

    def test_retained_command_is_not_replayed(self):
        self.send({'state': 'ON'}, retain=True)
        self.assertEqual(self.bridge.pending, {})

    def test_burst_keeps_the_newest_command(self):
        for _ in range(100):
            self.send({'state': 'ON', 'effect': 'Red'})
        self.send({'state': 'OFF'})
        self.assertEqual(self.bridge.pending, {'lamp': {'on': False}})
        self.send({'state': 'ON'})
        self.send({'effect': 'Blue'})
        self.assertEqual(self.bridge.pending, {'lamp': {'on': True, 'effect': 'Blue'}})

    def test_effect_after_off_is_sent_separately(self):
        self.send({'state': 'OFF', 'effect': 'Red'})
        self.assertEqual(self.bridge.pending, {'lamp': {'on': False}})
        self.send({'effect': 'Blue'})
        self.bridge.process(*self.bridge.next_command())
        self.assertEqual(self.executed, [('lamp', {'on': False}), ('lamp', {'effect': 'Blue'})])

    def test_only_removal_clears_the_retained_state(self):
        lamp = self.gateway.config['lights'][0]
        self.bridge.publish_state(lamp)
        self.bridge.unregister_light(lamp)
        self.assertTrue(self.last('beacon_cooked/lamp/state'))
        self.gateway.config['lights'] = []
        self.bridge.unregister_light(lamp)
        self.assertEqual(self.last('beacon_cooked/lamp/state'), '')

    def test_bad_light_does_not_stop_the_others(self):
        self.gateway.config['lights'] = [{'id': 'a+b', 'name': 'Bad'}, {'id': 'nameless'},
                                         {'id': 'lamp', 'name': 'Lamp'}]
        self.bridge.on_connect(self.bridge.client, None, None, 0)
        self.assertTrue(self.last('homeassistant/light/beacon_cooked/host_lamp/config'))

    def test_discovery_payload(self):
        self.bridge.register_light(self.gateway.config['lights'][0])
        data = json.loads(self.last('homeassistant/light/beacon_cooked/host_lamp/config'))
        self.assertEqual(data['command_topic'], 'beacon_cooked/lamp/set')
        self.assertEqual(data['unique_id'], 'beacon_cooked_host_lamp')
        self.assertIn('Blue', data['effect_list'])
        self.assertIs(data['transition'], False)
        self.assertIsNone(json.loads(self.last('beacon_cooked/lamp/state'))['state'])

    def test_light_without_color_has_no_effects(self):
        self.bridge.register_light({'id': 'lamp', 'name': 'Lamp', 'features': ['white']})
        self.assertNotIn('effect_list', json.loads(self.last('homeassistant/light/beacon_cooked/host_lamp/config')))

    def test_unconfirmed_or_removed_light_leaves_home_assistant(self):
        topic = 'homeassistant/light/beacon_cooked/host_lamp/config'
        lamp = self.gateway.config['lights'][0]
        self.bridge.register_light({**lamp, 'association': 'unverified'})
        self.assertEqual(self.last(topic), '')
        self.bridge.register_light({**lamp, 'association': 'user_confirmed'})
        self.assertTrue(self.last(topic))
        self.gateway.config['lights'] = []
        self.bridge.unregister_light(lamp)
        self.published.clear()
        self.bridge.on_connect(self.bridge.client, None, None, 0)
        self.assertEqual(self.last(topic), '')

    def test_failed_command_restores_the_published_state(self):
        self.gateway.saved = {'lamp': {'state': {'on': False}}}
        self.gateway.execute = mock.Mock(side_effect=OSError('radio'))
        self.bridge.process('lamp', {'on': True})
        self.assertEqual(json.loads(self.last('beacon_cooked/lamp/state'))['state'], 'OFF')

    def test_connection_problems_are_logged(self):
        logging.disable(logging.NOTSET)
        self.assertIsNotNone(self.bridge.client.logger)
        with self.assertLogs('beacon_cooked.mqtt', 'WARNING') as logs:
            try:
                raise ConnectionRefusedError('refused')
            except OSError:
                self.bridge.on_connect_fail(None, None)
            self.bridge.on_disconnect(None, None, 7)
            self.bridge.on_connect(None, None, None, 5)
        self.assertIn('refused', logs.output[0])
        self.assertEqual(len(logs.output), 3)


if __name__ == '__main__':
    unittest.main()
