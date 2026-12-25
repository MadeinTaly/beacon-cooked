"""Local Tuya Beacon gateway. State is the last command, never device feedback."""
import copy
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from .codec import PAIR_KEY, encode, parse_key, reply_counter, xxtea
from .commands import COLORS, DEFAULT_FEATURES, apply, data_points, merge, parse_features, upgrade_state, validate
from .discovery import scan
from .p2 import advertisement, frame, pack
from .radio import Radio

LOG = logging.getLogger('beacon_cooked')
VERSION = '0.4.0'
TARGET = bytes.fromhex('eeeeeeeeee00')
MAC = re.compile(r'(?:[0-9A-F]{2}:){5}[0-9A-F]{2}')
KEY_FIELDS = {'p1_key': {'mac', 'key'}, 'p2': {'local_key', 'beacon_key', 'node'}}
OPTIONAL_FIELDS = {'p1_key': {'features'}, 'p2': {'features', 'source', 'mac'}}
COUNTER_EPOCH = 1767225600  # 2026-01-01 UTC


def atomic_json(path, value):
    temporary = path.with_suffix('.tmp')
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, 'w') as file:
        os.fchmod(file.fileno(), 0o600)  # A leftover file keeps its old mode.
        json.dump(value, file)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)


def load_state(path):
    if not path.exists():
        return {}
    try:
        saved = json.loads(path.read_text())
        for entry in saved.values():
            if type(entry.get('counter', 0)) is not int or entry.get('counter', 0) < 0:
                raise ValueError
            if 'state' in entry:
                entry['state'] = upgrade_state(entry['state'])
        return saved
    except (ValueError, AttributeError, TypeError):
        # The original stays in place: a restart must not silently reset the counters.
        shutil.copy(path, path.with_name(path.name + '.corrupt'))
        raise ValueError(f'{path} is corrupt; restore it from a backup. Without its counters '
                         'the lights may ignore commands') from None


def protocol_of(lamp):
    return lamp.get('protocol', 'p1_remote')


def features_of(lamp):
    return parse_features(lamp.get('features', DEFAULT_FEATURES))


def hex_bytes(value, length, message):
    try:
        data = bytes.fromhex(value.replace(':', ''))
    except (AttributeError, ValueError):
        data = b''
    if len(data) != length:
        raise ValueError(message)
    return data


def check_lamp(lamp):
    """Validate one record without ever quoting its secrets."""
    if not isinstance(lamp.get('id'), str) or not re.fullmatch('[a-zA-Z0-9_-]+', lamp['id']):
        raise ValueError('Light IDs may only contain letters, digits, _ and -')
    sender = hex_bytes(lamp.get('sender'), 6, 'Sender must be a static random MAC')
    if sender[0] & 0xc0 != 0xc0:
        raise ValueError('Sender must be a static random MAC')
    features_of(lamp)
    protocol = protocol_of(lamp)
    if protocol == 'p1_remote':
        hex_bytes(lamp.get('salt'), 2, 'Salt must be 2 bytes')
    elif protocol == 'p1_key':
        parse_key(lamp.get('key'))
    elif protocol == 'p2':
        parse_key(lamp.get('local_key'))
        parse_key(lamp.get('beacon_key'))
        for value in (lamp.get('node'), lamp.get('source', 0x8001)):
            if type(value) is not int or not 1 <= value <= 0xffff:
                raise ValueError('node and source must be integers from 1 to 65535')
    else:
        raise ValueError('protocol must be p1_remote, p1_key or p2')
    if protocol == 'p1_key' or protocol == 'p2' and lamp.get('mac') is not None:
        if not isinstance(lamp.get('mac'), str) or not MAC.fullmatch(lamp['mac'].upper()):
            raise ValueError('Invalid device MAC')
    return sender


def clean_name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 80:
        raise ValueError('The name must have 1–80 characters')
    return value.strip()


class Batch:
    def __init__(self, body):
        self.body = body
        self.done = threading.Event()
        self.result = self.error = None


class Gateway:
    def __init__(self, config, state_path, radio=None, config_path=None):
        self.config = config
        self.config_path = Path(config_path) if config_path else None
        self.discovered = []
        self.discovered_at = 0
        self.mqtt = None
        self.repeat = config.get('repeat', 1)
        if type(self.repeat) is not int or not 0 <= self.repeat <= 3:
            raise ValueError('repeat must be an integer from 0 to 3')
        senders = [check_lamp(lamp) for lamp in config['lights']]
        if len(set(senders)) != len(senders) or len({x['id'] for x in config['lights']}) != len(senders):
            raise ValueError('Each virtual remote must have a unique sender and ID')
        self.state_path = Path(state_path)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.saved = load_state(self.state_path)
        self.radio = radio or Radio(config.get('adapter', 'hci0'))
        self.lock = threading.Lock()   # Radio. Never taken while holding self.data.
        self.data = threading.RLock()  # Config, saved state and queue; never held during radio work.
        self.pending = {}
        self.latest = {}

    def info(self):
        with self.data:
            return copy.deepcopy({
                'api_version': 1, 'api_level': 2, 'version': VERSION,
                'gateway_id': self.config['gateway_id'],
                'state_source': 'last_command', 'colors': COLORS,
                'name': 'Beacon Cooked', 'discovered': self.discovered,
                'lights': [dict(id=x['id'], name=x['name'],
                                mac=x.get('mac'), association=x.get('association', 'previously_configured'),
                                model=x.get('model') or f'Tuya Beacon {protocol_of(x)[:2].upper()}',
                                profile=x.get('profile', 'unverified_beacon'),
                                protocol=protocol_of(x), features=features_of(x),
                                capabilities_verified=x.get('capabilities_verified', []),
                                state=self.saved.get(x['id'], {}).get('state', {}))
                           for x in self.config['lights']]})

    def _lamp(self, light_id):
        with self.data:
            lamp = next((x for x in self.config['lights'] if x['id'] == light_id), None)
        if lamp is None:
            raise KeyError('Unknown light')
        return lamp

    def _save_lights(self, lights):
        """Write first: a failed save leaves the running configuration unchanged."""
        if self.config_path:
            atomic_json(self.config_path, {**self.config, 'lights': lights})
        self.config['lights'] = lights

    def _replace(self, light_id, lamp):
        self._save_lights([lamp if x['id'] == light_id else x for x in self.config['lights']])

    def _supersede(self, light_id):
        self.latest[light_id] = self.latest.get(light_id, 0) + 1

    def discover(self, seconds=8):
        if type(seconds) not in (int, float) or not 1 <= seconds <= 15:
            raise ValueError('Scan duration must be 1–15 seconds')
        with self.lock:
            found = scan(self.radio, seconds)
        with self.data:
            self.discovered = found
            self.discovered_at = time.monotonic()
        return {'devices': found}

    def _new_sender(self):
        used = {x['sender'].replace(':', '').lower() for x in self.config['lights']}
        while True:
            sender = bytes([0xc2]) + secrets.token_bytes(5)
            if sender.hex() not in used:
                return sender.hex(':')

    def enroll(self, body):
        if not isinstance(body, dict):
            raise ValueError('Expected JSON object')
        name = clean_name(body.get('name'))
        protocol = body.get('protocol', 'p1_remote')
        if protocol != 'p1_remote':
            return self._enroll_key(body, name, protocol)
        mac = body.get('mac')
        if not isinstance(mac, str) or not MAC.fullmatch(mac.upper()):
            raise ValueError('Select a discovered device')
        mac = mac.upper()
        with self.data:
            if time.monotonic() - self.discovered_at > 300 or not any(x['mac'] == mac for x in self.discovered):
                raise ValueError('Device scan expired; scan again')
            lamp = next((x for x in self.config['lights'] if x.get('mac') == mac), None)
            if lamp is None:
                lamp = {'id': mac.replace(':', '').lower(), 'mac': mac, 'name': name,
                        'sender': self._new_sender(), 'salt': secrets.token_hex(2),
                        'profile': 'unverified_beacon', 'capabilities_verified': [],
                        'association': 'unverified'}
                if any(x['id'] == lamp['id'] for x in self.config['lights']):
                    raise ValueError('Another light already uses this ID')
                self._save_lights(self.config['lights'] + [lamp])
            return {'id': lamp['id'], 'name': lamp['name'], 'association': lamp.get('association', 'unverified'),
                    'protocol': protocol_of(lamp), 'features': features_of(lamp)}

    def _enroll_key(self, body, name, protocol):
        if not isinstance(protocol, str) or protocol not in KEY_FIELDS:
            raise ValueError('protocol must be p1_remote, p1_key or p2')
        required, fields = KEY_FIELDS[protocol], KEY_FIELDS[protocol] | OPTIONAL_FIELDS[protocol]
        if not required <= set(body) or set(body) - fields - {'name', 'protocol'}:
            raise ValueError(f'{protocol} needs name, ' + ', '.join(sorted(required)))
        new = {key: body[key] for key in fields if body.get(key) is not None}
        new['protocol'] = protocol
        if protocol == 'p2':
            new.setdefault('source', 0x8001)
        with self.data:
            sender = self._new_sender()
            check_lamp({**new, 'id': 'new', 'sender': sender})
            if 'mac' in new:
                new['mac'] = new['mac'].upper()
            if 'features' in new:
                new['features'] = parse_features(new['features'])
            new['id'] = (new['mac'].replace(':', '').lower() if protocol == 'p1_key'
                         else f"p2-{new['node']:04x}-{new['source']:04x}")
            old = next((x for x in self.config['lights'] if x['id'] == new['id']), None)
            lamp = {'name': name, 'sender': sender, 'profile': 'unverified_beacon',
                    'capabilities_verified': [], **(old or {}), **new, 'association': 'unverified'}
            lamp.pop('salt', None)
            if (protocol == 'p1_key' and new['id'] in self.saved
                    and (old is None or protocol_of(old) != protocol)):
                # A remote counter says nothing about the device key counter.
                self.saved[new['id']]['unsynced'] = True
                atomic_json(self.state_path, self.saved)
            if old is None:
                self._save_lights(self.config['lights'] + [lamp])
            else:
                self._replace(new['id'], lamp)
            self._supersede(new['id'])
        if old is not None and self.mqtt:
            self.mqtt.unregister_light(lamp)
        return {'id': lamp['id'], 'name': lamp['name'], 'association': 'unverified'}

    def update(self, light_id, body):
        if not isinstance(body, dict) or not body or set(body) - {'name', 'features'}:
            raise ValueError('Expected name and/or features')
        changes = {}
        if 'name' in body:
            changes['name'] = clean_name(body['name'])
        if 'features' in body:
            changes['features'] = parse_features(body['features'])
        with self.data:
            lamp = {**self._lamp(light_id), **changes}
            self._replace(light_id, lamp)
        if self.mqtt:
            self.mqtt.register_light(lamp)
        return {'id': light_id, 'name': lamp['name'], 'features': features_of(lamp)}

    def remove(self, light_id):
        with self.data:
            lamp = self._lamp(light_id)
            self._save_lights([x for x in self.config['lights'] if x is not lamp])
            self._supersede(light_id)
            # Keep the counter: the lamp ignores numbers it has already seen.
            if self.saved.get(light_id, {}).pop('state', None) is not None:
                atomic_json(self.state_path, self.saved)
        if self.mqtt:
            self.mqtt.unregister_light(lamp)
        return {'removed': True}

    def confirm(self, light_id, body):
        if type(body.get('confirmed')) is not bool:
            raise ValueError('confirmed must be boolean')
        effect = body.get('effect')
        if 'effect' in body and (not isinstance(effect, str) or effect not in COLORS):
            raise ValueError('Unknown color')
        with self.data:
            lamp = copy.deepcopy(self._lamp(light_id))
            lamp['association'] = 'user_confirmed' if body['confirmed'] else 'unverified'
            if body['confirmed'] and effect:
                capability = 'color:' + effect.lower()
                if capability not in lamp.setdefault('capabilities_verified', []):
                    lamp['capabilities_verified'].append(capability)
                if lamp.get('profile', 'unverified_beacon') == 'unverified_beacon':
                    lamp['profile'] = 'beacon_control_verified'
            self._replace(light_id, lamp)
        if self.mqtt:
            (self.mqtt.register_light if body['confirmed'] else self.mqtt.unregister_light)(lamp)
        return {'association': lamp['association']}

    def execute(self, light_id, body, pair=False):
        lamp = self._lamp(light_id)
        if pair:
            return self._pair(lamp, body)
        body = validate(body, features_of(lamp))
        with self.data:
            self._supersede(light_id)
            batch = self.pending.get(light_id)
            owner = batch is None
            if owner:
                batch = self.pending[light_id] = Batch(body)
            else:
                merge(batch.body, body)
        if owner:
            try:
                with self.lock:
                    batch.result = self._transmit(light_id)
            except BaseException as error:
                batch.error = error
            finally:
                batch.done.set()
        batch.done.wait()
        if batch.error:
            raise batch.error
        return copy.deepcopy(batch.result)

    def _transmit(self, light_id):
        with self.data:
            body = self.pending.pop(light_id).body
            generation = self.latest[light_id]
            lamp = self._lamp(light_id)
            saved = self.saved.get(light_id, {})
            state = apply(saved.get('state', {}), body, features_of(lamp))
            unsynced = protocol_of(lamp) == 'p1_key' and ('counter' not in saved or 'unsynced' in saved)
        if unsynced:
            try:
                self._ping(lamp)
            except (OSError, RuntimeError):
                LOG.warning('Counter check failed for %s; sending anyway', light_id)
        points = data_points(body, state, protocol_of(lamp) == 'p1_remote')
        self._send_points(lamp, points)
        with self.data:  # Also around the publish, so remove() always clears the topic last.
            if any(x['id'] == light_id for x in self.config['lights']):
                self.saved.setdefault(light_id, {})['state'] = state
                atomic_json(self.state_path, self.saved)
                if self.mqtt:
                    self.mqtt.publish_state(lamp)
        if self.repeat:
            threading.Thread(target=self._repeat, args=(lamp, points, generation),
                             daemon=True, name='beacon-repeat').start()
        return {'transmitted': True, 'device_acknowledged': False, 'state': state}

    def _repeat(self, lamp, points, generation):
        def current():
            return self.latest[lamp['id']] == generation
        try:
            for _ in range(self.repeat):
                with self.lock:
                    if not current():
                        return
                    self._send_points(lamp, points, current)
        except Exception as error:
            LOG.warning('Repeat failed for %s: %s', lamp['id'], error)

    def _reserve(self, lamp, count):
        """Save the counter before transmitting; return the first free number."""
        shared = protocol_of(lamp) == 'p2'
        if shared:
            source = lamp.get('source', 0x8001).to_bytes(2, 'big')
            name = 'p2:' + hashlib.sha256(parse_key(lamp['beacon_key']) + source).hexdigest()[:16]
        else:
            name = lamp['id']
        with self.data:
            entry = self.saved.setdefault(name, {})
            first = entry.get('counter')
            if first is None:
                # A lost state file must not restart from numbers already used.
                first = 1000 if shared else 20000 + max(0, int(time.time()) - COUNTER_EPOCH) // 32
            if shared and first + count > 1 << 16:
                LOG.warning('P2 sequence wrapped; lights may ignore commands until they are power cycled')
                first = 1
            elif not shared and first + count >= 1 << 24:
                raise RuntimeError('Sequence counter exhausted')
            entry['counter'] = first + count
            atomic_json(self.state_path, self.saved)
            return first

    def _send_points(self, lamp, points, current=lambda: True):
        protocol = protocol_of(lamp)
        if protocol == 'p2':
            blocks = pack(points)
            first = self._reserve(lamp, len(blocks))
            local, beacon = parse_key(lamp['local_key']), parse_key(lamp['beacon_key'])
            frames = [advertisement(frame(lamp.get('source', 0x8001), lamp['node'], first + index, block, local, beacon))
                      for index, block in enumerate(blocks)]
        else:
            if protocol == 'p1_key':
                mac, key = bytes.fromhex(lamp['mac'].replace(':', '')), parse_key(lamp['key'])
            else:
                sender = bytes.fromhex(lamp['sender'].replace(':', ''))
                mac, key = TARGET, xxtea(bytes.fromhex(lamp['salt']) + sender[2:6] + b'TuyaIoT-OS', PAIR_KEY)
            first = self._reserve(lamp, max(3, len(points)))
            frames = [encode(mac, 7, first + index, bytes([number, kind, len(value)]) + value, key)
                      for index, (number, kind, value) in enumerate(points)]
        self._advertise(lamp, frames, current)
        LOG.info('Transmitted command for %s (%d frames)', lamp['id'], len(frames))

    def _advertise(self, lamp, frames, current=lambda: True):
        try:
            self.radio.prepare(bytes.fromhex(lamp['sender'].replace(':', '')))
            for data in frames:
                if not current():
                    break
                self.radio.send(data)
        except BaseException:
            try:
                self.radio.stop()
            except Exception as error:
                LOG.warning('Could not stop advertising: %s', error)
            raise
        self.radio.stop()

    def _pair(self, lamp, body):
        if protocol_of(lamp) != 'p1_remote':
            raise ValueError('Only virtual remotes can be paired')
        seconds = body.get('seconds', 15)
        if type(seconds) not in (int, float) or not 1 <= seconds <= 30:
            raise ValueError('Pairing duration must be 1–30 seconds')
        with self.data:
            self._supersede(lamp['id'])
        count = math.ceil(seconds / 0.7)
        params = b'\x03\x00\x01' + bytes.fromhex(lamp['salt']) + b'\0' * 4
        with self.lock:
            first = self._reserve(lamp, count)
            self._advertise(lamp, [encode(TARGET, 8, first + index, params, PAIR_KEY) for index in range(count)])
        LOG.info('Transmitted pair for %s (%d frames)', lamp['id'], count)
        with self.data:
            state = copy.deepcopy(self.saved.get(lamp['id'], {}).get('state', {}))
        return {'transmitted': True, 'device_acknowledged': False, 'state': state}

    def check(self, light_id):
        if protocol_of(self._lamp(light_id)) != 'p1_key':
            return {'answered': None}
        with self.lock:
            return {'answered': self._ping(self._lamp(light_id))}

    def _ping(self, lamp):
        """Ask the lamp for its counter and continue from there."""
        mac, key = bytes.fromhex(lamp['mac'].replace(':', '')), parse_key(lamp['key'])
        with self.data:
            self.saved.setdefault(lamp['id'], {})['unsynced'] = True  # Until the lamp had its chance to answer.
        first = self._reserve(lamp, 1)
        self._advertise(lamp, [encode(mac, 3, first, b'\x02\0\0', key)])
        replies = self.radio.listen(3, lambda address, data, rssi: reply_counter(data, mac, key) is not None)
        counters = [reply_counter(data, mac, key) for _, data, _ in replies]
        counter = next((x for x in counters if x is not None), None)
        with self.data:
            entry = self.saved[lamp['id']]
            entry.pop('unsynced', None)
            if counter is not None:
                entry['counter'] = counter + 1
            atomic_json(self.state_path, self.saved)
        return counter is not None
