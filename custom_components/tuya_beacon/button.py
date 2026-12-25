"""Explicitly bind a virtual remote during the lamp's binding window."""
from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from .const import is_remote
from .entity import BeaconEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    async_add_entities(BeaconPairButton(coordinator, lamp) for lamp in coordinator.data['lights']
                       if lamp.get('association') != 'unverified' and is_remote(lamp))


class BeaconPairButton(BeaconEntity, ButtonEntity):
    _attr_translation_key = 'pair_remote'
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = 'mdi:bluetooth-connect'

    def __init__(self, coordinator, lamp):
        super().__init__(coordinator, lamp)
        self._attr_unique_id += '_pair'

    async def async_press(self):
        await self._send({'seconds': 15}, pair=True)
