"""Turn a command body into lamp state and Tuya data points."""

COLORS = {'Red': 0, 'Orange': 30, 'Yellow': 60, 'Green': 120,
          'Cyan': 180, 'Blue': 240, 'Purple': 270, 'Magenta': 300}
FEATURES = ('color', 'brightness', 'white', 'color_temp')
DEFAULT_FEATURES = ('color', 'brightness')
NEEDS = {'on': None, 'effect': 'color', 'hs': 'color', 'brightness': 'brightness',
         'white': 'white', 'color_temp': 'color_temp'}
LIGHT_SOURCES = {'effect', 'hs', 'white', 'color_temp'}
RAW, BOOL, VALUE, ENUM = 0, 1, 2, 4


def parse_features(value):
    if not isinstance(value, (list, tuple)) or any(x not in FEATURES for x in value):
        raise ValueError('features must be a list of ' + ', '.join(FEATURES))
    return [x for x in FEATURES if x in value]


def _integer(body, key, low, high):
    if key in body and (type(body[key]) is not int or not low <= body[key] <= high):
        raise ValueError(f'{key} must be an integer from {low} to {high}')


def _number(value, high):
    return type(value) in (int, float) and 0 <= value <= high


def validate(body, features):
    """Return a checked copy of one request."""
    if not isinstance(body, dict) or not body or set(body) - set(NEEDS):
        raise ValueError('Expected one or more of ' + ', '.join(NEEDS))
    if len(LIGHT_SOURCES & set(body)) > 1:
        raise ValueError('effect, hs, white and color_temp are mutually exclusive')
    for key in body:
        if NEEDS[key] and NEEDS[key] not in features:
            raise ValueError(f'This light does not support {key}')
    if 'on' in body and type(body['on']) is not bool:
        raise ValueError('on must be boolean')
    if 'effect' in body and (not isinstance(body['effect'], str) or body['effect'] not in COLORS):
        raise ValueError('Unknown color')
    if 'hs' in body:
        hs = body['hs']
        if not isinstance(hs, (list, tuple)) or len(hs) != 2 or not _number(hs[0], 360) or not _number(hs[1], 100):
            raise ValueError('hs must be [hue 0-360, saturation 0-100]')
    _integer(body, 'brightness', 1, 100)
    _integer(body, 'white', 1, 100)
    _integer(body, 'color_temp', 2000, 6500)
    if body.get('on') is False:
        return {'on': False}
    return {key: list(value) if key == 'hs' else value for key, value in body.items()}


def merge(pending, body):
    """Fold a newer validated body into one that has not been sent yet."""
    if body.get('on') is False:
        pending.clear()
    if LIGHT_SOURCES & set(body):
        for key in LIGHT_SOURCES:
            pending.pop(key, None)
    if 'white' in body:
        pending.pop('brightness', None)
    pending.update(body)


def upgrade_state(state):
    """States saved by older versions only hold on and effect."""
    if state.get('effect') in COLORS and 'hs' not in state:
        return {**state, 'hs': [COLORS[state['effect']], 100], 'mode': 'color'}
    return state


def apply(state, body, features):
    state = dict(state)
    if 'on' in body:
        state['on'] = body['on']
    if 'effect' in body:
        state.update(mode='color', effect=body['effect'], hs=[COLORS[body['effect']], 100])
    elif 'hs' in body:
        hue, saturation = body['hs']
        state.update(mode='color', hs=[hue, saturation])
        state.pop('effect', None)
        name = next((x for x, value in COLORS.items() if value == round(hue) % 360), None)
        if name and round(saturation) == 100:
            state['effect'] = name
    elif 'white' in body or 'color_temp' in body:
        state['mode'] = 'white' if 'white' in body else 'color_temp'
        state.pop('effect', None)
        if 'color_temp' in body:
            state['color_temp'] = body['color_temp']
    if 'brightness' in body or 'white' in body:
        state['brightness'] = body.get('brightness', body.get('white'))
        if state.get('mode') not in features:
            state.pop('mode', None)
        state.setdefault('mode', next((x for x in ('color', 'color_temp') if x in features), 'white'))
    return state


def data_points(body, state, remote):
    """List (id, type, value). A virtual remote cannot set S and V through DP 11."""
    points = []
    if 'on' in body:
        points.append((1, BOOL, bytes([body['on']])))
    if not set(body) - {'on'}:
        return points
    brightness = state.get('brightness', 100)
    # A remote sends the hue only: pale colours, and the whites Home Assistant
    # converts to a hue, would come out fully saturated.
    whitish = remote and 'hs' in state and round(state['hs'][1]) < 50
    if state['mode'] == 'color' and not whitish:
        points.append((2, ENUM, b'\x01'))
        if remote:
            if 'hs' in state:
                points.append((11, RAW, (round(state['hs'][0]) % 360).to_bytes(2, 'big') + b'\x64\x64'))
            if 'brightness' in body:
                points.append((19, RAW, b'\x02' + (brightness * 10).to_bytes(2, 'big')))
        else:
            hue, saturation = state.get('hs', (0, 0))
            points.append((11, RAW, (round(hue) % 360).to_bytes(2, 'big') + bytes([round(saturation), brightness])))
        return points
    points += [(2, ENUM, b'\x00'), (3, VALUE, (brightness * 10).to_bytes(4, 'big'))]
    if state['mode'] == 'color_temp' and 'color_temp' in state:
        level = round((state['color_temp'] - 2700) * 1000 / 3800)
        points.append((4, VALUE, min(1000, max(0, level)).to_bytes(4, 'big')))
    return points
