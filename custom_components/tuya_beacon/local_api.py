"""Direct local USB Bluetooth control without an external gateway process."""
import asyncio
import json
import re
import time
import uuid
from pathlib import Path
from .beacon.controller import Gateway, Radio, atomic_json
from .beacon.discovery import candidate
from .const import GatewayError


class LocalAPI:
    def __init__(self, hass, gateway):
        self.hass, self.gateway = hass, gateway

    async def _run(self, method, *args):
        try:
            return await self.hass.async_add_executor_job(method, *args)
        except (OSError, RuntimeError, ValueError, KeyError) as error:
            text = error.args[0] if isinstance(error, KeyError) and error.args else error
            raise GatewayError(str(text) or 'Local Bluetooth operation failed') from error

    async def info(self):
        await self._run(self.gateway.radio.probe)
        return await self._run(self.gateway.info)

    async def discover(self):
        if 'bluetooth' not in self.hass.config.components:
            return await self._run(self.gateway.discover, 8)
        from homeassistant.components import bluetooth
        from homeassistant.core import callback
        if not bluetooth.async_scanner_count(self.hass, connectable=False):
            return await self._run(self.gateway.discover, 8)
        found = {}
        started = time.monotonic()

        @callback
        def discovered(info, change):
            if info.time < started:  # Replayed from Home Assistant's cache.
                return
            data = info.manufacturer_data.get(0xd007)
            if data is None or len(data) != 27:
                return
            try:
                address = bytes.fromhex(info.address.replace(':', ''))
            except ValueError:
                return
            item = candidate(address, bytes([30, 0xff, 7, 0xd0]) + data, info.rssi)
            if item:
                found[item['mac']] = item

        cancel = bluetooth.async_register_callback(self.hass, discovered,
                   {'manufacturer_id': 0xd007, 'connectable': False}, bluetooth.BluetoothScanningMode.ACTIVE)
        try:
            await asyncio.sleep(8)
        finally:
            cancel()
        def store():
            with self.gateway.data:
                self.gateway.discovered = sorted(found.values(), key=lambda x: x['rssi'], reverse=True)
                self.gateway.discovered_at = time.monotonic()
                return {'devices': self.gateway.discovered}
        return await self._run(store)

    async def command(self, light_id, body, pair=False):
        return await self._run(self.gateway.execute, light_id, body, pair)

    async def enroll(self, body):
        return await self._run(self.gateway.enroll, body)

    async def confirm(self, light_id, confirmed, effect=None):
        body = {'confirmed': confirmed}
        if effect is not None:
            body['effect'] = effect
        return await self._run(self.gateway.confirm, light_id, body)

    async def update(self, light_id, body):
        return await self._run(self.gateway.update, light_id, body)

    async def remove(self, light_id):
        return await self._run(self.gateway.remove, light_id)

    async def check(self, light_id):
        return await self._run(self.gateway.check, light_id)


def _create_local(hass, adapter, storage):
    root = Path(hass.config.path('.storage', 'beacon_cooked'))
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    config_path = root / f'{storage}-config.json'
    try:
        config = json.loads(config_path.read_text()) if config_path.exists() else {
            'gateway_id': 'local-' + uuid.uuid4().hex, 'lights': []}
    except ValueError as error:
        raise ValueError(f'{config_path} is corrupt; restore it from a backup') from error
    config['adapter'] = adapter
    gateway = Gateway(config, root / f'{storage}-state.json', config_path=config_path)
    gateway.radio.probe()
    atomic_json(config_path, config)
    return LocalAPI(hass, gateway)


def _switch_adapter(gateway, adapter):
    radio = Radio(adapter)
    radio.probe()
    with gateway.lock, gateway.data:
        gateway.radio = radio
        gateway.config['adapter'] = adapter
        atomic_json(gateway.config_path, gateway.config)


async def get_local_api(hass, adapter, storage=None):
    """storage names the files holding identity and counters; it outlives an adapter change."""
    storage = storage or adapter
    if not all(re.fullmatch(r'hci\d+', x) for x in (adapter, storage)):
        raise ValueError('Invalid adapter')
    state = hass.data.setdefault('beacon_cooked_local', {'lock': asyncio.Lock(), 'apis': {}})
    async with state['lock']:
        api = state['apis'].get(storage)
        try:
            if api is None:
                api = state['apis'][storage] = await hass.async_add_executor_job(_create_local, hass, adapter, storage)
            elif api.gateway.config['adapter'] != adapter:
                await hass.async_add_executor_job(_switch_adapter, api.gateway, adapter)
        except (OSError, RuntimeError, AttributeError) as error:
            raise GatewayError(f'Local USB Bluetooth is not accessible: {error}') from error
        return api
