# Truma iNet X BLE → MQTT bridge (Docker, any Linux with BlueZ)

Control a Truma Combi heater through its **iNet X** panel over Bluetooth Low
Energy, with Home Assistant auto-discovery over MQTT.

This is a fork of [daaaaan/truma-inetx-ble](https://github.com/daaaaan/truma-inetx-ble),
which reverse-engineered the protocol and ran it on a Victron Cerbo GX. All
the protocol work is upstream's. This fork:

- runs as a plain Docker container on any Linux box with BlueZ, instead of a
  Venus OS service. The Cerbo `run` script and the Venus D-Bus export are
  removed;
- is configured through environment variables (or `config.json`), with no
  hardcoded `hci1`, `/data/dbus-truma` or broker IP;
- **fixes the thermostat**: Home Assistant's setpoint now goes to
  `AirHeating.TgtTemp`, the value the panel shows and the heater regulates to.
  Upstream sent `RoomClimate.TgtTemp`, which the panel accepts and echoes back
  but does not pass on. The HA setpoint also no longer flaps between the two
  values;
- **pairs the way the panel actually does it**: the client starts the pairing,
  and the passkey is optional (see [Pairing](#pairing));
- never connects to an unpaired panel, because that only loops on errors while
  holding the panel's link;
- exposes the diesel switch only for diesel heaters and the electric element
  only for E models;
- binds the REST API to `127.0.0.1` by default. It can command a gas heater.

Tested on a **Truma Combi 6 E (gas + electric)** with an iNet X panel,
2026-11. Upstream tested a Combi D 4 E (diesel).

```
Truma iNet X panel  <--BLE-->  Linux box (BlueZ)  --MQTT-->  Home Assistant
                                     |
                               REST API / setup UI (127.0.0.1:8090)
```

## Running it

Needs BlueZ on the host (`bluetoothd` running) and an MQTT broker. The
container talks to the host's BlueZ through the system D-Bus socket, so it
needs no privileges or device access, only `/run/dbus` mounted.

```bash
cp docker-compose.example.yml docker-compose.yml   # adjust the environment
docker compose up -d
docker logs -f truma-inetx
```

On SELinux hosts (Fedora, openSUSE MicroOS…), uncomment
`security_opt: [label:disable]`, or the container cannot reach the D-Bus
socket.

### Configuration

Environment variables take precedence over `$TRUMA_DATA_DIR/config.json`,
which the setup UI writes.

| Variable | Default | Notes |
|---|---|---|
| `TRUMA_DATA_DIR` | `/data` | `config.json` and `.truma_identity.json`. Mount it as a volume |
| `TRUMA_BLE_ADAPTER` | `hci0` | or a full path like `/org/bluez/hci1` |
| `TRUMA_MQTT_HOST` | (empty: MQTT off) | setting it enables MQTT |
| `TRUMA_MQTT_PORT` | `1883` | |
| `TRUMA_REST_BIND` | `127.0.0.1` | `0.0.0.0` exposes heater control to the network |
| `TRUMA_REST_PORT` | `8090` | |
| `TRUMA_FUEL` | `gas` | `diesel` adds the DieselLevel switch |
| `TRUMA_ELECTRIC` | `false` | `true` on Combi **E** models: 900/1800 W element |
| `TRUMA_DEVICE_NAME` | `Truma Combi` | HA device name. Entity ids derive from it the first time they appear |
| `TRUMA_DEVICE_MODEL` | `Combi (iNet X)` | |
| `TRUMA_FAN_MODE_LABELS` | `Fast,Comfort` | names of the two Heating Fan options, in that order, e.g. `Rápido,Confort` to match a Spanish panel |

The pairing identity (`.truma_identity.json`) is what the panel remembers,
together with the BlueZ bond on the host (`/var/lib/bluetooth`). **Losing
either one means pairing again at the panel.**

## Pairing

Once, at the panel:

1. On the panel: **Settings → Bluetooth → "Connect a new device"**. It shows
   its name (`Truma iNetX-XXXXXX`) and waits. It shows no code yet.
2. Scan, and take the address from this scan, because the panel advertises
   with **rotating private addresses**:
   `curl -s -XPOST 127.0.0.1:8090/api/setup/scan`
3. Pair: `curl -s -XPOST 127.0.0.1:8090/api/setup/pair -d '{"address":"XX:XX:XX:XX:XX:XX"}'`.
   Alternatively, use `ssh -L 8090:127.0.0.1:8090 <box>` and open
   `http://localhost:8090/setup`.
4. Restart the container: `docker restart truma-inetx`.

On the Combi 6 E panel, the bond completed right after the client started it,
**with no passkey at all**. The panel then said it had connected a new device,
giving the host adapter's address. If your panel does show a 6-digit code,
send it while the pair request is still running (BLE gives ~30 s):
`curl -s -XPOST 127.0.0.1:8090/api/setup/passkey -d '{"passkey":123456}'`.
You can also pass `"passkey"` in the pair request if you already know it.

After bonding, BlueZ knows the panel by its **identity address** (public and
stable). `bluetoothctl devices` then lists it as `Truma iNetX-…` with
`Bonded: yes`. The rotating addresses seen before pairing no longer matter.
The panel keeps several clients: the phones with the Truma app keep working.

## Home Assistant entities

| Entity | Type | Notes |
|--------|------|-------|
| Room Heating | climate | mode off/heat/fan, **setpoint = AirHeating.TgtTemp**, current temp |
| Water Heating Mode | select | off / 40 / 60 / 70 |
| Room / Water / Internal Temperature | sensor | °C |
| Heating Fan | select | Fast / Comfort (`AirHeating.Mode`): the blower setting while heating, the same one as on the panel |
| Fan Level | number | 0–10 (`AirCirculation.FanLevel`). **Ventilation only**: unavailable unless the climate is in `fan_only` |
| Flame | binary_sensor | on while making heat (`System.FlameStatus` 1), also with the electric element. Off when idle (2) |
| BLE Connected | binary_sensor | |
| Fault | binary_sensor | on while any device raises a fault (`ErrorReset.ErrCode`) |
| Fault Code | sensor | `ok`, or the number the panel shows without its letters (`517` = E517H, no gas). Several are joined with commas. The `errors` attribute has severity, resettable and the device that raised each one |
| Electric Heating | select | Off / 900W / 1800W, only with `TRUMA_ELECTRIC=true` |
| Gas | switch | Gas source on/off (`EnergySrc.GasLevel`), the same setting as the panel. Replaces the read-only `Gas Enabled` binary sensor. Not with `TRUMA_FUEL=diesel` |
| Diesel Heating | switch | only with `TRUMA_FUEL=diesel` |

Entities that the configuration disables are removed from HA: an empty
retained discovery config is published for them.

### Faults

Each device publishes the list of the faults it is raising right now, as
`[{"sev": 2, "code": 517, "resettable": 1}]`, empty when healthy. The bridge
merges the lists. The number is the one in Truma's manuals, such as 507/516/517
(gas supply interrupted), 408 (Combi E in mixed mode without gas, heating on
electricity only) or 412 (window above the flue open). 517 on a Combi 6 E and
412 have been seen on the bus by
[hass-truma-inetx](https://github.com/rpodgorny/hass-truma-inetx); the others
come from the manuals. There is no reset button: a Combi 6 E describes
`ErrorReset.Req` as read-only, so acknowledge the fault on the panel.

## REST API

On `127.0.0.1:8090`:

```bash
curl -s 127.0.0.1:8090/api/status
# setpoint 19.0 °C (values in tenths of °C)
curl -s -XPOST 127.0.0.1:8090/api/command -H 'Content-Type: application/json' \
  -d '{"topic":"AirHeating","param":"TgtTemp","value":190}'
```

| Topic | Parameter | Values | Notes |
|-------|-----------|--------|-------|
| AirHeating | TgtTemp | 50–300 | **the thermostat setpoint** (tenths of °C) |
| AirHeating | Mode | 0=fast, 1=comfort | "Rápido"/"Confort" on the panel |
| RoomClimate | Mode | 0=off, 3=heating, 5=venting | sent to the panel |
| RoomClimate | TgtTemp | 160–300 | panel-side copy, **not** passed to the heater |
| WaterHeating | Mode | 0=40, 1=60, 2=70 °C | |
| WaterHeating | Active | 0/1 | |
| EnergySrc | ElectricLevel | 0=off, 1=900 W, 2=1800 W | E models |
| EnergySrc | GasLevel | 0 = off, 1 = on | Gas models |
| EnergySrc | DieselLevel | 0/1 | diesel models |
| AirCirculation | FanLevel | 0–10 | only acts in venting mode (RoomClimate.Mode 5); while heating it reads 0 and writes do nothing |

The built-in dashboard page at `/` is upstream's and has not been checked
against a gas model. Its mode buttons do not match the enum above. Prefer HA
or the API.

## Protocol

The protocol notes are upstream's, from BLE traffic analysis:
[`docs/truma-inetx-protocol-reference.md`](docs/truma-inetx-protocol-reference.md).
In short, the stack is GATT → transport handshake → TruMessageV3 (16-byte
header: dest, src, control) → MBP (subscribe / write / info / parameter
discovery) → CBOR `{tn, pn, v}`. Commands for `RoomClimate` go to the panel
(`0x0101`). `AirHeating`, `WaterHeating` and `EnergySrc` go to the heater
(`0x0201`).

## Layout

```
truma_inetx/          the service (python -m truma_inetx.main)
  main.py             orchestrator: BLE loop, MQTT, REST, setup actions
  ble_transport.py    BlueZ D-Bus connection + transport FSM
  protocol.py         V3 frame builder/parser
  truma_state.py      state model + command validation
  mqtt_ha.py          MQTT + HA discovery
  pairing.py          scan / pair agent / unpair
  rest_api.py         REST API and setup UI
  config.py           defaults < config.json < environment
docs/                 protocol reference (upstream)
scripts/              upstream's reverse-engineering tools, unchanged
                      (they still assume hci1 and a Cerbo)
```

## License

Upstream publishes no licence. This fork exists under GitHub's fork terms, and
any code here remains its authors'. Not affiliated with Truma or Victron. Use
at your own risk: it controls a gas appliance.
