# Beacon Cooked

### Local Tuya Beacon control · Home Assistant · MQTT

![Beacon Cooked](docs/beacon-cooked-banner.png)

Unofficial local control of Tuya Beacon Bluetooth lights from Home Assistant. Commands
are sent as Bluetooth advertisements by a Linux adapter. No Tuya cloud is used for commands.

[Install through HACS](https://my.home-assistant.io/redirect/hacs_repository/?owner=MadeinTaly&repository=beacon-cooked&category=integration)
· [First verified WRGB spotlight](docs/devices/wrgb-spotlight.md)
· [Report another device](https://github.com/MadeinTaly/beacon-cooked/issues/new)

## What is verified

**Seen on a real lamp:** red, blue and purple, through the P1 virtual remote, on one
AliExpress WRGB spotlight. The off command is sent but was never formally checked there.

**Not yet tried on a physical lamp:** everything new in 0.4.0. That is brightness, white,
colour temperature, P1 with a key, P2, and repeated commands. These are checked only by
automated tests and published test vectors. See [validation](docs/validation.md).

## Which connection type do I need?

Not sure? Start with **Search for the light**. It needs no keys. The table is for lamps that
do not react to it.

Use a BLE scanner app that shows raw advertisement data.

| | P1 virtual remote | P1 with beacon key | P2 "Beacon Mesh" |
|---|---|---|---|
| How to recognise it | Lamp advertises manufacturer id `0xD007` with its own MAC inside | Same as P1 virtual remote | App commands are a 26-byte frame in the 16-bit UUID list (AD type `0x03`). A scanner may show 13 odd UUIDs |
| Typical device | WRGB spotlight | P1 bulbs | Common RGBCCT AliExpress bulbs |
| Data you need | None | Lamp MAC, beacon key | Local key, beacon key, node id |
| Colour | Hue only | Hue and saturation | Hue and saturation |
| Brightness | Yes | Yes | Yes |
| White, 2700-6500 K | Optional, depends on the lamp | Yes | Yes |
| Physical status | Red, blue, purple seen. Rest not tested | Not tested | Not tested |

On the virtual remote path the lamp firmware ignores saturation. Pale
colours (saturation below 50%) are therefore sent as white light, which works only if the lamp
has a white channel.

Earlier versions of this page said brightness could not be controlled there. That was wrong:
the lamp demo in Tuya's public SDK accepts separate data points for colour brightness (19),
white brightness (3) and colour temperature (4). Your lamp's firmware may differ.

Tuya sockets, and Tuya Bluetooth devices that need a connection, are not supported.

## Install in Home Assistant

You need Home Assistant 2026.9 or newer.

1. Open the HACS link above and download the integration. Or copy
   `custom_components/tuya_beacon` into the `custom_components` folder of your HA configuration.
2. Restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration** and search for **Beacon Cooked**.
4. Choose where the Bluetooth adapter is:
   - **On this Home Assistant:** it sends the commands itself.
   - **On another computer:** install the [gateway](#gateway-on-another-machine) there first,
     then enter its address and token.
5. Follow the steps to find, bind and test the light. Home Assistant turns it red, then blue,
   and asks what you saw. Answer yes only if the real lamp did it.

**Adapter.** Local mode needs Linux and raw Bluetooth (HCI) access. In Docker, LXC and
virtual machines the adapter usually stays with the host: install the gateway on the host. A
dedicated adapter is recommended. Sharing one with Home Assistant's own scanner is handled.
ESPHome Bluetooth proxies cannot transmit these commands.

### Add a P1 lamp without a key

Switch the lamp on, near the adapter, and choose **Search for the light**. If it is new, put
it in pairing mode first. When asked, switch it off, press **It is off, start** and switch it
back on at once: binding lasts 15 seconds. Do not switch on other lamps meanwhile, or they
may bind too. This is a normal power cycle: do not factory-reset a working lamp for it. Some
lamps must first be activated in the Tuya app.

Lamps bound to the same virtual remote act as one group. Separate control of several lamps
has not been tested physically.

### Add a lamp with keys

Each key is 16 characters or 32 hexadecimal digits. No scan is needed. These MIT-licensed
projects explain the keys and published the protocol notes and test vectors used here.
Thanks to their authors.

| Project | Useful for |
|---|---|
| [AzaOne/tuya-beacon-mesh-p2-controller](https://github.com/AzaOne/tuya-beacon-mesh-p2-controller) | P2 lamps: getting the local key, beacon key and mesh addresses |
| [jkoop/ha-tuya-beacon-plug](https://github.com/jkoop/ha-tuya-beacon-plug) | P2 plugs: how the beacon key and node id are learned from app commands |
| [M4th12/ha-tuya-beacon-p1](https://github.com/M4th12/ha-tuya-beacon-p1) | P1 bulbs: beacon key use and packet format. It does not say how to get the key |

Pairing a lamp again in the app changes its local key. Never post keys in issues or logs.

## How it behaves

- **State is the last command, never lamp feedback.** The lamp does not report changes made
  in the app, power cuts, or missed commands.
- The newest command wins. Older commands still waiting for the radio are dropped or merged.
- Each command is repeated once in the background, because advertisements can be missed.
- From the integration page you can add, test, rebind or remove lights, choose the features of
  each light, change the connection, renew the token and download diagnostics.

## Gateway on another machine

On a Debian-based host with a Bluetooth adapter:

```sh
git clone https://github.com/MadeinTaly/beacon-cooked
cd beacon-cooked
sudo sh gateway/install.sh
```

The installer creates `/etc/tuya-beacon/config.json` with a random token and the
`tuya-beacon` service. Enter `http://HOST:8787` and the token in Home Assistant. On other
distributions, follow the steps in `gateway/install.sh` by hand.

**Security.** Use a trusted LAN. The token is not encrypted over HTTP. For HTTPS, put a local
reverse proxy in front and use its URL. Do not expose the API publicly. The service runs as
root for Bluetooth access, with restricted capabilities and filesystem writes. The
configuration holds the token and lamp keys: keep it readable only by root.

**Back up the sequence counters.** Keep `/var/lib/tuya-beacon/state.json` together with
`/etc/tuya-beacon/config.json`. Lamps ignore commands with an old counter. In local mode both
files are in `/config/.storage/beacon_cooked/`. Keep `gateway_id` and light ids unchanged.

## Upgrade from 0.3.1

Entities, unique ids, effects and MQTT topics do not change. Update in HACS and restart Home
Assistant. If you use a gateway, run `git pull` and the installer again to get the new
features. It keeps your configuration. An old gateway still works, with on/off and effects only.

Lights now also show a colour wheel and a brightness slider. Both are new and not yet tested
on a real lamp.

## MQTT (optional)

The installer adds the MQTT library. Add this to the gateway configuration and restart the service:

```json
"mqtt": {
  "enabled": true,
  "host": "YOUR_BROKER_HOST",
  "port": 1883,
  "prefix": "beacon_cooked",
  "discovery": false
}
```

Optional keys: `username`, `password`, `tls`. Publish `{"state":"ON","effect":"Purple"}` to
`beacon_cooked/LIGHT_ID/set`. The last command is retained on `beacon_cooked/LIGHT_ID/state`,
the gateway status on `beacon_cooked/availability`. MQTT covers on/off and effects only.
Set `discovery` to `true` only if you do not use the HACS integration, or you get two entities.

## Development

```sh
python3 -m unittest discover -s tests
pip install -r requirements_test.txt && pytest
```

The first command needs only the standard library. The second runs the Home Assistant tests.
Physical compatibility always needs a [real lamp test](docs/validation.md).

## Attribution

Protocol and codec reconstructed from the public
[Tuya IoTOS Beacon SDK AK80x](https://github.com/tuya/tuya-iotos-beacon-sdk-ak80x).
Its MIT copyright and license notice are preserved in `gateway/LICENSE-Tuya`.
This project is independent and is not endorsed by Tuya, Home Assistant or HACS.

## License

[GNU AGPL v3.0 only](LICENSE) (`AGPL-3.0-only`). The parts derived from the Tuya SDK keep their MIT notice.

Copyright (c) 2026 MadeinTaly.

Additional term under section 7(b) of the AGPL: copies and modified versions must keep the author attribution to MadeinTaly
and the link to https://github.com/MadeinTaly/beacon-cooked, in the source and in the legal or about notices shown to users, where present.

Versions published before this change stay under the license they were released with.
