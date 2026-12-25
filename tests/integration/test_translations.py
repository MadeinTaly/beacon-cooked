"""The wizard tests check every dialog they open; this keeps the files aligned."""
import pytest

from conftest import TRANSLATIONS, config_flow, placeholders

FLOWS = {'config': config_flow.BeaconConfigFlow, 'options': config_flow.BeaconOptionsFlow}
# Steps that only lead to another one. `testing` shows itself as testing_color or testing_switch.
SILENT = {'init', 'finish', 'reauth', 'reconfigure', 'testing', 'confirmed', 'white_confirmed', 'removed'}


def flatten(node, path=()):
    if isinstance(node, str):
        return {path: node}
    return {key: text for name, child in node.items() for key, text in flatten(child, (*path, name)).items()}


@pytest.mark.parametrize('name', [x for x in TRANSLATIONS if x != 'strings.json'])
def test_same_keys_and_placeholders(name):
    source, target = flatten(TRANSLATIONS['strings.json']), flatten(TRANSLATIONS[name])
    assert source.keys() == target.keys()
    for key, text in target.items():
        assert text.strip(), key
        assert placeholders(text) == placeholders(source[key]), key


def test_english_matches_the_source():
    assert TRANSLATIONS['translations/en.json'] == TRANSLATIONS['strings.json']


@pytest.mark.parametrize('category', FLOWS)
def test_every_step_has_texts_and_every_text_a_step(category):
    flow = FLOWS[category]
    steps = {name.removeprefix('async_step_') for name in dir(flow) if name.startswith('async_step_')
             and getattr(flow, name).__module__ == config_flow.__name__}
    texts = TRANSLATIONS['strings.json'][category]
    assert set(texts['step']) == steps - SILENT
    assert set(texts['progress']) <= steps
    for name, step in texts['step'].items():
        assert set(step.get('menu_options', {})) <= steps, name
        assert set(step.get('menu_option_descriptions', {})) <= set(step.get('menu_options', {})), name


@pytest.mark.parametrize('name', TRANSLATIONS)
def test_placeholders_only_where_the_frontend_fills_them(name):
    for path, text in flatten(TRANSLATIONS[name]).items():
        if path[0] in FLOWS and path[1] == 'step' and path[-1] != 'description':
            assert not placeholders(text), path


@pytest.mark.parametrize('name', TRANSLATIONS)
@pytest.mark.parametrize('section', ['step', 'progress', 'error'])
def test_setup_and_options_share_their_texts(name, section):
    setup, options = (TRANSLATIONS[name][x][section] for x in FLOWS)
    assert options == {key: setup[key] for key in options}
