import errno
import http.client
import json
import logging
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'gateway'))
import server

TOKEN = 'test-token-0123456789'
LAMP = {'id': 'lamp', 'name': 'Lamp', 'sender': 'c2:00:00:00:00:01', 'salt': '6172'}


class FakeGateway:
    def __init__(self, token=TOKEN):
        self.config = {'token': token}
        self.radio = mock.Mock()
        self.calls = []
        self.error = None

    def info(self):
        return {'api_version': 1}

    def call(self, *args):
        self.calls.append(args)
        if self.error:
            raise self.error
        return {'done': args[0]}

    def execute(self, light_id, body, pair=False):
        return self.call('pair' if pair else 'command', light_id, body)

    def confirm(self, light_id, body):
        return self.call('confirm', light_id, body)

    def update(self, light_id, body):
        return self.call('update', light_id, body)

    def remove(self, light_id):
        return self.call('remove', light_id)

    def check(self, light_id):
        return self.call('check', light_id)

    def enroll(self, body):
        return self.call('enroll', body)

    def discover(self, seconds):
        return self.call('discover', seconds)


class HTTPTests(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.server = server.Server(('127.0.0.1', 0), server.Handler)
        self.gateway = self.server.gateway = FakeGateway()
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, token=TOKEN):
        client = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        self.addCleanup(client.close)
        client.request(method, path, None if body is None else json.dumps(body),
                       {'Authorization': ('Bearer ' + token).encode()})
        response = client.getresponse()
        return response.status, json.loads(response.read())

    def test_authentication(self):
        for token in ('', 'wrong', 'tök€n'):
            self.assertEqual(self.request('GET', '/v1/info', token=token)[0], 401)
        self.gateway.config['token'] = 'tök€n-0123456789ab'
        self.assertEqual(self.request('GET', '/v1/info', token='tök€n-0123456789ab')[0], 200)

    def test_info_reports_a_dead_adapter(self):
        self.assertEqual(self.request('GET', '/v1/info'), (200, {'api_version': 1}))
        for error in (OSError(errno.ENODEV, 'No such device'), RuntimeError('status 0x1'), TimeoutError()):
            self.gateway.radio.probe.side_effect = error
            status, body = self.request('GET', '/v1/info')
            self.assertEqual((status, list(body)), (503, ['error']))

    def test_routes(self):
        for action in ('command', 'pair', 'confirm', 'update', 'remove', 'check'):
            self.assertEqual(self.request('POST', f'/v1/lights/lamp/{action}', {}), (200, {'done': action}))
        for action in ('remove', 'check'):
            self.assertEqual(self.request('POST', f'/v1/lights/lamp/{action}')[0], 200)
        self.assertEqual(self.request('POST', '/v1/lights/lamp/command')[0], 400)
        self.assertEqual(self.request('POST', '/v1/lights/lamp/other', {})[0], 404)
        self.assertEqual(self.request('POST', '/v1/enroll', {'name': 'x'}), (200, {'done': 'enroll'}))
        self.assertEqual(self.request('POST', '/v1/discover', {'seconds': 3})[0], 200)
        self.assertEqual(self.gateway.calls[-1], ('discover', 3))

    def test_error_mapping(self):
        for error, status in ((KeyError('Unknown light'), 404), (KeyError('salt'), 500),
                              (ValueError('bad'), 400), (RuntimeError('radio'), 503),
                              (OSError(errno.ENODEV, 'gone'), 503), (OSError(errno.ENOSPC, 'full'), 500),
                              (PermissionError(errno.EACCES, 'denied', '/etc/x'), 500)):
            self.gateway.error = error
            result = self.request('POST', '/v1/lights/lamp/command', {'on': True})
            self.assertEqual(result[0], status, error)
            self.assertNotIn('salt', result[1]['error'])

    def test_idle_client_is_dropped(self):
        with mock.patch.object(server.Handler, 'timeout', 0.1):
            with socket.create_connection(self.server.server_address, timeout=3) as client:
                self.assertEqual(client.recv(1), b'')

    def test_lost_client_is_not_an_error(self):
        logging.disable(logging.NOTSET)
        with self.assertLogs('beacon_cooked', 'DEBUG') as logs:
            try:
                raise BrokenPipeError()
            except OSError:
                self.server.handle_error(None, ('127.0.0.1', 1))
        self.assertEqual([x.levelname for x in logs.records], ['DEBUG'])

    def test_polling_is_not_logged_at_info(self):
        logging.disable(logging.NOTSET)
        with self.assertLogs('beacon_cooked', 'DEBUG') as logs:
            self.request('GET', '/v1/info')
            self.request('POST', '/v1/lights/lamp/check', {})
        self.assertEqual([x.levelname for x in logs.records], ['DEBUG', 'INFO'])


class StartTests(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'config.json'
        self.state = Path(directory.name) / 'state.json'
        self.config = {'gateway_id': 'test', 'token': TOKEN, 'lights': [LAMP]}

    def main(self, text):
        self.path.write_text(text)
        with mock.patch.object(sys, 'argv', ['server.py', '--config', str(self.path), '--state', str(self.state)]):
            return server.main()

    def test_valid_configuration(self):
        self.path.write_text(json.dumps(self.config))
        self.assertEqual(server.load_config(self.path), self.config)

    def test_bad_configuration_stops_without_restart(self):
        for change in ({'token': ''}, {'token': ' '}, {'token': None}, {'token': server.PLACEHOLDER_TOKENS[0]},
                       {'gateway_id': None}, {'port': '8787'}, {'lights': None}, {'lights': [{'id': 'x'}]},
                       {'mqtt': {'enabled': True}}, {'adapter': 'usb0'}):
            self.assertEqual(self.main(json.dumps({**self.config, **change})), server.EXIT_CONFIG, change)
        self.assertEqual(self.main('{'), server.EXIT_CONFIG)

    def test_corrupt_state_stops_without_restart(self):
        self.state.write_text('')
        self.assertEqual(self.main(json.dumps(self.config)), server.EXIT_CONFIG)

    def test_address_not_assigned_yet(self):
        with server.open_server(('192.0.2.1', 0)) as listening:
            self.assertEqual(listening.server_address[0], '192.0.2.1')

    def test_waits_when_the_address_cannot_be_reserved(self):
        missing = OSError(errno.EADDRNOTAVAIL, 'Cannot assign requested address')
        with mock.patch.object(server, 'Server', side_effect=[missing, missing, 'ready']):
            self.assertEqual(server.open_server(('192.0.2.1', 1), wait=0), 'ready')

    def test_busy_port_fails(self):
        with socket.create_server(('127.0.0.1', 0)) as busy, self.assertRaises(OSError):
            server.open_server(busy.getsockname())

    def test_stop_radio_with_corrupt_configuration(self):
        self.path.write_text('{')
        with mock.patch.object(server, 'Radio') as radio:
            server.stop_radio(self.path)
        radio.assert_called_once_with('hci0')
        radio.return_value.stop.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
