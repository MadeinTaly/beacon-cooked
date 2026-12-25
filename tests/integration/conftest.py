"""Real Home Assistant and real gateway service; only the radio is simulated."""
import json
import re
import sys
import threading
import time
from pathlib import Path

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import SelectSelector

try:
    from pytest_homeassistant.common import MockConfigEntry
except ImportError:  # Home Assistant before 2026.12
    from pytest_homeassistant_custom_component.common import MockConfigEntry

ROOT = Path(__file__).resolve().parents[2]
if 'custom_components' in sys.modules:  # That older test package brings its own folder.
    sys.modules['custom_components'].__path__.insert(0, str(ROOT / 'custom_components'))
sys.path.insert(0, str(ROOT / 'gateway'))
import custom_components  # noqa: E402, F401  Before the package of the same name in the old test plugin.
from codec import PAIR_KEY, ad_fields, crc, decode, xxtea  # noqa: E402
from server import Gateway, open_server  # noqa: E402
from custom_components.tuya_beacon import config_flow  # noqa: E402

DOMAIN = 'tuya_beacon'
GATEWAY_ID = 'test-host'
TOKEN = 'test-token'
KEY, BEACON_KEY = 'k1-0123456789abc', 'k2-0123456789abc'
# Records written by v0.3.1: no protocol and no features.
SPOTLIGHT = {'id': 'spotlight', 'name': 'Spotlight', 'sender': 'c2:00:00:00:00:01', 'salt': '6172'}
UNVERIFIED = {'id': 'hallway', 'name': 'Hallway', 'sender': 'c2:00:00:00:00:02', 'salt': '6173',
              'mac': 'DC:23:50:00:00:09', 'association': 'unverified'}
BULB = {'id': 'dc2350000010', 'name': 'Bulb', 'protocol': 'p1_key', 'mac': 'DC:23:50:00:00:10', 'key': KEY,
        'sender': 'c2:00:00:00:00:03', 'association': 'user_confirmed'}
STRIP = {'id': 'p2-0005-8001', 'name': 'Strip', 'protocol': 'p2', 'local_key': KEY, 'beacon_key': BEACON_KEY,
         'node': 5, 'source': 0x8001, 'sender': 'c2:00:00:00:00:04', 'association': 'user_confirmed'}
list_adapters = config_flow.list_adapters  # the real one, replaced in every test
COMPONENT = ROOT / 'custom_components' / DOMAIN
TRANSLATIONS = {name: json.loads((COMPONENT / name).read_text())
                for name in ('strings.json', 'translations/en.json', 'translations/it.json')}


def unhex(address):
    return bytes.fromhex(address.replace(':', ''))


class Lamp:
    """Obeys frames made with its own keys, once each and only in order."""

    def __init__(self, key, mac=None, node=None, beacon_key=None, counter=0):
        self.key, self.mac, self.node, self.beacon_key = key, mac, node, beacon_key
        self.counter = counter
        self.shows = {}
        self.answer = None

    def receive(self, frame):
        message = self.read_p2(frame) if self.node else self.read_p1(frame)
        if message is None:
            return
        command, sequence, points = message
        if command == 3:  # ping: answered with the last counter seen
            serial = bytes(3) + b'\x01'
            body = xxtea(serial + b'\0' + self.counter.to_bytes(3, 'big') + bytes(8), self.key)
            self.answer = b'\x1e\xff\x07\xd0\x04' + self.mac + serial + body
            return
        if sequence <= self.counter:
            return
        self.counter = sequence
        for point, value in points:
            if point == 1:
                self.shows['on'] = bool(value[0])
            elif point == 2:
                self.shows['mode'] = ['white', 'color'][value[0]]
            elif point == 3:
                self.shows['white'] = int.from_bytes(value, 'big')
            elif point == 4:
                self.shows['temperature'] = int.from_bytes(value, 'big')
            elif point == 11:
                self.shows['hsv'] = (int.from_bytes(value[:2], 'big'), value[2], value[3])
            elif point == 19:
                assert value[0] == 2 and self.mac is None, 'only remotes dim colors this way'
                self.shows['color_level'] = int.from_bytes(value[1:], 'big')

    def read_p1(self, frame):
        try:
            message = decode(frame, self.key)
        except (KeyError, ValueError):
            return None
        if self.mac and unhex(message['mac']) != self.mac:
            return None
        params = bytes.fromhex(message['params'])
        return message['command'], message['sequence'], [(params[0], params[3:3 + params[2]])]

    def read_p2(self, frame):
        body = ad_fields(frame).get(3, b'')
        if frame[:3] != b'\x02\x01\x06' or len(body) != 26 or int.from_bytes(body[3:5], 'big') != self.node:
            return None
        cipher = bytes(a ^ b for a, b in zip(body[9:25], self.beacon_key))
        plain = xxtea(cipher, self.key, decrypt=True)
        if crc(bytes([body[0] & 0xfc]) + body[1:9] + cipher) != body[25] or crc(plain) != body[8] or body[7] != 5:
            return None
        points, offset = [], 0
        while offset < 16 and plain[offset]:
            size = plain[offset + 1] & 15
            points.append((plain[offset], plain[offset + 2:offset + 2 + size]))
            offset += 2 + size
        return 7, int.from_bytes(body[5:7], 'big'), points


class FakeRadio:
    """The Bluetooth adapter and the lamps in range of it."""

    def __init__(self):
        self.fail = False
        self.pairing = []  # MAC addresses of lamps announcing themselves
        self.frames = []
        self.lamps = []
        self.bound = []  # lamps associated by a pairing transmission
        self.scans = 0
        self.found_after = 0  # scans that hear nothing before the lamps do announce themselves
        self.hold = None  # an event that keeps the adapter busy until it is set

    def probe(self):
        if self.fail:
            raise OSError('adapter unavailable')

    def prepare(self, sender):
        self.sender = sender

    def stop(self):
        pass

    def send(self, frame):
        if self.fail:
            raise RuntimeError('radio unavailable')
        if self.hold:
            self.hold.wait(5)
        self.frames.append(frame)
        try:
            message = decode(frame, PAIR_KEY)
        except (KeyError, ValueError):
            message = None
        if message and message['command'] == 8:
            key = remote_key(self.sender, bytes.fromhex(message['params'])[3:5])
            if all(lamp.key != key for lamp in self.lamps):
                self.bound.append(Lamp(key))
                self.lamps.append(self.bound[-1])
        for lamp in self.lamps:
            lamp.receive(frame)

    def listen(self, seconds, stop_when=None):
        self.probe()
        if self.hold:
            self.hold.wait(5)
        time.sleep(0.01)  # a scan never ends at once
        self.scans += 1
        nearby = self.pairing if self.scans > self.found_after else []
        heard = [(unhex(x), b'\x1e\xff\x07\xd0\x01' + unhex(x) + bytes(20), -50) for x in nearby]
        for lamp in self.lamps:
            if lamp.answer:
                heard.append((lamp.mac, lamp.answer, -50))
                lamp.answer = None
        return heard


def remote_key(sender, salt):
    return xxtea(salt + sender[2:] + b'TuyaIoT-OS', PAIR_KEY)


def physical_lamp(record):
    """The lamp a configuration record talks to."""
    protocol = record.get('protocol', 'p1_remote')
    if protocol == 'p1_remote':
        return Lamp(remote_key(unhex(record['sender']), bytes.fromhex(record['salt'])))
    if protocol == 'p1_key':
        # Already used by the phone: far ahead of a new controller's counter.
        return Lamp(record['key'].encode(), mac=unhex(record['mac']), counter=5000000)
    return Lamp(record['local_key'].encode(), node=record['node'], beacon_key=record['beacon_key'].encode())


class OldGateway(Gateway):
    """What HTTP clients see of v0.3.1."""

    def info(self):
        info = super().info()
        old = ('id', 'name', 'mac', 'association', 'model', 'profile', 'capabilities_verified')
        lights = [{**{k: x.get(k) for k in old}, 'protocol': 'tuya_beacon_xxtea_v1',
                   'state': {k: v for k, v in x['state'].items() if k in ('on', 'effect')}} for x in info['lights']]
        return {**{k: v for k, v in info.items() if k not in ('version', 'api_level')}, 'lights': lights}

    def enroll(self, body):
        return {k: v for k, v in super().enroll(body).items() if k in ('id', 'name', 'association')}

    def execute(self, light_id, body, pair=False):
        if not pair and set(body) - {'on', 'effect'}:
            raise ValueError('Expected on and/or effect')
        return super().execute(light_id, body, pair)


class BeaconHost:
    """The gateway service as installed on a remote machine."""

    def __init__(self, path):
        self.path = path
        self.radio = FakeRadio()
        self.model = Gateway
        self.port = 0
        self.server = None
        self.save({'gateway_id': GATEWAY_ID, 'token': TOKEN, 'lights': []})

    @property
    def url(self):
        return f'http://127.0.0.1:{self.port}'

    @property
    def config(self):
        return json.loads((self.path / 'config.json').read_text())

    def save(self, config):
        (self.path / 'config.json').write_text(json.dumps(config))

    def restart(self, *lights, **changes):
        """Apply a configuration edited by hand and return the lamps it drives."""
        self.stop()
        self.save({**self.config, **({'lights': lights} if lights else {}), **changes})
        lamps = [physical_lamp(x) for x in lights if x.get('association') != 'unverified']
        if lights:
            self.radio.lamps = lamps
        self.start()
        return lamps

    def start(self):
        self.server = open_server(('127.0.0.1', self.port))
        self.server.daemon_threads = False  # lets server_close() wait for open requests
        self.server.gateway = self.model(self.config, self.path / 'state.json', self.radio,
                                         self.path / 'config.json')
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.01,))
        self.thread.start()

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join()
            self.server = None


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir):
    return hass_tmp_config_dir


@pytest.fixture(autouse=True)
def background_threads():
    """Wait for the repeated transmission that follows each command."""
    before = set(threading.enumerate())
    yield
    for thread in set(threading.enumerate()) - before:
        if thread.daemon:
            thread.join(5)


@pytest.fixture(autouse=True)
def no_real_radio(monkeypatch):
    """The machine running the tests may have an adapter in use."""
    def refuse(*args, **kwargs):
        raise AssertionError('a test tried to open a real Bluetooth adapter')
    for package in ('beacon', 'custom_components.tuya_beacon.beacon'):
        for method in ('__init__', '_channel', 'command'):
            monkeypatch.setattr(f'{package}.radio.Radio.{method}', refuse)


@pytest.fixture(autouse=True)
def adapters(monkeypatch):
    """The Bluetooth adapters of the Home Assistant machine; no pauses between test colors."""
    found = {'hci0': 'USB dongle (hci0)'}
    monkeypatch.setattr(config_flow, 'list_adapters', lambda: found)
    monkeypatch.setattr(config_flow, 'TEST_PAUSE', 0)
    return found


@pytest.fixture(autouse=True)
def no_deprecated_calls(caplog):
    yield
    reported = [x.getMessage() for x in caplog.get_records('call') if 'Detected that custom integration' in x.getMessage()]
    assert reported == []


@pytest.fixture
def gateway(enable_custom_integrations, socket_enabled, tmp_path):
    path = tmp_path / 'gateway'
    path.mkdir()
    host = BeaconHost(path)
    host.restart(SPOTLIGHT, UNVERIFIED)
    yield host
    host.stop()


@pytest.fixture
def local_radio(enable_custom_integrations, monkeypatch):
    """A USB adapter plugged into the Home Assistant machine."""
    radio = FakeRadio()
    for module in ('beacon.controller', 'local_api'):
        monkeypatch.setattr(f'custom_components.tuya_beacon.{module}.Radio', lambda adapter: radio)
    return radio


@pytest.fixture
def entry(hass, gateway):
    entry = MockConfigEntry(domain=DOMAIN, title='Beacon Cooked', unique_id=GATEWAY_ID,
                            data={'connection_type': 'remote', 'gateway_url': gateway.url, 'token': TOKEN})
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def loaded_entry(hass, entry):
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


@pytest.fixture
def entity_id(hass):
    def find(light_id, domain='light', gateway_id=GATEWAY_ID):
        suffix = '_pair' if domain == 'button' else ''
        return er.async_get(hass).async_get_entity_id(domain, DOMAIN, f'{gateway_id}_{light_id}{suffix}')
    return find


def placeholders(text):
    return set(re.findall(r'{(\w+)}', text))


def assert_translated(category, result):
    """Everything this dialog shows must have a text in every language."""
    supplied = set(result.get('description_placeholders') or {})
    for name, strings in TRANSLATIONS.items():
        texts = strings[category]
        if result['type'] is FlowResultType.ABORT:
            assert texts['abort'].get(result['reason']), (name, result['reason'])
            continue
        step = texts['step'].get(result['step_id'], {})
        where = (name, category, result['step_id'])
        assert step.get('title'), where
        assert not placeholders(step['title']), (*where, 'the frontend does not fill titles')
        assert placeholders(step.get('description', '')) <= supplied, where
        if result['type'] is FlowResultType.SHOW_PROGRESS:
            text = texts['progress'].get(result['progress_action'])
            assert text and placeholders(text) <= supplied, where
        if result['type'] is FlowResultType.MENU:
            for option in result['menu_options']:
                assert step['menu_options'].get(option), (*where, option)
            assert set(step.get('menu_option_descriptions', {})) <= set(step['menu_options']), where
            continue
        for error in (result.get('errors') or {}).values():
            assert texts['error'].get(error), (*where, error)
        schema = result.get('data_schema')
        for field, kind in (schema.schema if schema else {}).items():
            assert step['data'].get(str(field)), (*where, str(field))
            if isinstance(kind, SelectSelector) and (key := kind.config.get('translation_key')):
                for option in kind.config['options']:
                    if isinstance(option, dict):  # brings its own label
                        option = option['value']
                        if option != 'rescan':
                            continue
                    assert strings['selector'][key]['options'].get(option), (*where, key, option)


class Wizard:
    """Uses a flow as the frontend does; every action returns the step, or the outcome, it leads to."""

    def __init__(self, hass, manager, category):
        self.hass, self.manager, self.category = hass, manager, category
        self.spinners = []

    async def open(self, handler, **kwargs):
        return await self._show(await self.manager.async_init(handler, **kwargs))

    async def resume(self, flow_id):
        return await self._show(await self.manager.async_configure(flow_id))

    async def fill(self, **answers):
        assert self.result['type'] is FlowResultType.FORM
        return await self._show(await self.manager.async_configure(self.flow_id, answers))

    async def click(self, *buttons):
        for button in buttons:
            assert button in self.buttons
            shown = await self._show(await self.manager.async_configure(self.flow_id, {'next_step_id': button}))
        return shown

    @property
    def buttons(self):
        assert self.result['type'] is FlowResultType.MENU, self.result['type']
        return list(self.result['menu_options'])

    @property
    def errors(self):
        return self.result.get('errors') or {}

    def choices(self, field):
        """What a list offers, by value."""
        return {x['value']: x['label'] for x in self.result['data_schema'].schema[field].config['options']}

    async def _show(self, result):
        self.flow_id = result['flow_id']
        while result['type'] is FlowResultType.SHOW_PROGRESS:
            assert_translated(self.category, result)
            self.spinners.append(result['step_id'])
            await self.hass.async_block_till_done()
            result = await self.manager.async_configure(self.flow_id)
        self.result = result
        if result['type'] is FlowResultType.CREATE_ENTRY:
            await self.hass.async_block_till_done()
            return 'created'
        assert_translated(self.category, result)
        return result.get('step_id') or result['reason']


@pytest.fixture
def setup_wizard(hass):
    return Wizard(hass, hass.config_entries.flow, 'config')


@pytest.fixture
def options_wizard(hass):
    return Wizard(hass, hass.config_entries.options, 'options')
