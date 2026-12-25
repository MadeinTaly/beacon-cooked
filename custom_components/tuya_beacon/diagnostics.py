"""Diagnostics without addresses, credentials or keys."""
from homeassistant.components.diagnostics import async_redact_data

# Lamp ids and discovered names are built from the MAC address.
TO_REDACT = {'token', 'gateway_url', 'gateway_id', 'mac', 'id', 'discovered',
             'key', 'local_key', 'beacon_key', 'sender', 'salt'}


async def async_get_config_entry_diagnostics(hass, entry):
    coordinator = getattr(entry, 'runtime_data', None)
    return async_redact_data({'entry': dict(entry.data),
                              'last_update_success': coordinator and coordinator.last_update_success,
                              'gateway': coordinator and coordinator.data}, TO_REDACT)
