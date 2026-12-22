# meatstick-mcp

An unofficial, read-only MCP server for the MeatStick WiFi Bridge. Ask your agent "how's the pork?" and it can read the meat and cooker temperatures, how fast the meat is warming, and how old the readings are.

This project is not affiliated with or endorsed by The MeatStick or Soma Labs LLC. It relies on undocumented behavior that could change or stop working at any time.

## Tools

- `meatstick_status`: current cooks, with temperatures, targets, the warming trend and notes about anything wrong.
- `meatstick_history`: temperatures over a whole cook.

The server cannot start, stop or change a cook.

## How it works

The bridge announces its current cooks on the local network, on UDP port 23857. The bridge has no known way to read temperatures locally, so the server downloads them from MeatStick's cloud, where the bridge and the app upload them. You need an internet connection, but the server does not ask for your MeatStick login.

## Requirements

- A MeatStick WiFi Bridge. Only the BR500 with firmware 9.13 has been tested.
- An always-on Linux or macOS machine on the same network as the bridge, so it can hear the broadcasts.
- A fixed address for the bridge, reserved in your router.

## Run it

With Docker on Linux:

```sh
cp .env.example .env   # then set MEATSTICK_BRIDGE_IP
docker compose up -d --build
```

Or with [uv](https://docs.astral.sh/uv/):

```sh
MEATSTICK_BRIDGE_IP=192.0.2.10 uv run --with-requirements requirements.txt server.py
```

Then add `http://127.0.0.1:9305/mcp` to your MCP client as a streamable HTTP server. To reach it from other machines, set `MEATSTICK_HTTP_HOST` to the machine's LAN address. `.env.example` lists every setting.

The first request after a restart can take up to 45 seconds, while the server waits for the bridge's next announcement.

## Privacy and security

- The server has no authentication. Keep it on a trusted network and off the internet.
- Treat cook IDs as private, and leave them out of issues and screenshots. The cook data is readable without a login by anyone who has the ID.

## Limits

- The cooker sensor sits beside the meat, where the air is cooler, so it often reads below the real cooker temperature. Check a thermometer at the grate before adding heat.
- The lowest meat reading is 32°F, even when the meat is colder.
- Results are labeled °F. Cooks set to Celsius in the app are untested.
- This is not a food-safety device. Confirm doneness with a separate thermometer.

## Tests

```sh
uv run --with-requirements requirements.txt --with pytest python -m pytest
```

## License

MIT
