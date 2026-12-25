"""Decode the observed Tuya Beacon advertisements, not generic Tuya BLE."""
from datetime import datetime, timezone
from .codec import ad_fields


def candidate(address, raw, rssi):
    try:
        manufacturer = ad_fields(raw).get(0xff, b'')
    except ValueError:
        return None
    if len(manufacturer) != 29 or manufacturer[:2] != b'\x07\xd0':
        return None
    payload = manufacturer[2:]
    if payload[0] not in (1, 4) or payload[1:7] != address:
        return None
    mac = address.hex(':').upper()
    return {'mac': mac, 'name': 'Tuya Beacon ' + address[-3:].hex().upper(),
            'protocol': 'p1_remote', 'profile': 'unverified_beacon',
            'identity_source': 'embedded_static_mac', 'manufacturer_id': '0xd007',
            'capabilities_verified': [],
            'pairing': payload[0] == 1, 'rssi': rssi,
            'last_seen': datetime.now(timezone.utc).isoformat()}


def scan(radio, seconds):
    found = {}
    for address, raw, rssi in radio.listen(seconds):
        item = candidate(address, raw, rssi)
        if item:
            found[item['mac']] = item
    return sorted(found.values(), key=lambda x: x['rssi'], reverse=True)
