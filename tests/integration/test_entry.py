"""Life of a configured gateway: outages, credentials, lamps that come and go."""
import json
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util.dt import utcnow

from conftest import BULB, DOMAIN, GATEWAY_ID, SPOTLIGHT, STRIP, TOKEN, UNVERIFIED, MockConfigEntry, physical_lamp

try:
    from pytest_homeassistant.common import async_fire_time_changed
    from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
except ImportError:  # Home Assistant before 2026.12
    from pytest_homeassistant_custom_component.common import async_fire_time_changed
    from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry


async def minutes_pass(hass, minutes=1):
    async_fire_time_changed(hass, utcnow() + timedelta(minutes=minutes))
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_only_verified_lamps_are_exposed(hass, loaded_entry, entity_id):
    entities = er.async_entries_for_config_entry(er.async_get(hass), loaded_entry.entry_id)
    assert {x.entity_id for x in entities} == {'light.spotlight', 'button.spotlight_bind_virtual_remote'}
    assert entity_id('hallway') is None


async def test_setup_recovers_when_gateway_comes_up(hass, gateway, entry):
    gateway.stop()
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    gateway.start()
    await minutes_pass(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get('light.spotlight').state == 'unknown'


async def test_setup_waits_for_the_bluetooth_adapter(hass, gateway, entry):
    gateway.radio.fail = True
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_outage_after_setup(hass, gateway, loaded_entry):
    gateway.stop()
    await minutes_pass(hass)
    for entity in ('light.spotlight', 'button.spotlight_bind_virtual_remote'):
        assert hass.states.get(entity).state == 'unavailable'
    gateway.start()
    await minutes_pass(hass, 2)
    assert hass.states.get('light.spotlight').state == 'unknown'


async def test_unload_and_reload(hass, loaded_entry):
    await hass.services.async_call('light', 'turn_on', {'entity_id': 'light.spotlight', 'effect': 'Cyan'},
                                   blocking=True)
    assert await hass.config_entries.async_unload(loaded_entry.entry_id)
    assert loaded_entry.state is ConfigEntryState.NOT_LOADED
    assert hass.states.get('light.spotlight').state == 'unavailable'
    assert await hass.config_entries.async_setup(loaded_entry.entry_id)
    assert await hass.config_entries.async_reload(loaded_entry.entry_id)
    state = hass.states.get('light.spotlight')
    assert (state.state, state.attributes['effect']) == ('on', 'Cyan')
    assert len(er.async_entries_for_config_entry(er.async_get(hass), loaded_entry.entry_id)) == 2


@pytest.mark.parametrize('title', ['Tuya Beacon', 'Beacon Cooked'])
async def test_installation_from_v0_3_1_is_unchanged(hass, gateway, title):
    entry = MockConfigEntry(domain=DOMAIN, title=title, unique_id=GATEWAY_ID, version=1,
                            data={'gateway_url': gateway.url, 'token': TOKEN}, options={'revision': 2})
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    unique_ids = {'light': 'test-host_spotlight', 'button': 'test-host_spotlight_pair'}
    before = {domain: registry.async_get_or_create(domain, DOMAIN, unique_id, config_entry=entry,
                                                   suggested_object_id='renamed_by_user').entity_id
              for domain, unique_id in unique_ids.items()}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert {x.domain: (x.unique_id, x.entity_id) for x in entities} == {
        domain: (unique_ids[domain], before[domain]) for domain in unique_ids}
    assert hass.states.get(before['light']).state == 'unknown'


async def test_state_saved_by_v0_3_1_is_kept(hass, gateway, entry):
    gateway.stop()
    (gateway.path / 'state.json').write_text(json.dumps(
        {'spotlight': {'counter': 30000, 'state': {'on': True, 'effect': 'Purple'}}}))
    gateway.radio.lamps[0].counter = 29999
    gateway.start()
    assert await hass.config_entries.async_setup(entry.entry_id)
    state = hass.states.get('light.spotlight')
    assert (state.state, state.attributes['effect'], state.attributes['hs_color']) == ('on', 'Purple', (270, 100))
    await hass.services.async_call('light', 'turn_off', {'entity_id': 'light.spotlight'}, blocking=True)
    assert gateway.radio.lamps[0].shows == {'on': False}


async def test_lamps_changed_on_the_gateway(hass, gateway, loaded_entry, entity_id):
    gateway.restart({**SPOTLIGHT, 'name': 'Desk'}, STRIP)
    await minutes_pass(hass)
    assert hass.states.get('light.spotlight').attributes['friendly_name'] == 'Desk'
    assert hass.states.get(entity_id(STRIP['id'])).state == 'unknown'
    gateway.restart(STRIP)
    await minutes_pass(hass, 2)
    state = hass.states.get('light.spotlight')
    assert state is None or state.state == 'unavailable'
    assert hass.states.get(entity_id(STRIP['id'])).state == 'unknown'


async def test_changed_token_asks_for_the_new_one(hass, gateway, loaded_entry, setup_wizard):
    gateway.restart(token='another-secret')
    await minutes_pass(hass)
    [flow] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow['context']['source'] == SOURCE_REAUTH
    assert await setup_wizard.resume(flow['flow_id']) == 'reauth_confirm'
    await setup_wizard.fill(token='wrong')
    assert setup_wizard.errors == {'base': 'invalid_auth'}
    assert await setup_wizard.fill(token='another-secret') == 'reauth_successful'
    await hass.async_block_till_done()
    assert loaded_entry.data == {'connection_type': 'remote', 'gateway_url': gateway.url, 'token': 'another-secret'}
    assert loaded_entry.state is ConfigEntryState.LOADED


def reconfigure(entry):
    return {'context': {'source': SOURCE_RECONFIGURE, 'entry_id': entry.entry_id}}


async def test_gateway_moved_to_another_address(hass, gateway, loaded_entry, setup_wizard):
    gateway.stop()
    gateway.port = 0
    gateway.start()
    assert await setup_wizard.open(DOMAIN, **reconfigure(loaded_entry)) == 'remote'
    await setup_wizard.fill(gateway_url='http://127.0.0.1:1', token=TOKEN)
    assert setup_wizard.errors == {'base': 'cannot_connect'}
    assert await setup_wizard.fill(gateway_url=gateway.url, token=TOKEN) == 'reconfigure_successful'
    await hass.async_block_till_done()
    assert loaded_entry.data['gateway_url'] == gateway.url
    assert loaded_entry.state is ConfigEntryState.LOADED


async def test_reconfiguring_to_another_gateway_is_refused(gateway, loaded_entry, setup_wizard):
    data = dict(loaded_entry.data)
    gateway.restart(gateway_id='another-host')
    await setup_wizard.open(DOMAIN, **reconfigure(loaded_entry))
    assert await setup_wizard.fill(gateway_url=gateway.url, token=TOKEN) == 'wrong_gateway'
    assert loaded_entry.data == data


@pytest.fixture
async def local_entry(hass, local_radio):
    """An adapter in use since v0.3.1."""
    storage = Path(hass.config.path('.storage', 'beacon_cooked'))
    storage.mkdir(parents=True)
    (storage / 'hci0-config.json').write_text(json.dumps(
        {'gateway_id': 'local-1234', 'adapter': 'hci0', 'lights': [SPOTLIGHT]}))
    (storage / 'hci0-state.json').write_text(json.dumps(
        {'spotlight': {'counter': 30000, 'state': {'on': False}}}))
    lamp = physical_lamp(SPOTLIGHT)
    lamp.counter = 29999
    local_radio.lamps.append(lamp)
    entry = MockConfigEntry(domain=DOMAIN, title='Beacon Cooked', unique_id='local-1234',
                            data={'connection_type': 'local', 'adapter': 'hci0'})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    return entry


async def test_local_installation_from_v0_3_1_is_unchanged(hass, local_radio, local_entry):
    assert er.async_get(hass).async_get('light.spotlight').unique_id == 'local-1234_spotlight'
    assert hass.states.get('light.spotlight').state == 'off'
    await hass.services.async_call('light', 'turn_on', {'entity_id': 'light.spotlight'}, blocking=True)
    assert local_radio.lamps[0].shows == {'on': True}


@pytest.mark.parametrize('adapter', ['hci0', 'hci1'])
async def test_local_adapter_can_be_changed(hass, local_radio, local_entry, adapters, setup_wizard, adapter):
    adapters['hci1'] = 'New dongle (hci1)'
    assert await setup_wizard.open(DOMAIN, **reconfigure(local_entry)) == 'local'
    assert setup_wizard.choices('adapter') == adapters
    assert await setup_wizard.fill(adapter=adapter) == 'reconfigure_successful'
    await hass.async_block_till_done()
    assert (local_entry.state, local_entry.unique_id) == (ConfigEntryState.LOADED, 'local-1234')
    assert local_entry.data['adapter'] == adapter
    # Same identity and counters: the lamp still obeys and its entity is the same.
    await hass.services.async_call('light', 'turn_on', {'entity_id': 'light.spotlight'}, blocking=True)
    assert local_radio.lamps[0].shows == {'on': True}


async def test_local_reconfigure_without_a_working_adapter(local_radio, local_entry, adapters, setup_wizard):
    data = dict(local_entry.data)
    dongle = dict(adapters)
    adapters.clear()
    assert await setup_wizard.open(DOMAIN, **reconfigure(local_entry)) == 'no_adapter'
    assert setup_wizard.buttons == ['local']
    adapters.update(dongle)
    assert await setup_wizard.click('local') == 'local'
    local_radio.fail = True
    assert await setup_wizard.fill(adapter='hci0') == 'adapter_blocked'
    assert setup_wizard.buttons == ['local']
    assert local_entry.data == data


async def test_deleting_a_device_removes_the_lamp_from_the_gateway(hass, hass_ws_client, gateway, loaded_entry):
    assert await async_setup_component(hass, 'config', {})
    device_id = er.async_get(hass).async_get('light.spotlight').device_id
    reply = await (await hass_ws_client(hass)).remove_device(device_id)
    assert reply['success']
    assert [x['id'] for x in gateway.config['lights']] == ['hallway']
    await minutes_pass(hass)
    assert hass.states.async_all('light') == []


async def test_diagnostics_hide_addresses_and_secrets(hass, hass_client, gateway, entry):
    gateway.radio.pairing = ['DC:23:50:00:00:77']
    gateway.restart(SPOTLIGHT, UNVERIFIED, BULB, STRIP)
    gateway.server.gateway.discover(1)
    assert await hass.config_entries.async_setup(entry.entry_id)
    text = json.dumps(await get_diagnostics_for_config_entry(hass, hass_client, entry)).lower()
    assert 'color_temp' in text or 'features' in text
    secrets = [TOKEN, gateway.url, str(gateway.port), GATEWAY_ID, 'dc:23:50', 'dc2350', '000077']
    for lamp in (SPOTLIGHT, UNVERIFIED, BULB, STRIP):
        secrets += [lamp[x] for x in ('sender', 'salt', 'key', 'local_key', 'beacon_key') if x in lamp]
    assert [x for x in secrets if x.lower() in text] == []
