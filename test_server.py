import asyncio
import json
import os
import socket
import time
from unittest.mock import Mock

import pytest

os.environ["MEATSTICK_BRIDGE_IP"] = "192.0.2.10"

from mcp.server.mcpserver.exceptions import ToolError

import server

COOK = "00000000000000000000AA"
OTHER_COOK = "00000000000000000000BB"


def announce(*cook_ids):
    server.bridge.record(json.dumps({"Recipe": [{"RecipeKey": cook_id} for cook_id in cook_ids]}).encode())


def status():
    return asyncio.run(server.meatstick_status())


@pytest.fixture(autouse=True)
def bridge(monkeypatch):
    monkeypatch.setattr(server, "bridge", server.Bridge())


@pytest.fixture
def cloud(monkeypatch):
    """Serves one cook. Tests change its readings, given as (minutes ago, °F)."""
    cook = {"meat": [(1, 100)], "cooker": [(1, 225)]}

    def entries(group, field):
        now = time.time()
        return [{"TimeStamp": int(now - age * 60) - server.EPOCH, field: str(value)} for age, value in cook[group]]

    def fetch(cook_id, name):
        if cook_id != COOK:
            raise ToolError("no data")
        return {
            "RecipeSetting": {
                "MeatName": "Pork Butt",
                "TargetInternalTemperature": 203,
                "EarlyWarning": 197,
                "AirTemperatureBelow": 177,
                "AirTemperatureAbove": 236,
            },
            "RecipeVersion": {},
            "RecipeDetail": {
                "InternalDetailInfo": entries("meat", "InternalTemperature"),
                "ExternalDetailInfo": entries("cooker", "AirTemperature"),
            },
        }[name]

    monkeypatch.setattr(server, "fetch", fetch)
    return cook


def test_healthy_cook_reports_latest_readings_and_trend(cloud):
    cloud["meat"] = [(1, 100), (21, 80), (90, 32)]
    announce(COOK)
    result = status()
    cook = result["cooks"][0]
    assert result["bridge"]["online"] and result["bridge"]["notes"] == []
    assert (cook["meat"]["temperature_f"], cook["cooker"]["temperature_f"]) == (100, 225)
    assert cook["meat_trend_f_per_hour"] == pytest.approx(60, abs=0.2)
    assert cook["notes"] == []


def test_unreadable_cooks_do_not_hide_the_others(cloud):
    announce(OTHER_COOK, "new-format", COOK)
    missing, unknown, good = status()["cooks"]
    assert missing == {"cook_id": OTHER_COOK, "error": "no data"}
    assert "new-format" in unknown["error"]
    assert good["meat"]["temperature_f"] == 100


def test_old_cooker_reading_is_stale_not_out_of_range(cloud):
    cloud["cooker"] = [(120, 100)]
    announce(COOK)
    notes = status()["cooks"][0]["notes"]
    assert len(notes) == 1
    assert notes[0].startswith("STALE: the cooker")


def test_silent_bridge_is_reported_offline_even_without_a_cook():
    announce()
    assert status()["bridge"]["notes"] == []
    server.bridge.heard_at -= server.BRIDGE_SILENT_AFTER + 1
    result = status()
    assert result["cooks"] == []
    assert result["bridge"]["online"] is False
    assert result["bridge"]["notes"][0].startswith("OFFLINE")


def test_port_conflict_stops_startup(monkeypatch):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        other.bind(("", 0))
        monkeypatch.setattr(server, "ANNOUNCE_PORT", other.getsockname()[1])
        with pytest.raises(OSError):
            server.bridge.start()


def test_history_rejects_an_unsafe_cook_id():
    with pytest.raises(ToolError):
        asyncio.run(server.meatstick_history("../../other"))


@pytest.fixture
def connection(monkeypatch):
    client = Mock()
    client.getresponse.return_value.status = 200
    client.getresponse.return_value.read.return_value = b'{"Result":1}'
    monkeypatch.setattr(server, "HTTPConnection", Mock(return_value=client))
    return client


def test_sound_control_is_available_by_default():
    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    assert tools["meatstick_set_silent_mode"].annotations.read_only_hint is False


@pytest.mark.parametrize("enabled", [True, False])
def test_sound_control_waits_for_matching_announcement(enabled, connection, monkeypatch):
    def broadcast(mode):
        server.bridge.record(json.dumps({"Recipe": [], "SilentMode": int(mode)}).encode())

    broadcast(not enabled)
    assert status()["bridge"]["silent_mode"] is not enabled
    replies = iter([not enabled, enabled])
    monkeypatch.setattr(server.bridge.updated, "wait", lambda timeout: broadcast(next(replies)))
    result = asyncio.run(server.meatstick_set_silent_mode(enabled))
    method, path, body, headers = connection.request.call_args.args
    assert (method, path, headers) == ("POST", "/Bridge.cgi", {"Content-Type": "application/json"})
    assert json.loads(body) == {"OperationCode": 22, "SilentMode": int(enabled)}
    assert result["silent_mode"] is enabled
    assert status()["bridge"]["silent_mode"] is enabled


def test_cached_mode_cannot_confirm_a_write(connection, monkeypatch):
    server.bridge.record(b'{"Recipe":[],"SilentMode":1}')
    monkeypatch.setattr(server, "FIRST_ANNOUNCEMENT_WAIT", 0)
    with pytest.raises(ToolError, match="not confirmed"):
        asyncio.run(server.meatstick_set_silent_mode(True))
    connection.request.assert_called_once()


def test_unknown_or_offline_mode_blocks_sound_changes(connection):
    announce()
    assert status()["bridge"]["silent_mode"] is None
    with pytest.raises(ToolError, match="does not report"):
        asyncio.run(server.meatstick_set_silent_mode(True))
    server.bridge.record(b'{"Recipe":[],"SilentMode":0}')
    server.bridge.heard_at -= server.BRIDGE_SILENT_AFTER + 1
    assert status()["bridge"]["silent_mode"] is None
    with pytest.raises(ToolError, match="No recent"):
        asyncio.run(server.meatstick_set_silent_mode(True))
    connection.request.assert_not_called()
