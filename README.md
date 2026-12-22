# MeatStick MCP

<img src="docs/meatstick-fuggler.jpeg" alt="A MeatStick plush in the style of a Fuggler doll, with human teeth and googly eyes, stuck into a plush steak" align="left" width="400">

An unofficial MCP server for the MeatStick WiFi Bridge. Ask your agent "what's cooking?" to check temperatures, warming trends and how old the readings are. You can also ask it to mute the bridge or turn the beeps back on.

This project is not affiliated with or endorsed by The MeatStick or Soma Labs LLC. It relies on undocumented behavior that could change or stop working at any time.

<br clear="left">

## Is it any good?

Yes.

## Tools

- `meatstick_status`: bridge silent mode (`null` if unknown), current cooks, temperatures, targets, the warming trend and notes about anything wrong.
- `meatstick_history`: temperatures over a whole cook.
- `meatstick_set_silent_mode`: mute the bridge with `enabled: true` or restore sound with `enabled: false`.

The server cannot start, stop or change a cook.

### Sound control

**Anyone who can reach this server can silence the entire bridge**, including potential target and safety alerts. Starting the server leaves the bridge's sound setting unchanged.

Sound control uses local TCP port 1280 and needs no internet. The server waits up to 45 seconds for a new bridge broadcast to confirm the setting. If confirmation times out, check `meatstick_status` before retrying. Bridges that don't report `SilentMode` cannot use this tool.

## How it works

The bridge announces its current cooks on the local network, on UDP port 23857. The bridge has no known way to read temperatures locally, so the server downloads them from MeatStick's cloud, where the bridge and the app upload them. You need an internet connection, but the server does not ask for your MeatStick login.

## Requirements

- A MeatStick WiFi Bridge. Only the BR500 with firmware 9.13 has been tested.
- An always-on machine on the same subnet or VLAN as the bridge, so it can hear the broadcasts. Guest networks often block them. Docker's host networking is used to receive the broadcasts, which rules out Docker Desktop; on macOS, use the uv path instead.

### Bridge discovery

The server listens for broadcasts about every 35 seconds. It uses a single bridge automatically and follows its hardware address (`bridge_id`) if its IP changes. It keeps listening even if the first request times out. After three minutes without a broadcast, it marks that bridge offline.

If the server has seen multiple bridges, `meatstick_status` lists them, including offline ones. Pass `bridge_id` to get that bridge's cooks, request history for its only cook or change its sound. For a specific cook, pass `cook_id` alone to `meatstick_history`. During the first 45 seconds of automatic discovery, sound changes also require a bridge ID.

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

The first request after a restart can take up to 45 seconds, while the server waits for the bridge's next announcement.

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

- The cooker sensor sits beside the meat, where the air is cooler, so it often reads below the real cooker temperature. Check a thermometer at the grate before adding heat.
- The lowest meat reading is 32°F, even when the meat is colder.
- Results are labeled °F. Cooks set to Celsius in the app are untested.
- This is not a food-safety device. Confirm doneness with a separate thermometer.

## Tests

```sh
uv run --extra dev pytest
```

## License

MIT
