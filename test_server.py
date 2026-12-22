import asyncio
import json
import socket
import time
from unittest.mock import Mock

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import server

COOK = "00000000000000000000AA"
OTHER_COOK = "00000000000000000000BB"
MAC = "0200000000AA"
OTHER_MAC = "0200000000BB"
IP = "192.0.2.10"
OTHER_IP = "192.0.2.11"


def announce(*cook_ids, mac=MAC, ip=IP, mode=None):
    data = {"CompanyID": "002", "MAC": mac, "Recipe": [{"RecipeKey": cook_id} for cook_id in cook_ids]}
    if mode is not None:
        data["SilentMode"] = int(mode)
    server.discovery.record(ip, json.dumps(data).encode())


def status(bridge_id=None):
    return asyncio.run(server.meatstick_status(bridge_id))


@pytest.fixture(autouse=True)
def discovery(monkeypatch):
    monkeypatch.setattr(server, "BRIDGE_IP", None)
    monkeypatch.setattr(server, "discovery", server.Discovery())
    server.discovery.started -= 60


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
    server.discovery.bridges[MAC].heard_at -= server.BRIDGE_SILENT_AFTER + 1
    result = status()
    assert result["cooks"] == []
    assert result["bridge"]["online"] is False
    assert result["bridge"]["notes"][0].startswith("OFFLINE")


def test_port_conflict_stops_startup(monkeypatch):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        other.bind(("", 0))
        monkeypatch.setattr(server, "ANNOUNCE_PORT", other.getsockname()[1])
        with pytest.raises(OSError):
            server.discovery.start()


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
        announce(mode=mode)

    broadcast(not enabled)
    assert status()["bridge"]["silent_mode"] is not enabled
    replies = iter([not enabled, enabled])
    monkeypatch.setattr(server.discovery.updated, "wait", lambda timeout: broadcast(next(replies)))
    result = asyncio.run(server.meatstick_set_silent_mode(enabled))
    method, path, body, headers = connection.request.call_args.args
    assert (method, path, headers) == ("POST", "/Bridge.cgi", {"Content-Type": "application/json"})
    assert json.loads(body) == {"OperationCode": 22, "SilentMode": int(enabled)}
    assert result["silent_mode"] is enabled
    assert status()["bridge"]["silent_mode"] is enabled


def test_cached_mode_cannot_confirm_a_write(connection, monkeypatch):
    announce(mode=1)
    monkeypatch.setattr(server, "FIRST_ANNOUNCEMENT_WAIT", 0)
    with pytest.raises(ToolError, match="not confirmed"):
        asyncio.run(server.meatstick_set_silent_mode(True))
    connection.request.assert_called_once()


def test_unknown_or_offline_mode_blocks_sound_changes(connection):
    announce()
    assert status()["bridge"]["silent_mode"] is None
    with pytest.raises(ToolError, match="does not report"):
        asyncio.run(server.meatstick_set_silent_mode(True))
    announce(mode=0)
    server.discovery.bridges[MAC].heard_at -= server.BRIDGE_SILENT_AFTER + 1
    assert status()["bridge"]["silent_mode"] is None
    with pytest.raises(ToolError, match="No recent"):
        asyncio.run(server.meatstick_set_silent_mode(True))
    connection.request.assert_not_called()


def test_discovery_ignores_unrelated_packets_and_recovers_after_timeout(monkeypatch):
    monkeypatch.setattr(server, "FIRST_ANNOUNCEMENT_WAIT", 0)
    for packet in [b"not json", b"[]", b'{"Recipe":[]}', b'{"MAC":"0200000000AA","Recipe":[]}']:
        server.discovery.record(IP, packet)
    announce(mac="invalid")
    with pytest.raises(ToolError, match="Still listening"):
        status()
    announce()
    assert status()["bridge"]["bridge_id"] == MAC


def test_explicit_ip_filters_announcements(monkeypatch):
    monkeypatch.setattr(server, "BRIDGE_IP", IP)
    announce()
    announce(ip=OTHER_IP, mac=OTHER_MAC)
    announce(ip=OTHER_IP)
    assert status()["bridge"]["ip"] == IP


def test_follows_address_change_for_sound(connection, monkeypatch):
    announce(mode=False)
    announce(ip=OTHER_IP, mac=MAC.lower(), mode=False)
    assert status()["bridge"]["ip"] == OTHER_IP
    monkeypatch.setattr(server.discovery.updated, "wait", lambda timeout: announce(ip=OTHER_IP, mode=True))
    assert asyncio.run(server.meatstick_set_silent_mode(True))["bridge_id"] == MAC
    server.HTTPConnection.assert_called_once_with(OTHER_IP, 1280, timeout=5)


def test_multiple_bridges_require_selection_and_isolate_cooks(cloud, connection):
    announce(COOK, mode=False)
    announce(OTHER_COOK, COOK, ip=OTHER_IP, mac=OTHER_MAC, mode=True)
    assert {b["bridge_id"] for b in status()["bridges"]} == {MAC, OTHER_MAC}
    assert [c["cook_id"] for c in status(OTHER_MAC)["cooks"]] == [OTHER_COOK, COOK]
    assert asyncio.run(server.meatstick_history(bridge_id=MAC))["cook_id"] == COOK
    with pytest.raises(ToolError, match="cook_id"):
        asyncio.run(server.meatstick_history(bridge_id=OTHER_MAC))
    with pytest.raises(ToolError, match="bridge_id"):
        asyncio.run(server.meatstick_history())
    for selector in [None, "unknown"]:
        with pytest.raises(ToolError, match="bridge_id"):
            asyncio.run(server.meatstick_set_silent_mode(True, selector))
    connection.request.assert_not_called()


def test_only_selected_bridge_can_confirm_sound(connection, monkeypatch):
    announce(mode=False)
    announce(ip=OTHER_IP, mac=OTHER_MAC, mode=False)
    replies = iter([(OTHER_MAC, OTHER_IP), (MAC, IP)])

    def reply(timeout):
        mac, ip = next(replies)
        announce(mac=mac, ip=ip, mode=True)

    monkeypatch.setattr(server.discovery.updated, "wait", reply)
    result = asyncio.run(server.meatstick_set_silent_mode(True, MAC))
    assert result["bridge_id"] == MAC and status(MAC)["bridge"]["silent_mode"] is True
    server.HTTPConnection.assert_called_once_with(IP, 1280, timeout=5)


def test_startup_and_shared_address_block_ambiguous_sound(connection):
    server.discovery.started = time.monotonic()
    announce(mode=True)
    with pytest.raises(ToolError, match="Discovery"):
        asyncio.run(server.meatstick_set_silent_mode(False))
    announce(mac=OTHER_MAC, mode=True)
    with pytest.raises(ToolError, match="Conflicting"):
        asyncio.run(server.meatstick_set_silent_mode(False, MAC))
    connection.request.assert_not_called()


@pytest.fixture
def active(monkeypatch):
    now = int(time.time()) - server.EPOCH
    files = {
        "RecipeSetting": dict(
            MeatName="Roast",
            TemperatureUnit=0,
            SettingTimeStamp=now - 900,
            TargetInternalTemperature=75,
            TargetOvenTemperature=120,
            AtTarget=74,
            EarlyWarning=255,
            AirTemperatureBelow=999,
            AirTemperatureAbove=999,
        ),
        "RecipeVersion": dict(
            SettingTimeStamp=now - 900,
            BeaconTimeStamp=now - 30,
            BatteryVoltage="2.31",
            InitialVoltage="2.45",
            InternalPeak=65,
            ExternalPeak=130,
            TargetTimeStamp=now + 120,
            MINRemaining=600,
        ),
        "RecipeDetail": {"ExternalDetailInfo": [dict(TimeStamp=now - 60, AirTemperature="100")]},
    }
    monkeypatch.setattr(server, "fetch", lambda cook_id, name: files[name])
    announce(COOK, mode=True)
    return files


def test_celsius_channels_history_and_disabled_alerts(active, monkeypatch):
    now = active["RecipeVersion"]["BeaconTimeStamp"] + 30
    monkeypatch.setattr(time, "time", lambda: server.EPOCH + now)
    for i, value in enumerate([60, 61, 64, 62, 63], 1):
        active["RecipeDetail"][f"Internal{i}DetailInfo"] = [
            dict(TimeStamp=now - (700 if i == 1 else 30), InternalTemperature=value)
        ]
    cook = status()["cooks"][0]
    history = asyncio.run(server.meatstick_history())
    assert cook["notes"] == [] and cook["source_unit"] == "C"
    assert cook["meat_channel"] == history["meat_channel"] == "2"
    assert len(history["internal_sensors"]) == len(cook["internal_sensors"]) == 5
    assert cook["meat"]["temperature_f"] == history["meat"][-1]["temperature_f"] == 141.8
    assert cook["cooker"]["temperature_f"] == history["cooker"][-1]["temperature_f"] == 212
    assert (cook["meat_peak_f"], cook["cooker_peak_f"]) == (149, 266)
    assert (cook["meat_target_f"], cook["target_alarm_f"]) == (167, 165.2)
    assert cook["meat_early_warning_f"] is None and cook["cooker_range_f"] == [None, None]
    assert (cook["battery_voltage"], cook["initial_voltage"], cook["beacon_minutes_ago"]) == (2.31, 2.45, 0.5)
    assert cook["manufacturer_estimated_finish"] == server.iso(time.time() + 600)
    active["RecipeVersion"]["BeaconTimeStamp"] -= 601
    stale = status()["cooks"][0]
    assert stale["manufacturer_estimated_finish"] is None and "STALE" in stale["notes"][0]


@pytest.mark.parametrize("mode", [True, False])
def test_dismiss_does_not_toggle_sound(mode, connection):
    announce(mode=mode)
    result = asyncio.run(server.meatstick_dismiss_alarm())
    assert json.loads(connection.request.call_args.args[2]) == {"OperationCode": 13}
    assert result["acknowledged"] and result["silent_mode"] is mode


def test_edit_preserves_native_settings_and_waits_for_upload(active, connection):
    result = asyncio.run(
        server.mcp.call_tool("meatstick_update_cook", {"cook_id": COOK, "unit": "C", "target_alarm": 73})
    )
    assert json.loads(result.content[0].text)["acknowledged"]
    payload = json.loads(connection.request.call_args.args[2])
    stamp = payload.pop("SettingTimeStamp")
    assert stamp > active["RecipeSetting"]["SettingTimeStamp"]
    assert payload == dict(
        OperationCode=2,
        RecipeKey=COOK,
        MeatName="Roast",
        TargetInternalTemperature=75,
        TargetOvenTemperature=120,
        AtTarget=73,
        EarlyWarning=255,
        AirTemperatureBelow=999,
        AirTemperatureAbove=999,
    )
    with pytest.raises(ToolError, match="synchronized"):
        asyncio.run(server.meatstick_update_cook(COOK, "C", name="New"))
    connection.request.assert_called_once()


@pytest.mark.parametrize(
    "change",
    [
        dict(early_warning=74),
        dict(cooker_low=100),
        dict(meat_target=101),
        dict(early_warning=255),
        dict(cooker_high=999),
        dict(name=" "),
        {},
    ],
)
def test_invalid_edits_never_sent(active, connection, change):
    with pytest.raises(ToolError):
        asyncio.run(server.meatstick_update_cook(COOK, "C", **change))
    connection.request.assert_not_called()


def test_edit_guards(active, connection):
    def edit(cook=COOK, unit="C"):
        return asyncio.run(server.meatstick_update_cook(cook, unit, name="New"))

    with pytest.raises(ToolError, match="source_unit"):
        edit(unit="F")
    with pytest.raises(ToolError, match="active"):
        edit(OTHER_COOK)
    version = active["RecipeVersion"]
    version["SettingTimeStamp"] += 6
    assert not status()["cooks"][0]["settings_in_sync"]
    with pytest.raises(ToolError, match="synchronized"):
        edit()
    version["SettingTimeStamp"] -= 6
    version["BeaconTimeStamp"] -= 601
    with pytest.raises(ToolError, match="beacon"):
        edit()
    server.discovery.bridges[MAC].heard_at -= 181
    with pytest.raises(ToolError, match="No recent"):
        edit()
    announce(mac=OTHER_MAC, ip=OTHER_IP)
    with pytest.raises(ToolError, match="bridge_id"):
        edit()
    connection.request.assert_not_called()


def test_no_retry_on_uncertain_edit(active, connection):
    connection.getresponse.side_effect = TimeoutError()
    with pytest.raises(ToolError, match="uncertain"):
        asyncio.run(server.meatstick_update_cook(COOK, "C", name="New"))
    connection.request.assert_called_once()


@pytest.mark.parametrize("offset,elapsed,ready", [(2, 120, True), (5, 300, True), (5, 119, False), (-1, 300, False)])
def test_only_settled_version_lead_allows_edits(active, connection, offset, elapsed, ready):
    version = active["RecipeVersion"]
    version["SettingTimeStamp"] = version["BeaconTimeStamp"] - elapsed
    active["RecipeSetting"]["SettingTimeStamp"] = version["SettingTimeStamp"] - offset
    assert status()["cooks"][0]["settings_in_sync"] is ready
    if ready:
        assert asyncio.run(server.meatstick_update_cook(COOK, "C", name="New"))["acknowledged"]
        connection.request.assert_called_once()
    else:
        with pytest.raises(ToolError, match="synchronized"):
            asyncio.run(server.meatstick_update_cook(COOK, "C", name="New"))
        connection.request.assert_not_called()


def test_concurrent_alarm_change_blocks_edit(active, connection, monkeypatch):
    settings = active["RecipeSetting"]
    monkeypatch.setattr(
        server, "fetch", Mock(side_effect=[settings, active["RecipeVersion"], {**settings, "AtTarget": 72}])
    )
    with pytest.raises(ToolError, match="changed during"):
        asyncio.run(server.meatstick_update_cook(COOK, "C", name="New"))
    connection.request.assert_not_called()


def test_archive_is_opt_in():
    with pytest.raises(ToolError, match="disabled"):
        asyncio.run(server.meatstick_archive())


def test_archive_replays_after_restart_without_network(active, tmp_path, monkeypatch):
    path = tmp_path / "cooks.sqlite3"
    store = server.Archive(path)
    t = active["RecipeVersion"]["BeaconTimeStamp"]
    active["RecipeVersion"]["InitialTimeStamp"] = t - 600
    active["RecipeDetail"]["Internal1DetailInfo"] = [dict(TimeStamp=t - 90, InternalTemperature=50)]
    active["RecipeDetail"]["Internal2DetailInfo"] = [dict(TimeStamp=t, InternalTemperature=65)]
    previous = server.archive_cycle(store, set())
    assert previous == {COOK}
    server.archive_cycle(store, previous)
    announce()
    active["RecipeDetail"] = {"Internal1DetailInfo": [dict(TimeStamp=t, InternalTemperature=60)]}
    assert server.archive_cycle(store, previous) == set()
    monkeypatch.setattr(server, "archive", server.Archive(path))
    monkeypatch.setattr(server, "discovery", server.Discovery())
    monkeypatch.setattr(server, "fetch", Mock(side_effect=AssertionError("unexpected network access")))
    result = asyncio.run(server.mcp.call_tool("meatstick_archive", {}))
    (cook,) = json.loads(result.content[0].text)["cooks"]
    assert cook["name"] == "Roast" and cook["meat_target_f"] == 167
    assert cook["started"] == server.iso(server.EPOCH + t - 600)
    assert cook["last_reading"] == server.iso(server.EPOCH + t)
    saved = asyncio.run(server.meatstick_archive(cook["archive_id"]))
    assert [p["temperature_f"] for p in saved["meat"]] == [122, 140]
    assert saved["internal_sensors"]["2"][0]["temperature_f"] == 149
    assert saved["cooker"][0]["temperature_f"] == 212
    assert COOK.encode() not in path.read_bytes()
    assert path.stat().st_mode & 0o077 == 0


def test_archive_skips_broken_cooks_and_deduplicates_bridges(cloud, tmp_path, monkeypatch, caplog):
    store = server.Archive(tmp_path / "cooks.sqlite3")
    announce(COOK, OTHER_COOK, "invalid")
    announce(COOK, mac=OTHER_MAC, ip=OTHER_IP)
    fetch = Mock(wraps=server.fetch)
    monkeypatch.setattr(server, "fetch", fetch)
    server.archive_cycle(store, set())
    assert fetch.call_count == 4
    assert len(store.list_cooks(20)) == 1
    assert "Could not archive" in caplog.text and OTHER_COOK not in caplog.text


def test_archive_paging_and_thinning(tmp_path, monkeypatch):
    store = server.Archive(tmp_path / "cooks.sqlite3")
    monkeypatch.setattr(server, "archive", store)
    assert asyncio.run(server.meatstick_archive()) == {"cooks": []}
    for i in range(21):
        store.save(str(i), "Same name", None, None, {}, [(10, 111), (20, 112), (30, 113)])
    page = asyncio.run(server.meatstick_archive())["cooks"]
    assert len(page) == 20
    older = asyncio.run(server.meatstick_archive(before=page[-1]["archive_id"]))["cooks"]
    assert [row["archive_id"] for row in older] == [1]
    result = asyncio.run(server.meatstick_archive(1, points=2))
    assert [p["temperature_f"] for p in result["cooker"]] == [111, 113]
    assert result["meat"] == []
    with pytest.raises(ToolError, match="Unknown"):
        asyncio.run(server.meatstick_archive(22))
