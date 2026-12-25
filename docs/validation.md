# Validation

## v0.4.0

**No v0.4.0 feature has been confirmed on a physical lamp yet.** Automated tests and
published test vectors show that packets are built as documented. They do not show that a
lamp accepts them.

Automated tests on 2026-12-25, all with a simulated radio:

- 94 protocol, radio, gateway and MQTT tests.
- 176 tests inside real Home Assistant, on both 2026.9.3 and 2026.12.3: every setup and
  options dialog, re-authentication, light services and lamps that decode the frames.
- The setup dialogs were also walked through in a browser, in Italian, with a simulated lamp.
- hassfest: no errors.
- On/off, the eight colours and binding send the same bytes, in the same order, as v0.1.0
  and v0.3.1.

| Feature | Automated tests | Real lamp |
|---|---|---|
| P1 virtual remote: red, blue, purple | Yes | Seen with an earlier version |
| P1 virtual remote: off | Yes | Not formally checked |
| P1 virtual remote: brightness, white, colour temperature | Yes | Not tested |
| P1 with beacon key | Yes | Not tested |
| P2 with local key, beacon key and node id | Yes | Not tested |
| Background repeat, newest command wins | Yes | Not tested |

### Physical checklist

Watch the lamp, not the Home Assistant state. Note the lamp model, connection type and adapter.

1. Turn the lamp off, then on.
2. Set red, blue and purple. On P1 virtual remote these must work as in v0.3.1.
3. Set brightness to 100%, 50% and 1% in colour mode.
4. If offered, set white and change its brightness.
5. If offered, set 2700 K, then 6500 K. The first must look warmer.
6. With keys only: set a hue at 100% and at 30% saturation. The second must look paler.
7. Move the brightness slider quickly. The lamp must end on the last value.
8. Send one command and wait. The background repeat must cause no visible flicker.
9. Restart Home Assistant or the gateway, then send a command. The lamp must still obey.
10. With two lamps: command one. The other must not change.

Report results in an [issue](https://github.com/MadeinTaly/beacon-cooked/issues/new). Remove keys and MAC addresses first.

## v0.3.1 (history)

Tested on 2026-10-07. Stable scope: control of the already associated, verified
AliExpress WRGB spotlight using the Linux Bluetooth service and native Home Assistant
integration or MQTT. Stability here does not establish support for unknown Tuya devices.

### Automated checks

- Nine codec/discovery/gateway/MQTT unit tests passed.
- Six wizard tests passed inside Home Assistant 2026.9.3, including the complete
  discovery → selection → binding → color test → confirmation software flow with
  a simulated API, cancellation and isolation checks.
- Python compilation, JSON parsing and installer shell syntax passed.
- Real end-to-end tests passed from inside the HA Docker container in an LXC:
  HA light services → authenticated HTTP → CSR Bluetooth 4.0 HCI transmission;
  actual HA options wizard → color test → cancellation → save/reload;
  actual discovery wizard → HCI scan; MQTT broker → shared transmission path.
- Invalid HTTP credentials and invalid color commands were rejected.
- The same real end-to-end suite passed after restarting the Bluetooth service.
  Persisted counters advanced and the original commanded state was restored.
- HACS downloaded the tagged integration into the real installation.

The automated discovery scan ran with the lamp out of pairing mode. It verifies
execution and the no-device path, not fresh physical discovery or association.
Successful HCI commands and optimistic state are not lamp acknowledgements.

### Physical observations

The owner previously confirmed red, blue and purple on the actual spotlight.
Blue was also confirmed after a command from the real HA configuration wizard.
A raw local Intel AX211 probe and extended-advertising transmission succeeded;
the remote CSR adapter uses legacy advertising.

### Not physically validated end to end

- Fresh factory activation without the Tuya app.
- First association through the new discovery wizard.
- Complete local-USB onboarding inside Home Assistant with an exposed adapter.
- Independent control of multiple physical lamps.
- Brightness, saturation and white channels. Version 0.3.1 did not offer them.

## Repeat the real-system checks

Run `python scripts/e2e.py` in a Python environment with access to the HA and
Bluetooth-host APIs. Set `HA_URL`, `HA_TOKEN`, `BEACON_URL`, `BEACON_TOKEN`,
`BEACON_LIGHT_ID` and `HA_LIGHT_ENTITY` privately in the environment. When multiple
Beacon Cooked hosts are configured, also set `HA_CONFIG_ENTRY`. Optional MQTT
validation uses `MQTT_HOST`, `MQTT_PORT` and `MQTT_PREFIX` and requires paho-mqtt.
This script operates an already configured light; it does not confirm physical
output or bind additional remotes.
