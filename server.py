"""MCP server for a MeatStick WiFi Bridge.

The bridge broadcasts its current cook IDs on UDP 23857. Temperatures are not
available from the bridge itself: it uploads them to a public S3 object named
after the cook ID, which this server reads. Optional sound control uses local HTTP.
"""

import asyncio
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.client import HTTPConnection, HTTPException

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

BRIDGE_IP = os.environ["MEATSTICK_BRIDGE_IP"]
HOST = os.environ.get("MEATSTICK_HTTP_HOST", "127.0.0.1")
PORT = int(os.environ.get("MEATSTICK_HTTP_PORT", "9305"))
PUBLIC_HOST = os.environ.get("MEATSTICK_PUBLIC_HOST")  # The hostname clients use behind a reverse proxy.
ALLOW_SOUND_CONTROL = os.environ.get("MEATSTICK_ALLOW_SOUND_CONTROL") == "1"

ANNOUNCE_PORT = 23857
CLOUD = "https://s3-us-west-1.amazonaws.com/somalabs-meatstick-s3/Recipe"
EPOCH = 1483228800  # MeatStick timestamps count from 2017-01-01 UTC.
COOK_ID = re.compile(r"[0-9A-F]{16,32}")
FIRST_ANNOUNCEMENT_WAIT = 45  # The bridge announces about every 35 seconds.
BRIDGE_SILENT_AFTER = 180
READING_STALE_AFTER = 600  # Uploads normally arrive every 1 to 2 minutes.
SENSOR_FLOOR_F = 32  # The Stick reports 32 for anything colder.
TREND_WINDOW = 1800


class Bridge:
    """Remembers the most recent announcement heard from the bridge."""

    def __init__(self) -> None:
        self.cooks: list[str] = []
        self.heard_at: float | None = None
        self.heard = threading.Event()
        self.silent_mode: bool | None = None
        self.updated = threading.Condition()
        self.sound_lock = threading.Lock()

    def start(self) -> None:
        """Binds before starting the thread, so a port conflict stops the server at startup."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.bind(("", ANNOUNCE_PORT))
        threading.Thread(target=self.listen, args=(sock,), daemon=True).start()

    def listen(self, sock: socket.socket) -> None:
        while True:
            data, (ip, _) = sock.recvfrom(4096)
            if ip == BRIDGE_IP:
                self.record(data)

    def record(self, data: bytes) -> None:
        try:
            announcement = json.loads(data)
            cooks = [str(cook["RecipeKey"]) for cook in announcement["Recipe"]]
        except (ValueError, KeyError, TypeError):
            return
        mode = announcement.get("SilentMode")
        with self.updated:
            self.cooks = cooks
            self.silent_mode = bool(mode) if mode in (0, 1) else None
            self.heard_at = time.time()
            self.heard.set()
            self.updated.notify_all()

    def set_silent_mode(self, enabled: bool) -> dict:
        if not self.sound_lock.acquire(blocking=False):
            raise ToolError("Another sound change is awaiting confirmation.")
        try:
            if self.heard_at is None or time.time() - self.heard_at >= BRIDGE_SILENT_AFTER:
                raise ToolError("No recent bridge announcement. Check status before changing sound.")
            if self.silent_mode is None:
                raise ToolError("This bridge does not report silent mode.")
            connection = HTTPConnection(BRIDGE_IP, 1280, timeout=5)
            try:
                body = json.dumps({"OperationCode": 22, "SilentMode": int(enabled)})
                connection.request("POST", "/Bridge.cgi", body, {"Content-Type": "application/json"})
                response = connection.getresponse()
                if response.status != 200 or json.loads(response.read(4096)) != {"Result": 1}:
                    raise ToolError("Bridge did not acknowledge the sound change. Check status.")
            except (OSError, HTTPException, ValueError) as error:
                raise ToolError(f"Sound change uncertain. Check status before retrying: {error}") from error
            finally:
                connection.close()

            with self.updated:
                previous = self.heard_at
                confirmed = self.updated.wait_for(
                    lambda: self.heard_at != previous and self.silent_mode is enabled, FIRST_ANNOUNCEMENT_WAIT
                )
                if not confirmed:
                    raise ToolError("Change acknowledged but not confirmed. Check status before retrying.")
                return {"silent_mode": enabled, "confirmed_at": iso(self.heard_at)}
        finally:
            self.sound_lock.release()


bridge = Bridge()


def fetch(cook_id: str, name: str) -> dict:
    try:
        with urllib.request.urlopen(f"{CLOUD}/{cook_id}/{name}.json", timeout=10) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise ToolError(f"MeatStick's cloud has no data for cook {cook_id} (HTTP {error.code})") from error
    except (OSError, ValueError) as error:
        raise ToolError(f"Could not read MeatStick's cloud: {error}") from error


def series(files: list[dict], group: str, field: str) -> list[tuple[int, float]]:
    """Unix time and °F, oldest first. The phone and the bridge both upload, so times can repeat."""
    readings = {}
    for file in files:
        for entry in file.get(group, []):
            try:
                readings[int(entry["TimeStamp"]) + EPOCH] = float(entry[field])
            except (KeyError, TypeError, ValueError):
                continue
    return sorted(readings.items())


def load(cook_id: str) -> tuple[dict, dict, list, list]:
    if not COOK_ID.fullmatch(cook_id):
        raise ToolError(f"{cook_id!r} is not in the cook ID format this server knows")
    settings, version, detail = (fetch(cook_id, f"Recipe{name}") for name in ("Setting", "Version", "Detail"))
    meat = series([detail, version], "InternalDetailInfo", "InternalTemperature")
    cooker = series([detail, version], "ExternalDetailInfo", "AirTemperature")
    return settings, version, meat, cooker


def iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


def latest(readings: list[tuple[int, float]], now: float) -> dict | None:
    if not readings:
        return None
    timestamp, value = readings[-1]
    return {"temperature_f": value, "time": iso(timestamp), "minutes_ago": round(max(0, now - timestamp) / 60, 1)}


def trend(readings: list[tuple[int, float]]) -> float | None:
    """°F per hour over the last 30 minutes of readings, or None with under 10 minutes of them."""
    if not readings:
        return None
    end, value = readings[-1]
    start, first = next(reading for reading in readings if reading[0] >= end - TREND_WINDOW)
    return round((value - first) / (end - start) * 3600, 1) if end - start >= 600 else None


def summarize(cook_id: str, now: float) -> dict:
    settings, version, meat, cooker = load(cook_id)
    target, early = settings.get("TargetInternalTemperature"), settings.get("EarlyWarning")
    low, high = settings.get("AirTemperatureBelow"), settings.get("AirTemperatureAbove")

    notes = []
    if not meat:
        notes.append("No meat temperature has been uploaded for this cook.")
    else:
        timestamp, value = meat[-1]
        if now - timestamp > READING_STALE_AFTER:
            notes.append("STALE: the meat reading is old. The Stick, bridge or internet may be disconnected.")
        if value <= SENSOR_FLOOR_F:
            notes.append("32°F is the lowest the Stick reports. The meat may be colder, or the sensor may be wrong.")
        elif target is not None and value >= target:
            notes.append("The meat has reached its target temperature.")
        elif early is not None and value >= early:
            notes.append("The meat has reached its early-warning temperature.")
    if not cooker:
        notes.append("No cooker temperature has been uploaded for this cook.")
    elif now - cooker[-1][0] > READING_STALE_AFTER:
        notes.append("STALE: the cooker reading is old. The Stick, bridge or internet may be disconnected.")
    elif low is not None and high is not None and not low <= cooker[-1][1] <= high:
        notes.append(f"The cooker reading is outside this cook's {low}-{high}°F range.")

    return {
        "cook_id": cook_id,
        "name": settings.get("MeatName"),
        "started": iso(version["InitialTimeStamp"] + EPOCH) if "InitialTimeStamp" in version else None,
        "meat": latest(meat, now),
        "meat_trend_f_per_hour": trend(meat),
        "meat_target_f": target,
        "meat_early_warning_f": early,
        "cooker": latest(cooker, now),
        "cooker_target_f": settings.get("TargetOvenTemperature"),
        "cooker_range_f": [low, high],
        "notes": notes,
    }


def summarize_or_explain(cook_id: str, now: float) -> dict:
    """Keeps one unreadable cook, such as one with no uploads yet, from hiding the others."""
    try:
        return summarize(cook_id, now)
    except ToolError as error:
        return {"cook_id": cook_id, "error": str(error)}


def thin(readings: list[tuple[int, float]], points: int) -> list[dict]:
    """At most `points` evenly spaced readings, always keeping the first and last."""
    if len(readings) > points:
        step = (len(readings) - 1) / (points - 1)
        readings = [readings[round(i * step)] for i in range(points)]
    return [{"time": iso(timestamp), "temperature_f": value} for timestamp, value in readings]


async def current_cooks() -> list[str]:
    if not await asyncio.to_thread(bridge.heard.wait, FIRST_ANNOUNCEMENT_WAIT):
        raise ToolError(f"No announcement from the MeatStick bridge at {BRIDGE_IP}. It may be off or not on the WiFi.")
    return bridge.cooks


mcp = MCPServer(
    "meatstick",
    instructions=(
        "Reads meat and cooker temperatures from a MeatStick thermometer. It cannot start, "
        "stop or change a cook. Always tell the user about any notes in a result. Readings arrive every one to "
        "two minutes, so polling faster is pointless. The cooker sensor sits beside the meat, where the air is "
        "cooler, so it often reads below the real cooker temperature. Not a food-safety device."
    ),
)
READ_ONLY = ToolAnnotations(read_only_hint=True)


if ALLOW_SOUND_CONTROL:

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=True, open_world_hint=False))
    async def meatstick_set_silent_mode(enabled: bool) -> dict:
        """Only on explicit request, mute (true) or restore (false) audible alerts for the whole bridge.
        Muting may silence target and safety warnings. Waits up to 45 seconds for broadcast confirmation.
        """
        return await asyncio.to_thread(bridge.set_silent_mode, enabled)


@mcp.tool(annotations=READ_ONLY)
async def meatstick_status() -> dict:
    """Bridge silent mode (null if unknown) and current cooks: meat and cooker temperature in °F, reading age,
    targets, how fast the meat is warming, and notes about anything wrong. An empty cooks list means no
    cook is running only when the bridge is online. A cook that cannot be read has an error instead."""
    cook_ids = await current_cooks()
    now = time.time()
    online = now - bridge.heard_at < BRIDGE_SILENT_AFTER
    notes = (
        [] if online else ["OFFLINE: the bridge has gone silent, so cooks may have started or ended since last_heard."]
    )
    return {
        "bridge": {
            "online": online,
            "last_heard": iso(bridge.heard_at),
            "silent_mode": bridge.silent_mode if online else None,
            "notes": notes,
        },
        "cooks": await asyncio.gather(*(asyncio.to_thread(summarize_or_explain, cook_id, now) for cook_id in cook_ids)),
    }


@mcp.tool(annotations=READ_ONLY)
async def meatstick_history(cook_id: str | None = None, points: int = 40) -> dict:
    """Meat and cooker temperatures over a whole cook, in °F, thinned to at most `points` (2 to 500) readings
    each. Omit cook_id for the current cook; pass one from meatstick_status to read an earlier cook."""
    if not 2 <= points <= 500:
        raise ToolError("points must be from 2 to 500")
    if cook_id is None:
        cooks = await current_cooks()
        if len(cooks) != 1:
            raise ToolError(f"Pass a cook_id: the bridge has {len(cooks)} current cooks {cooks}")
        cook_id = cooks[0]
    settings, _, meat, cooker = await asyncio.to_thread(load, cook_id)
    return {
        "cook_id": cook_id,
        "name": settings.get("MeatName"),
        "meat": thin(meat, points),
        "cooker": thin(cooker, points),
    }


def main() -> None:
    bridge.start()
    mcp.run(
        "streamable-http",
        host=HOST,
        port=PORT,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[f"{HOST}:{PORT}", *([PUBLIC_HOST] if PUBLIC_HOST else [])]
        ),
    )


if __name__ == "__main__":
    main()
