"""Light and button services, checked on what the lamp shows."""
import pytest
from homeassistant.exceptions import HomeAssistantError

from conftest import BULB, SPOTLIGHT, STRIP, OldGateway

REMOTE = {**SPOTLIGHT, 'protocol': 'p1_remote'}
PROTOCOLS = pytest.mark.parametrize('record', [REMOTE, BULB, STRIP], ids=['p1_remote', 'p1_key', 'p2'])


@pytest.fixture
def add_light(hass, gateway, entry, entity_id):
    """Set up Home Assistant with one lamp; return it and a function calling its services."""
    async def add(record, features=None, model=None):
        gateway.model = model or gateway.model
        [lamp] = gateway.restart({**record, **({'features': features} if features else {})})
        assert await hass.config_entries.async_setup(entry.entry_id)
        light = entity_id(record['id'])

        async def call(service, **data):
            await hass.services.async_call('light', service, {'entity_id': light, **data}, blocking=True)
            return hass.states.get(light)
        return lamp, call
    return add


@pytest.fixture
def press(hass, entity_id):
    async def call():
        await hass.services.async_call('button', 'press', {'entity_id': entity_id('spotlight', 'button')},
                                       blocking=True)
    return call


@PROTOCOLS
async def test_on_and_off(add_light, record):
    lamp, call = await add_light(record)
    state = await call('turn_on')
    assert (state.state, lamp.shows) == ('on', {'on': True})
    state = await call('turn_off')
    assert (state.state, lamp.shows) == ('off', {'on': False})


@pytest.mark.parametrize(('effect', 'hue'), [('Red', 0), ('Orange', 30), ('Yellow', 60), ('Green', 120),
                                             ('Cyan', 180), ('Blue', 240), ('Purple', 270), ('Magenta', 300)])
async def test_color_effect(add_light, effect, hue):
    lamp, call = await add_light(SPOTLIGHT)
    state = await call('turn_on', effect=effect)
    assert lamp.shows == {'on': True, 'mode': 'color', 'hsv': (hue, 100, 100)}
    assert (state.state, state.attributes['effect']) == ('on', effect)
    assert effect in state.attributes['effect_list']


@pytest.mark.parametrize(('record', 'saturation', 'expected'), [
    (REMOTE, 100, {'hsv': (240, 100, 100), 'color_level': 500}),
    (BULB, 40, {'hsv': (240, 40, 50)}),
    (STRIP, 40, {'hsv': (240, 40, 50)}),
], ids=['p1_remote', 'p1_key', 'p2'])
async def test_color_and_brightness(add_light, record, saturation, expected):
    lamp, call = await add_light(record)
    state = await call('turn_on', hs_color=[240, saturation], brightness_pct=50)
    assert lamp.shows == {'on': True, 'mode': 'color', **expected}
    assert state.attributes['color_mode'] == 'hs'
    assert state.attributes['hs_color'] == (240, saturation)
    assert state.attributes['brightness'] == pytest.approx(128, abs=1)


@PROTOCOLS
async def test_brightness_alone_keeps_the_color(add_light, record):
    lamp, call = await add_light(record)
    await call('turn_on', hs_color=[120, 100], brightness_pct=100)
    state = await call('turn_on', brightness_pct=20)
    assert lamp.shows['mode'] == 'color'
    assert lamp.shows['hsv'][0] == 120
    assert lamp.shows.get('color_level', lamp.shows['hsv'][2] * 10) == 200
    assert state.attributes['hs_color'] == (120, 100)
    assert state.attributes['brightness'] == pytest.approx(51, abs=1)


@PROTOCOLS
@pytest.mark.parametrize(('kelvin', 'level'), [(2700, 0), (4600, 500), (6500, 1000)])
async def test_color_temperature(add_light, record, kelvin, level):
    lamp, call = await add_light(record, ['color', 'brightness', 'color_temp'])
    state = await call('turn_on', color_temp_kelvin=kelvin, brightness_pct=50)
    assert lamp.shows == {'on': True, 'mode': 'white', 'white': 500, 'temperature': level}
    assert state.attributes['color_mode'] == 'color_temp'
    assert state.attributes['color_temp_kelvin'] == kelvin
    assert (state.attributes['min_color_temp_kelvin'], state.attributes['max_color_temp_kelvin']) == (2700, 6500)


@PROTOCOLS
async def test_white_channel(add_light, record):
    lamp, call = await add_light(record, ['color', 'brightness', 'white'])
    await call('turn_on', effect='Red')
    state = await call('turn_on', white=128)
    assert (lamp.shows['mode'], lamp.shows['white']) == ('white', 500)
    assert (state.attributes['color_mode'], state.attributes['effect']) == ('white', None)


@pytest.mark.parametrize(('features', 'modes'), [
    (['color', 'brightness'], ['hs']),
    (['color', 'brightness', 'color_temp'], ['color_temp', 'hs']),
    (['color', 'brightness', 'white', 'color_temp'], ['color_temp', 'hs']),
    (['color', 'brightness', 'white'], ['hs', 'white']),
    (['brightness'], ['brightness']),
])
async def test_color_modes_follow_the_features(add_light, features, modes):
    _, call = await add_light(BULB, features)
    state = await call('turn_on')
    assert sorted(state.attributes['supported_color_modes']) == modes


async def test_old_gateway_keeps_on_off_and_effects(gateway, add_light):
    lamp, call = await add_light(SPOTLIGHT, model=OldGateway)
    state = await call('turn_on', effect='Blue')
    assert lamp.shows == {'on': True, 'mode': 'color', 'hsv': (240, 100, 100)}
    assert (state.state, state.attributes['effect']) == ('on', 'Blue')
    assert state.attributes['supported_color_modes'] == ['onoff']
    state = await call('turn_off')
    assert (state.state, lamp.shows['on']) == ('off', False)


async def test_state_follows_quick_commands(add_light):
    lamp, call = await add_light(SPOTLIGHT)
    for effect in ('Blue', 'Red', 'Green'):
        state = await call('turn_on', effect=effect)
        assert (state.state, state.attributes['effect']) == ('on', effect)
        state = await call('turn_off')
        assert (state.state, lamp.shows['on']) == ('off', False)


@pytest.mark.parametrize('outage', ['radio', 'gateway'])
async def test_failed_command_keeps_the_state(hass, gateway, add_light, entity_id, outage):
    lamp, call = await add_light(SPOTLIGHT)
    await call('turn_off')
    if outage == 'radio':
        gateway.radio.fail = True
    else:
        gateway.stop()
    with pytest.raises(HomeAssistantError):
        await call('turn_on', effect='Blue')
    assert lamp.shows['on'] is False
    assert hass.states.get(entity_id('spotlight')).state in ('off', 'unavailable')


async def test_unknown_effect_is_refused(gateway, add_light):
    _, call = await add_light(SPOTLIGHT)
    with pytest.raises(HomeAssistantError):
        await call('turn_on', effect='Disco')
    assert gateway.radio.frames == []


async def test_button_binds_the_virtual_remote(gateway, add_light, press):
    _, call = await add_light(SPOTLIGHT)
    gateway.radio.lamps.clear()  # a reset lamp obeys no remote
    await press()
    [lamp] = gateway.radio.bound
    await call('turn_on', effect='Green')
    assert lamp.shows == {'on': True, 'mode': 'color', 'hsv': (120, 100, 100)}


async def test_button_failure(gateway, loaded_entry, press):
    gateway.radio.fail = True
    with pytest.raises(HomeAssistantError):
        await press()


@pytest.mark.parametrize('record', [BULB, STRIP], ids=['p1_key', 'p2'])
async def test_lamps_with_a_key_have_no_bind_button(add_light, entity_id, record):
    await add_light(record)
    assert entity_id(record['id'], 'button') is None


async def test_dimming_a_little_before_any_brightness_command(add_light):
    lamp, call = await add_light(SPOTLIGHT)
    state = await call('turn_on', effect='Blue')
    assert state.attributes['brightness'] == 255
    state = await call('turn_on', brightness_step_pct=-10)
    assert (state.state, lamp.shows['on'], lamp.shows['color_level']) == ('on', True, 900)


async def test_white_tones_on_a_remote_are_not_shown_as_orange(add_light):
    lamp, call = await add_light(SPOTLIGHT)
    await call('turn_on', color_temp_kelvin=4000)
    assert (lamp.shows['mode'], lamp.shows['white']) == ('white', 1000)
