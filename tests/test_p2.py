import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'custom_components' / 'tuya_beacon'))
from beacon.p2 import advertisement, frame, pack


class P2Tests(unittest.TestCase):
    def test_published_unicast_vector(self):
        # Joe Koop, ha-tuya-beacon-plug, MIT.
        data = frame(0x8001, 2, 0x0123, bytes.fromhex('0111010324000001f4'), b'abcdefghijklmnop',
                     bytes.fromhex('00112233445566778899aabbccddeeff'))
        self.assertEqual(data.hex(), '0b8001000201230565fd940f46363fa6f45cd1a88a8e1bc25887')

    def test_published_mesh_example(self):
        # AzaOne, tuya-beacon-mesh-p2-controller, MIT.
        data = frame(0x7df9, 5, 0x1234, bytes.fromhex('011101'), b'0123456789abcdef',
                     bytes.fromhex('0102030405060708090a0b0c0d0e0f10'))
        self.assertEqual(data.hex(), '0b7df90005123405' '33' 'ea17c6a573426c642bab6266a6479c3f' 'f6')
        raw = advertisement(data)
        self.assertEqual((len(raw), raw[:5].hex()), (31, '0201061b03'))

    def test_pack_starts_a_new_block_when_full(self):
        value = b'\0\0\3\xe8'
        blocks = pack([(1, 1, b'\1'), (2, 4, b'\0'), (3, 2, value), (4, 2, value)])
        self.assertEqual([x.hex() for x in blocks], ['0111010241000324000003e8', '0424000003e8'])

    def test_rejects_out_of_range_fields(self):
        key = b'k' * 16
        for args in ((0x10000, 1, 1, b'', key, key), (1, 1, 0x10000, b'', key, key),
                     (1, 1, 1, b'x' * 17, key, key), (1, 1, 1, b'', b'short', key)):
            with self.assertRaises(ValueError):
                frame(*args)


if __name__ == '__main__':
    unittest.main()
