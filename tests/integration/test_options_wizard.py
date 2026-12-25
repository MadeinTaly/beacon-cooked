"""Managing lamps from the options of an existing entry."""
import pytest

from conftest import BULB, DOMAIN, SPOTLIGHT, STRIP, MockConfigEntry, OldGateway


@pytest.fixture
def manage(loaded_entry, options_wizard):
    """Open the page of one of the lamps."""
    async def choose(light_id):
        assert await options_wizard.open(loaded_entry.entry_id) == 'menu'
        assert await options_wizard.click('known_devices') == 'known_devices'
        assert await options_wizard.fill(device=light_id) == 'manage'
    return choose


async def test_add_lamp(hass, gateway, loaded_entry, options_wizard, entity_id):
    gateway.radio.pairing = ['DC:23:50:00:00:01']
    await options_wizard.open(loaded_entry.entry_id)
    assert await options_wizard.click('scan', 'scanning') == 'select_device'
    assert await options_wizard.fill(device='DC:23:50:00:00:01', name='Kitchen') == 'bind'
    assert await options_wizard.click('binding', 'confirmed', 'finish') == 'created'
    assert gateway.radio.bound[0].shows['hsv'] == (240, 100, 100)
    assert hass.states.get(entity_id('dc2350000001')).attributes['effect'] == 'Blue'
    assert hass.states.get('light.spotlight').state == 'unknown'


async def test_draft_lamp_can_be_completed(hass, manage, options_wizard, entity_id):
    await manage('hallway')
    assert await options_wizard.click('bind', 'binding', 'confirmed') == 'added'
    assert await options_wizard.click('finish') == 'created'
    assert hass.states.get(entity_id('hallway')).state == 'on'


async def test_draft_lamps_are_marked(loaded_entry, options_wizard):
    await options_wizard.open(loaded_entry.entry_id)
    assert options_wizard.result['description_placeholders'] == {'lights': 'Spotlight'}
    await options_wizard.click('known_devices')
    assert options_wizard.choices('device') == {'spotlight': 'Spotlight', 'hallway': '⚠ Hallway'}


async def test_lamp_that_did_not_react_stays_hidden(manage, options_wizard, entity_id):
    await manage('hallway')
    assert await options_wizard.click('bind', 'binding', 'menu', 'finish') == 'created'
    assert entity_id('hallway') is None


async def test_known_lamp_can_be_tested_without_binding(gateway, manage, options_wizard):
    await manage('spotlight')
    assert await options_wizard.click('testing') == 'verify_color'
    [lamp] = gateway.radio.lamps
    assert lamp.shows == {'on': True, 'mode': 'color', 'hsv': (240, 100, 100)}
    assert gateway.radio.bound == []


async def test_only_lamp_needs_no_choice(gateway, loaded_entry, options_wizard):
    gateway.restart(SPOTLIGHT)
    await options_wizard.open(loaded_entry.entry_id)
    assert await options_wizard.click('known_devices') == 'manage'
    assert options_wizard.buttons == ['testing', 'bind', 'white_testing', 'features', 'rename', 'remove', 'menu']


@pytest.mark.parametrize('record', [BULB, STRIP], ids=['p1_key', 'p2'])
async def test_lamps_with_a_key_cannot_be_bound(gateway, loaded_entry, options_wizard, record):
    gateway.restart(record)
    await options_wizard.open(loaded_entry.entry_id)
    await options_wizard.click('known_devices')
    assert options_wizard.buttons == ['testing', 'features', 'rename', 'remove', 'menu']


async def test_white_light_is_added(hass, manage, options_wizard):
    await manage('spotlight')
    assert await options_wizard.click('white_testing', 'white_confirmed', 'finish') == 'created'
    modes = hass.states.get('light.spotlight').attributes['supported_color_modes']
    assert sorted(modes) == ['hs', 'white']


async def test_change_features(hass, manage, options_wizard):
    assert hass.states.get('light.spotlight').attributes['supported_color_modes'] == ['hs']
    await manage('spotlight')
    assert await options_wizard.click('features') == 'features'
    assert await options_wizard.fill(features=['color', 'brightness', 'color_temp']) == 'manage'
    assert await options_wizard.click('menu', 'finish') == 'created'
    modes = hass.states.get('light.spotlight').attributes['supported_color_modes']
    assert sorted(modes) == ['color_temp', 'hs']


async def test_rename_lamp(hass, manage, options_wizard):
    await manage('spotlight')
    assert await options_wizard.click('rename') == 'rename'
    assert await options_wizard.fill(name=' ') == 'rename'
    assert options_wizard.errors == {'name': 'invalid_name'}
    assert await options_wizard.fill(name='Desk') == 'manage'
    assert await options_wizard.click('menu', 'finish') == 'created'
    assert hass.states.get('light.spotlight').attributes['friendly_name'] == 'Desk'


async def test_remove_lamp(hass, gateway, manage, options_wizard, entity_id):
    await manage('spotlight')
    assert await options_wizard.click('remove') == 'remove'
    assert await options_wizard.click('manage') == 'manage'
    assert len(gateway.config['lights']) == 2
    assert await options_wizard.click('remove', 'removed') == 'menu'
    assert [x['id'] for x in gateway.config['lights']] == ['hallway']
    assert await options_wizard.click('finish') == 'created'
    assert hass.states.get('light.spotlight') is None
    assert (entity_id('spotlight'), entity_id('spotlight', 'button')) == (None, None)


async def test_removing_the_last_lamp_leads_to_the_search(gateway, loaded_entry, options_wizard):
    gateway.restart(SPOTLIGHT)
    await options_wizard.open(loaded_entry.entry_id)
    assert await options_wizard.click('known_devices', 'remove', 'removed') == 'scan'
    assert options_wizard.buttons == ['scanning', 'add_key', 'finish']


async def test_old_gateway_only_tests_and_binds(hass, gateway, entry, options_wizard):
    gateway.model = OldGateway
    gateway.restart(SPOTLIGHT)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await options_wizard.open(entry.entry_id)
    assert options_wizard.buttons == ['scan', 'known_devices', 'finish']
    await options_wizard.click('known_devices')
    assert options_wizard.buttons == ['testing', 'bind', 'menu']


async def test_gateway_offline(gateway, loaded_entry, options_wizard):
    gateway.stop()
    assert await options_wizard.open(loaded_entry.entry_id) == 'cannot_connect'


async def test_local_adapter_unplugged(hass, local_radio, options_wizard):
    local_radio.fail = True
    entry = MockConfigEntry(domain=DOMAIN, data={'connection_type': 'local', 'adapter': 'hci0'})
    entry.add_to_hass(hass)
    assert await options_wizard.open(entry.entry_id) == 'cannot_connect'
