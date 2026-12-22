"""MCP server for a MeatStick WiFi Bridge.

The bridge broadcasts its current cook IDs on UDP 23857. Temperatures are not
available from the bridge itself: it uploads them to a public S3 object named
after the cook ID, which this server reads. Bridge commands use local HTTP.
"""

import asyncio
import json
import logging
import math
import os
import re
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from http.client import HTTPConnection, HTTPException
from typing import Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from meatstick_archive import Archive

archive: Archive | None = None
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
                self.bridges[mac] = Bridge(mac)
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

    @contextmanager
    def command(self, bridge_id: str | None) -> Iterator["Bridge"]:
        with self.updated:
            if not self.bridges:
                raise ToolError("No recent bridge announcement. Check status before sending commands.")
            # Give a second bridge a full announcement cycle before choosing implicitly.
            if bridge_id is None and not BRIDGE_IP and time.monotonic() - self.started < FIRST_ANNOUNCEMENT_WAIT:
                raise ToolError("Discovery is starting. Pass a bridge_id from meatstick_status or wait 45 seconds.")
            bridge = self.select(bridge_id)
            if not bridge.online:
                raise ToolError("No recent bridge announcement. Check status before sending commands.")
            if not bridge.command_lock.acquire(blocking=False):
                raise ToolError("Another bridge command is in progress.")
        try:
            yield bridge
        finally:
            bridge.command_lock.release()

    def post(self, bridge: "Bridge", payload: dict) -> None:
        with self.updated:
            if not bridge.online or self.bridges.get(bridge.mac) is not bridge:
                raise ToolError("No recent bridge announcement. Check status before sending commands.")
            if any(b is not bridge and b.ip == bridge.ip and b.online for b in self.bridges.values()):
                raise ToolError("Conflicting bridge addresses. Check status before sending commands.")
            if "RecipeKey" in payload and payload["RecipeKey"] not in bridge.cooks:
                raise ToolError("This cook is no longer on the selected bridge.")
            ip = bridge.ip
        connection = HTTPConnection(ip, 1280, timeout=5)
        try:
            connection.request("POST", "/Bridge.cgi", json.dumps(payload), {"Content-Type": "application/json"})
            response = connection.getresponse()
            if response.status != 200 or json.loads(response.read(4096)) != {"Result": 1}:
                raise ToolError("Bridge did not acknowledge the command. Check status.")
        except (OSError, HTTPException, ValueError) as error:
            raise ToolError(f"Command outcome uncertain. Check status before retrying: {error}") from error
        finally:
            connection.close()

    def dismiss_alarm(self, bridge_id: str | None) -> dict:
        with self.command(bridge_id) as bridge:
            self.post(bridge, {"OperationCode": 13})
            return {"bridge_id": bridge.mac, "acknowledged": True, "silent_mode": bridge.silent_mode}

    def change_sound(self, enabled: bool, bridge_id: str | None) -> dict:
        with self.command(bridge_id) as bridge:
            if bridge.silent_mode is None:
                raise ToolError("This bridge does not report silent mode.")
            self.post(bridge, {"OperationCode": 22, "SilentMode": int(enabled)})
            with self.updated:
                previous = bridge.heard_at
                confirmed = self.updated.wait_for(
                    lambda: bridge.heard_at != previous and bridge.silent_mode is enabled, FIRST_ANNOUNCEMENT_WAIT
                )
                if not confirmed:
                    raise ToolError("Change acknowledged but not confirmed. Check status before retrying.")
                return {"bridge_id": bridge.mac, "silent_mode": enabled, "confirmed_at": iso(bridge.heard_at)}


class Bridge:
    def __init__(self, mac: str) -> None:
        self.mac = mac
        self.command_lock = threading.Lock()
        self.pending_edits: dict[str, int] = {}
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


discovery = Discovery()


def fetch(cook_id: str, name: str) -> dict:
    try:
        with urllib.request.urlopen(f"{CLOUD}/{cook_id}/{name}.json", timeout=10) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise ToolError(f"MeatStick's cloud has no data for cook {cook_id} (HTTP {error.code})") from error
    except (OSError, ValueError) as error:
        raise ToolError(f"Could not read MeatStick's cloud: {error}") from error


def number(raw: object) -> float | None:
    if type(raw) not in (int, float, str):
        return None
    try:
        value = float(raw)
    except (ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def fahrenheit(raw: object, unit: str, disabled: int | None = None) -> float | None:
    value = number(raw)
    if value is None or value == disabled or not -200 < value < 999:
        return None
    return round(value * 1.8 + 32, 2) if unit == "C" else value


def timestamp(raw: object) -> int | None:
    value = number(raw)
    return EPOCH + int(value) if value is not None and 0 < value < 2**32 - 1 else None


def series(files: list[dict], group: str, field: str, unit: str) -> list[tuple[int, float]]:
    """Unix time and °F, oldest first. The phone and the bridge both upload, so times can repeat."""
    readings = {}
    for file in files:
        for entry in file.get(group) or []:
            if not isinstance(entry, dict):
                continue
            when = timestamp(entry.get("TimeStamp"))
            value = fahrenheit(entry.get(field), unit)
            if when is not None and value is not None:
                readings[when] = value
    return sorted(readings.items())


def load(cook_id: str) -> tuple[dict, dict, str, dict, list]:
    if not COOK_ID.fullmatch(cook_id):
        raise ToolError(f"{cook_id!r} is not in the cook ID format this server knows")
    settings, version, detail = (fetch(cook_id, f"Recipe{name}") for name in ("Setting", "Version", "Detail"))
    unit = {"0": "C", "1": "F"}.get(str(settings.get("TemperatureUnit", 1)))
    if unit is None:
        raise ToolError("Unrecognized cook temperature unit.")
    sensors = {}
    for channel in ("", "1", "2", "3", "4", "5"):
        readings = series([detail, version], f"Internal{channel}DetailInfo", "InternalTemperature", unit)
        if readings:
            sensors[channel or "primary"] = readings
    cooker = series([detail, version], "ExternalDetailInfo", "AirTemperature", unit)
    return settings, version, unit, sensors, cooker


def archive_cycle(store: Archive, previous: set[str]) -> set[str]:
    with discovery.updated:
        active = {key for b in discovery.bridges.values() if b.online for key in b.cooks if COOK_ID.fullmatch(key)}
    # Fetch once more after a cook disappears to pick up its final upload.
    for key in active | previous:
        try:
            settings, version, unit, sensors, cooker = load(key)
            store.save(
                key,
                settings.get("MeatName"),
                timestamp(version.get("InitialTimeStamp")),
                fahrenheit(settings.get("TargetInternalTemperature"), unit),
                sensors,
                cooker,
            )
        except (ToolError, sqlite3.Error, TypeError, AttributeError, OverflowError) as error:
            # Cloud errors can contain a private cook ID.
            logging.warning("Could not archive a cook (%s). Live tools remain available.", type(error).__name__)
    return active


def record_cooks(store: Archive) -> None:
    previous = set()
    while True:
        if not previous:
            with discovery.updated:
                discovery.updated.wait_for(lambda: any(b.online and b.cooks for b in discovery.bridges.values()))
        previous = archive_cycle(store, previous)
        time.sleep(120)


def primary_sensor(sensors: dict) -> str | None:
    # Prefer the coolest recent channel, keeping its entire curve for the trend.
    newest = max((rows[-1][0] for rows in sensors.values()), default=0)
    recent = [key for key, rows in sensors.items() if newest - rows[-1][0] <= READING_STALE_AFTER]
    if "primary" in recent:
        return "primary"
    return min(recent, key=lambda key: sensors[key][-1][1], default=None)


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


def settings_in_sync(settings: dict, version: dict) -> bool:
    sent = settings.get("SettingTimeStamp")
    reported = version.get("SettingTimeStamp")
    if type(sent) is not int or type(reported) is not int or sent <= 0:
        return False
    if sent == reported:
        return True
    # BR500 version records ran 2–5 seconds ahead after an edit and a new cook.
    # Only tolerate that direction once a later upload cycle has passed.
    beacon = version.get("BeaconTimeStamp")
    return 0 < reported - sent <= 5 and type(beacon) is int and beacon >= reported + 120


def summarize(cook_id: str, now: float) -> dict:
    settings, version, unit, sensors, cooker = load(cook_id)
    channel = primary_sensor(sensors)
    meat = sensors.get(channel, [])
    target = fahrenheit(settings.get("TargetInternalTemperature"), unit)
    early = fahrenheit(settings.get("EarlyWarning"), unit, 255)
    low = fahrenheit(settings.get("AirTemperatureBelow"), unit)
    high = fahrenheit(settings.get("AirTemperatureAbove"), unit)
    started = timestamp(version.get("InitialTimeStamp"))
    beacon = timestamp(version.get("BeaconTimeStamp"))
    eta = timestamp(version.get("TargetTimeStamp"))
    minimum = number(version.get("MINRemaining"))

    notes = []
    if beacon and now - beacon > READING_STALE_AFTER:
        notes.append("STALE: the last uploaded probe beacon is over 10 minutes old. Check the connection.")
    if not beacon or abs(now - beacon) > READING_STALE_AFTER or not eta or eta <= now:
        eta = None
    elif minimum and 0 < minimum < 2**31:
        eta = max(eta, int(now + minimum))
    if not meat:
        notes.append("No meat temperature has been uploaded for this cook.")
    else:
        measured_at, value = meat[-1]
        if now - measured_at > READING_STALE_AFTER:
            notes.append("STALE: the meat reading is old. The Stick, bridge or internet may be disconnected.")
        elif value <= SENSOR_FLOOR_F:
            notes.append("32°F is the lowest the Stick reports. The meat may be colder, or the sensor may be wrong.")
        elif target is not None and value >= target:
            notes.append("The meat has reached its target temperature.")
        elif early is not None and value >= early:
            notes.append("The meat has reached its early-warning temperature.")
    if not cooker:
        notes.append("No cooker temperature has been uploaded for this cook.")
    elif now - cooker[-1][0] > READING_STALE_AFTER:
        notes.append("STALE: the cooker reading is old. The Stick, bridge or internet may be disconnected.")
    elif low is not None and cooker[-1][1] < low:
        notes.append(f"The cooker reading is below this cook's {low:g}°F limit.")
    elif high is not None and cooker[-1][1] > high:
        notes.append(f"The cooker reading is above this cook's {high:g}°F limit.")

    return {
        "cook_id": cook_id,
        "name": settings.get("MeatName"),
        "started": iso(started) if started else None,
        "source_unit": unit,
        "settings_in_sync": settings_in_sync(settings, version),
        "battery_voltage": number(version.get("BatteryVoltage")),
        "initial_voltage": number(version.get("InitialVoltage")),
        "last_beacon": iso(beacon) if beacon else None,
        "beacon_minutes_ago": round(max(0, now - beacon) / 60, 1) if beacon else None,
        "manufacturer_estimated_finish": iso(eta) if eta else None,
        "meat_peak_f": fahrenheit(version.get("InternalPeak"), unit),
        "cooker_peak_f": fahrenheit(version.get("ExternalPeak"), unit),
        "meat_channel": channel,
        "internal_sensors": {key: latest(rows, now) for key, rows in sensors.items() if key != "primary"},
        "meat": latest(meat, now),
        "meat_trend_f_per_hour": trend(meat),
        "meat_target_f": target,
        "target_alarm_f": fahrenheit(settings.get("AtTarget"), unit, 255),
        "meat_early_warning_f": early,
        "cooker": latest(cooker, now),
        "cooker_target_f": fahrenheit(settings.get("TargetOvenTemperature"), unit),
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


def update_cook(bridge_id: str | None, cook_id: str, unit: str, changes: dict) -> dict:
    with discovery.command(bridge_id) as bridge:
        if not COOK_ID.fullmatch(cook_id) or cook_id not in bridge.cooks:
            raise ToolError("Choose an active cook_id from this bridge's status.")
        settings = fetch(cook_id, "RecipeSetting")
        version = fetch(cook_id, "RecipeVersion")
        if str(settings.get("TemperatureUnit")) != ("0" if unit == "C" else "1"):
            raise ToolError("Use the cook's source_unit from status for edits.")
        stamp = settings.get("SettingTimeStamp")
        now = int(time.time()) - EPOCH
        if (
            not settings_in_sync(settings, version)
            or version["SettingTimeStamp"] >= now
            or stamp < bridge.pending_edits.get(cook_id, 0)
        ):
            raise ToolError("Cook settings have not synchronized. Check status before editing.")
        beacon = timestamp(version.get("BeaconTimeStamp"))
        if not beacon or abs(time.time() - beacon) > READING_STALE_AFTER:
            raise ToolError("No fresh probe beacon. Check the connection before editing.")

        # The bridge replaces the entire settings block, including alerts the caller didn't edit.
        if not all(key in settings for key in changes):
            raise ToolError("Incomplete cook settings. Cannot safely preserve the other alerts.")
        fields = {key: settings[key] if value is None else value for key, value in changes.items()}
        if fields == {key: settings[key] for key in changes}:
            return {"cook_id": cook_id, "changed": False}
        name = fields["MeatName"]
        if not isinstance(name, str) or not name.strip() or not name.isprintable() or len(name.encode()) > 64:
            raise ToolError("Use a nonempty, printable cook name up to 64 UTF-8 bytes.")
        if any(type(v) is not int for k, v in fields.items() if k != "MeatName"):
            raise ToolError("Expected whole-degree cook settings.")
        mini = str(settings.get("ModelType")) == "8"
        lower, upper = (38, 85 if mini else 100) if unit == "C" else (100, 185 if mini else 212)
        for key in ("TargetInternalTemperature", "AtTarget", "EarlyWarning"):
            if key == "EarlyWarning" and fields[key] == 255:
                continue
            if not lower <= fields[key] <= upper:
                raise ToolError(f"{key} must be {lower}–{upper}°{unit}.")
        if fields["EarlyWarning"] != 255 and fields["EarlyWarning"] >= fields["AtTarget"]:
            raise ToolError("Early warning must be below the target alarm. Adjust it or turn it off.")
        lower, upper = (40, 300) if unit == "C" else (105, 570)
        low, high = fields["AirTemperatureBelow"], fields["AirTemperatureAbove"]
        if (low, high) != (999, 999) and not lower <= low < high <= upper:
            raise ToolError(f"Provide ascending cooker limits within {lower}–{upper}°{unit}.")
        if not lower <= fields["TargetOvenTemperature"] <= upper:
            raise ToolError(f"Cooker target must be {lower}–{upper}°{unit}.")

        if fetch(cook_id, "RecipeSetting") != settings:
            raise ToolError("Cook settings changed during the edit. Check status before editing.")
        discovery.post(bridge, {"OperationCode": 2, "RecipeKey": cook_id, "SettingTimeStamp": now, **fields})
        bridge.pending_edits[cook_id] = now
        return {
            "bridge_id": bridge.mac,
            "cook_id": cook_id,
            "acknowledged": True,
            "notes": ["Bridge accepted the edit. Check status after the next upload to verify settings."],
        }


mcp = MCPServer(
    "meatstick",
    instructions=(
        "Reads temperatures and updates active MeatStick cooks. Only send commands on explicit request. "
        "Always tell the user about any notes in a result. Readings arrive every one to "
        "two minutes. The cooker reading measures air beside the food. The cooker target is a recipe setting, "
        "not the appliance thermostat. Check history for heating cycles. Not a food-safety device."
    ),
)
READ_ONLY = ToolAnnotations(read_only_hint=True)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False))
async def meatstick_update_cook(
    cook_id: str,
    unit: Literal["C", "F"],
    bridge_id: str | None = None,
    name: str | None = None,
    meat_target: int | None = None,
    cooker_target: int | None = None,
    target_alarm: int | None = None,
    early_warning: int | Literal["off"] | None = None,
    cooker_low: int | None = None,
    cooker_high: int | None = None,
    disable_cooker_alerts: bool = False,
) -> dict:
    """Edit an active cook on explicit request. Use whole degrees in the cook's source_unit from status.
    Meat target and target alarm are separate. Omitted settings stay unchanged. Set early_warning to 'off'
    or disable_cooker_alerts to true only if requested. Cooker target does not control the heat source.
    """
    if disable_cooker_alerts and (cooker_low is not None or cooker_high is not None):
        raise ToolError("Set cooker limits or disable them, not both.")
    if early_warning == 255 or 999 in (cooker_low, cooker_high):
        raise ToolError("Use the explicit alert controls to disable warnings.")
    changes = {
        "MeatName": name,
        "TargetInternalTemperature": meat_target,
        "TargetOvenTemperature": cooker_target,
        "AtTarget": target_alarm,
        "EarlyWarning": 255 if early_warning == "off" else early_warning,
        "AirTemperatureBelow": 999 if disable_cooker_alerts else cooker_low,
        "AirTemperatureAbove": 999 if disable_cooker_alerts else cooker_high,
    }
    if all(value is None for value in changes.values()):
        raise ToolError("Specify at least one setting to change.")
    return await asyncio.to_thread(update_cook, bridge_id, cook_id, unit, changes)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, open_world_hint=False))
async def meatstick_dismiss_alarm(bridge_id: str | None = None) -> dict:
    """Dismiss the current bridge alarm once. Later alarms can still sound, including repeated disconnects.
    Does not change silent mode. Acknowledgement confirms receipt only, not that an alarm was sounding.
    """
    return await asyncio.to_thread(discovery.dismiss_alarm, bridge_id)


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
    targets, trends, channels, peaks, voltage, beacon age and manufacturer ETA. An empty list means no cook
    is running only when the bridge is online. With multiple bridges, lists them first; pass a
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
    settings, _, unit, sensors, cooker = await asyncio.to_thread(load, cook_id)
    return {
        "cook_id": cook_id,
        "name": settings.get("MeatName"),
        "source_unit": unit,
        **history_series(sensors, cooker, points),
    }


def history_series(sensors: dict, cooker: list, points: int) -> dict:
    channel = primary_sensor(sensors)
    return {
        "meat_channel": channel,
        "internal_sensors": {key: thin(rows, points) for key, rows in sensors.items() if key != "primary"},
        "meat": thin(sensors.get(channel, []), points),
        "cooker": thin(cooker, points),
    }


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
async def meatstick_archive(archive_id: int | None = None, points: int = 40, before: int | None = None) -> dict:
    """List the last 20 locally recorded cooks or pass archive_id for its saved °F readings (2–500 points).
    Pass the oldest listed ID as before for the next page. Last reading is not proof of completion.
    Works offline; use meatstick_status for current readings.
    """
    if archive is None:
        raise ToolError("Local recording is disabled. Set MEATSTICK_ARCHIVE_PATH and restart to enable it.")
    if not 2 <= points <= 500:
        raise ToolError("points must be from 2 to 500")
    if archive_id is not None and before is not None:
        raise ToolError("Use before only when listing cooks.")
    if any(not 0 < key < 2**63 for key in (archive_id, before) if key is not None):
        raise ToolError("Use a positive local archive ID.")
    try:
        if archive_id is None:
            cooks = await asyncio.to_thread(archive.list_cooks, 20, before)
            for cook in cooks:
                if cook["started"] is not None:
                    cook["started"] = iso(cook["started"])
                cook["last_reading"] = iso(cook["last_reading"])
            return {"cooks": cooks}
        sensors, cooker = await asyncio.to_thread(archive.read, archive_id)
    except sqlite3.Error as error:
        raise ToolError("Cannot read the local cook archive. Check storage and permissions.") from error
    if not sensors and not cooker:
        raise ToolError("Unknown archive_id. List saved cooks first.")
    return {"archive_id": archive_id, **history_series(sensors, cooker, points)}


def main() -> None:
    global archive
    discovery.start()
    if path := os.environ.get("MEATSTICK_ARCHIVE_PATH"):
        archive = Archive(path)
        threading.Thread(target=record_cooks, args=(archive,), daemon=True).start()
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
