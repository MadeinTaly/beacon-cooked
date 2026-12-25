"""Adding the integration from the Home Assistant UI."""
import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType

from conftest import BEACON_KEY, DOMAIN, GATEWAY_ID, KEY, TOKEN, Lamp, MockConfigEntry, OldGateway, unhex

MAC = 'DC:23:50:00:00:01'
USER = {'context': {'source': SOURCE_USER}}


@pytest.fixture
def connect(gateway, setup_wizard):
    """Open the wizard and send the address of the gateway."""
    async def send(**answers):
        result = await setup_wizard.start(DOMAIN, **USER)
        assert result['step_id'] == 'user'
        result = await setup_wizard.submit(connection_type='remote')
        assert result['step_id'] == 'remote'
        return await setup_wizard.submit(**{'gateway_url': gateway.url, 'token': TOKEN, **answers})
    return send


@pytest.fixture
def reach(setup_wizard):
    """Give an answer, or pick a menu entry, and check the next dialog."""
    async def go(step_id, choice=None, **answers):
        result = await (setup_wizard.choose(choice) if choice else setup_wizard.submit(**answers))
        assert (result.get('step_id'), result.get('errors') or {}) == (step_id, {})
        return result
    return go


async def scan_and_bind(reach, name):
    await reach('scan', 'scan')
    await reach('select_device')
    await reach('bind', device=MAC, name=name)
    await reach('test', only_target=True)
    await reach('verify', effect='blue')
    await reach('added', result='confirmed')


async def test_remote_onboarding(hass, gateway, setup_wizard, connect, reach, entity_id):
    gateway.radio.pairing = [MAC]
    assert (await connect())['step_id'] == 'menu'
    await scan_and_bind(reach, 'Kitchen')
    [lamp] = gateway.radio.bound
    assert lamp.shows == {'on': True, 'mode': 'color', 'hsv': (240, 100, 100)}

    result = await setup_wizard.submit(next='finish')
    assert result['type'] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = result['result']
    assert (entry.state, entry.unique_id) == (ConfigEntryState.LOADED, GATEWAY_ID)
    assert dict(entry.data) == {'connection_type': 'remote', 'gateway_url': gateway.url, 'token': TOKEN}
    state = hass.states.get(entity_id('dc2350000001'))
    assert (state.state, state.attributes['effect']) == ('on', 'Blue')
    assert state.attributes['friendly_name'] == 'Kitchen'
    assert state.attributes['capabilities_verified'] == ['color:blue']


P1 = {'name': 'Bulb', 'mac': 'dc-23-50-00-00-20', 'key': KEY}
P2 = {'name': 'Strip', 'local_key': KEY.encode().hex(), 'beacon_key': BEACON_KEY, 'node': '0x0007'}


async def test_add_p1_lamp_with_its_key(hass, gateway, setup_wizard, connect, reach, entity_id):
    lamp = Lamp(KEY.encode(), mac=unhex('DC:23:50:00:00:20'), counter=5000000)
    gateway.radio.lamps.append(lamp)
    await connect()
    await reach('add_key', 'add_key')
    await reach('add_p1', 'add_p1')
    await reach('answered', **P1, features=['color', 'brightness', 'color_temp'])
    await reach('test', 'test')
    await reach('verify', effect='green')
    assert lamp.shows == {'on': True, 'mode': 'color', 'hsv': (120, 100, 100)}
    await reach('added', result='confirmed')
    await setup_wizard.submit(next='finish')
    await hass.async_block_till_done()
    state = hass.states.get(entity_id('dc2350000020'))
    assert (state.state, state.attributes['friendly_name']) == ('on', 'Bulb')
    assert sorted(state.attributes['supported_color_modes']) == ['color_temp', 'hs']


async def test_add_p2_lamp_with_its_keys(hass, gateway, setup_wizard, connect, reach, entity_id):
    lamp = Lamp(KEY.encode(), node=7, beacon_key=BEACON_KEY.encode())
    gateway.radio.lamps.append(lamp)
    await connect()
    await reach('add_key', 'add_key')
    await reach('add_p2', 'add_p2')
    await reach('test', **P2, features=['brightness'])  # no color: tested by switching it
    await reach('verify', on=True)
    assert lamp.shows == {'on': True}
    await reach('added', result='confirmed')
    await setup_wizard.submit(next='finish')
    await hass.async_block_till_done()
    state = hass.states.get(entity_id('p2-0007-8001'))
    assert (state.state, state.attributes['friendly_name']) == ('on', 'Strip')
    assert state.attributes['supported_color_modes'] == ['brightness']


async def test_p1_lamp_out_of_range(setup_wizard, connect, reach):
    await connect()
    await reach('add_key', 'add_key')
    await reach('add_p1', 'add_p1')
    result = await reach('no_answer', **P1)
    assert {'check', 'test', 'add_p1', 'menu'} == set(result['menu_options'])
    await reach('no_answer', 'check')
    await reach('add_p1', 'add_p1')


@pytest.mark.parametrize(('step', 'answers', 'field', 'error'), [
    ('add_p1', {**P1, 'name': ' '}, 'name', 'invalid_name'),
    ('add_p1', {**P1, 'mac': 'DC:23:50'}, 'mac', 'invalid_mac'),
    ('add_p1', {**P1, 'key': 'short'}, 'key', 'invalid_key'),
    ('add_p2', {**P2, 'local_key': 'short'}, 'local_key', 'invalid_key'),
    ('add_p2', {**P2, 'beacon_key': 'à' * 16}, 'beacon_key', 'invalid_key'),
    ('add_p2', {**P2, 'node': '0'}, 'node', 'invalid_number'),
    ('add_p2', {**P2, 'source': 'abc'}, 'source', 'invalid_number'),
])
async def test_wrong_key_data_is_explained(gateway, setup_wizard, connect, reach, step, answers, field, error):
    await connect()
    await reach('add_key', 'add_key')
    await reach(step, step)
    result = await setup_wizard.submit(**answers)
    assert (result['step_id'], result['errors']) == (step, {field: error})
    assert len(gateway.config['lights']) == 2


async def test_empty_scan_is_not_a_dead_end(gateway, connect, reach):
    await connect()
    await reach('scan', 'scan')
    result = await reach('scan_empty')
    assert {'scan', 'add_key', 'menu'} == set(result['menu_options'])
    assert len(gateway.config['lights']) == 2
    gateway.radio.pairing = [MAC]
    await reach('scan', 'scan')
    await reach('select_device')


async def test_every_failure_can_be_repeated_or_left(gateway, connect, reach):
    async def fails(retry, **answers):
        gateway.radio.fail = True
        result = await reach('failed', **answers)
        assert set(result['menu_options']) == {retry, 'menu'}
        gateway.radio.fail = False
        await reach(retry, retry)

    gateway.radio.pairing = [MAC]
    await connect()
    await reach('scan', 'scan')
    await fails('scan')
    await reach('select_device')
    await reach('bind', device=MAC, name='Kitchen')
    await fails('bind', only_target=True)
    await reach('test', only_target=True)
    await fails('test', effect='red')
    await reach('verify', effect='red')
    await reach('test', result='another_color')
    await reach('verify', effect='green')
    assert gateway.radio.bound[0].shows['hsv'] == (120, 100, 100)
    await reach('bind', result='retry')
    assert gateway.config['lights'][-1]['association'] == 'unverified'
    await reach('test', only_target=True)
    await reach('verify', effect='red')
    gateway.stop()
    await reach('failed', result='confirmed')
    gateway.start()
    await reach('verify', 'verify')
    await reach('added', result='confirmed')
    await reach('menu', next='another')


async def test_binding_needs_the_other_lamps_off(gateway, setup_wizard, connect, reach):
    gateway.radio.pairing = [MAC]
    await connect()
    await reach('scan', 'scan')
    await reach('select_device')
    result = await setup_wizard.submit(device=MAC, name=' ')
    assert result['errors'] == {'name': 'invalid_name'}
    await reach('bind', device=MAC, name='Kitchen')
    result = await setup_wizard.submit(only_target=False)
    assert (result['step_id'], result['errors']) == ('bind', {'base': 'isolate_target'})
    assert gateway.radio.frames == []


@pytest.mark.parametrize('token', ['wrong-token', 'contraseña'])
async def test_wrong_token(gateway, setup_wizard, connect, token):
    result = await connect(token=token)
    assert (result['step_id'], result['errors']) == ('remote', {'base': 'invalid_auth'})
    result = await setup_wizard.submit(gateway_url=gateway.url, token=TOKEN)
    assert result['type'] is FlowResultType.MENU


async def test_unreachable_gateway(gateway, setup_wizard, connect):
    gateway.stop()
    result = await connect()
    assert (result['step_id'], result['errors']) == ('remote', {'base': 'cannot_connect'})
    gateway.start()
    result = await setup_wizard.submit(gateway_url=gateway.url, token=TOKEN)
    assert result['type'] is FlowResultType.MENU


async def test_gateway_without_its_adapter(gateway, connect):
    gateway.radio.fail = True
    assert (await connect())['errors'] == {'base': 'adapter_unavailable'}


@pytest.mark.parametrize('url', ['gateway.example', 'ftp://127.0.0.1', 'http://user:secret@127.0.0.1',
                                 'http://127.0.0.1:99999'])
async def test_invalid_gateway_address(connect, url):
    assert (await connect(gateway_url=url))['errors'] == {'base': 'invalid_gateway'}


@pytest.mark.parametrize('answer', [{'api_version': 2}, [], ['x'], {}])
async def test_address_of_another_service(gateway, connect, monkeypatch, answer):
    monkeypatch.setattr(gateway.server.gateway, 'info', lambda: answer)
    assert (await connect())['errors'] == {'base': 'invalid_gateway'}


async def test_duplicate_gateway(hass, gateway, loaded_entry, connect):
    result = await connect(gateway_url=gateway.url + '/')
    assert (result['type'], result['reason']) == (FlowResultType.ABORT, 'already_configured')
    await hass.async_block_till_done()
    assert hass.config_entries.async_entries(DOMAIN) == [loaded_entry]
    assert loaded_entry.state is ConfigEntryState.LOADED


async def test_old_gateway_hides_what_it_cannot_do(gateway, connect, reach):
    gateway.model = OldGateway
    gateway.restart()
    result = await connect()
    assert set(result['menu_options']) == {'scan', 'known_devices', 'finish'}
    result = await reach('known_devices', 'known_devices')
    assert result['data_schema'].schema['action'].config['options'] == ['test', 'bind']


async def test_local_onboarding(hass, local_radio, setup_wizard, reach, entity_id):
    local_radio.pairing = [MAC]
    await setup_wizard.start(DOMAIN, **USER)
    result = await setup_wizard.submit(connection_type='local')
    assert result['step_id'] == 'local'
    await reach('menu')
    await scan_and_bind(reach, 'Kitchen')
    [lamp] = local_radio.bound
    assert lamp.shows == {'on': True, 'mode': 'color', 'hsv': (240, 100, 100)}
    result = await setup_wizard.submit(next='finish')
    await hass.async_block_till_done()
    entry = result['result']
    assert entry.state is ConfigEntryState.LOADED
    light = entity_id('dc2350000001', gateway_id=entry.unique_id)
    await hass.services.async_call('light', 'turn_on', {'entity_id': light, 'hs_color': [30, 100]}, blocking=True)
    assert lamp.shows['hsv'] == (30, 100, 100)
    assert hass.states.get(light).attributes['effect'] == 'Orange'


async def test_local_adapter_unavailable(local_radio, setup_wizard):
    local_radio.fail = True
    await setup_wizard.start(DOMAIN, **USER)
    await setup_wizard.submit(connection_type='local')
    result = await setup_wizard.submit()
    assert (result['step_id'], result['errors']) == ('local', {'base': 'local_unavailable'})


async def test_adapter_files_still_used_by_a_moved_entry(hass, local_radio, setup_wizard):
    entry = MockConfigEntry(domain=DOMAIN, unique_id='local-test',
                            data={'connection_type': 'local', 'adapter': 'hci1', 'storage': 'hci0'})
    entry.add_to_hass(hass)
    await setup_wizard.start(DOMAIN, **USER)
    await setup_wizard.submit(connection_type='local')
    result = await setup_wizard.submit(adapter='hci0')
    assert (result['type'], result['reason']) == (FlowResultType.ABORT, 'already_configured')
    assert entry.data['adapter'] == 'hci1'
