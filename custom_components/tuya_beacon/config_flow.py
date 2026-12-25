"""Discover, bind and physically verify Beacon lights from Home Assistant."""
from pathlib import Path
import re
from urllib.parse import urlsplit
import voluptuous as vol
from aiohttp import ClientError
from homeassistant import config_entries
from homeassistant.helpers import device_registry as dr, selector
from .api import get_api
from .beacon.controller import COLORS
from .const import CONF_GATEWAY_URL, CONF_TOKEN, DOMAIN, FEATURES, is_remote

ERRORS = (ClientError, TimeoutError, ValueError, KeyError)
SECRET = selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))
KEYS = ('key', 'local_key', 'beacon_key')


def choices(key, values, multiple=False):
    return selector.SelectSelector(selector.SelectSelectorConfig(options=values, translation_key=key, multiple=multiple))


def clean_name(value):
    value = value.strip()
    if not 1 <= len(value) <= 80:
        raise ValueError
    return value


def clean_mac(value):
    value = re.sub(r'[:\-\s]', '', value).upper()
    if not re.fullmatch(r'[0-9A-F]{12}', value):
        raise ValueError
    return ':'.join(value[i:i + 2] for i in range(0, 12, 2))


def clean_key(value):
    value = value.strip()
    if not re.fullmatch(r'[!-~]{16}|[0-9a-fA-F]{32}', value):
        raise ValueError
    return value


def clean_number(value):
    value = int(value.strip(), 0)
    if not 1 <= value <= 0xffff:
        raise ValueError
    return value


CLEANERS = {'name': (clean_name, 'invalid_name'), 'mac': (clean_mac, 'invalid_mac'),
            'node': (clean_number, 'invalid_number'), 'source': (clean_number, 'invalid_number'),
            **{key: (clean_key, 'invalid_key') for key in KEYS}}


def clean(user_input):
    """Return the normalised fields and the error of each wrong one."""
    body, errors = dict(user_input), {}
    for field in body.keys() & CLEANERS.keys():
        cleaner, error = CLEANERS[field]
        try:
            body[field] = cleaner(body[field])
        except ValueError:
            errors[field] = error
    return body, errors


class DeviceWizard:
    """Shared setup and options wizard; never equate transmission with binding."""
    _api_level = 1
    _gateway_id = None
    _devices = ()
    _retry = 'menu'
    _error = ''

    async def async_step_menu(self, user_input=None):
        keys = ['add_key'] if self._api_level >= 2 else []
        return self.async_show_menu(step_id='menu', menu_options=['scan', *keys, 'known_devices', 'finish'])

    async def _fail(self, step, error):
        """Offer to repeat a step or leave it, so an error never costs the whole flow."""
        self._retry, self._error = step, str(error) or type(error).__name__
        return await self.async_step_failed()

    async def async_step_failed(self, user_input=None):
        return self.async_show_menu(step_id='failed', menu_options=[self._retry, 'menu'],
                                    description_placeholders={'error': self._error})

    async def async_step_scan(self, user_input=None):
        if user_input is None:
            return self.async_show_form(step_id='scan', data_schema=vol.Schema({}))
        try:
            self._devices = (await self._api.discover())['devices']
        except ERRORS as error:
            return await self._fail('scan', error)
        return await (self.async_step_select_device() if self._devices else self.async_step_scan_empty())

    async def async_step_scan_empty(self, user_input=None):
        keys = ['add_key'] if self._api_level >= 2 else []
        return self.async_show_menu(step_id='scan_empty', menu_options=['scan', *keys, 'menu'])

    async def async_step_select_device(self, user_input=None):
        errors = {}
        if user_input is not None:
            body, errors = clean(user_input)
            if not errors:
                try:
                    self._lamp = await self._api.enroll({'mac': body['device'], 'name': body['name']})
                except ERRORS as error:
                    return await self._fail('scan', error)
                return await (self.async_step_bind() if is_remote(self._lamp) else self.async_step_test())
        devices = {x['mac']: f"{x['mac']} ({x['rssi']} dBm)" + (' · pairing' if x.get('pairing') else '')
                   for x in sorted(self._devices, key=lambda x: not x.get('pairing'))}
        return self.async_show_form(step_id='select_device', errors=errors, data_schema=vol.Schema({
            vol.Required('device'): vol.In(devices),
            vol.Required('name', default='Beacon light'): str,
        }))

    async def async_step_add_key(self, user_input=None):
        return self.async_show_menu(step_id='add_key', menu_options=['add_p1', 'add_p2', 'menu'])

    async def _add_with_key(self, protocol, fields, user_input):
        errors = {}
        if user_input is not None:
            body, errors = clean(user_input)
            if not errors:
                try:
                    lamp = await self._api.enroll({**body, 'protocol': protocol})
                except ERRORS as error:
                    return await self._fail(f'add_{protocol[:2]}', error)
                self._lamp = {**lamp, 'protocol': protocol, 'features': body['features']}
                return await (self.async_step_check() if protocol == 'p1_key' else self.async_step_test())
        schema = vol.Schema({
            vol.Required('name', default='Beacon light'): str, **fields,
            vol.Required('features', default=['color', 'brightness']): choices('features', FEATURES, multiple=True),
        })
        if user_input is not None:  # Everything but the keys comes back.
            schema = self.add_suggested_values_to_schema(
                schema, {k: v for k, v in user_input.items() if k not in KEYS})
        return self.async_show_form(step_id=f'add_{protocol[:2]}', errors=errors, data_schema=schema)

    async def async_step_add_p1(self, user_input=None):
        return await self._add_with_key('p1_key', {vol.Required('mac'): str, vol.Required('key'): SECRET}, user_input)

    async def async_step_add_p2(self, user_input=None):
        return await self._add_with_key('p2', {
            vol.Required('local_key'): SECRET, vol.Required('beacon_key'): SECRET,
            vol.Required('node'): str, vol.Required('source', default='0x8001'): str}, user_input)

    async def async_step_check(self, user_input=None):
        try:
            answered = (await self._api.check(self._lamp['id']))['answered']
        except ERRORS as error:
            return await self._fail('check', error)
        return await (self.async_step_answered() if answered else self.async_step_no_answer())

    async def async_step_answered(self, user_input=None):
        return self.async_show_menu(step_id='answered', menu_options=['test', 'menu'],
                                    description_placeholders={'name': self._lamp['name']})

    async def async_step_no_answer(self, user_input=None):
        return self.async_show_menu(step_id='no_answer', menu_options=['check', 'test', 'add_p1', 'menu'],
                                    description_placeholders={'name': self._lamp['name']})

    async def async_step_known_devices(self, user_input=None):
        errors = {}
        try:
            lights = (await self._api.info())['lights']
        except ERRORS as error:
            return await self._fail('known_devices', error)
        if not lights:
            return await self.async_step_scan()
        if user_input is not None:
            lamp = next((x for x in lights if x['id'] == user_input['device']), None)
            action = user_input['action']
            if lamp is None:
                errors['device'] = 'unknown_light'
            elif action == 'bind' and not is_remote(lamp):
                errors['action'] = 'bind_not_supported'
            else:
                self._lamp = lamp
                return await getattr(self, f'async_step_{action}')()
        actions = ['test', 'bind'] + (['features', 'rename', 'remove'] if self._api_level >= 2 else [])
        return self.async_show_form(step_id='known_devices', errors=errors, data_schema=vol.Schema({
            vol.Required('device'): vol.In({x['id']: x['name'] for x in lights}),
            vol.Required('action', default='test'): choices('action', actions),
        }))

    async def async_step_features(self, user_input=None):
        if user_input is not None:
            try:
                await self._api.update(self._lamp['id'], {'features': user_input['features']})
            except ERRORS as error:
                return await self._fail('features', error)
            return await self.async_step_menu()
        features = self._lamp.get('features')
        if features is None:  # A scan does not tell; a lamp found again may already have more than the default.
            try:
                lights = (await self._api.info())['lights']
            except ERRORS as error:
                return await self._fail('features', error)
            features = next((x['features'] for x in lights if x['id'] == self._lamp['id'] and 'features' in x),
                            ['color', 'brightness'])
        return self.async_show_form(step_id='features', description_placeholders={'name': self._lamp['name']},
                                    data_schema=vol.Schema({
            vol.Required('features', default=features): choices('features', FEATURES, multiple=True)}))

    async def async_step_rename(self, user_input=None):
        errors = {}
        if user_input is not None:
            body, errors = clean(user_input)
            if not errors:
                try:
                    await self._api.update(self._lamp['id'], body)
                except ERRORS as error:
                    return await self._fail('rename', error)
                return await self.async_step_menu()
        return self.async_show_form(step_id='rename', errors=errors,
                                    description_placeholders={'name': self._lamp['name']},
                                    data_schema=vol.Schema({vol.Required('name', default=self._lamp['name']): str}))

    async def async_step_remove(self, user_input=None):
        if user_input is not None:
            if user_input['confirm']:
                try:
                    await self._api.remove(self._lamp['id'])
                except ERRORS as error:
                    return await self._fail('remove', error)
                registry = dr.async_get(self.hass)
                device = registry.async_get_device(identifiers={(DOMAIN, f"{self._gateway_id}_{self._lamp['id']}")})
                if device:
                    registry.async_remove_device(device.id)
            return await self.async_step_menu()
        return self.async_show_form(step_id='remove', description_placeholders={'name': self._lamp['name']},
                                    data_schema=vol.Schema({vol.Required('confirm', default=False): bool}))

    async def async_step_bind(self, user_input=None):
        errors = {}
        if user_input is not None:
            if user_input['only_target']:
                try:
                    await self._api.command(self._lamp['id'], {'seconds': 15}, pair=True)
                except ERRORS as error:
                    return await self._fail('bind', error)
                return await self.async_step_test()
            errors['base'] = 'isolate_target'
        return self.async_show_form(step_id='bind', errors=errors,
                                    data_schema=vol.Schema({vol.Required('only_target', default=False): bool}),
                                    description_placeholders={'name': self._lamp['name']})

    async def async_step_test(self, user_input=None):
        """Lamps without colour are tested by switching them."""
        color = 'color' in self._lamp.get('features', ['color'])
        if user_input is not None:
            self._test_effect = user_input['effect'].capitalize() if color else None
            body = {'on': True, 'effect': self._test_effect} if color else {'on': user_input['on']}
            try:
                await self._api.command(self._lamp['id'], body)
            except ERRORS as error:
                return await self._fail('test', error)
            return await self.async_step_verify()
        field = {vol.Required('effect', default='blue'): choices('color', [x.lower() for x in COLORS])} if color else {
            vol.Required('on', default=False): bool}
        return self.async_show_form(step_id='test', description_placeholders={'name': self._lamp['name']},
                                    data_schema=vol.Schema(field))

    async def async_step_verify(self, user_input=None):
        if user_input is not None:
            if user_input['result'] == 'retry':
                return await self.async_step_bind()
            if user_input['result'] == 'another_color':
                return await self.async_step_test()
            if user_input['result'] == 'cancel':
                return await self.async_step_menu()
            try:
                await self._api.confirm(self._lamp['id'], True, self._test_effect)
            except ERRORS as error:
                return await self._fail('verify', error)
            return await self.async_step_added()
        results = ['confirmed', *(['retry'] if is_remote(self._lamp) else []), 'another_color', 'cancel']
        return self.async_show_form(step_id='verify',
                                    description_placeholders={'name': self._lamp['name']},
                                    data_schema=vol.Schema({vol.Required('result'): choices('result', results)}))

    async def async_step_added(self, user_input=None):
        if user_input is not None:
            step = {'another': 'menu'}.get(user_input['next'], user_input['next'])
            return await getattr(self, f'async_step_{step}')()
        features = ['features'] if self._api_level >= 2 else []
        return self.async_show_form(step_id='added',
                                    description_placeholders={'name': self._lamp['name']},
                                    data_schema=vol.Schema({vol.Required('next', default='finish'): choices('next', ['finish', *features, 'another'])}))


class BeaconConfigFlow(DeviceWizard, config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    def async_get_options_flow(config_entry):
        return BeaconOptionsFlow()

    async def _connect(self, settings):
        """Reach the gateway, then update its entry or start adding lamps."""
        self._api = await get_api(self.hass, settings)
        info = await self._api.info()
        await self.async_set_unique_id(info['gateway_id'], raise_on_progress=False)
        if self.source in (config_entries.SOURCE_REAUTH, config_entries.SOURCE_RECONFIGURE):
            self._abort_if_unique_id_mismatch(reason='wrong_gateway')
            return self.async_update_reload_and_abort(self._entry(), data_updates=settings)
        self._abort_if_unique_id_configured(updates=settings)
        self._settings, self._api_level, self._gateway_id = settings, info.get('api_level', 1), info['gateway_id']
        return await self.async_step_menu()

    def _entry(self):
        return self._get_reauth_entry() if self.source == config_entries.SOURCE_REAUTH else self._get_reconfigure_entry()

    async def _connect_remote(self, settings, errors):
        try:
            parsed = urlsplit(settings[CONF_GATEWAY_URL])
            if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
                raise ValueError('Invalid Bluetooth host URL')
            return await self._connect({**settings, 'connection_type': 'remote'})
        except (ValueError, KeyError):
            errors['base'] = 'invalid_gateway'
        except (ClientError, TimeoutError) as error:
            errors['base'] = {401: 'invalid_auth', 503: 'adapter_unavailable'}.get(
                getattr(error, 'status', None), 'cannot_connect')

    async def async_step_user(self, user_input=None):
        if user_input is not None:
            return await (self.async_step_local() if user_input['connection_type'] == 'local' else self.async_step_remote())
        return self.async_show_form(step_id='user', data_schema=vol.Schema({
            vol.Required('connection_type', default='local'): choices('connection_type', ['local', 'remote']),
        }))

    async def async_step_reconfigure(self, user_input=None):
        local = self._entry().data.get('connection_type', 'remote') == 'local'
        return await (self.async_step_local() if local else self.async_step_remote())

    async def async_step_reauth(self, entry_data):
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        errors = {}
        if user_input is not None:
            result = await self._connect_remote({**self._entry().data, **user_input}, errors)
            if result:
                return result
        return self.async_show_form(step_id='reauth_confirm', errors=errors,
                                    data_schema=vol.Schema({vol.Required(CONF_TOKEN): SECRET}))

    async def async_step_local(self, user_input=None):
        errors = {}
        adapters = await self.hass.async_add_executor_job(lambda: sorted(
            p.name for p in Path('/sys/class/bluetooth').glob('hci*') if re.fullmatch(r'hci\d+', p.name)))
        current = self._entry().data if self.source == config_entries.SOURCE_RECONFIGURE else {}
        if user_input is not None:
            settings = {'connection_type': 'local', 'adapter': user_input['adapter']}
            self._async_abort_entries_match(settings)
            if current:  # Identity and counters stay in the files of the first adapter.
                settings['storage'] = current.get('storage', current['adapter'])
            else:  # Another entry may have moved to a new adapter and still own these files.
                self._async_abort_entries_match({'connection_type': 'local', 'storage': user_input['adapter']})
            try:
                return await self._connect(settings)
            except ValueError:
                errors['base'] = 'corrupt_storage'
            except (ClientError, TimeoutError):
                errors['base'] = 'local_unavailable'
        elif not adapters:
            errors['base'] = 'no_local_adapter'
        default = current.get('adapter')
        if default not in adapters:
            default = adapters[0] if adapters else 'hci0'
        return self.async_show_form(step_id='local', errors=errors,
                                    data_schema=vol.Schema({vol.Required('adapter', default=default): vol.In(adapters) if adapters else str}))

    async def async_step_remote(self, user_input=None):
        errors = {}
        if user_input is not None:
            result = await self._connect_remote(user_input, errors)
            if result:
                return result
        known = user_input or (self._entry().data if self.source == config_entries.SOURCE_RECONFIGURE else {})
        schema = vol.Schema({vol.Required(CONF_GATEWAY_URL): str, vol.Required(CONF_TOKEN): SECRET})
        return self.async_show_form(step_id='remote', errors=errors, data_schema=self.add_suggested_values_to_schema(
            schema, {CONF_GATEWAY_URL: known.get(CONF_GATEWAY_URL)}))

    async def async_step_finish(self, user_input=None):
        where = self._settings.get('adapter') or urlsplit(self._settings[CONF_GATEWAY_URL]).hostname
        return self.async_create_entry(title=f'Beacon Cooked ({where})', data=self._settings)


class BeaconOptionsFlow(DeviceWizard, config_entries.OptionsFlowWithReload):
    async def async_step_init(self, user_input=None):
        try:
            self._api = await get_api(self.hass, self.config_entry.data)
            info = await self._api.info()
            self._api_level, self._gateway_id = info.get('api_level', 1), info['gateway_id']
        except ERRORS:
            return self.async_abort(reason='cannot_connect')
        return await self.async_step_menu()

    async def async_step_finish(self, user_input=None):
        return self.async_create_entry(title='', data={'revision': self.config_entry.options.get('revision', 0) + 1})
