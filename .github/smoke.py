import json
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

request = Request(
    "http://127.0.0.1:9305/mcp",
    data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
    headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
)
deadline = time.monotonic() + 30
while True:
    try:
        with urlopen(request, timeout=5) as response:
            tools = {tool["name"] for tool in json.load(response)["result"]["tools"]}
        break
    except URLError as error:
        if not isinstance(error.reason, ConnectionRefusedError) or time.monotonic() >= deadline:
            raise
        time.sleep(0.25)

expected = {
    "meatstick_status",
    "meatstick_history",
    "meatstick_archive",
    "meatstick_set_silent_mode",
    "meatstick_dismiss_alarm",
    "meatstick_update_cook",
}
if missing := expected - tools:
    raise SystemExit(f"Missing MCP tools: {sorted(missing)}")
print("Available MCP tools:", sorted(tools))
