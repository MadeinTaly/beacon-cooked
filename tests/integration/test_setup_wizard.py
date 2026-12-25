"""Adding the integration from the Home Assistant UI."""
import asyncio
import threading
from pathlib import Path

import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState

from conftest import (BEACON_KEY, BULB, DOMAIN, GATEWAY_ID, KEY, SPOTLIGHT, STRIP, TOKEN, UNVERIFIED, Lamp,
                      MockConfigEntry, OldGateway, config_flow, list_adapters, unhex)

MAC = 'DC:23:50:00:00:01'
USER = {'context': {'source': SOURCE_USER}}
SWITCHED = {**STRIP, 'features': ['brightness']}  # no color: tested by switching it
P1 = {'name': 'Bulb', 'mac': 'dc-23-50-00-00-20', 'key': KEY}
P2 = {'name': 'Strip', 'local_key': KEY.encode().hex(), 'beacon_key': BEACON_KEY, 'node': '0x0007'}


@pytest.fixture
def connect(gateway, setup_wizard):
    """Open the wizard and send the address of the gateway."""
    async def send(**answers):
        assert await setup_wizard.open(DOMAIN, **USER) == 'user'
        assert await setup_wizard.click('remote') == 'remote'
        return await setup_wizard.fill(**{'gateway_url': gateway.url, 'token': TOKEN, **answers})
    return send


@pytest.fixture
def manage(gateway, setup_wizard, connect):
    """Open the page of the only lamp on the gateway."""
    async def send(record):
        gateway.restart(record)
        await connect()
        assert await setup_wizard.click('known_devices') == 'manage'
    return send


async def add_found_lamp(wizard):
    """From the search button to a lamp that was seen to obey."""
    assert await wizard.click('scanning') == 'select_device'
    assert await wizard.fill(device=MAC, name='Kitchen') == 'bind'
    assert await wizard.click('binding') == 'verify_color'
    assert await wizard.click('confirmed') == 'added'
    assert wizard.spinners == ['scanning', 'binding', 'testing_color']


# Onboarding

async def test_remote_onboarding(hass, gateway, setup_wizard, connect, entity_id):
    gateway.restart(lights=[])
    gateway.radio.pairing = [MAC]
    assert await connect() == 'scan'
    await add_found_lamp(setup_wizard)
    [lamp] = gateway.radio.bound
    assert lamp.shows == {'on': True, 'mode': 'color', 'hsv': (240, 100, 100)}
    assert await setup_wizard.click('finish') == 'created'
    entry = setup_wizard.result['result']
    assert (entry.state, entry.unique_id) == (ConfigEntryState.LOADED, GATEWAY_ID)
    assert dict(entry.data) == {'connection_type': 'remote', 'gateway_url': gateway.url, 'token': TOKEN}
    state = hass.states.get(entity_id('dc2350000001'))
    assert (state.state, state.attributes['effect']) == ('on', 'Blue')
    assert state.attributes['friendly_name'] == 'Kitchen'
    assert state.attributes['capabilities_verified'] == ['color:red', 'color:blue']


async def test_local_onboarding(hass, local_radio, setup_wizard, entity_id):
    local_radio.pairing = [MAC]
    await setup_wizard.open(DOMAIN, **USER)
    assert await setup_wizard.click('local') == 'scan'  # the only adapter needs no question
    await add_found_lamp(setup_wizard)
    assert await setup_wizard.click('finish') == 'created'
    entry = setup_wizard.result['result']
    assert dict(entry.data) == {'connection_type': 'local', 'adapter': 'hci0'}
    light = entity_id('dc2350000001', gateway_id=entry.unique_id)
    await hass.services.async_call('light', 'turn_on', {'entity_id': light, 'hs_color': [30, 100]}, blocking=True)
    [lamp] = local_radio.bound
    assert lamp.shows['hsv'] == (30, 100, 100)
    assert hass.states.get(light).attributes['effect'] == 'Orange'


async def test_the_color_test_shows_red_and_then_blue(gateway, setup_wizard, manage):
    await manage(SPOTLIGHT)
    [lamp] = gateway.radio.lamps
    seen = []
    receive = lamp.receive
    lamp.receive = lambda frame: (receive(frame), seen.append(lamp.shows.get('hsv')))
    await setup_wizard.click('testing')
    assert list(dict.fromkeys(x for x in seen if x)) == [(0, 100, 100), (240, 100, 100)]


async def test_another_lamp_can_follow(gateway, setup_wizard, connect):
    gateway.restart(lights=[])
    gateway.radio.pairing = [MAC]
    await connect()
    await add_found_lamp(setup_wizard)
    assert await setup_wizard.click('scan', 'scanning') == 'select_device'


async def test_wizard_can_end_without_lamps(gateway, setup_wizard, connect):
    gateway.restart(lights=[])
    await connect()
    assert await setup_wizard.click('finish') == 'created'
    assert setup_wizard.result['result'].state is ConfigEntryState.LOADED


# Local adapters

async def test_choice_between_adapters(local_radio, adapters, setup_wizard):
    adapters['hci1'] = 'Another dongle (hci1)'
    await setup_wizard.open(DOMAIN, **USER)
    assert await setup_wizard.click('local') == 'local'
    assert setup_wizard.choices('adapter') == adapters
    assert await setup_wizard.fill(adapter='hci1') == 'scan'
    assert await setup_wizard.click('finish') == 'created'
    assert setup_wizard.result['data']['adapter'] == 'hci1'


async def test_no_adapter(local_radio, adapters, setup_wizard):
    adapters.clear()
    await setup_wizard.open(DOMAIN, **USER)
    assert await setup_wizard.click('local') == 'no_adapter'
    assert setup_wizard.buttons == ['remote', 'local']
    assert await setup_wizard.click('local') == 'no_adapter'
    adapters['hci0'] = 'Dongle (hci0)'
    assert await setup_wizard.click('local') == 'scan'


async def test_adapter_visible_but_not_usable(local_radio, setup_wizard):
    local_radio.fail = True
    await setup_wizard.open(DOMAIN, **USER)
    assert await setup_wizard.click('local') == 'adapter_blocked'
    assert setup_wizard.result['description_placeholders'] == {'adapter': 'USB dongle (hci0)'}
    assert setup_wizard.buttons == ['remote', 'local']
    assert await setup_wizard.click('local') == 'adapter_blocked'
    local_radio.fail = False
    assert await setup_wizard.click('local') == 'scan'


async def test_blocked_adapter_leads_to_the_other_computer(gateway, local_radio, setup_wizard):
    local_radio.fail = True
    await setup_wizard.open(DOMAIN, **USER)
    assert await setup_wizard.click('local', 'remote') == 'remote'
    assert await setup_wizard.fill(gateway_url=gateway.url, token=TOKEN) == 'menu'


async def test_corrupt_files_are_reported(hass, local_radio, setup_wizard):
    storage = Path(hass.config.path('.storage', 'beacon_cooked'))
    storage.mkdir(parents=True)
    (storage / 'hci0-config.json').write_text('{')
    await setup_wizard.open(DOMAIN, **USER)
    assert await setup_wizard.click('local') == 'local'
    assert setup_wizard.errors == {'base': 'corrupt_storage'}
    assert (storage / 'hci0-config.json').read_text() == '{'


async def test_adapter_files_still_used_by_a_moved_entry(hass, local_radio, setup_wizard):
    entry = MockConfigEntry(domain=DOMAIN, unique_id='local-test',
                            data={'connection_type': 'local', 'adapter': 'hci1', 'storage': 'hci0'})
    entry.add_to_hass(hass)
    await setup_wizard.open(DOMAIN, **USER)
    assert await setup_wizard.click('local') == 'already_configured'
    assert entry.data['adapter'] == 'hci1'


def test_adapters_are_named_after_the_usb_product(tmp_path, monkeypatch):
    usb = tmp_path / 'usb/1-1'
    (usb / '1-1:1.0').mkdir(parents=True)
    (usb / 'product').write_text('CSR8510 A10\n')
    for name in ('hci0', 'hci1', 'hci0:12'):
        (tmp_path / 'bluetooth' / name).mkdir(parents=True)
    (tmp_path / 'bluetooth/hci0/device').symlink_to(usb / '1-1:1.0')
    monkeypatch.setattr(config_flow, 'Path', lambda path: tmp_path / 'bluetooth')
    assert list_adapters() == {'hci0': 'CSR8510 A10 (hci0)', 'hci1': 'Bluetooth (hci1)'}


# Searching

async def test_lamp_heard_only_by_a_later_scan(gateway, setup_wizard, connect):
    gateway.radio.pairing, gateway.radio.found_after = [MAC], 2
    await connect()
    assert await setup_wizard.click('scan', 'scanning') == 'select_device'
    assert (gateway.radio.scans, setup_wizard.spinners) == (3, ['scanning'])


async def test_empty_search_is_not_a_dead_end(gateway, setup_wizard, connect):
    gateway.radio.pairing, gateway.radio.found_after = [MAC], config_flow.SCANS
    await connect()
    assert await setup_wizard.click('scan', 'scanning') == 'scan_empty'
    assert setup_wizard.buttons == ['scanning', 'add_key', 'menu']
    assert len(gateway.config['lights']) == 2
    assert await setup_wizard.click('scanning') == 'select_device'


async def test_search_again(gateway, setup_wizard, connect):
    gateway.radio.pairing = [MAC]
    await connect()
    await setup_wizard.click('scan', 'scanning')
    gateway.radio.pairing = [MAC, 'DC:23:50:00:00:02']
    assert await setup_wizard.fill(device='rescan', name='') == 'select_device'
    assert set(setup_wizard.choices('device')) == {MAC, 'DC:23:50:00:00:02', 'rescan'}


async def test_lamps_already_added_are_marked(gateway, setup_wizard, connect):
    gateway.restart(BULB, UNVERIFIED)
    gateway.radio.pairing = [BULB['mac'], UNVERIFIED['mac'], MAC]
    await connect()
    await setup_wizard.click('scan', 'scanning')
    labels = setup_wizard.choices('device')
    assert {mac for mac, label in labels.items() if '✓' in label} == {BULB['mac']}
    assert list(labels)[-2:] == [BULB['mac'], 'rescan']
    # Its key makes binding useless.
    assert await setup_wizard.fill(device=BULB['mac'], name='Again') == 'verify_color'


async def test_name_of_a_found_lamp_is_checked(gateway, setup_wizard, connect):
    gateway.radio.pairing = [MAC]
    await connect()
    await setup_wizard.click('scan', 'scanning')
    assert await setup_wizard.fill(device=MAC, name=' ') == 'select_device'
    assert setup_wizard.errors == {'name': 'invalid_name'}


async def test_binding_waits_for_the_user(gateway, setup_wizard, connect):
    gateway.radio.pairing = [MAC]
    await connect()
    await setup_wizard.click('scan', 'scanning')
    assert await setup_wizard.fill(device=MAC, name='Kitchen') == 'bind'
    assert gateway.radio.frames == []
    assert await setup_wizard.click('menu') == 'menu'


async def test_lamp_that_did_not_react(gateway, setup_wizard, connect):
    gateway.radio.pairing = [MAC]
    await connect()
    await setup_wizard.click('scan', 'scanning')
    await setup_wizard.fill(device=MAC, name='Kitchen')
    await setup_wizard.click('binding')
    assert setup_wizard.buttons == ['confirmed', 'testing', 'bind', 'menu']
    assert await setup_wizard.click('testing') == 'verify_color'
    assert await setup_wizard.click('bind', 'binding') == 'verify_color'
    assert await setup_wizard.click('menu') == 'menu'
    assert gateway.config['lights'][-1]['association'] == 'unverified'


# Lamps with a key

async def test_add_p1_lamp_with_its_key(hass, gateway, setup_wizard, connect, entity_id):
    lamp = Lamp(KEY.encode(), mac=unhex('DC:23:50:00:00:20'), counter=5000000)
    gateway.radio.lamps.append(lamp)
    await connect()
    assert await setup_wizard.click('add_key', 'add_p1') == 'add_p1'
    assert await setup_wizard.fill(**P1, features=['color', 'brightness', 'color_temp']) == 'verify_color'
    assert setup_wizard.spinners == ['checking', 'testing_color']
    assert setup_wizard.buttons == ['confirmed', 'testing', 'menu']
    assert lamp.shows == {'on': True, 'mode': 'color', 'hsv': (240, 100, 100)}
    assert await setup_wizard.click('confirmed') == 'added'
    assert 'white_testing' not in setup_wizard.buttons
    assert await setup_wizard.click('finish') == 'created'
    state = hass.states.get(entity_id('dc2350000020'))
    assert (state.state, state.attributes['friendly_name']) == ('on', 'Bulb')
    assert sorted(state.attributes['supported_color_modes']) == ['color_temp', 'hs']


async def test_add_p2_lamp_with_its_keys(hass, gateway, setup_wizard, connect, entity_id):
    lamp = Lamp(KEY.encode(), node=7, beacon_key=BEACON_KEY.encode())
    gateway.radio.lamps.append(lamp)
    await connect()
    assert await setup_wizard.click('add_key', 'add_p2') == 'add_p2'
    assert await setup_wizard.fill(**P2, features=['brightness']) == 'verify_switch'
    assert setup_wizard.spinners == ['testing_switch']
    assert lamp.shows == {'on': True}
    assert await setup_wizard.click('confirmed', 'finish') == 'created'
    state = hass.states.get(entity_id('p2-0007-8001'))
    assert (state.state, state.attributes['friendly_name']) == ('on', 'Strip')
    assert state.attributes['supported_color_modes'] == ['brightness']


async def test_p1_lamp_that_does_not_answer(setup_wizard, connect):
    await connect()
    await setup_wizard.click('add_key', 'add_p1')
    assert await setup_wizard.fill(**P1) == 'no_answer'
    assert setup_wizard.buttons == ['testing', 'checking', 'add_p1', 'menu']
    assert await setup_wizard.click('checking') == 'no_answer'
    assert await setup_wizard.click('testing') == 'verify_color'  # some lamps obey without answering
    assert await setup_wizard.click('menu') == 'menu'


async def test_p1_data_can_be_corrected(gateway, setup_wizard, connect):
    gateway.radio.lamps.append(Lamp(KEY.encode(), mac=unhex('DC:23:50:00:00:20')))
    await connect()
    await setup_wizard.click('add_key', 'add_p1')
    assert await setup_wizard.fill(**{**P1, 'key': 'wrong-key-012345'}) == 'no_answer'
    assert await setup_wizard.click('add_p1') == 'add_p1'
    assert await setup_wizard.fill(**P1) == 'verify_color'


@pytest.mark.parametrize(('step', 'answers', 'field', 'error'), [
    ('add_p1', {**P1, 'name': ' '}, 'name', 'invalid_name'),
    ('add_p1', {**P1, 'mac': 'DC:23:50'}, 'mac', 'invalid_mac'),
    ('add_p1', {**P1, 'key': 'short'}, 'key', 'invalid_key'),
    ('add_p2', {**P2, 'local_key': 'short'}, 'local_key', 'invalid_key'),
    ('add_p2', {**P2, 'beacon_key': 'à' * 16}, 'beacon_key', 'invalid_key'),
    ('add_p2', {**P2, 'node': '0'}, 'node', 'invalid_number'),
    ('add_p2', {**P2, 'source': 'abc'}, 'source', 'invalid_number'),
])
async def test_wrong_key_data_is_explained(gateway, setup_wizard, connect, step, answers, field, error):
    await connect()
    await setup_wizard.click('add_key', step)
    assert await setup_wizard.fill(**answers) == step
    assert setup_wizard.errors == {field: error}
    assert len(gateway.config['lights']) == 2


# White light of a virtual remote

@pytest.mark.parametrize('white', [True, False])
async def test_white_light_test(hass, gateway, setup_wizard, manage, entity_id, white):
    await manage(SPOTLIGHT)
    [lamp] = gateway.radio.lamps
    assert await setup_wizard.click('white_testing') == 'verify_white'
    assert (lamp.shows['mode'], lamp.shows['hsv'], lamp.shows['white']) == ('white', (240, 100, 100), 1000)
    assert await setup_wizard.click('white_testing') == 'verify_white'
    assert await setup_wizard.click('white_confirmed' if white else 'added') == 'added'
    assert ('white_testing' in setup_wizard.buttons) is not white
    assert await setup_wizard.click('finish') == 'created'
    modes = hass.states.get(entity_id('spotlight')).attributes['supported_color_modes']
    assert sorted(modes) == (['hs', 'white'] if white else ['hs'])


async def test_new_remote_lamp_is_offered_the_white_test(gateway, setup_wizard, connect):
    gateway.restart(lights=[])
    gateway.radio.pairing = [MAC]
    await connect()
    await add_found_lamp(setup_wizard)
    assert setup_wizard.buttons == ['finish', 'white_testing', 'scan']


# Failures

@pytest.mark.parametrize(('record', 'button', 'spinner', 'following'), [
    (SPOTLIGHT, 'testing', 'testing_color', 'verify_color'),
    (SWITCHED, 'testing', 'testing_switch', 'verify_switch'),
    (SPOTLIGHT, 'white_testing', 'white_testing', 'verify_white'),
], ids=['testing_color', 'testing_switch', 'white_testing'])
async def test_radio_failure_during_a_test(gateway, setup_wizard, manage, record, button, spinner, following):
    await manage(record)
    gateway.radio.fail = True
    assert await setup_wizard.click(button) == 'failed'
    assert (setup_wizard.spinners, setup_wizard.buttons) == ([spinner], [button, 'menu'])
    gateway.radio.fail = False
    assert await setup_wizard.click(button) == following


async def test_radio_failure_while_adding(gateway, setup_wizard, connect):
    async def fails(retry, button):
        gateway.radio.fail = True
        assert await setup_wizard.click(button) == 'failed'
        assert setup_wizard.buttons == [retry, 'menu']
        gateway.radio.fail = False
        return await setup_wizard.click(retry)

    gateway.radio.pairing = [MAC]
    await connect()
    await setup_wizard.click('scan')
    assert await fails('scanning', 'scanning') == 'select_device'
    await setup_wizard.fill(device=MAC, name='Kitchen')
    assert await fails('bind', 'binding') == 'bind'
    assert await setup_wizard.click('binding') == 'verify_color'


async def test_radio_failure_while_checking(gateway, setup_wizard, connect):
    gateway.radio.lamps.append(Lamp(KEY.encode(), mac=unhex('DC:23:50:00:00:20')))
    await connect()
    await setup_wizard.click('add_key', 'add_p1')
    gateway.radio.fail = True
    assert await setup_wizard.fill(**P1) == 'failed'
    assert setup_wizard.buttons == ['checking', 'menu']
    gateway.radio.fail = False
    assert await setup_wizard.click('checking') == 'verify_color'


@pytest.mark.parametrize(('path', 'button', 'answers', 'retry', 'following'), [
    ([], 'known_devices', None, 'known_devices', 'manage'),
    (['known_devices'], 'menu', None, 'menu', 'menu'),
    (['known_devices', 'testing'], 'confirmed', None, 'confirmed', 'added'),
    (['known_devices', 'white_testing'], 'white_confirmed', None, 'white_confirmed', 'added'),
    (['known_devices', 'remove'], 'removed', None, 'removed', 'scan'),
    (['known_devices', 'features'], None, {'features': ['color']}, 'features', 'features'),
    (['known_devices', 'rename'], None, {'name': 'Desk'}, 'rename', 'rename'),
    (['scan', 'scanning'], None, {'device': MAC, 'name': 'Kitchen'}, 'scanning', 'select_device'),
    (['add_key', 'add_p1'], None, P1, 'add_p1', 'add_p1'),
    (['add_key', 'add_p2'], None, P2, 'add_p2', 'add_p2'),
], ids=lambda x: x if isinstance(x, str) else '')
async def test_gateway_lost_in_every_step(gateway, setup_wizard, connect, path, button, answers, retry, following):
    gateway.restart(SPOTLIGHT)
    gateway.radio.pairing = [MAC]
    await connect()
    if path:
        await setup_wizard.click(*path)
    gateway.stop()
    assert await (setup_wizard.click(button) if button else setup_wizard.fill(**answers)) == 'failed'
    assert setup_wizard.buttons == [retry, 'finish' if retry == 'menu' else 'menu']
    gateway.start()
    assert await setup_wizard.click(retry) == following


@pytest.mark.parametrize(('path', 'spinner'), [(['menu', 'scan'], 'scanning'), (['bind'], 'binding'),
                                               (['remove', 'manage'], 'testing')])
async def test_closing_the_dialog_stops_its_work(hass, gateway, setup_wizard, manage, path, spinner):
    await manage(SPOTLIGHT)
    await setup_wizard.click(*path)
    before = asyncio.all_tasks()
    gateway.radio.hold = threading.Event()
    try:
        flow = hass.config_entries.flow
        await flow.async_configure(setup_wizard.flow_id, {'next_step_id': spinner})
        await asyncio.sleep(0.05)
        flow.async_abort(setup_wizard.flow_id)
        await asyncio.sleep(0.05)
        assert asyncio.all_tasks() - before == set()
    finally:
        gateway.radio.hold.set()


# Address and token

@pytest.mark.parametrize('token', ['wrong-token', 'contraseña'])
async def test_wrong_token(gateway, setup_wizard, connect, token):
    assert await connect(token=token) == 'remote'
    assert setup_wizard.errors == {'base': 'invalid_auth'}
    assert await setup_wizard.fill(gateway_url=gateway.url, token=TOKEN) == 'menu'


async def test_unreachable_gateway(gateway, setup_wizard, connect):
    gateway.stop()
    assert await connect() == 'remote'
    assert setup_wizard.errors == {'base': 'cannot_connect'}
    gateway.start()
    assert await setup_wizard.fill(gateway_url=gateway.url, token=TOKEN) == 'menu'


async def test_gateway_without_its_adapter(gateway, setup_wizard, connect):
    gateway.radio.fail = True
    await connect()
    assert setup_wizard.errors == {'base': 'adapter_unavailable'}


async def test_address_without_scheme(gateway, setup_wizard, connect):
    assert await connect(gateway_url=f' 127.0.0.1:{gateway.port}/ ') == 'menu'
    assert await setup_wizard.click('finish') == 'created'
    assert setup_wizard.result['data']['gateway_url'] == gateway.url


@pytest.mark.parametrize(('typed', 'used'), [
    ('192.0.2.10', 'http://192.0.2.10:8787'),
    (' gateway.local/ ', 'http://gateway.local:8787'),
    ('192.0.2.10:9000', 'http://192.0.2.10:9000'),
    ('http://192.0.2.10:8787/', 'http://192.0.2.10:8787'),
    ('http://192.0.2.10', 'http://192.0.2.10:8787'),
    ('https://home.example/beacon/', 'https://home.example/beacon'),
    ('home.example/beacon', 'http://home.example/beacon'),
    ('[2001:db8::1]', 'http://[2001:db8::1]:8787'),
    ('[2001:db8::1]:9000', 'http://[2001:db8::1]:9000'),
])
def test_accepted_addresses(typed, used):
    assert config_flow.clean_address(typed) == used


@pytest.mark.parametrize('address', [
    '', 'two words', 'ftp://192.0.2.10', 'http://user:secret@192.0.2.10', 'user:secret@192.0.2.10',
    '192.0.2.10:99999', '192.0.2.10:port', '192.0.2.10?a=1', '2001:db8::1'])
async def test_refused_addresses(setup_wizard, connect, address):
    assert await connect(gateway_url=address) == 'remote'
    assert setup_wizard.errors == {'base': 'invalid_gateway'}


@pytest.mark.parametrize('answer', [{'api_version': 2}, [], ['x'], {}])
async def test_address_of_another_service(gateway, setup_wizard, connect, monkeypatch, answer):
    monkeypatch.setattr(gateway.server.gateway, 'info', lambda: answer)
    await connect()
    assert setup_wizard.errors == {'base': 'invalid_gateway'}


async def test_duplicate_gateway(hass, gateway, loaded_entry, connect):
    assert await connect(gateway_url=gateway.url + '/') == 'already_configured'
    await hass.async_block_till_done()
    assert hass.config_entries.async_entries(DOMAIN) == [loaded_entry]
    assert loaded_entry.state is ConfigEntryState.LOADED


# Old gateways

async def test_old_gateway_hides_what_it_cannot_do(gateway, setup_wizard, connect):
    gateway.model = OldGateway
    gateway.restart(SPOTLIGHT)
    gateway.radio.pairing = [MAC]
    assert await connect() == 'menu'
    assert setup_wizard.buttons == ['scan', 'known_devices', 'finish']
    assert await setup_wizard.click('known_devices') == 'manage'
    assert setup_wizard.buttons == ['testing', 'bind', 'menu']
    assert await setup_wizard.click('testing') == 'verify_color'
    assert await setup_wizard.click('menu', 'scan') == 'scan'
    assert setup_wizard.buttons == ['scanning', 'menu']
    setup_wizard.spinners.clear()
    await add_found_lamp(setup_wizard)
    assert setup_wizard.buttons == ['finish', 'scan']
    assert await setup_wizard.click('finish') == 'created'
