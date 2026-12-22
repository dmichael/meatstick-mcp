"""MCP server for a MeatStick WiFi Bridge.

The bridge broadcasts its current cook IDs on UDP 23857. Temperatures are not
available from the bridge itself: it uploads them to a public S3 object named
after the cook ID, which this server reads. Sound control uses local HTTP.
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

BRIDGE_IP = os.environ.get("MEATSTICK_BRIDGE_IP") or None
HOST = os.environ.get("MEATSTICK_HTTP_HOST", "127.0.0.1")
PORT = int(os.environ.get("MEATSTICK_HTTP_PORT", "9305"))
PUBLIC_HOST = os.environ.get("MEATSTICK_PUBLIC_HOST")  # The hostname clients use behind a reverse proxy.

ANNOUNCE_PORT = 23857
CLOUD = "https://s3-us-west-1.amazonaws.com/somalabs-meatstick-s3/Recipe"
EPOCH = 1483228800  # MeatStick timestamps count from 2017-01-01 UTC.
COOK_ID = re.compile(r"[0-9A-F]{16,32}")
FIRST_ANNOUNCEMENT_WAIT = 45  # The bridge announces about every 35 seconds.
BRIDGE_SILENT_AFTER = 180
READING_STALE_AFTER = 600  # Uploads normally arrive every 1 to 2 minutes.
SENSOR_FLOOR_F = 32  # The Stick reports 32 for anything colder.
TREND_WINDOW = 1800


class Discovery:
    """Track broadcast senders by hardware address across DHCP changes."""

    def __init__(self) -> None:
        self.bridges: dict[str, Bridge] = {}
        self.updated = threading.Condition()
        self.started = time.monotonic()

    def start(self) -> None:
        """Binds before starting the thread, so a port conflict stops the server at startup."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.bind(("", ANNOUNCE_PORT))
        self.started = time.monotonic()
        threading.Thread(target=self.listen, args=(sock,), daemon=True).start()

    def listen(self, sock: socket.socket) -> None:
        while True:
            data, (ip, _) = sock.recvfrom(4096)
            self.record(ip, data)

    def record(self, ip: str, data: bytes) -> None:
        if BRIDGE_IP and ip != BRIDGE_IP:
            return
        try:
            announcement = json.loads(data)
            mac = announcement["MAC"]
            if not isinstance(mac, str) or not re.fullmatch(r"[0-9a-fA-F]{12}", mac):
                return
            if announcement.get("CompanyID") != "002" or not isinstance(announcement["Recipe"], list):
                return
            mac = mac.upper()
            cooks = [str(cook["RecipeKey"]) for cook in announcement["Recipe"]]
        except (ValueError, KeyError, TypeError, RecursionError):
            return
        mode = announcement.get("SilentMode")
        with self.updated:
            if mac not in self.bridges:
                if len(self.bridges) >= 64:
                    oldest = min(self.bridges.values(), key=lambda b: b.heard_at)
                    if oldest.online:
                        return
                    del self.bridges[oldest.mac]
                self.bridges[mac] = Bridge(mac, self.updated)
            bridge = self.bridges[mac]
            bridge.ip = ip
            bridge.cooks = cooks
            version = announcement.get("BridgeVersion")
            bridge.firmware = version if isinstance(version, str) else None
            bridge.silent_mode = bool(mode) if mode in (0, 1) else None
            bridge.heard_at = time.time()
            self.updated.notify_all()

    def select(self, bridge_id: str | None) -> "Bridge":
        if bridge_id is not None:
            if bridge_id.upper() not in self.bridges:
                raise ToolError("Unknown bridge_id. Call meatstick_status to see available bridges.")
            return self.bridges[bridge_id.upper()]
        if len(self.bridges) != 1:
            raise ToolError("Pass a bridge_id from meatstick_status. Multiple bridges have been detected.")
        return next(iter(self.bridges.values()))

    def change_sound(self, enabled: bool, bridge_id: str | None) -> dict:
        with self.updated:
            if not self.bridges:
                raise ToolError("No recent bridge announcement. Check status before changing sound.")
            # Give a second bridge a full announcement cycle before choosing implicitly.
            if bridge_id is None and not BRIDGE_IP and time.monotonic() - self.started < FIRST_ANNOUNCEMENT_WAIT:
                raise ToolError("Discovery is starting. Pass a bridge_id from meatstick_status or wait 45 seconds.")
            bridge = self.select(bridge_id)
            if any(b is not bridge and b.ip == bridge.ip and b.online for b in self.bridges.values()):
                raise ToolError("Conflicting bridge addresses. Check status before changing sound.")
            ip = bridge.ip
        return bridge.set_silent_mode(enabled, ip)


class Bridge:
    def __init__(self, mac: str, updated: threading.Condition) -> None:
        self.mac = mac
        self.updated = updated
        self.sound_lock = threading.Lock()
        self.ip: str
        self.firmware: str | None
        self.heard_at: float
        self.cooks: list[str]
        self.silent_mode: bool | None

    @property
    def online(self) -> bool:
        return time.time() - self.heard_at < BRIDGE_SILENT_AFTER

    def status(self) -> dict:
        online = self.online
        return {
            "bridge_id": self.mac,
            "ip": self.ip,
            "firmware": self.firmware,
            "cook_count": len(self.cooks) if online else None,
            "online": online,
            "last_heard": iso(self.heard_at),
            "silent_mode": self.silent_mode if online else None,
            "notes": [] if online else ["OFFLINE: cooks may have started or ended since last_heard."],
        }

    def set_silent_mode(self, enabled: bool, ip: str) -> dict:
        if not self.sound_lock.acquire(blocking=False):
            raise ToolError("Another sound change is awaiting confirmation.")
        try:
            if not self.online or ip != self.ip:
                raise ToolError("No recent bridge announcement. Check status before changing sound.")
            if self.silent_mode is None:
                raise ToolError("This bridge does not report silent mode.")
            connection = HTTPConnection(ip, 1280, timeout=5)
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
                return {"bridge_id": self.mac, "silent_mode": enabled, "confirmed_at": iso(self.heard_at)}
        finally:
            self.sound_lock.release()


discovery = Discovery()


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


def wait_for_bridge() -> None:
    with discovery.updated:
        if not discovery.updated.wait_for(lambda: bool(discovery.bridges), FIRST_ANNOUNCEMENT_WAIT):
            target = f" at {BRIDGE_IP}" if BRIDGE_IP else ""
            raise ToolError(f"No announcement from the MeatStick bridge{target}. Still listening on UDP 23857.")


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


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=True, open_world_hint=False))
async def meatstick_set_silent_mode(enabled: bool, bridge_id: str | None = None) -> dict:
    """Only on explicit request, mute (true) or restore (false) audible alerts for the whole bridge.
    Use the bridge_id from status when several bridges are present or discovery is starting.
    Muting may silence target and safety warnings. Waits up to 45 seconds for broadcast confirmation.
    """
    return await asyncio.to_thread(discovery.change_sound, enabled, bridge_id)


@mcp.tool(annotations=READ_ONLY)
async def meatstick_status(bridge_id: str | None = None) -> dict:
    """Bridge silent mode (null if unknown) and current cooks: meat and cooker temperature in °F, reading age,
    targets, how fast the meat is warming, and notes about anything wrong. An empty cooks list means no
    cook is running only when the bridge is online. With multiple bridges, lists them first; pass a
    bridge_id for its cooks. A cook that cannot be read has an error instead."""
    await asyncio.to_thread(wait_for_bridge)
    with discovery.updated:
        if bridge_id is None and len(discovery.bridges) > 1:
            return {"bridges": [b.status() for b in discovery.bridges.values()], "notes": ["Select a bridge_id."]}
        bridge = discovery.select(bridge_id)
        info, cook_ids = bridge.status(), bridge.cooks
    now = time.time()
    return {
        "bridge": info,
        "cooks": await asyncio.gather(*(asyncio.to_thread(summarize_or_explain, cook_id, now) for cook_id in cook_ids)),
    }


@mcp.tool(annotations=READ_ONLY)
async def meatstick_history(cook_id: str | None = None, points: int = 40, bridge_id: str | None = None) -> dict:
    """Meat and cooker temperatures over a whole cook, in °F, thinned to at most `points` (2 to 500) readings
    each. Pass bridge_id for its only current cook, or cook_id alone for any specific cook."""
    if not 2 <= points <= 500:
        raise ToolError("points must be from 2 to 500")
    if cook_id is not None and bridge_id is not None:
        raise ToolError("Pass cook_id alone for a specific cook.")
    if cook_id is None:
        await asyncio.to_thread(wait_for_bridge)
        with discovery.updated:
            cooks = discovery.select(bridge_id).cooks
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
    discovery.start()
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
