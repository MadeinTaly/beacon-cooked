"""Expose each lamp's features as a light with colour effects."""
from homeassistant.components.light import (ATTR_BRIGHTNESS, ATTR_COLOR_TEMP_KELVIN, ATTR_EFFECT, ATTR_HS_COLOR,
                                            ATTR_WHITE, ColorMode, LightEntity, LightEntityFeature)
from homeassistant.exceptions import ServiceValidationError
from .beacon.commands import apply
from .const import DOMAIN
from .entity import BeaconEntity

PARALLEL_UPDATES = 0  # The gateway merges commands that pile up.
MODES = {'color': ColorMode.HS, 'white': ColorMode.WHITE, 'color_temp': ColorMode.COLOR_TEMP}


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    async_add_entities(BeaconLight(coordinator, lamp) for lamp in coordinator.data['lights']
                       if lamp.get('association') != 'unverified')


def percent(value):
    return max(1, round(value * 100 / 255))


class BeaconLight(BeaconEntity, LightEntity):
    """State is the last command. On p1_remote lamps saturation is not transmitted, only hue."""
    _attr_name = None
    _attr_assumed_state = True
    _attr_min_color_temp_kelvin = 2700
    _attr_max_color_temp_kelvin = 6500
    _sending = None

    @property
    def features(self):
        """Gateways older than API level 2 list no features: on/off and effects only."""
        return self.lamp.get('features', [])

    @property
    def supported_color_modes(self):
        features = self.features
        modes = {MODES[x] for x in ('color', 'color_temp') if x in features}
        if 'white' in features and modes == {ColorMode.HS}:
            modes.add(ColorMode.WHITE)
        if modes:
            return modes
        # Home Assistant allows WHITE only next to a colour mode.
        return {ColorMode.BRIGHTNESS if {'brightness', 'white'} & set(features) else ColorMode.ONOFF}

    @property
    def color_mode(self):
        modes = self.supported_color_modes
        mode = MODES.get(self.state_data.get('mode'))
        if mode in modes:
            return mode
        return ColorMode.HS if ColorMode.HS in modes else next(iter(modes))

    @property
    def effect_list(self):
        if 'features' in self.lamp and 'color' not in self.features:
            return None
        return list(self.coordinator.data['colors'])

    @property
    def supported_features(self):
        return LightEntityFeature.EFFECT if self.effect_list else LightEntityFeature(0)

    @property
    def state_data(self):
        return self._sending or self.lamp.get('state', {})

    @property
    def is_on(self):
        return self.state_data.get('on')

    @property
    def effect(self):
        return self.state_data.get('effect')

    @property
    def brightness(self):
        level = self.state_data.get('brightness')
        if level is None and self.is_on and 'brightness' in self.features:
            level = 100  # Unknown would count as 0, and "dim a little" would switch the lamp off.
        return None if level is None else max(1, round(level * 255 / 100))

    @property
    def hs_color(self):
        hs = self.state_data.get('hs')
        return tuple(hs) if hs else None

    @property
    def color_temp_kelvin(self):
        return self.state_data.get('color_temp')

    @property
    def extra_state_attributes(self):
        lamp = self.lamp
        return {'state_source': 'last_command', 'device_acknowledged': False,
                'device_mac': lamp.get('mac'), 'device_profile': lamp.get('profile', 'unverified_beacon'),
                'protocol': lamp.get('protocol'),
                'capabilities_verified': lamp.get('capabilities_verified', [])}

    async def _command(self, body):
        # On air for 2-3 s: show the target now, or the frontend flips the toggle back.
        mine = self._sending = apply(self.state_data, body, self.features)
        self.async_write_ha_state()
        reply = None
        try:
            reply = await self._send(body)
        finally:
            if self._sending is mine:
                self._sending = None
            if reply is None:
                self.async_write_ha_state()
        data = self.coordinator.data
        self.coordinator.async_set_updated_data({**data, 'lights': [
            {**x, 'state': reply.get('state', body)} if x['id'] == self.light_id else x for x in data['lights']]})

    async def async_turn_on(self, **kwargs):
        body = {'on': True}
        if ATTR_EFFECT in kwargs:
            if kwargs[ATTR_EFFECT] not in (self.effect_list or ()):
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key='unknown_effect',
                                             translation_placeholders={'effect': str(kwargs[ATTR_EFFECT])})
            body['effect'] = kwargs[ATTR_EFFECT]
        elif ATTR_HS_COLOR in kwargs:
            body['hs'] = list(kwargs[ATTR_HS_COLOR])
        elif ATTR_COLOR_TEMP_KELVIN in kwargs:
            body['color_temp'] = min(6500, max(2700, kwargs[ATTR_COLOR_TEMP_KELVIN]))
        elif ATTR_WHITE in kwargs:
            body['white'] = percent(kwargs[ATTR_WHITE] or 255)
        if ATTR_BRIGHTNESS in kwargs and 'white' not in body:
            if 'brightness' in self.features:
                body['brightness'] = percent(kwargs[ATTR_BRIGHTNESS])
            elif self.color_mode is ColorMode.BRIGHTNESS or (len(body) == 1 and self.color_mode is ColorMode.WHITE):
                body['white'] = percent(kwargs[ATTR_BRIGHTNESS])
        await self._command(body)

    async def async_turn_off(self, **kwargs):
        await self._command({'on': False})
