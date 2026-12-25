"""Managing lamps from the options of an existing entry."""
import pytest
from homeassistant.data_entry_flow import FlowResultType

from conftest import BULB, DOMAIN, SPOTLIGHT, MockConfigEntry, OldGateway


@pytest.fixture
def manage(hass, loaded_entry, options_wizard):
    """Open the options and choose what to do with an existing lamp."""
    async def choose(light_id, action):
        await options_wizard.start(loaded_entry.entry_id)
        result = await options_wizard.choose('known_devices')
        assert result['step_id'] == 'known_devices'
        return await options_wizard.submit(device=light_id, action=action)
    return choose


@pytest.fixture
def finish(hass, options_wizard):
    async def close():
        result = await options_wizard.choose('finish')
        assert result['type'] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
    return close


async def test_add_lamp(hass, gateway, loaded_entry, options_wizard, entity_id):
    gateway.radio.pairing = ['DC:23:50:00:00:01']
    await options_wizard.start(loaded_entry.entry_id)
    await options_wizard.choose('scan')
    await options_wizard.submit()
    await options_wizard.submit(device='DC:23:50:00:00:01', name='Kitchen')
    await options_wizard.submit(only_target=True)
    await options_wizard.submit(effect='purple')
    result = await options_wizard.submit(result='confirmed')
    assert result['step_id'] == 'added'
    await options_wizard.submit(next='finish')
    await hass.async_block_till_done()
    assert gateway.radio.bound[0].shows['hsv'] == (270, 100, 100)
    assert hass.states.get(entity_id('dc2350000001')).attributes['effect'] == 'Purple'
    assert hass.states.get('light.spotlight').state == 'unknown'


async def test_confirming_an_unverified_lamp_exposes_it(hass, manage, options_wizard, entity_id):
    result = await manage('hallway', 'bind')
    assert result['step_id'] == 'bind'
    await options_wizard.submit(only_target=True)
    await options_wizard.submit(effect='red')
    await options_wizard.submit(result='confirmed')
    await options_wizard.submit(next='finish')
    await hass.async_block_till_done()
    assert hass.states.get(entity_id('hallway')).state == 'on'


async def test_lamp_that_did_not_react_stays_hidden(manage, finish, options_wizard, entity_id):
    await manage('hallway', 'bind')
    await options_wizard.submit(only_target=True)
    await options_wizard.submit(effect='red')
    result = await options_wizard.submit(result='cancel')
    assert result['step_id'] == 'menu'
    await finish()
    assert entity_id('hallway') is None


async def test_known_lamp_can_be_tested_without_binding(gateway, manage, options_wizard):
    await manage('spotlight', 'test')
    result = await options_wizard.submit(effect='green')
    assert result['step_id'] == 'verify'
    [lamp] = gateway.radio.lamps
    assert lamp.shows == {'on': True, 'mode': 'color', 'hsv': (120, 100, 100)}


async def test_change_features(hass, manage, finish, options_wizard):
    assert hass.states.get('light.spotlight').attributes['supported_color_modes'] == ['hs']
    result = await manage('spotlight', 'features')
    assert result['step_id'] == 'features'
    result = await options_wizard.submit(features=['color', 'brightness', 'color_temp'])
    assert result['step_id'] == 'menu'
    await finish()
    modes = hass.states.get('light.spotlight').attributes['supported_color_modes']
    assert sorted(modes) == ['color_temp', 'hs']


async def test_rename_lamp(hass, manage, finish, options_wizard):
    await manage('spotlight', 'rename')
    result = await options_wizard.submit(name=' ')
    assert result['errors'] == {'name': 'invalid_name'}
    result = await options_wizard.submit(name='Desk')
    assert result['step_id'] == 'menu'
    await finish()
    assert hass.states.get('light.spotlight').attributes['friendly_name'] == 'Desk'


async def test_remove_lamp(hass, gateway, manage, finish, options_wizard, entity_id):
    result = await manage('spotlight', 'remove')
    assert result['step_id'] == 'remove'
    result = await options_wizard.submit(confirm=False)
    assert (result['step_id'], len(gateway.config['lights'])) == ('menu', 2)
    await options_wizard.choose('known_devices')
    await options_wizard.submit(device='spotlight', action='remove')
    result = await options_wizard.submit(confirm=True)
    assert result['step_id'] == 'menu'
    await finish()
    assert [x['id'] for x in gateway.config['lights']] == ['hallway']
    assert hass.states.get('light.spotlight') is None
    assert (entity_id('spotlight'), entity_id('spotlight', 'button')) == (None, None)


async def test_scanning_a_lamp_added_with_its_key_skips_binding(gateway, loaded_entry, options_wizard):
    gateway.restart(BULB)
    gateway.radio.pairing = [BULB['mac']]
    await options_wizard.start(loaded_entry.entry_id)
    await options_wizard.choose('scan')
    await options_wizard.submit()
    result = await options_wizard.submit(device=BULB['mac'], name='Again')
    assert result['step_id'] == 'test'


async def test_old_gateway_only_tests_and_binds(gateway, entry, hass, options_wizard):
    gateway.model = OldGateway
    gateway.restart(SPOTLIGHT)
    assert await hass.config_entries.async_setup(entry.entry_id)
    result = await options_wizard.start(entry.entry_id)
    assert set(result['menu_options']) == {'scan', 'known_devices', 'finish'}
    result = await options_wizard.choose('known_devices')
    assert result['data_schema'].schema['action'].config['options'] == ['test', 'bind']


async def test_gateway_offline(gateway, loaded_entry, options_wizard):
    gateway.stop()
    result = await options_wizard.start(loaded_entry.entry_id)
    assert (result['type'], result['reason']) == (FlowResultType.ABORT, 'cannot_connect')


async def test_local_adapter_unplugged(hass, local_radio, options_wizard):
    local_radio.fail = True
    entry = MockConfigEntry(domain=DOMAIN, data={'connection_type': 'local', 'adapter': 'hci0'})
    entry.add_to_hass(hass)
    result = await options_wizard.start(entry.entry_id)
    assert (result['type'], result['reason']) == (FlowResultType.ABORT, 'cannot_connect')
