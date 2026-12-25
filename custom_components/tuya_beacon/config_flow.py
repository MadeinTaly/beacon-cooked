"""Discover, bind and physically verify Beacon lights from Home Assistant."""
import asyncio
from pathlib import Path
import re
from urllib.parse import urlsplit
import voluptuous as vol
from aiohttp import ClientError
from homeassistant import config_entries
from homeassistant.helpers import device_registry as dr, selector
from .api import get_api
from .const import CONF_GATEWAY_URL, CONF_TOKEN, DOMAIN, FEATURES, is_remote

ERRORS = (ClientError, TimeoutError, ValueError, KeyError)
SECRET = selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))
KEYS = ('key', 'local_key', 'beacon_key')
SCANS = 4  # 8 seconds each
BIND_SECONDS = 15
TEST_PAUSE = 2  # Long enough to see the first change.


def choices(key, values, multiple=False):
    return selector.SelectSelector(selector.SelectSelectorConfig(
        options=values, multiple=multiple, mode=selector.SelectSelectorMode.LIST, **({'translation_key': key} if key else {})))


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


def clean_address(value):
    """Accept a bare host or IP address. Without a port or path, the gateway's usual port is added."""
    value = value.strip().rstrip('/')
    value = value if '://' in value else 'http://' + value
    parsed = urlsplit(value)
    if (parsed.scheme not in ('http', 'https') or not re.fullmatch(r'[\w.:-]+', parsed.hostname or '')
            or parsed.username or parsed.query or parsed.fragment):
        raise ValueError('Invalid gateway address')
    port = parsed.port  # Raises ValueError when out of range.
    return value if port or parsed.path or parsed.scheme == 'https' else value + ':8787'


def list_adapters():
    """Map each Bluetooth adapter to a name people recognise."""
    found = {}
    for path in sorted(Path('/sys/class/bluetooth').glob('hci*')):
        if re.fullmatch(r'hci\d+', path.name):
            product = path / 'device/../product'  # Only USB adapters have one.
            label = product.read_text(errors='replace').strip() if product.is_file() else 'Bluetooth'
            found[path.name] = f'{label} ({path.name})'
    return found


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
    """Shared by setup and options. Only the user can tell that a lamp obeyed."""
    _api_level = 1
    _gateway_id = None
    _lights = ()
    _devices = ()
    _task = None
    _retry = 'menu'
    _error = ''

    def _run(self, step, work, retry=None):
        """Show a spinner while work() runs, then open the step it names."""
        if self._task is None:
            self._task = self.hass.async_create_task(work())
        if not self._task.done():
            return self.async_show_progress(step_id=step, progress_action=step, progress_task=self._task,
                                            description_placeholders=self._names())
        task, self._task = self._task, None
        try:
            following = task.result()
        except ERRORS as error:
            self._note(retry or step, error)
            following = 'failed'
        return self.async_show_progress_done(next_step_id=following)

    def _names(self):
        return {'name': self._lamp['name']} if getattr(self, '_lamp', None) else {}

    def _note(self, step, error):
        self._retry, self._error = step, str(error) or type(error).__name__

    async def _fail(self, step, error):
        """Offer to repeat a step or leave it, so an error never costs the whole flow."""
        self._note(step, error)
        return await self.async_step_failed()

    async def async_step_failed(self, user_input=None):
        return self.async_show_menu(step_id='failed', menu_options=[*dict.fromkeys((self._retry, 'menu', 'finish'))][:2],
                                    description_placeholders={'error': self._error})

    async def async_step_menu(self, user_input=None):
        """Without lamps there is only one thing to do: look for one."""
        try:
            self._lights = (await self._api.info())['lights']
        except ERRORS as error:
            return await self._fail('menu', error)
        if not self._lights:
            return await self.async_step_scan()
        ready = ', '.join(x['name'] for x in self._lights if x.get('association') != 'unverified')
        return self.async_show_menu(step_id='menu', menu_options=['scan', 'known_devices', *self._keys(), 'finish'],
                                    description_placeholders={'lights': ready or '—'})

    def _keys(self):
        return ['add_key'] if self._api_level >= 2 else []

    def _back(self):
        return 'menu' if self._lights else 'finish'

    async def async_step_scan(self, user_input=None):
        return self.async_show_menu(step_id='scan', menu_options=['scanning', *self._keys(), self._back()])

    async def async_step_scanning(self, user_input=None):
        return self._run('scanning', self._scan)

    async def _scan(self):
        # A lamp that is not pairing announces itself only every 15-25 seconds.
        # Short scans leave the radio free for commands in between.
        for done in range(1, SCANS + 1):
            self._devices = (await self._api.discover())['devices']
            if self._devices:
                return 'select_device'
            self.async_update_progress(done / SCANS)
        return 'scan_empty'

    async def async_step_scan_empty(self, user_input=None):
        return self.async_show_menu(step_id='scan_empty', menu_options=['scanning', *self._keys(), self._back()])

    async def async_step_select_device(self, user_input=None):
        errors = {}
        if user_input and 'device' in user_input:  # Home Assistant may pass on the button that led here.
            if user_input['device'] == 'rescan':
                return await self.async_step_scanning()
            body, errors = clean(user_input)
            if not errors:
                try:
                    self._lamp = await self._api.enroll({'mac': body['device'], 'name': body['name']})
                except ERRORS as error:
                    return await self._fail('scanning', error)
                return await (self.async_step_bind() if is_remote(self._lamp) else self.async_step_testing())
        known = {x.get('mac') for x in self._lights if x.get('association') != 'unverified'}
        devices = [{'value': x['mac'], 'label': f"{'✓ ' if x['mac'] in known else ''}{x.get('name', x['mac'])}"
                                                f"{' · pairing' if x.get('pairing') else ''} ({x['rssi']} dBm)"}
                   for x in sorted(self._devices, key=lambda x: (x['mac'] in known, not x.get('pairing'), -x['rssi']))]
        return self.async_show_form(step_id='select_device', errors=errors, last_step=False, data_schema=vol.Schema({
            vol.Required('device', default=devices[0]['value']): choices(
                'device', [*devices, {'value': 'rescan', 'label': 'Search again'}]),
            vol.Required('name', default=self._new_name()): str,
        }))

    def _new_name(self):
        return f'Beacon {len(self._lights) + 1}'

    async def async_step_add_key(self, user_input=None):
        return self.async_show_menu(step_id='add_key', menu_options=['add_p1', 'add_p2', 'scan'])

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
                return await (self.async_step_checking() if protocol == 'p1_key' else self.async_step_testing())
        schema = vol.Schema({
            vol.Required('name', default=self._new_name()): str, **fields,
            vol.Required('features', default=['color', 'brightness', 'color_temp']): choices('features', FEATURES, multiple=True),
        })
        if user_input is not None:  # Everything but the keys comes back.
            schema = self.add_suggested_values_to_schema(
                schema, {k: v for k, v in user_input.items() if k not in KEYS})
        return self.async_show_form(step_id=f'add_{protocol[:2]}', errors=errors, last_step=False, data_schema=schema)

    async def async_step_add_p1(self, user_input=None):
        return await self._add_with_key('p1_key', {vol.Required('mac'): str, vol.Required('key'): SECRET}, user_input)

    async def async_step_add_p2(self, user_input=None):
        return await self._add_with_key('p2', {
            vol.Required('local_key'): SECRET, vol.Required('beacon_key'): SECRET,
            vol.Required('node'): str, vol.Required('source', default='0x8001'): str}, user_input)

    async def async_step_checking(self, user_input=None):
        return self._run('checking', self._check)

    async def _check(self):
        return 'testing' if (await self._api.check(self._lamp['id']))['answered'] else 'no_answer'

    async def async_step_no_answer(self, user_input=None):
        return self.async_show_menu(step_id='no_answer', menu_options=['testing', 'checking', 'add_p1', 'menu'],
                                    description_placeholders=self._names())

    async def async_step_bind(self, user_input=None):
        return self.async_show_menu(step_id='bind', menu_options=['binding', 'menu'],
                                    description_placeholders=self._names())

    async def async_step_binding(self, user_input=None):
        return self._run('binding', self._bind, retry='bind')

    async def _bind(self):
        """The user switches the lamp on while this runs: the ring shows the time left."""
        task = self.hass.async_create_task(self._api.command(self._lamp['id'], {'seconds': BIND_SECONDS}, pair=True))
        try:
            for second in range(1, BIND_SECONDS + 1):
                if (await asyncio.wait({task}, timeout=1))[0]:
                    break
                self.async_update_progress(second / BIND_SECONDS)
            await task
        finally:
            task.cancel()  # The dialog may be closed meanwhile.
        return 'testing'

    def _has_color(self):
        return 'color' in self._lamp.get('features', ['color'])

    async def async_step_testing(self, user_input=None):
        return self._run('testing_color' if self._has_color() else 'testing_switch', self._test, retry='testing')

    # Home Assistant resumes a spinner through the step it names.
    async_step_testing_color = async_step_testing_switch = async_step_testing

    async def _test(self):
        """Two changes in a row cannot be mistaken for the state the lamp was already in."""
        color = self._has_color()
        first, second = ({'on': True, 'effect': 'Red'}, {'on': True, 'effect': 'Blue'}) if color else (
            {'on': False}, {'on': True})
        await self._api.command(self._lamp['id'], first)
        await asyncio.sleep(TEST_PAUSE)
        await self._api.command(self._lamp['id'], second)
        return 'verify_color' if color else 'verify_switch'

    def _verify(self, step):
        bind = ['bind'] if is_remote(self._lamp) else []
        return self.async_show_menu(step_id=step, menu_options=['confirmed', 'testing', *bind, 'menu'],
                                    description_placeholders=self._names())

    async def async_step_verify_color(self, user_input=None):
        return self._verify('verify_color')

    async def async_step_verify_switch(self, user_input=None):
        return self._verify('verify_switch')

    async def async_step_confirmed(self, user_input=None):
        try:
            for effect in ('Red', 'Blue') if self._has_color() else (None,):
                await self._api.confirm(self._lamp['id'], True, effect)
        except ERRORS as error:
            return await self._fail('confirmed', error)
        return await self.async_step_added()

    def _can_try_white(self):
        """A colour without saturation is sent to a remote's lamp as white light."""
        features = self._lamp.get('features', [])
        return self._api_level >= 2 and is_remote(self._lamp) and 'color' in features and 'white' not in features

    async def async_step_added(self, user_input=None):
        white = ['white_testing'] if self._can_try_white() else []
        return self.async_show_menu(step_id='added', menu_options=['finish', *white, 'scan'],
                                    description_placeholders=self._names())

    async def async_step_white_testing(self, user_input=None):
        return self._run('white_testing', self._test_white)

    async def _test_white(self):
        await self._api.command(self._lamp['id'], {'on': True, 'effect': 'Blue'})
        await asyncio.sleep(TEST_PAUSE)
        await self._api.command(self._lamp['id'], {'on': True, 'hs': [0, 0]})
        return 'verify_white'

    async def async_step_verify_white(self, user_input=None):
        return self.async_show_menu(step_id='verify_white', menu_options=['white_confirmed', 'white_testing', 'added'],
                                    description_placeholders=self._names())

    async def async_step_white_confirmed(self, user_input=None):
        features = [*self._lamp['features'], 'white']
        try:
            await self._api.update(self._lamp['id'], {'features': features})
        except ERRORS as error:
            return await self._fail('white_confirmed', error)
        self._lamp = {**self._lamp, 'features': features}
        return await self.async_step_added()

    async def async_step_known_devices(self, user_input=None):
        try:
            self._lights = (await self._api.info())['lights']
        except ERRORS as error:
            return await self._fail('known_devices', error)
        if not self._lights:
            return await self.async_step_scan()
        light_id = self._lights[0]['id'] if len(self._lights) == 1 else (user_input or {}).get('device')
        lamp = next((x for x in self._lights if x['id'] == light_id), None)
        if lamp:
            self._lamp = lamp
            return await self.async_step_manage()
        return self.async_show_form(step_id='known_devices', last_step=False, data_schema=vol.Schema({
            vol.Required('device', default=self._lights[0]['id']): choices('device', [
                {'value': x['id'], 'label': f"{'⚠ ' if x.get('association') == 'unverified' else ''}{x['name']}"}
                for x in self._lights])}))

    async def async_step_manage(self, user_input=None):
        bind = ['bind'] if is_remote(self._lamp) else []
        white = ['white_testing'] if self._can_try_white() else []
        edit = ['features', 'rename', 'remove'] if self._api_level >= 2 else []
        return self.async_show_menu(step_id='manage', menu_options=['testing', *bind, *white, *edit, 'menu'],
                                    description_placeholders=self._names())

    async def _edit(self, step, schema, user_input):
        errors = {}
        if user_input is not None:
            body, errors = clean(user_input)
            if not errors:
                try:
                    await self._api.update(self._lamp['id'], body)
                except ERRORS as error:
                    return await self._fail(step, error)
                self._lamp = {**self._lamp, **body}
                return await self.async_step_manage()
        return self.async_show_form(step_id=step, errors=errors, description_placeholders=self._names(),
                                    data_schema=vol.Schema(schema))

    async def async_step_features(self, user_input=None):
        return await self._edit('features', {vol.Required('features', default=self._lamp.get('features', [])): choices(
            'features', FEATURES, multiple=True)}, user_input)

    async def async_step_rename(self, user_input=None):
        return await self._edit('rename', {vol.Required('name', default=self._lamp['name']): str}, user_input)

    async def async_step_remove(self, user_input=None):
        return self.async_show_menu(step_id='remove', menu_options=['removed', 'manage'],
                                    description_placeholders=self._names())

    async def async_step_removed(self, user_input=None):
        try:
            await self._api.remove(self._lamp['id'])
        except ERRORS as error:
            return await self._fail('removed', error)
        entry = self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, self._gateway_id)
        registry = dr.async_get(self.hass)
        if entry and (device := registry.async_get_device_by_identifier(
                (DOMAIN, f"{self._gateway_id}_{self._lamp['id']}"), entry.entry_id)):
            registry.async_remove_device(device.id)
        return await self.async_step_menu()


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
            address = clean_address(settings[CONF_GATEWAY_URL])
            return await self._connect({**settings, CONF_GATEWAY_URL: address, 'connection_type': 'remote'})
        except (ValueError, KeyError):
            errors['base'] = 'invalid_gateway'
        except (ClientError, TimeoutError) as error:
            errors['base'] = {401: 'invalid_auth', 503: 'adapter_unavailable'}.get(
                getattr(error, 'status', None), 'cannot_connect')

    async def async_step_user(self, user_input=None):
        return self.async_show_menu(step_id='user', menu_options=['local', 'remote'])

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
        adapters = await self.hass.async_add_executor_job(list_adapters)
        current = self._entry().data if self.source == config_entries.SOURCE_RECONFIGURE else {}
        if not adapters:
            return self._no_adapter('no_adapter')
        if user_input is None and len(adapters) == 1 and not current:
            user_input = {'adapter': next(iter(adapters))}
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
                return self._no_adapter('adapter_blocked', adapter=adapters.get(user_input['adapter'], ''))
        default = (user_input or current).get('adapter')
        return self.async_show_form(step_id='local', errors=errors, last_step=False, data_schema=vol.Schema({
            vol.Required('adapter', default=default if default in adapters else next(iter(adapters))): choices(
                None, [{'value': name, 'label': label} for name, label in adapters.items()])}))

    def _no_adapter(self, step, **placeholders):
        other = [] if self.source == config_entries.SOURCE_RECONFIGURE else ['remote']
        return self.async_show_menu(step_id=step, menu_options=[*other, 'local'], description_placeholders=placeholders)

    async def async_step_no_adapter(self, user_input=None):
        return await self.async_step_local()

    async_step_adapter_blocked = async_step_no_adapter

    async def async_step_remote(self, user_input=None):
        errors = {}
        if user_input is not None:
            result = await self._connect_remote(user_input, errors)
            if result:
                return result
        known = user_input or (self._entry().data if self.source == config_entries.SOURCE_RECONFIGURE else {})
        schema = vol.Schema({vol.Required(CONF_GATEWAY_URL): str, vol.Required(CONF_TOKEN): SECRET})
        return self.async_show_form(step_id='remote', errors=errors, last_step=False, data_schema=self.add_suggested_values_to_schema(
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
