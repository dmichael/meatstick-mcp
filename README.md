# MeatStick MCP

<img src="docs/meatstick-fuggler.jpeg" alt="A MeatStick plush in the style of a Fuggler doll, with human teeth and googly eyes, stuck into a plush steak" align="left" width="400">

An unofficial MCP server for the MeatStick WiFi Bridge. Start a cook in the MeatStick app, then ask your assistant how the food is warming, whether the cooker is holding steady or when MeatStick expects the cook to finish.

The server finds the bridge on your network. You don't need a fixed IP, a MeatStick login or Bluetooth on the computer running the server. **Live temperatures need internet access.** The optional [local archive](#save-cooks-locally) works offline.

[Run it](#run-it) · [Connect an MCP client](#connect-an-mcp-client) · [Troubleshooting](#troubleshooting)

This project is not affiliated with or endorsed by The MeatStick or Soma Labs LLC. It relies on undocumented behavior that could change or stop working at any time.

<br clear="left">

## Is it any good?

Yes.

## What you can ask

| Ask your assistant | MCP tool | Tested on a BR500 |
| --- | --- | --- |
| “What's cooking, and how fresh are the readings?” | `meatstick_status` | Yes |
| “Did the heat recover after that last dip?” | `meatstick_history` | Yes |
| “Compare my last two cooks.” | `meatstick_archive` | Reads saved data without a bridge |
| “Mute the bridge until I turn sound back on.” | `meatstick_set_silent_mode` | Mute confirmed by broadcast |
| “Dismiss just this alarm.” | `meatstick_dismiss_alarm` | Experimental: simulated command only |
| “Change the early warning to 155°F. Leave the target alone.” | `meatstick_update_cook` | Experimental: live data, simulated write |

**You still need the app to pair a Stick and start or stop a cook.** The BR500 announces active cooks, not idle probes. A Wi-Fi-only start hasn't been verified.

## How it works

The bridge announces active cook IDs on UDP port 23857. The server uses those IDs to read temperatures, history and settings from MeatStick's cloud. Readings normally arrive every one to two minutes.

Commands go directly to the bridge on TCP port 1280. Sound controls work without internet. Cook edits also need the cloud because the bridge expects the complete settings, including alerts you didn't ask to change.

## Requirements

- A MeatStick WiFi Bridge. Only the BR500 with firmware 9.13 has been tested.
- An always-on machine on the same subnet or VLAN as the bridge, so it can hear the broadcasts. Guest networks often block them. Docker's host networking is used to receive the broadcasts, which rules out Docker Desktop; on macOS, use the uv path instead.

### Bridge discovery

The server listens for broadcasts about every 35 seconds. It uses a single bridge automatically and follows its hardware address (`bridge_id`) if its IP changes. It keeps listening even if the first request times out. After three minutes without a broadcast, it marks that bridge offline.

If the server has seen multiple bridges, `meatstick_status` lists them, including offline ones. Pass `bridge_id` to get that bridge's cooks, request history for its only cook or send commands. For a specific cook, pass `cook_id` alone to `meatstick_history`. During the first 45 seconds of automatic discovery, commands also require a bridge ID.

To listen only to a fixed IP, set `MEATSTICK_BRIDGE_IP` to that address. This filter still requires broadcasts.

## Run it

No configuration is required. The server listens on `127.0.0.1:9305` by default.

Clone the repository first:

```sh
git clone https://github.com/dmichael/meatstick-mcp && cd meatstick-mcp
```

With Docker Compose 2.24 or newer on Linux:

```sh
docker compose up -d --build
```

Or with [uv](https://docs.astral.sh/uv/), which needs Python 3.11 or later and will download it if asked:

```sh
uv run --python 3.12 meatstick-mcp
```

For optional settings, copy `.env.example` to `.env` and uncomment the lines you need. Compose reads it automatically. With uv, run `uv run --python 3.12 --env-file .env meatstick-mcp`.

### Connect an MCP client

The server speaks MCP over streamable HTTP. Add it to clients that accept a local server URL (such as Cursor) as:

```
http://127.0.0.1:9305/mcp
```

Use the exact address in `MEATSTICK_HTTP_HOST`, not `localhost`, and note that `0.0.0.0` won't work as a client URL. To reach the server from other machines, set `MEATSTICK_HTTP_HOST` to this machine's LAN address and use that same address in the URL everywhere, including on this machine.

Claude Desktop runs MCP servers as local commands and cannot take a URL directly, so bridge it with [`mcp-remote`](https://www.npmjs.com/package/mcp-remote) (needs Node.js) in `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "meatstick": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "http://127.0.0.1:9305/mcp", "--allow-http"]
    }
  }
}
```

### Check the connection

Ask your assistant to call `meatstick_status`. Discovery can take up to 45 seconds after startup. An online bridge with an empty `cooks` list means there's no active cook. If the bridge is offline, any listed cooks are from its last broadcast.

## Reading a cook

Status includes the current temperatures, reading ages, targets and a 30-minute warming trend. When available, it also reports peaks, battery voltage, time since the last uploaded probe beacon and MeatStick's estimated finish. A recent beacon can't rule out intermittent Bluetooth drops. Voltage isn't a battery percentage.

`meatstick_history` returns up to 40 readings per series by default. Request `points: 500` to see more detail. For probes with multiple internal sensors, status and history include the numbered channels. If there's no recent primary reading, the server uses the coolest recent channel for the main reading and its trend.

The handle measures air beside the food. Cold food and evaporation can pull that reading down, especially early in a cook. It often gets closer to the surrounding air temperature as the surface dries. Look for repeated dips and recoveries over several heating cycles before adjusting the heat. Check a grate thermometer a few inches from the food if the temperature keeps falling.

## Save cooks locally

Recording is off by default. To enable it with Docker, include the archive file whenever you start or update the service:

```sh
docker compose -f docker-compose.yml -f compose.archive.yml up -d --build
```

With uv, use a private, writable directory outside the checkout:

```sh
mkdir -p -m 700 "$HOME/.local/share/meatstick"
MEATSTICK_ARCHIVE_PATH="$HOME/.local/share/meatstick/cooks.sqlite3" uv run --python 3.12 meatstick-mcp
```

The server checks active cooks about every two minutes, even when no assistant is connected. It saves the available history, including earlier readings from a cook already underway, and checks once more when the cook disappears. It can't recover cooks it never saw. Gaps are possible if uploads fail. The last reading isn't necessarily the finish time.

Call `meatstick_archive` to list 20 cooks in reverse order of discovery. Pass the oldest `archive_id` as `before` for another page, or pass `archive_id` and `points` (2–500) to read a saved curve. Archive IDs are local and can't be used to edit a cook.

The SQLite file retains cook names, timestamps, food targets, sensor readings and a fingerprint of each cloud ID. Anyone with MCP access can read saved cooks. Docker keeps the file in the `cooks` volume across rebuilds. There's no automatic deletion. Starting without the archive option stops recording and hides the history without erasing it.

## Controlling the bridge

**Anyone who can reach this server can change cook settings or silence the entire bridge**, including target and safety alerts. Starting the server changes nothing.

### Dismiss once or stay silent

`meatstick_dismiss_alarm` acknowledges one alarm without changing silent mode. If the probe reconnects and drops out again, the bridge can beep again.

`meatstick_set_silent_mode` takes `enabled: true` to mute or `false` to restore sound. It waits up to 45 seconds for a new broadcast to confirm the change. If that times out, check status before retrying. A `null` value for `silent_mode` means the state is unknown.

### Edit an active cook

1. Call `meatstick_status` and choose the active `cook_id`. Readings are always in °F, but edits take whole degrees in the cook's `source_unit` (`C` or `F`). Pass that value as `unit`.
2. Send only the changes you want. `meat_target` and `target_alarm` are independent. `cooker_target` changes the recipe, **not the appliance thermostat**. To disable alerts, use `early_warning: "off"` or `disable_cooker_alerts: true`.
3. Check the changed values after the next upload. Acknowledgement confirms receipt only. Avoid editing in the app at the same time.

The server preserves omitted fields and blocks edits if the probe beacon is stale or `settings_in_sync` is false. That flag checks timing: the version timestamp may lead the settings timestamp by up to five seconds once a probe beacon is at least two minutes past the version timestamp. The server rereads the settings before sending and cancels if they changed.

## Troubleshooting

If a request returns "No announcement from the MeatStick bridge":

- If you set `MEATSTICK_BRIDGE_IP`, check the address or remove it to discover all bridges.
- Allow inbound UDP on port 23857 in the machine's firewall.
- Keep the machine on the bridge's subnet or VLAN; guest and isolated networks often block broadcasts.
- On macOS, grant the app Local Network permission. A server launched from Terminal is exempt, but one started by `launchd` is not.

## Privacy and security

- The server has no authentication. Keep it on a trusted network and off the internet.
- Discovery trusts unauthenticated LAN broadcasts. Keep bridge IDs, local addresses and cook IDs out of issues and screenshots. Anyone with a cook ID can read its data without a login.

## Limits

- The lowest meat reading is 32°F, even when the meat is colder.
- Celsius conversion and multi-sensor selection have been tested with sample data only.
- This is not a food-safety device. Confirm doneness with a separate thermometer.

## Tests

```sh
uv run --extra dev pytest
```

GitHub Actions tests Python 3.11–3.13, builds the Python packages and validates both Compose configurations. It also starts the Docker image with an empty archive and no external network, then checks the MCP tool list over loopback. No bridge or credentials are needed.

## Container releases

Publishing a GitHub release reruns the checks. If they pass, GitHub Actions pushes the tested Linux amd64 image to `ghcr.io/<owner>/meatstick-mcp:<release-tag>`. Use a Docker-compatible tag such as `v0.1.0`. Pushes and pull requests never publish images. The workflow does not deploy to any hosts.

## License

MIT
