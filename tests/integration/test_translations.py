"""The wizard tests check every dialog they open; this keeps the files aligned."""
import re

import pytest

from conftest import TRANSLATIONS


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
        assert set(re.findall(r'{\w+}', text)) == set(re.findall(r'{\w+}', source[key])), key


def test_english_matches_the_source():
    assert TRANSLATIONS['translations/en.json'] == TRANSLATIONS['strings.json']
