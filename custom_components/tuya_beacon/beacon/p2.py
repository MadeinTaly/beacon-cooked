"""Tuya Beacon P2 frames: XXTEA with the local key, then XOR with the beacon key."""
from .codec import crc, xxtea


def pack(points):
    """Pack (id, type, value) entries into as few 16-byte blocks as possible."""
    blocks = []
    for number, kind, value in points:
        entry = bytes([number, kind << 4 | len(value)]) + value
        if blocks and len(blocks[-1]) + len(entry) <= 16:
            blocks[-1] += entry
        else:
            blocks.append(entry)
    return blocks


def frame(source, node, sequence, payload, local_key, beacon_key):
    if len(payload) > 16 or len(local_key) != 16 or len(beacon_key) != 16:
        raise ValueError('Invalid P2 payload or key length')
    if not all(0 <= x <= 0xffff for x in (source, node, sequence)):
        raise ValueError('Invalid P2 address or sequence')
    plain = payload.ljust(16, b'\0')
    header = b''.join(x.to_bytes(2, 'big') for x in (source, node, sequence)) + bytes([5, crc(plain)])
    cipher = xxtea(plain, local_key)
    # The checksum input clears the two low bits of the 0x0b type byte.
    return (b'\x0b' + header + bytes(a ^ b for a, b in zip(cipher, beacon_key)) +
            bytes([crc(b'\x08' + header + cipher)]))


def advertisement(data):
    return b'\x02\x01\x06\x1b\x03' + data
