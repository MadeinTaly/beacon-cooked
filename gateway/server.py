"""Optional HTTP/MQTT service for a remote Linux Bluetooth host."""
import argparse
import errno
import hmac
import json
import logging
import re
import socketserver
import sys
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
# Source checkout: share exactly the library shipped by HACS.
source = Path(__file__).resolve().parents[1] / 'custom_components' / 'tuya_beacon'
if source.is_dir():
    sys.path.insert(0, str(source))
from beacon.controller import Gateway, Radio
LOG = logging.getLogger('beacon_cooked')
PLACEHOLDER_TOKENS = ('REPLACE_WITH_A_RANDOM_TOKEN', 'GENERATE_A_LONG_RANDOM_TOKEN')
EXIT_CONFIG = 78  # The unit does not restart on this status.
IP_FREEBIND = 15  # Linux value, not exposed by every Python version.
LIGHT_ROUTE = re.compile(r'/v1/lights/([a-zA-Z0-9_-]+)/(command|pair|confirm|update|remove|check)')


class Unavailable(Exception):
    """The Bluetooth adapter does not answer."""


class Server(ThreadingHTTPServer):
    def __init__(self, address, handler, freebind=False):
        self.freebind = freebind
        super().__init__(address, handler)

    def server_bind(self):
        if self.freebind:
            self.socket.setsockopt(0, IP_FREEBIND, 1)
        # HTTPServer.server_bind does a reverse DNS lookup that can hang at boot.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], ConnectionError):
            LOG.debug('Client %s disconnected', client_address[0])
        else:
            LOG.exception('Request from %s failed', client_address[0])


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, fmt, *args):
        LOG.info(fmt, *args)

    def log_request(self, code='-', size='-'):
        if code == 200 and self.command == 'GET':  # Home Assistant polls this.
            LOG.debug('"%s" %s', self.requestline, code)
        else:
            super().log_request(code, size)

    def respond(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def authorized(self):
        expected = 'Bearer ' + self.server.gateway.config['token']
        received = self.headers.get('Authorization', '').encode('latin-1', 'replace')
        if not hmac.compare_digest(received, expected.encode()):
            self.respond(401, {'error': 'Unauthorized'})
            return False
        return True

    def do_GET(self):
        if not self.authorized():
            return
        if self.path != '/v1/info':
            self.respond(404, {'error': 'Not found'})
            return
        self.respond(*self.result(self.info))

    def do_POST(self):
        if not self.authorized():
            return
        match = LIGHT_ROUTE.fullmatch(self.path)
        if not match and self.path not in ('/v1/discover', '/v1/enroll'):
            self.respond(404, {'error': 'Not found'})
            return
        try:
            body = self.body(optional=bool(match) and match[2] in ('remove', 'check'))
        except TimeoutError:
            self.respond(408, {'error': 'Request body timed out'})
            return
        except (ValueError, RecursionError) as error:
            self.respond(400, {'error': str(error)})
            return
        # Answer outside the error mapping: a lost client is not a failed command.
        self.respond(*self.result(lambda: self.dispatch(match, body)))

    def body(self, optional=False):
        length = int(self.headers.get('Content-Length', '0'))
        if optional and length == 0:
            return {}
        if not 0 < length <= 1024:
            raise ValueError('Invalid body size')
        self.connection.settimeout(5)
        body = json.loads(self.rfile.read(length))
        if not isinstance(body, dict):
            raise ValueError('Expected JSON object')
        return body

    def info(self):
        gateway = self.server.gateway
        try:
            gateway.radio.probe()
        except (OSError, RuntimeError) as error:
            raise Unavailable(str(error)) from error
        return gateway.info()

    def dispatch(self, match, body):
        gateway = self.server.gateway
        if self.path == '/v1/discover':
            return gateway.discover(body.get('seconds', 8))
        if self.path == '/v1/enroll':
            return gateway.enroll(body)
        light_id, action = match.groups()
        if action in ('remove', 'check'):
            return getattr(gateway, action)(light_id)
        if action in ('confirm', 'update'):
            return getattr(gateway, action)(light_id, body)
        return gateway.execute(light_id, body, action == 'pair')

    def result(self, action):
        try:
            return 200, action() or {}
        except Unavailable as error:
            LOG.warning('Bluetooth adapter does not answer: %s', error)
            return 503, {'error': 'Bluetooth adapter does not answer'}
        except KeyError as error:
            if error.args == ('Unknown light',):
                return 404, {'error': 'Unknown light'}
            LOG.exception('Gateway request failed')
            return 500, {'error': 'Internal gateway error'}
        except (ValueError, TypeError) as error:
            return 400, {'error': str(error)}
        except OSError as error:
            LOG.exception('Gateway request failed')
            # Socket errors carry no file name.
            if error.filename or error.errno in (errno.ENOSPC, errno.EROFS, errno.EDQUOT):
                return 500, {'error': 'Cannot save gateway data'}
            return 503, {'error': 'Bluetooth transmission failed'}
        except Exception:
            LOG.exception('Gateway request failed')
            return 503, {'error': 'Bluetooth transmission failed'}


def load_config(path):
    """Read and check the configuration; every problem is a ValueError naming it."""
    try:
        config = json.loads(Path(path).read_text())
    except (OSError, ValueError) as error:
        raise ValueError(f'cannot read it: {error}') from error
    if not isinstance(config, dict):
        raise ValueError('expected a JSON object')
    for key in ('gateway_id', 'token'):
        if not isinstance(config.get(key), str) or not config[key].strip():
            raise ValueError(f'"{key}" must be a non-empty string')
    if config['token'] in PLACEHOLDER_TOKENS:
        raise ValueError('"token" is still the example value; set a random one')
    if len(config['token']) < 16:
        LOG.warning('The API token is short; use at least 16 random characters')
    port = config.get('port', 8787)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('"port" must be a number from 1 to 65535')
    lights = config.get('lights')
    if not isinstance(lights, list):
        raise ValueError('"lights" must be a list')
    for position, lamp in enumerate(lights, 1):
        if not isinstance(lamp, dict) or not all(isinstance(lamp.get(x), str) and lamp[x] for x in ('id', 'name')):
            raise ValueError(f'light number {position} needs "id" and "name"')
    mqtt = config.get('mqtt', {})
    if not isinstance(mqtt, dict) or mqtt.get('enabled') and not mqtt.get('host'):
        raise ValueError('"mqtt" must be an object with a "host"')
    return config


def open_server(address, wait=5):
    """At boot the LAN address may not exist yet: listen on it anyway, or wait."""
    freebind = False
    while True:
        try:
            return Server(address, Handler, freebind)
        except OSError as error:
            if error.errno != errno.EADDRNOTAVAIL:
                raise
            if not freebind:
                LOG.warning('%s is not assigned to this host yet; listening for when it appears', address[0])
                freebind = True
                continue
            LOG.warning('Cannot listen on %s: %s; retrying in %s s', address[0], error, wait)
            time.sleep(wait)


def stop_radio(path):
    try:
        adapter = json.loads(Path(path).read_text()).get('adapter', 'hci0')
    except (OSError, ValueError, AttributeError) as error:
        LOG.warning('Cannot read %s (%s); stopping hci0', path, error)
        adapter = 'hci0'
    Radio(adapter).stop()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default='/etc/tuya-beacon/config.json')
    parser.add_argument('--state', default='/var/lib/tuya-beacon/state.json')
    parser.add_argument('--stop-radio', action='store_true')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if args.stop_radio:
        stop_radio(args.config)
        return 0
    try:
        config = load_config(args.config)
        gateway = Gateway(config, args.state, config_path=args.config)
        bridge = None
        if config.get('mqtt', {}).get('enabled'):
            from mqtt_bridge import MQTTBridge
            bridge = MQTTBridge(gateway, config['mqtt'])
    except (ValueError, KeyError, TypeError, ImportError) as error:
        LOG.error('Cannot start with %s and %s: %s: %s', args.config, args.state, type(error).__name__, error)
        return EXIT_CONFIG
    server = open_server((config.get('bind', '127.0.0.1'), config.get('port', 8787)))
    server.gateway = gateway
    if bridge:  # Only once HTTP is bound: a failed start must not announce or transmit.
        gateway.mqtt = bridge
        bridge.start()
    server.serve_forever()


if __name__ == '__main__':
    sys.exit(main())
