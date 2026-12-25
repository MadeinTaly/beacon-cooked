"""Tuya Beacon control through a network Bluetooth gateway."""
from datetime import timedelta
import logging
from aiohttp import ClientError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from .api import get_api
from .const import DOMAIN

PLATFORMS = [Platform.LIGHT, Platform.BUTTON]


def layout(data):
    """What entities are built from: a change needs a reload."""
    return [(x['id'], x['name'], x.get('association'), x.get('features')) for x in data['lights']]


def unreachable(error):
    return {'translation_domain': DOMAIN, 'translation_key': 'cannot_connect',
            'translation_placeholders': {'error': str(error) or type(error).__name__}}


class BeaconCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry, api):
        super().__init__(hass, logging.getLogger(__name__), name='Tuya Beacon',
                         config_entry=entry, update_interval=timedelta(seconds=15))
        self.api = api

    async def _async_update_data(self):
        try:
            data = await self.api.info()
        except (ClientError, TimeoutError, ValueError) as error:
            if getattr(error, 'status', None) == 401:
                raise ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key='invalid_auth') from error
            raise UpdateFailed(**unreachable(error)) from error
        if self.data and layout(data) != layout(self.data):
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
        return data


async def async_setup_entry(hass, entry):
    if entry.title == 'Tuya Beacon':
        hass.config_entries.async_update_entry(entry, title='Beacon Cooked')
    try:
        api = await get_api(hass, entry.data)
    except (ClientError, TimeoutError, ValueError) as error:
        raise ConfigEntryNotReady(**unreachable(error)) from error
    coordinator = BeaconCoordinator(hass, entry, api)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass, entry):
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(hass, entry, device):
    """Deleting the device of a lamp still on the gateway removes it there too."""
    if entry.state is not ConfigEntryState.LOADED:
        return False
    coordinator = entry.runtime_data
    unique_ids = {identifier[1] for identifier in device.identifiers if identifier[0] == DOMAIN}
    lamp = next((x for x in coordinator.data['lights']
                 if f"{coordinator.data['gateway_id']}_{x['id']}" in unique_ids), None)
    if lamp is None:
        return True
    if coordinator.data.get('api_level', 1) < 2:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key='remove_unsupported')
    try:
        await coordinator.api.remove(lamp['id'])
    except (ClientError, TimeoutError, ValueError) as error:
        raise HomeAssistantError(**unreachable(error)) from error
    return True
