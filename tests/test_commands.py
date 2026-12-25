import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'custom_components' / 'tuya_beacon'))
from beacon.commands import FEATURES, apply, data_points, merge, upgrade_state, validate


def points(body, state=None, remote=False, features=FEATURES):
    body = validate(body, features)
    return [(number, value.hex()) for number, _, value in data_points(body, apply(state or {}, body, features), remote)]


class CommandTests(unittest.TestCase):
    def test_invalid_bodies(self):
        nan = float('nan')
        for body in ({}, [], None, {'other': 1}, {'on': 1}, {'effect': 'Pink'}, {'effect': ['Red']},
                     {'hs': [nan, 1]}, {'hs': [1]}, {'hs': [361, 1]}, {'hs': [10 ** 400, 1]}, {'hs': [1, float('inf')]}, {'hs': [True, 1]}, {'hs': 'ab'},
                     {'brightness': True}, {'brightness': 0}, {'brightness': 101}, {'brightness': 5.0},
                     {'white': 0}, {'color_temp': 1999}, {'color_temp': nan},
                     {'effect': 'Red', 'hs': [0, 100]}, {'white': 5, 'color_temp': 3000}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                validate(body, FEATURES)

    def test_missing_feature(self):
        for body in ({'effect': 'Red'}, {'hs': [0, 0]}, {'white': 5}, {'color_temp': 3000}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                validate(body, ['brightness'])

    def test_off_wins_over_everything_in_the_same_body(self):
        self.assertEqual(points({'on': False, 'effect': 'Red'}), [(1, '00')])

    def test_colour(self):
        self.assertEqual(points({'hs': [240.4, 50], 'brightness': 30}), [(2, '01'), (11, '00f0321e')])
        self.assertEqual(points({'hs': [360, 50], 'brightness': 30}, remote=True),
                         [(2, '01'), (11, '00006464'), (19, '02012c')])

    def test_remote_shows_unsaturated_colours_as_white(self):
        old = ['color', 'brightness']
        white = [(2, '00'), (3, '000001f4')]
        self.assertEqual(points({'hs': [0, 49], 'brightness': 50}, remote=True, features=old), white)
        self.assertEqual(points({'brightness': 50}, {'mode': 'color', 'hs': [0, 0]}, True, old), white)
        self.assertEqual(points({'hs': [0, 50]}, remote=True, features=old), [(2, '01'), (11, '00006464')])
        self.assertEqual(points({'hs': [0, 0]}), [(2, '01'), (11, '00000064')])
        self.assertEqual(apply({}, {'hs': [0, 0]}, old), {'mode': 'color', 'hs': [0, 0]})

    def test_white_and_temperature(self):
        self.assertEqual(points({'white': 1}), [(2, '00'), (3, '0000000a')])
        self.assertEqual(points({'on': True, 'color_temp': 4600}),
                         [(1, '01'), (2, '00'), (3, '000003e8'), (4, '000001f4')])
        self.assertEqual(points({'color_temp': 2000})[-1], (4, '00000000'))
        self.assertEqual(points({'color_temp': 6500})[-1], (4, '000003e8'))

    def test_brightness_keeps_the_current_mode(self):
        self.assertEqual(points({'brightness': 50}, {'mode': 'color', 'hs': [120, 80]}), [(2, '01'), (11, '00785032')])
        self.assertEqual(points({'brightness': 50}, {'mode': 'color_temp', 'color_temp': 6500}),
                         [(2, '00'), (3, '000001f4'), (4, '000003e8')])
        self.assertEqual(points({'brightness': 50}, {'mode': 'color', 'hs': [120, 80]}, features=['brightness']),
                         [(2, '00'), (3, '000001f4')])

    def test_effect_follows_hs(self):
        state = apply({}, {'effect': 'Blue'}, FEATURES)
        self.assertEqual(state, {'mode': 'color', 'effect': 'Blue', 'hs': [240, 100]})
        self.assertNotIn('effect', apply(state, {'hs': [240, 90]}, FEATURES))
        self.assertEqual(apply(state, {'hs': [360, 100]}, FEATURES)['effect'], 'Red')
        self.assertNotIn('effect', apply(state, {'white': 10}, FEATURES))

    def test_merge(self):
        for pending, body, expected in (
                ({'on': True, 'effect': 'Red'}, {'hs': [1, 2]}, {'on': True, 'hs': [1, 2]}),
                ({'effect': 'Red'}, {'brightness': 5}, {'effect': 'Red', 'brightness': 5}),
                ({'brightness': 5}, {'white': 50}, {'white': 50}),
                ({'on': True, 'effect': 'Red'}, {'on': False}, {'on': False})):
            merge(pending, body)
            self.assertEqual(pending, expected)

    def test_old_state(self):
        self.assertEqual(upgrade_state({'on': True, 'effect': 'Green'})['hs'], [120, 100])
        self.assertEqual(upgrade_state({'on': True}), {'on': True})


if __name__ == '__main__':
    unittest.main()
