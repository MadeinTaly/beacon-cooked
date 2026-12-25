"""Shared base for the entities of one Beacon lamp."""
from aiohttp import ClientError
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from .const import DOMAIN


class BeaconEntity(CoordinatorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, lamp):
        super().__init__(coordinator)
        self.light_id = lamp['id']
        self._attr_unique_id = f"{coordinator.data['gateway_id']}_{self.light_id}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, self._attr_unique_id)}, name=lamp['name'],
                                            manufacturer='Tuya compatible',
                                            model=lamp.get('model', 'Beacon virtual remote group'))

    @property
    def lamp(self):
        return next((x for x in self.coordinator.data['lights'] if x['id'] == self.light_id), {})

    @property
    def available(self):
        return super().available and bool(self.lamp)

    async def _send(self, body, pair=False):
        try:
            return await self.coordinator.api.command(self.light_id, body, pair=pair)
        except (ClientError, TimeoutError, ValueError) as error:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key='command_failed',
                                     translation_placeholders={'error': str(error) or type(error).__name__}) from error
