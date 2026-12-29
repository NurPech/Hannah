import json
import os
import queue
import sqlite3
import threading
import time

import pytest
from types import SimpleNamespace
from unittest.mock import patch, MagicMock, call

from werkzeug.security import generate_password_hash

from hannah.grpc_server import HannahServicer, _ChannelSub, _LogCollectorSub, _peer_host, _user_to_pb
from hannah.component_registry import KIND_CHANNEL, KIND_LOG_COLLECTOR
from hannah_proto.v1 import hannah_pb2 as pb1
from hannah_proto.v2 import hannah_pb2 as pb
from hannah.user_manager import UserManager
from hannah.models.user import User
from hannah.residents.Roomie import Roomie
from hannah.weather import WeatherCache
from hannah_proto.v1.hannah_pb2 import AgentDevice, AgentStateValue
from hannah_proto.v2.hannah_pb2 import AgentResident, AgentRoom, SatelliteRegistration, ResidentType, LinkAccountRequest, ProxyHeartbeat, CreateGroupRequest, UpdateGroupRequest, DeleteGroupRequest, SetGroupSatellitesRequest, SetSatelliteRoomRequest, SetSatelliteDisplayNameRequest, SetSatelliteOwnerRequest, SetSatelliteSmalltalkFollowupRequest, SetSatelliteLedBrightnessRequest, DeleteSatelliteRequest, AnnounceRequest, LoginRequest, CreateTriggerRequest, UpdateTriggerRequest, DeleteTriggerRequest, CreateAlarmRequest, UpdateAlarmRequest, DeleteAlarmRequest, UpdateConfigRequest, SettingUpdate, CreateBleTagRequest, UpdateBleTagRequest, DeleteBleTagRequest, CreateCarRequest, UpdateCarRequest, DeleteCarRequest, CreatePresenceSourceRequest, UpdatePresenceSourceRequest, DeletePresenceSourceRequest, CreateUserRequest, UpdateUserRequest, DeleteUserRequest, GetTimersRequest, DeleteTimerRequest, TimerInfo, TimerListResponse, AgentWeatherUpdate, WeatherCurrentData, ListActivityLogRequest, StreamActivityAudioRequest, CaptureCommand, StartVoiceEnrollmentRequest
from hannah.satellite_manager import SatellitePermissionError
from hannah.grpc_interceptors import CallerIdentity

from hannah import grpc_server

def _make_server(user_manager=None,satellite_manager=None,handle_text=None,handle_voice=None,get_satellites=None,get_car_state=None,announce=None,notificate=None,on_agent_device_snapshot=None,on_agent_send_residents=None,on_agent_room_snapshot=None,on_weather_update=None,on_satellite_change=None,resolve_satellite_room=None,upsert_satellite=None,get_rooms=None,get_groups=None,create_group=None,update_group=None,delete_group=None,set_group_satellites=None,get_db_satellites=None,set_satellite_room=None,set_satellite_display_name=None,set_satellite_owner=None,get_trigger_records=None,create_trigger=None,update_trigger=None,delete_trigger=None,get_alarm_records=None,create_alarm=None,update_alarm=None,delete_alarm=None,get_categories=None,get_settings_records=None,update_setting_value=None,get_ble_tag_records=None,create_ble_tag=None,update_ble_tag=None,delete_ble_tag=None,get_car_records=None,create_car=None,update_car=None,delete_car=None,get_presence_source_records=None,create_presence_source=None,update_presence_source=None,delete_presence_source=None,get_residents=None,on_led_brightness=None):
    return HannahServicer(
        user_manager=user_manager or MagicMock(),
        satellite_manager=satellite_manager or MagicMock(),
        handle_text=handle_text or MagicMock(),
        handle_voice=handle_voice or MagicMock(),
        announce=announce or MagicMock(),
        notificate=notificate or MagicMock(),
        get_satellites=get_satellites or MagicMock(),
        get_car_state=get_car_state or MagicMock(),
        on_agent_device_snapshot=on_agent_device_snapshot,
        on_agent_send_residents = on_agent_send_residents,
        on_agent_room_snapshot=on_agent_room_snapshot,
        on_weather_update=on_weather_update,
        on_satellite_change=on_satellite_change,
        on_led_brightness=on_led_brightness,
        resolve_satellite_room=resolve_satellite_room,
        upsert_satellite=upsert_satellite,
        get_rooms=get_rooms,
        get_groups=get_groups,
        create_group=create_group,
        update_group=update_group,
        delete_group=delete_group,
        set_group_satellites=set_group_satellites,
        get_db_satellites=get_db_satellites,
        set_satellite_room=set_satellite_room,
        set_satellite_display_name=set_satellite_display_name,
        set_satellite_owner=set_satellite_owner,
        get_trigger_records=get_trigger_records,
        create_trigger=create_trigger,
        update_trigger=update_trigger,
        delete_trigger=delete_trigger,
        get_alarm_records=get_alarm_records,
        create_alarm=create_alarm,
        update_alarm=update_alarm,
        delete_alarm=delete_alarm,
        get_categories=get_categories,
        get_settings_records=get_settings_records,
        update_setting_value=update_setting_value,
        get_ble_tag_records=get_ble_tag_records,
        create_ble_tag=create_ble_tag,
        update_ble_tag=update_ble_tag,
        delete_ble_tag=delete_ble_tag,
        get_car_records=get_car_records,
        create_car=create_car,
        update_car=update_car,
        delete_car=delete_car,
        get_presence_source_records=get_presence_source_records,
        create_presence_source=create_presence_source,
        update_presence_source=update_presence_source,
        delete_presence_source=delete_presence_source,
        get_residents=get_residents,
    )

def test_device_snapshot_dispatched():
    on_snapshot = MagicMock()
    servicer = _make_server(on_agent_device_snapshot=on_snapshot)

    devices = [
        AgentDevice(
            state_id="javascript.0.virtualDevice.Licht.EG.Wohnzimmer.Decke.on",
            device_id="javascript.0.virtualDevice.Licht.EG.Wohnzimmer.Decke",
            canonical_key="on",
            room="wohnzimmer",
            device="Decke",
            functions=["Licht"],
            value=AgentStateValue(value="true", ack=True),
            room_names={"de": "Wohnzimmer", "en": "Living Room"},
        )
    ]
    servicer._on_agent_device_snapshot(devices)
    on_snapshot.assert_called_once_with(devices)

def test_room_snapshot_dispatched():
    sync_rooms = MagicMock()
    servicer = _make_server(on_agent_room_snapshot=sync_rooms)
    rooms = [
        AgentRoom(room_id="wohnzimmer", display_names={"de": "Wohnzimmer", "en": "Living Room"}),
    ]
    servicer._on_agent_room_snapshot(rooms)
    sync_rooms.assert_called_once_with(rooms)

def test_weather_update_dispatched():
    weather = WeatherCache()
    servicer = _make_server(on_weather_update=weather.apply_update)
    update = AgentWeatherUpdate(
        current=WeatherCurrentData(temperature=12.0, condition_detail="sonnig"),
    )
    servicer._on_weather_update(update)
    assert "12 Grad" in weather.build_answer(scope="today")
    assert "sonnig" in weather.build_answer(scope="today")

def test_notify_satellite_registered_does_not_double_send():
    on_satellite_change = MagicMock()
    servicer = _make_server(on_satellite_change=on_satellite_change, resolve_satellite_room=lambda _d: "wohnzimmer")
    servicer.agent_satellite_update = MagicMock()

    request = SatelliteRegistration(device_id="wz-sat", address="192.168.1.50")
    response = servicer.NotifySatelliteRegistered(request, None)

    assert response.ok
    servicer.agent_satellite_update.assert_not_called()
    on_satellite_change.assert_called_once_with({"wz-sat": "wohnzimmer"})

def test_notify_satellite_registered_upserts_last_seen():
    """Regression: NotifySatelliteRegistered never refreshed RoomManager's last_seen,
    unlike the UDP "register" path — satellites connected via the proxy showed a
    last_seen frozen at whatever it last was before they switched to proxy routing."""
    upsert = MagicMock()
    servicer = _make_server(resolve_satellite_room=lambda _d: "wohnzimmer", upsert_satellite=upsert)

    servicer.NotifySatelliteRegistered(SatelliteRegistration(device_id="wz-sat", address="192.168.1.50"), None)

    upsert.assert_called_once_with("wz-sat")

def test_register_proxy_heartbeat_upserts_known_satellites():
    """Regression: the proxy never forwards individual satellite heartbeats, only one
    heartbeat per proxy connection — without touching last_seen here too, it would
    freeze again right after the registration-time upsert for the whole proxy session."""
    upsert = MagicMock()
    servicer = _make_server(resolve_satellite_room=lambda _d: "wohnzimmer", upsert_satellite=upsert)
    servicer.NotifySatelliteRegistered(SatelliteRegistration(device_id="wz-sat", address="192.168.1.50"), None)
    upsert.reset_mock()

    class _FakeContext:
        def __init__(self):
            self._active = True
        def is_active(self):
            active = self._active
            self._active = False
            return active

    list(servicer.RegisterProxy(iter([ProxyHeartbeat(proxy_id="proxy-1")]), _FakeContext()))

    upsert.assert_called_once_with("wz-sat")

def test_register_proxy_heartbeat_pushes_last_seen_to_adapter():
    """#185: last_seen in ioBroker froze after the initial registration because only
    NotifySatelliteRegistered/Gone pushed agent_satellite_update, never the recurring
    proxy heartbeat — GetSatellites' last_seen kept advancing in Core's DB, but nothing
    told the adapter. The heartbeat loop must now push a live keep-alive too."""
    servicer = _make_server(
        resolve_satellite_room=lambda _d: "wohnzimmer",
        get_db_satellites=lambda: [{"device_id": "wz-sat", "display_name": "Wohnzimmer01"}],
    )
    servicer.NotifySatelliteRegistered(SatelliteRegistration(device_id="wz-sat", address="192.168.1.50"), None)
    servicer.agent_satellite_update = MagicMock()

    class _FakeContext:
        def __init__(self):
            self._active = True
        def is_active(self):
            active = self._active
            self._active = False
            return active

    list(servicer.RegisterProxy(iter([ProxyHeartbeat(proxy_id="proxy-1")]), _FakeContext()))

    servicer.agent_satellite_update.assert_called_once_with(
        "wz-sat", "wohnzimmer", "192.168.1.50", True, display_name="Wohnzimmer01",
    )

class _OneHeartbeatContext:
    def __init__(self):
        self._active = True

    def is_active(self):
        active = self._active
        self._active = False
        return active


class TestHeartbeatPushesWholeSatelliteState:
    """#422: ioBroker kept a failed satellite online for good. The adapter only changes
    `online` on an incoming push, and the one-shot offline event could be overtaken by an
    online push from a stale copy. Every heartbeat now states the whole truth."""

    @staticmethod
    def _heartbeat(servicer):
        list(servicer.RegisterProxy(iter([ProxyHeartbeat(proxy_id="proxy-1")]), _OneHeartbeatContext()))

    def test_known_satellite_that_is_not_connected_is_pushed_offline(self):
        servicer = _make_server(
            resolve_satellite_room=lambda _d: "wohnzimmer",
            get_db_satellites=lambda: [
                {"device_id": "wz-sat", "display_name": "Wohnzimmer01", "room_id": "wohnzimmer"},
                {"device_id": "bad-sat", "display_name": "Bad01", "room_id": "bad"},
            ],
        )
        servicer.NotifySatelliteRegistered(SatelliteRegistration(device_id="wz-sat", address="192.168.1.50"), None)
        servicer.agent_satellite_update = MagicMock()

        self._heartbeat(servicer)

        assert servicer.agent_satellite_update.call_args_list == [
            call("wz-sat", "wohnzimmer", "192.168.1.50", True, display_name="Wohnzimmer01"),
            call("bad-sat", "bad", "", False, display_name="Bad01"),
        ]

    def test_satellite_without_a_room_is_not_pushed(self):
        servicer = _make_server(
            get_db_satellites=lambda: [
                {"device_id": "new-sat", "display_name": "", "room_id": ""},
                {"device_id": "none-sat", "display_name": "", "room_id": None},
            ],
        )
        servicer.agent_satellite_update = MagicMock()

        self._heartbeat(servicer)

        servicer.agent_satellite_update.assert_not_called()

    def test_gone_satellite_is_pushed_offline_by_the_next_heartbeat(self):
        servicer = _make_server(
            resolve_satellite_room=lambda _d: "wohnzimmer",
            get_db_satellites=lambda: [{"device_id": "wz-sat", "display_name": "W", "room_id": "wohnzimmer"}],
        )
        servicer.NotifySatelliteRegistered(SatelliteRegistration(device_id="wz-sat", address="192.168.1.50"), None)
        servicer.NotifySatelliteGone(SatelliteRegistration(device_id="wz-sat"), None)
        servicer.agent_satellite_update = MagicMock()

        self._heartbeat(servicer)

        servicer.agent_satellite_update.assert_called_once_with("wz-sat", "wohnzimmer", "", False, display_name="W")

    def test_gone_during_the_database_access_is_not_overtaken_by_an_online_push(self):
        """The exact race of #422: the satellite is registered when the heartbeat starts and
        gone when the database access of that heartbeat is done."""
        servicer = None

        def _db():
            servicer.NotifySatelliteGone(SatelliteRegistration(device_id="wz-sat"), None)
            return [{"device_id": "wz-sat", "display_name": "W", "room_id": "wohnzimmer"}]

        servicer = _make_server(resolve_satellite_room=lambda _d: "wohnzimmer", get_db_satellites=_db)
        servicer.NotifySatelliteRegistered(SatelliteRegistration(device_id="wz-sat", address="192.168.1.50"), None)
        servicer.agent_satellite_update = MagicMock()

        self._heartbeat(servicer)

        servicer.agent_satellite_update.assert_called_once_with("wz-sat", "wohnzimmer", "", False, display_name="W")

    def test_pushes_happen_under_the_satellite_lock(self):
        """A NotifySatelliteGone must not slip in between reading the state and pushing it."""
        servicer = _make_server(
            resolve_satellite_room=lambda _d: "wohnzimmer",
            get_db_satellites=lambda: [{"device_id": "bad-sat", "display_name": "", "room_id": "bad"}],
        )
        servicer.NotifySatelliteRegistered(SatelliteRegistration(device_id="wz-sat", address="192.168.1.50"), None)
        lock_held = []
        servicer.agent_satellite_update = MagicMock(
            side_effect=lambda *a, **k: lock_held.append(servicer._proxy_sat_lock.locked())
        )

        self._heartbeat(servicer)

        assert lock_held == [True, True]


class TestRoomsGroupsRpcs:
    """#27 Phase 1 — reine Verdrahtung, RoomManager selbst ist in test_room_manager.py
    abgedeckt. Hier nur: ruft die RPC den richtigen Callback auf und baut die richtige
    Response-Shape."""

    def test_get_rooms(self):
        get_rooms = MagicMock(return_value=[{"room_id": "wohnzimmer", "display_name": "Wohnzimmer"}])
        servicer = _make_server(get_rooms=get_rooms)

        response = servicer.GetRooms(None, None)

        get_rooms.assert_called_once_with()
        assert len(response.rooms) == 1
        assert response.rooms[0].room_id == "wohnzimmer"
        assert response.rooms[0].display_name == "Wohnzimmer"

    def test_get_groups(self):
        get_groups = MagicMock(return_value=[{
            "group_id": "og", "display_name": "Obergeschoss",
            "satellites": [{"device_id": "bad-esp", "display_name": "Bad", "room_id": "bad"}],
        }])
        servicer = _make_server(get_groups=get_groups)

        response = servicer.GetGroups(None, None)

        assert len(response.groups) == 1
        group = response.groups[0]
        assert group.group_id == "og"
        assert group.display_name == "Obergeschoss"
        assert len(group.satellites) == 1
        assert group.satellites[0].device_id == "bad-esp"
        assert group.satellites[0].room_id == "bad"

    def test_create_group_ok(self):
        create_group = MagicMock(return_value=True)
        servicer = _make_server(create_group=create_group)

        response = servicer.CreateGroup(CreateGroupRequest(group_id="og", display_name="Obergeschoss"), None)

        create_group.assert_called_once_with("og", "Obergeschoss")
        assert response.ok is True

    def test_create_group_duplicate(self):
        servicer = _make_server(create_group=MagicMock(return_value=False))

        response = servicer.CreateGroup(CreateGroupRequest(group_id="og", display_name="Obergeschoss"), None)

        assert response.ok is False

    def test_update_group(self):
        update_group = MagicMock(return_value=True)
        servicer = _make_server(update_group=update_group)

        response = servicer.UpdateGroup(UpdateGroupRequest(group_id="og", display_name="OG neu"), None)

        update_group.assert_called_once_with("og", "OG neu")
        assert response.ok is True

    def test_delete_group(self):
        delete_group = MagicMock(return_value=True)
        servicer = _make_server(delete_group=delete_group)

        response = servicer.DeleteGroup(DeleteGroupRequest(group_id="og"), None)

        delete_group.assert_called_once_with("og")
        assert response.ok is True

    def test_set_group_satellites(self):
        set_group_satellites = MagicMock()
        servicer = _make_server(set_group_satellites=set_group_satellites)

        response = servicer.SetGroupSatellites(SetGroupSatellitesRequest(group_id="og", device_ids=["bad-esp", "schlafzimmer-esp"]), None)

        set_group_satellites.assert_called_once_with("og", ["bad-esp", "schlafzimmer-esp"])
        assert response.ok is True

class TestSatelliteRpcs:
    """#27 Phase 2 — GetSatellites merged DB-Status (RoomManager.get_satellites) mit
    Live-Status (get_satellites-Closure aus udp_server/Proxy); SetSatelliteRoom/
    SetSatelliteDisplayName sind reine Verdrahtung auf RoomManager."""

    def test_get_satellites_connected_no_mismatch(self):
        servicer = _make_server(
            get_satellites=lambda: {"wz-sat": {"room": "wohnzimmer", "addr": "10.0.0.5:7775"}},
            get_db_satellites=lambda: [{"device_id": "wz-sat", "display_name": "Wohnzimmer-Sat", "room_id": "wohnzimmer", "room_display_name": "Wohnzimmer", "last_seen": "2026-06-27 10:00:00", "owner_user_id": 3, "owner_display_name": "Leonie", "smalltalk_followup_listen": True}],
        )

        response = servicer.GetSatellites(None, None)

        assert len(response.satellites) == 1
        sat = response.satellites[0]
        assert sat.device_id == "wz-sat"
        assert sat.connected is True
        assert sat.room == "wohnzimmer"
        assert sat.address == "10.0.0.5:7775"
        assert sat.display_name == "Wohnzimmer-Sat"
        assert sat.room_id == "wohnzimmer"
        assert sat.room_display_name == "Wohnzimmer"
        assert sat.last_seen == "2026-06-27 10:00:00"
        assert sat.room_mismatch is False
        assert sat.owner_user_id == 3
        assert sat.owner_display_name == "Leonie"
        assert sat.smalltalk_followup_listen is True

    def test_get_satellites_no_owner_defaults(self):
        servicer = _make_server(
            get_satellites=lambda: {},
            get_db_satellites=lambda: [{"device_id": "wz-sat", "display_name": "", "room_id": "", "room_display_name": "", "last_seen": "", "owner_user_id": None, "owner_display_name": None}],
        )

        response = servicer.GetSatellites(None, None)

        sat = response.satellites[0]
        assert sat.owner_user_id == 0
        assert sat.owner_display_name == ""

    def test_get_satellites_connected_with_mismatch(self):
        servicer = _make_server(
            get_satellites=lambda: {"wz-sat": {"room": "kueche", "addr": "10.0.0.5:7775"}},
            get_db_satellites=lambda: [{"device_id": "wz-sat", "display_name": "", "room_id": "wohnzimmer", "room_display_name": "Wohnzimmer", "last_seen": None}],
        )

        response = servicer.GetSatellites(None, None)

        assert response.satellites[0].room_mismatch is True

    def test_get_satellites_disconnected_db_only(self):
        servicer = _make_server(
            get_satellites=lambda: {},
            get_db_satellites=lambda: [{"device_id": "bad-sat", "display_name": "Bad-Sat", "room_id": "bad", "room_display_name": "Bad", "last_seen": "2026-06-20 08:00:00"}],
        )

        response = servicer.GetSatellites(None, None)

        assert len(response.satellites) == 1
        sat = response.satellites[0]
        assert sat.connected is False
        assert sat.room == ""
        assert sat.address == ""
        assert sat.room_id == "bad"
        assert sat.room_mismatch is False

    def test_get_satellites_connected_but_unknown_to_db_gets_upserted(self):
        upsert = MagicMock()
        servicer = _make_server(
            get_satellites=lambda: {"new-sat": {"room": "flur", "addr": "10.0.0.9:7775"}},
            get_db_satellites=lambda: [],
            upsert_satellite=upsert,
        )

        response = servicer.GetSatellites(None, None)

        upsert.assert_called_once_with("new-sat")
        assert len(response.satellites) == 1
        sat = response.satellites[0]
        assert sat.connected is True
        assert sat.room_mismatch is True
        assert sat.device_id == "new-sat"

    def test_set_satellite_room_ok(self):
        set_satellite_room = MagicMock(return_value=True)
        upsert = MagicMock()
        servicer = _make_server(
            set_satellite_room=set_satellite_room, upsert_satellite=upsert,
            get_satellites=lambda: {"wz-sat": {"room": "wohnzimmer", "addr": "10.0.0.5:7775"}},
        )

        response = servicer.SetSatelliteRoom(SetSatelliteRoomRequest(device_id="wz-sat", room_id="wohnzimmer", requestor_id=1), None)

        upsert.assert_called_once_with("wz-sat")
        set_satellite_room.assert_called_once_with("wz-sat", "wohnzimmer", requestor_id=1)
        assert response.ok is True

    def test_set_satellite_room_pushes_agent_update_when_connected(self):
        """#109: eine Raumänderung muss sofort an verbundene Adapter gepusht werden,
        nicht erst beim nächsten Connect/Disconnect-Event des Satelliten."""
        set_satellite_room = MagicMock(return_value=True)
        servicer = _make_server(
            set_satellite_room=set_satellite_room,
            get_satellites=lambda: {"wz-sat": {"room": "wohnzimmer", "addr": "10.0.0.5:7775"}},
        )
        servicer.agent_satellite_update = MagicMock()

        servicer.SetSatelliteRoom(SetSatelliteRoomRequest(device_id="wz-sat", room_id="wohnzimmer", requestor_id=1), None)

        servicer.agent_satellite_update.assert_called_once_with("wz-sat", "wohnzimmer", "10.0.0.5:7775", True)

    def test_set_satellite_room_pushes_agent_update_when_disconnected(self):
        """Der betroffene Satellit muss nicht live verbunden sein, damit der Adapter
        die Raumänderung mitbekommt (#109 Schritt 2)."""
        set_satellite_room = MagicMock(return_value=True)
        servicer = _make_server(set_satellite_room=set_satellite_room, get_satellites=lambda: {})
        servicer.agent_satellite_update = MagicMock()

        servicer.SetSatelliteRoom(SetSatelliteRoomRequest(device_id="wz-sat", room_id="wohnzimmer", requestor_id=1), None)

        servicer.agent_satellite_update.assert_called_once_with("wz-sat", "wohnzimmer", "", False)

    def test_set_satellite_room_unassign(self):
        set_satellite_room = MagicMock(return_value=True)
        servicer = _make_server(set_satellite_room=set_satellite_room, get_satellites=lambda: {})

        servicer.SetSatelliteRoom(SetSatelliteRoomRequest(device_id="wz-sat", room_id="", requestor_id=1), None)

        set_satellite_room.assert_called_once_with("wz-sat", None, requestor_id=1)

    def test_set_satellite_room_not_found(self):
        servicer = _make_server(set_satellite_room=MagicMock(return_value=False))

        response = servicer.SetSatelliteRoom(SetSatelliteRoomRequest(device_id="unknown", room_id="bad", requestor_id=1), None)

        assert response.ok is False

    def test_set_satellite_room_forbidden(self):
        """Permission-Logik selbst lebt in SatelliteManager (siehe test_satellite_manager.py)
        — hier wird nur geprüft, dass die RPC eine SatellitePermissionError sauber in
        ok=False/"forbidden" übersetzt."""
        set_satellite_room = MagicMock(side_effect=SatellitePermissionError("nope"))
        servicer = _make_server(set_satellite_room=set_satellite_room)

        response = servicer.SetSatelliteRoom(SetSatelliteRoomRequest(device_id="wz-sat", room_id="wohnzimmer", requestor_id=1), None)

        assert response.ok is False
        assert response.message == "forbidden"

    def test_set_satellite_display_name_ok(self):
        set_satellite_display_name = MagicMock(return_value=True)
        servicer = _make_server(set_satellite_display_name=set_satellite_display_name)

        response = servicer.SetSatelliteDisplayName(SetSatelliteDisplayNameRequest(device_id="wz-sat", display_name="Wohnzimmer-Sat", requestor_id=1), None)

        set_satellite_display_name.assert_called_once_with("wz-sat", "Wohnzimmer-Sat", requestor_id=1)
        assert response.ok is True

    def test_set_satellite_display_name_rejects_empty(self):
        set_satellite_display_name = MagicMock()
        servicer = _make_server(set_satellite_display_name=set_satellite_display_name)

        response = servicer.SetSatelliteDisplayName(SetSatelliteDisplayNameRequest(device_id="wz-sat", display_name="", requestor_id=1), None)

        set_satellite_display_name.assert_not_called()

    def test_set_satellite_display_name_forbidden(self):
        set_satellite_display_name = MagicMock(side_effect=SatellitePermissionError("nope"))
        servicer = _make_server(set_satellite_display_name=set_satellite_display_name)

        response = servicer.SetSatelliteDisplayName(SetSatelliteDisplayNameRequest(device_id="wz-sat", display_name="Neu", requestor_id=1), None)

        assert response.ok is False
        assert response.message == "forbidden"

    def test_set_satellite_owner_ok(self):
        set_satellite_owner = MagicMock(return_value=True)
        upsert = MagicMock()
        servicer = _make_server(set_satellite_owner=set_satellite_owner, upsert_satellite=upsert)

        response = servicer.SetSatelliteOwner(SetSatelliteOwnerRequest(device_id="wz-sat", user_id=3, requestor_id=1), None)

        upsert.assert_called_once_with("wz-sat")
        set_satellite_owner.assert_called_once_with("wz-sat", 3, requestor_id=1)
        assert response.ok is True

    def test_set_satellite_owner_unassign(self):
        set_satellite_owner = MagicMock(return_value=True)
        servicer = _make_server(set_satellite_owner=set_satellite_owner)

        servicer.SetSatelliteOwner(SetSatelliteOwnerRequest(device_id="wz-sat", user_id=0, requestor_id=1), None)

        set_satellite_owner.assert_called_once_with("wz-sat", None, requestor_id=1)

    def test_set_satellite_owner_not_found(self):
        servicer = _make_server(set_satellite_owner=MagicMock(return_value=False))

        response = servicer.SetSatelliteOwner(SetSatelliteOwnerRequest(device_id="unknown", user_id=3, requestor_id=1), None)

        assert response.ok is False

    def test_set_satellite_owner_forbidden(self):
        set_satellite_owner = MagicMock(side_effect=SatellitePermissionError("nope"))
        servicer = _make_server(set_satellite_owner=set_satellite_owner)

        response = servicer.SetSatelliteOwner(SetSatelliteOwnerRequest(device_id="wz-sat", user_id=3, requestor_id=1), None)

        assert response.ok is False
        assert response.message == "forbidden"

    def test_set_satellite_smalltalk_followup_ok(self):
        satellite_manager = MagicMock(set_satellite_smalltalk_followup=MagicMock(return_value=True))
        upsert = MagicMock()
        servicer = _make_server(satellite_manager=satellite_manager, upsert_satellite=upsert)

        response = servicer.SetSatelliteSmalltalkFollowup(
            SetSatelliteSmalltalkFollowupRequest(device_id="wz-sat", enabled=True, requestor_id=1), None,
        )

        upsert.assert_called_once_with("wz-sat")
        satellite_manager.set_satellite_smalltalk_followup.assert_called_once_with("wz-sat", True, requestor_id=1)
        assert response.ok is True

    def test_set_satellite_smalltalk_followup_not_found(self):
        satellite_manager = MagicMock(set_satellite_smalltalk_followup=MagicMock(return_value=False))
        servicer = _make_server(satellite_manager=satellite_manager)

        response = servicer.SetSatelliteSmalltalkFollowup(
            SetSatelliteSmalltalkFollowupRequest(device_id="unknown", enabled=True, requestor_id=1), None,
        )

        assert response.ok is False

    def test_set_satellite_smalltalk_followup_forbidden(self):
        satellite_manager = MagicMock(
            set_satellite_smalltalk_followup=MagicMock(side_effect=SatellitePermissionError("nope")),
        )
        servicer = _make_server(satellite_manager=satellite_manager)

        response = servicer.SetSatelliteSmalltalkFollowup(
            SetSatelliteSmalltalkFollowupRequest(device_id="wz-sat", enabled=True, requestor_id=1), None,
        )

        assert response.ok is False
        assert response.message == "forbidden"

    def test_get_satellites_includes_led_brightness(self):
        servicer = _make_server(
            get_satellites=lambda: {},
            get_db_satellites=lambda: [{"device_id": "wz-sat", "led_brightness": 0}],
        )

        sat = servicer.GetSatellites(None, None).satellites[0]

        assert sat.HasField("led_brightness")   # 0 (Ring aus) ist ein Wert, nicht "unbekannt"
        assert sat.led_brightness == 0

    def test_get_satellites_without_led_brightness_leaves_it_unset(self):
        servicer = _make_server(
            get_satellites=lambda: {},
            get_db_satellites=lambda: [{"device_id": "wz-sat"}],
        )

        sat = servicer.GetSatellites(None, None).satellites[0]

        assert not sat.HasField("led_brightness")

    def test_set_satellite_led_brightness_ok(self):
        satellite_manager = MagicMock(set_satellite_led_brightness=MagicMock(return_value=True))
        upsert = MagicMock()
        on_led_brightness = MagicMock()
        servicer = _make_server(
            satellite_manager=satellite_manager, upsert_satellite=upsert, on_led_brightness=on_led_brightness,
        )

        response = servicer.SetSatelliteLedBrightness(
            SetSatelliteLedBrightnessRequest(device_id="wz-sat", percent=30, requestor_id=1), None,
        )

        upsert.assert_called_once_with("wz-sat")
        satellite_manager.set_satellite_led_brightness.assert_called_once_with("wz-sat", 30, requestor_id=1)
        on_led_brightness.assert_called_once_with("wz-sat", 30)
        assert response.ok is True

    def test_set_satellite_led_brightness_zero_is_accepted(self):
        satellite_manager = MagicMock(set_satellite_led_brightness=MagicMock(return_value=True))
        servicer = _make_server(satellite_manager=satellite_manager)

        response = servicer.SetSatelliteLedBrightness(
            SetSatelliteLedBrightnessRequest(device_id="wz-sat", percent=0, requestor_id=1), None,
        )

        assert response.ok is True
        satellite_manager.set_satellite_led_brightness.assert_called_once_with("wz-sat", 0, requestor_id=1)

    def test_set_satellite_led_brightness_not_found(self):
        satellite_manager = MagicMock(set_satellite_led_brightness=MagicMock(return_value=False))
        on_led_brightness = MagicMock()
        servicer = _make_server(satellite_manager=satellite_manager, on_led_brightness=on_led_brightness)

        response = servicer.SetSatelliteLedBrightness(
            SetSatelliteLedBrightnessRequest(device_id="unknown", percent=30, requestor_id=1), None,
        )

        assert response.ok is False
        on_led_brightness.assert_not_called()

    def test_set_satellite_led_brightness_forbidden(self):
        satellite_manager = MagicMock(
            set_satellite_led_brightness=MagicMock(side_effect=SatellitePermissionError("nope")),
        )
        on_led_brightness = MagicMock()
        servicer = _make_server(satellite_manager=satellite_manager, on_led_brightness=on_led_brightness)

        response = servicer.SetSatelliteLedBrightness(
            SetSatelliteLedBrightnessRequest(device_id="wz-sat", percent=30, requestor_id=1), None,
        )

        assert response.ok is False
        assert response.message == "forbidden"
        on_led_brightness.assert_not_called()

    @pytest.mark.parametrize("percent", [-1, 101])
    def test_set_satellite_led_brightness_out_of_range(self, percent):
        satellite_manager = MagicMock()
        servicer = _make_server(satellite_manager=satellite_manager)

        response = servicer.SetSatelliteLedBrightness(
            SetSatelliteLedBrightnessRequest(device_id="wz-sat", percent=percent, requestor_id=1), None,
        )

        assert response.ok is False
        satellite_manager.set_satellite_led_brightness.assert_not_called()

    def test_agent_satellite_update_carries_led_brightness(self):
        servicer = _make_server()
        session = MagicMock()
        servicer._agent_sessions.append(session)

        servicer.agent_satellite_update("wz-sat", "wohnzimmer", "", True, led_brightness=0)

        update = session.put.call_args.args[0].satellite_update
        assert update.HasField("led_brightness")
        assert update.led_brightness == 0

    def test_agent_satellite_update_without_led_brightness_leaves_it_unset(self):
        servicer = _make_server()
        session = MagicMock()
        servicer._agent_sessions.append(session)

        servicer.agent_satellite_update("wz-sat", "wohnzimmer", "", True, volume=40)

        assert not session.put.call_args.args[0].satellite_update.HasField("led_brightness")

    def test_delete_satellite_ok(self):
        satellite_manager = MagicMock(
            get_satellite=MagicMock(return_value=SimpleNamespace(device_id="wz-sat", room_id="wohnzimmer")),
            delete_satellite=MagicMock(return_value=True),
        )
        servicer = _make_server(satellite_manager=satellite_manager)

        response = servicer.DeleteSatellite(DeleteSatelliteRequest(device_id="wz-sat", requestor_id=1), None)

        satellite_manager.delete_satellite.assert_called_once_with("wz-sat", requestor_id=1)
        assert response.ok is True

    def test_delete_satellite_not_found(self):
        satellite_manager = MagicMock(get_satellite=MagicMock(return_value=None))
        servicer = _make_server(satellite_manager=satellite_manager)

        response = servicer.DeleteSatellite(DeleteSatelliteRequest(device_id="unknown", requestor_id=1), None)

        satellite_manager.delete_satellite.assert_not_called()
        assert response.ok is False

    def test_delete_satellite_forbidden(self):
        satellite_manager = MagicMock(
            get_satellite=MagicMock(return_value=SimpleNamespace(device_id="wz-sat", room_id="wohnzimmer")),
            delete_satellite=MagicMock(side_effect=SatellitePermissionError("nope")),
        )
        servicer = _make_server(satellite_manager=satellite_manager)

        response = servicer.DeleteSatellite(DeleteSatelliteRequest(device_id="wz-sat", requestor_id=1), None)

        assert response.ok is False
        assert response.message == "forbidden"


class TestAnnounceRpc:
    def test_announce_forwards_device_and_text(self):
        announce = MagicMock()
        servicer = _make_server(announce=announce)

        response = servicer.Announce(AnnounceRequest(device="wz-sat", text="Hallo"), None)

        announce.assert_called_once_with("wz-sat", "Hallo", room_id="", user_id=0)
        assert response.ok is True

    def test_announce_forwards_room_id_and_user_id(self):
        announce = MagicMock()
        servicer = _make_server(announce=announce)

        servicer.Announce(AnnounceRequest(text="Hallo", room_id="wohnzimmer", user_id=3), None)

        announce.assert_called_once_with("", "Hallo", room_id="wohnzimmer", user_id=3)

    def test_announce_failure_returns_not_ok(self):
        announce = MagicMock(side_effect=RuntimeError("boom"))
        servicer = _make_server(announce=announce)

        response = servicer.Announce(AnnounceRequest(device="wz-sat", text="Hallo"), None)

        assert response.ok is False
        assert response.ok is False

class TestLoginRpc:
    """#27 Phase 3 — reine Verdrahtung auf UserManager.login_user(), kein eigener Callback
    (user_manager ist bereits Pflichtparameter)."""

    def test_login_ok(self):
        user = User(row={"id": 1, "username": "leonie", "display_name": "Leonie", "trust_level": 8,
                          "is_active": True, "system_messages": True, "email": "leonie@example.com",
                          "type": "roomie"}, db=None)
        user_manager = MagicMock(login_user=MagicMock(return_value=user))
        servicer = _make_server(user_manager=user_manager)

        response = servicer.Login(LoginRequest(username="leonie", password="geheim"), MagicMock())

        user_manager.login_user.assert_called_once_with("leonie", "geheim")
        assert response.found is True
        assert response.user.user_name == "leonie"

    def test_login_wrong_password(self):
        user_manager = MagicMock(login_user=MagicMock(return_value=None))
        servicer = _make_server(user_manager=user_manager)
        context = MagicMock()

        response = servicer.Login(LoginRequest(username="leonie", password="falsch"), context)

        assert response.found is False
        context.set_code.assert_called_once()

class TestUserManagementRpcs:
    """#27 Phase 6 — CreateUser/DeleteUser sind reine Verdrahtung auf UserManager;
    UpdateUser mutiert das User-Objekt direkt + save(), analog zu SetTrustLevel/
    SetSystemMessages (keine eigene UserManager-Methode dafür)."""

    def test_create_user_ok(self):
        created = MagicMock(id=5)
        user_manager = MagicMock(create_user=MagicMock(return_value=created))
        servicer = _make_server(user_manager=user_manager)

        response = servicer.CreateUser(CreateUserRequest(
            username="rene", password="geheim", email="rene@example.com",
            display_name="René", type="roomie",
        ), MagicMock())

        assert response.ok is True
        assert response.id == 5
        args, kwargs = user_manager.create_user.call_args
        assert args[0] == "rene"
        assert args[1] != "geheim"  # Passwort muss gehasht sein, nicht im Klartext ankommen
        assert kwargs["email"] == "rene@example.com"
        assert kwargs["display_name"] == "René"
        assert kwargs["type"] == "roomie"

    def test_create_user_duplicate(self):
        user_manager = MagicMock(create_user=MagicMock(side_effect=sqlite3.IntegrityError))
        servicer = _make_server(user_manager=user_manager)

        response = servicer.CreateUser(CreateUserRequest(username="rene", password="x", email="r@x.de"), MagicMock())

        assert response.ok is False

    def test_create_user_invalid_email(self):
        user_manager = MagicMock(create_user=MagicMock(side_effect=ValueError("Ungültige E-Mail-Adresse")))
        servicer = _make_server(user_manager=user_manager)

        response = servicer.CreateUser(CreateUserRequest(username="rene", password="x", email="x"), MagicMock())

        assert response.ok is False

    def test_update_user_ok(self):
        user = MagicMock()
        user_manager = MagicMock(get_user_by_id=MagicMock(return_value=user))
        servicer = _make_server(user_manager=user_manager)

        response = servicer.UpdateUser(UpdateUserRequest(
            user_id=1, display_name="Leonie neu", email="leonie@neu.de", type="roomie",
            is_active=True, password="neugeheim",
        ), MagicMock())

        assert response.ok is True
        assert user.display_name == "Leonie neu"
        assert user.email == "leonie@neu.de"
        assert user.is_active == 1
        user.save.assert_called_once()

    def test_update_user_not_found(self):
        user_manager = MagicMock(get_user_by_id=MagicMock(return_value=None))
        servicer = _make_server(user_manager=user_manager)
        context = MagicMock()

        response = servicer.UpdateUser(UpdateUserRequest(user_id=999), context)

        assert response.ok is False
        context.set_code.assert_called_once()

    def test_update_user_password_unchanged_when_blank(self):
        user = MagicMock(password_hash="old-hash")
        user_manager = MagicMock(get_user_by_id=MagicMock(return_value=user))
        servicer = _make_server(user_manager=user_manager)

        servicer.UpdateUser(UpdateUserRequest(user_id=1, display_name="x", password=""), MagicMock())

        assert user.password_hash == "old-hash"

    def test_update_user_night_end(self):
        user = MagicMock(night_end="07:00")
        user_manager = MagicMock(get_user_by_id=MagicMock(return_value=user))
        servicer = _make_server(user_manager=user_manager)

        servicer.UpdateUser(UpdateUserRequest(user_id=1), MagicMock())
        assert user.night_end == "07:00"  # absent = unchanged

        servicer.UpdateUser(UpdateUserRequest(user_id=1, night_end="10:30"), MagicMock())
        assert user.night_end == "10:30"

        response = servicer.UpdateUser(UpdateUserRequest(user_id=1, night_end="25:00"), MagicMock())
        assert response.ok is False
        assert user.night_end == "10:30"

        servicer.UpdateUser(UpdateUserRequest(user_id=1, night_end=""), MagicMock())
        assert user.night_end == ""

    def test_delete_user_ok(self):
        delete = MagicMock(return_value=True)
        servicer = _make_server(user_manager=MagicMock(delete_user=delete))

        response = servicer.DeleteUser(DeleteUserRequest(user_id=1), None)

        delete.assert_called_once_with(1)
        assert response.ok is True

    def test_get_residents(self):
        resident = Roomie("leonie", "Leonie", presence_state=1)
        servicer = _make_server(get_residents=lambda: [resident])

        response = servicer.GetResidents(None, None)

        assert len(response.residents) == 1
        r = response.residents[0]
        assert r.id == "leonie_roomie"
        assert r.roomie_id == "leonie"
        assert r.display_name == "Leonie"
        assert r.type == "roomie"
        assert r.home is True

class TestTriggerRpcs:
    """#27 Phase 4 — Verdrahtung auf TriggerEngine.get_trigger_records/create_trigger/
    update_trigger/delete_trigger."""

    def test_get_triggers(self):
        get_trigger_records = MagicMock(return_value=[{
            "id": "aussentuer_abend", "when": {"time": "23:00"}, "cancel_when": None, "on_response": [],
            "actions": [{"say": "Denk an die Außentüren."}],
            "say": "Denk an die Außentüren.", "ask": "", "rephrase": 1, "room": "all", "cooldown": 3600, "delay": "",
        }])
        servicer = _make_server(get_trigger_records=get_trigger_records)

        response = servicer.GetTriggers(None, None)

        assert len(response.triggers) == 1
        t = response.triggers[0]
        assert t.id == "aussentuer_abend"
        assert json.loads(t.when_json) == {"time": "23:00"}
        assert t.cancel_when_json == ""
        assert t.rephrase is True
        assert json.loads(t.actions_json) == [{"say": "Denk an die Außentüren."}]

    def test_create_trigger_ok(self):
        create_trigger = MagicMock(return_value=True)
        servicer = _make_server(create_trigger=create_trigger)

        response = servicer.CreateTrigger(CreateTriggerRequest(
            id="fenster_kalt", when_json=json.dumps({"state": "x", "value": True}), say="Fenster offen.",
        ), None)

        create_trigger.assert_called_once_with("fenster_kalt", {"state": "x", "value": True}, None, [], [],
                                                "Fenster offen.", "", False, "all", 3600, "")
        assert response.ok is True

    def test_create_trigger_actions_round_trip(self):
        create_trigger = MagicMock(return_value=True)
        servicer = _make_server(create_trigger=create_trigger)
        actions = [{"say": "Licht im Flur ist an.", "room": "all"},
                   {"set_state": {"id": "javascript.0.virtualDevice.Licht.EG.Flur.on", "value": False}}]

        response = servicer.CreateTrigger(CreateTriggerRequest(
            id="flur_licht", when_json=json.dumps([{"state": "x", "value": True}, {"state": "y", "value": True}]),
            actions_json=json.dumps(actions),
        ), None)

        create_trigger.assert_called_once_with(
            "flur_licht", [{"state": "x", "value": True}, {"state": "y", "value": True}], None, [], actions,
            "", "", False, "all", 3600, "")
        assert response.ok is True

    def test_update_trigger_actions_round_trip(self):
        update_trigger = MagicMock(return_value=True)
        servicer = _make_server(update_trigger=update_trigger)
        actions = [{"say": "Aktualisiert."}]

        response = servicer.UpdateTrigger(UpdateTriggerRequest(
            id="flur_licht", when_json="{}", actions_json=json.dumps(actions),
        ), None)

        update_trigger.assert_called_once_with("flur_licht", {}, None, [], actions,
                                                "", "", False, "all", 3600, "")
        assert response.ok is True

    def test_create_trigger_duplicate_id(self):
        servicer = _make_server(create_trigger=MagicMock(return_value=False))

        response = servicer.CreateTrigger(CreateTriggerRequest(id="x", when_json="{}"), None)

        assert response.ok is False

    def test_create_trigger_invalid_json(self):
        servicer = _make_server(create_trigger=MagicMock())

        response = servicer.CreateTrigger(CreateTriggerRequest(id="x", when_json="{not json"), None)

        assert response.ok is False

    def test_update_trigger_not_found(self):
        servicer = _make_server(update_trigger=MagicMock(return_value=False))

        response = servicer.UpdateTrigger(UpdateTriggerRequest(id="unknown", when_json="{}"), None)

        assert response.ok is False

    def test_delete_trigger_ok(self):
        delete_trigger = MagicMock(return_value=True)
        servicer = _make_server(delete_trigger=delete_trigger)

        response = servicer.DeleteTrigger(DeleteTriggerRequest(id="fenster_kalt"), None)

        delete_trigger.assert_called_once_with("fenster_kalt")
        assert response.ok is True

class TestAlarmRpcs:
    """#4 — Verdrahtung auf AlarmManager.get_alarm_records/create_alarm/update_alarm/
    delete_alarm. Wie bei Routine/Trigger reine Weiterleitung, Berechtigungs-/Fachlogik
    lebt im Manager (siehe test_alarm_manager.py)."""

    def test_get_alarms(self):
        get_alarm_records = MagicMock(return_value=[{
            "id": 1, "satellite_id": "wz-sat", "time": "08:00", "weekdays": [0, 1, 2, 3, 4],
            "skip_dates": [], "one_shot_date": "", "enabled": True, "label": "Aufstehen", "user_id": 3,
        }])
        servicer = _make_server(get_alarm_records=get_alarm_records)

        response = servicer.GetAlarms(None, None)

        assert len(response.alarms) == 1
        a = response.alarms[0]
        assert a.id == 1
        assert a.satellite_id == "wz-sat"
        assert list(a.weekdays) == [0, 1, 2, 3, 4]
        assert a.label == "Aufstehen"
        assert a.user_id == 3

    def test_create_alarm_ok(self):
        create_alarm = MagicMock(return_value={"id": 7})
        servicer = _make_server(create_alarm=create_alarm)

        response = servicer.CreateAlarm(CreateAlarmRequest(
            satellite_id="wz-sat", time="08:00", weekdays=[0], one_shot_date="", label="", user_id=3,
        ), None)

        create_alarm.assert_called_once_with("wz-sat", "08:00", [0], None, 3, "")
        assert response.ok is True
        assert response.id == 7

    def test_create_alarm_one_off_no_weekdays(self):
        create_alarm = MagicMock(return_value={"id": 8})
        servicer = _make_server(create_alarm=create_alarm)

        servicer.CreateAlarm(CreateAlarmRequest(
            satellite_id="wz-sat", time="08:00", one_shot_date="2026-07-06", user_id=3,
        ), None)

        create_alarm.assert_called_once_with("wz-sat", "08:00", None, "2026-07-06", 3, "")

    def test_create_alarm_invalid(self):
        servicer = _make_server(create_alarm=MagicMock(return_value=None))

        response = servicer.CreateAlarm(CreateAlarmRequest(satellite_id="wz-sat", time="08:00"), None)

        assert response.ok is False

    def test_update_alarm_not_found(self):
        servicer = _make_server(update_alarm=MagicMock(return_value=False))

        response = servicer.UpdateAlarm(UpdateAlarmRequest(id=99, satellite_id="wz-sat", time="08:00"), None)

        assert response.ok is False

    def test_delete_alarm_ok(self):
        delete_alarm = MagicMock(return_value=True)
        servicer = _make_server(delete_alarm=delete_alarm)

        response = servicer.DeleteAlarm(DeleteAlarmRequest(id=7), None)

        delete_alarm.assert_called_once_with(7)
        assert response.ok is True

class TestSettingsRpcs:
    """#27 Phase 5 — Verdrahtung auf SettingsManager.get_categories/get_settings/
    update_setting_value. CreateSetting/DeleteSetting wurden mit #115 entfernt
    (ble.tags/cars haben jetzt eigene Modelle, siehe TestBleTagRpcs/TestCarRpcs)."""

    def test_get_settings(self):
        get_categories = MagicMock(return_value=[
            {"id": 1, "name": "ble", "parent": None},
            {"id": 2, "name": "ble.tags", "parent": 1},
        ])
        get_settings_records = MagicMock(return_value=[
            {"id": 1, "category": 2, "name": "leonie", "value": {"mac": "aa:bb", "username": "leonie"}},
        ])
        servicer = _make_server(get_categories=get_categories, get_settings_records=get_settings_records)

        response = servicer.GetSettings(None, None)

        assert len(response.categories) == 2
        assert response.categories[0].parent_id == 0
        assert response.categories[1].parent_id == 1
        assert len(response.settings) == 1
        s = response.settings[0]
        assert s.id == 1
        assert s.category_id == 2
        assert s.name == "leonie"
        assert json.loads(s.value) == {"mac": "aa:bb", "username": "leonie"}

    def test_update_config_ok(self):
        update_setting_value = MagicMock(return_value=True)
        servicer = _make_server(update_setting_value=update_setting_value)

        response = servicer.UpdateConfig(UpdateConfigRequest(updates=[
            SettingUpdate(setting_id=1, value=json.dumps({"mac": "aa:bb"})),
        ]), None)

        update_setting_value.assert_called_once_with(1, {"mac": "aa:bb"})
        assert response.ok is True

    def test_update_config_not_found(self):
        servicer = _make_server(update_setting_value=MagicMock(return_value=False))

        response = servicer.UpdateConfig(UpdateConfigRequest(updates=[
            SettingUpdate(setting_id=99, value="{}"),
        ]), None)

        assert response.ok is False

    def test_update_config_invalid_json(self):
        update_setting_value = MagicMock()
        servicer = _make_server(update_setting_value=update_setting_value)

        response = servicer.UpdateConfig(UpdateConfigRequest(updates=[
            SettingUpdate(setting_id=1, value="{not json"),
        ]), None)

        update_setting_value.assert_not_called()
        assert response.ok is False

class TestBleTagRpcs:
    """#115 — Verdrahtung auf BleTagManager.get_tag_records/create_tag/update_tag/
    delete_tag (eigenes Modell statt Settings-JSON-Blob)."""

    def test_get_ble_tags(self):
        get_ble_tag_records = MagicMock(return_value=[
            {"id": 1, "mac_address": "aa:bb:cc:dd:ee:ff", "label": "leonie", "user_id": 3},
        ])
        servicer = _make_server(get_ble_tag_records=get_ble_tag_records)

        response = servicer.GetBleTags(None, None)

        assert len(response.tags) == 1
        t = response.tags[0]
        assert t.id == 1
        assert t.mac_address == "aa:bb:cc:dd:ee:ff"
        assert t.label == "leonie"
        assert t.user_id == 3

    def test_create_ble_tag_ok(self):
        create_ble_tag = MagicMock(return_value={"id": 5})
        servicer = _make_server(create_ble_tag=create_ble_tag)

        response = servicer.CreateBleTag(CreateBleTagRequest(
            mac_address="aa:bb:cc:dd:ee:ff", label="leonie", user_id=3,
        ), None)

        create_ble_tag.assert_called_once_with("aa:bb:cc:dd:ee:ff", "leonie", 3)
        assert response.ok is True
        assert response.id == 5

    def test_create_ble_tag_duplicate_mac(self):
        servicer = _make_server(create_ble_tag=MagicMock(return_value=None))

        response = servicer.CreateBleTag(CreateBleTagRequest(mac_address="aa:bb:cc:dd:ee:ff", label="leonie"), None)

        assert response.ok is False

    def test_update_ble_tag_not_found(self):
        servicer = _make_server(update_ble_tag=MagicMock(return_value=False))

        response = servicer.UpdateBleTag(UpdateBleTagRequest(id=99, mac_address="aa:bb", label="x"), None)

        assert response.ok is False

    def test_delete_ble_tag_ok(self):
        delete_ble_tag = MagicMock(return_value=True)
        servicer = _make_server(delete_ble_tag=delete_ble_tag)

        response = servicer.DeleteBleTag(DeleteBleTagRequest(id=5), None)

        delete_ble_tag.assert_called_once_with(5)
        assert response.ok is True

class TestPresenceSourceRpcs:
    """hannah#294 — Verdrahtung auf PresenceSourceManager.get_source_records/
    create_source/update_source/delete_source (eigenes Modell statt Settings-JSON-Blob)."""

    def test_get_presence_sources(self):
        get_presence_source_records = MagicMock(return_value=[
            {"id": 1, "user_id": 3, "source_type": "ble_tag", "reference": "aa:bb",
             "home_confidence": 0.3, "away_confidence": 1.0, "enabled": 1},
        ])
        servicer = _make_server(get_presence_source_records=get_presence_source_records)

        response = servicer.GetPresenceSources(None, None)

        assert len(response.presence_sources) == 1
        s = response.presence_sources[0]
        assert s.id == 1
        assert s.user_id == 3
        assert s.source_type == "ble_tag"
        assert s.reference == "aa:bb"
        assert s.home_confidence == pytest.approx(0.3)
        assert s.away_confidence == pytest.approx(1.0)
        assert s.enabled is True

    def test_create_presence_source_ok(self):
        create_presence_source = MagicMock(return_value={"id": 5})
        servicer = _make_server(create_presence_source=create_presence_source)

        response = servicer.CreatePresenceSource(CreatePresenceSourceRequest(
            user_id=3, source_type="ble_tag", reference="aa:bb",
            home_confidence=0.3, away_confidence=1.0, enabled=True,
        ), None)

        create_presence_source.assert_called_once_with(3, "ble_tag", "aa:bb", pytest.approx(0.3), pytest.approx(1.0), True)
        assert response.ok is True
        assert response.id == 5

    def test_create_presence_source_failed(self):
        servicer = _make_server(create_presence_source=MagicMock(return_value=None))

        response = servicer.CreatePresenceSource(CreatePresenceSourceRequest(user_id=3), None)

        assert response.ok is False

    def test_update_presence_source_not_found(self):
        servicer = _make_server(update_presence_source=MagicMock(return_value=False))

        response = servicer.UpdatePresenceSource(UpdatePresenceSourceRequest(id=99), None)

        assert response.ok is False

    def test_delete_presence_source_ok(self):
        delete_presence_source = MagicMock(return_value=True)
        servicer = _make_server(delete_presence_source=delete_presence_source)

        response = servicer.DeletePresenceSource(DeletePresenceSourceRequest(id=5), None)

        delete_presence_source.assert_called_once_with(5)
        assert response.ok is True

class TestCarRpcs:
    """#115 — Verdrahtung auf CarRegistry.get_car_records/create_car/update_car/
    delete_car (eigenes Modell + user_to_car-Pivot statt Settings-JSON-Blob)."""

    def test_get_cars(self):
        get_car_records = MagicMock(return_value=[
            {"id": 1, "name": "Mein Auto", "topic_prefix": "javascript/0/virtualDevice/Auto/Leonie/Auto1",
             "home_address": "Musterstr. 1", "owner_user_ids": [3, 4]},
        ])
        servicer = _make_server(get_car_records=get_car_records)

        response = servicer.GetCars(None, None)

        assert len(response.cars) == 1
        c = response.cars[0]
        assert c.id == 1
        assert c.name == "Mein Auto"
        assert c.topic_prefix == "javascript/0/virtualDevice/Auto/Leonie/Auto1"
        assert list(c.owner_user_ids) == [3, 4]

    def test_create_car_ok(self):
        create_car = MagicMock(return_value={"id": 7})
        servicer = _make_server(create_car=create_car)

        response = servicer.CreateCar(CreateCarRequest(
            name="Mein Auto", topic_prefix="auto1", home_address="Musterstr. 1", owner_user_ids=[3],
        ), None)

        create_car.assert_called_once_with("Mein Auto", "auto1", "Musterstr. 1", [3])
        assert response.ok is True
        assert response.id == 7

    def test_create_car_duplicate_topic_prefix(self):
        servicer = _make_server(create_car=MagicMock(return_value=None))

        response = servicer.CreateCar(CreateCarRequest(topic_prefix="auto1", home_address=""), None)

        assert response.ok is False

    def test_update_car_not_found(self):
        servicer = _make_server(update_car=MagicMock(return_value=False))

        response = servicer.UpdateCar(UpdateCarRequest(id=99, topic_prefix="auto1"), None)

        assert response.ok is False

    def test_delete_car_ok(self):
        delete_car = MagicMock(return_value=True)
        servicer = _make_server(delete_car=delete_car)

        response = servicer.DeleteCar(DeleteCarRequest(id=7), None)

        delete_car.assert_called_once_with(7)
        assert response.ok is True

def test_notify_satellite_gone_does_not_double_send():
    on_satellite_change = MagicMock()
    servicer = _make_server(on_satellite_change=on_satellite_change, resolve_satellite_room=lambda _d: "wohnzimmer")
    servicer.agent_satellite_update = MagicMock()
    servicer.NotifySatelliteRegistered(SatelliteRegistration(device_id="wz-sat", address="192.168.1.50"), None)
    on_satellite_change.reset_mock()

    request = SatelliteRegistration(device_id="wz-sat")
    response = servicer.NotifySatelliteGone(request, None)

    assert response.ok
    servicer.agent_satellite_update.assert_not_called()
    on_satellite_change.assert_called_once_with({})

def _make_user_manager_with_leonie(tmp_path):
    """Real (non-mocked) UserManager against a throwaway SQLite DB. User/LinkedAccount
    bugs only show up against the real model layer — a MagicMock hides them.

    hannah.utils.db.DB_PATH is read once at import time, so the env var alone
    only takes effect on the very first import in this test session — patch
    the module attribute directly to get a fresh DB per test.
    """
    import hannah.utils.db as db_module
    db_module.DB_PATH = os.path.join(str(tmp_path), "h.db")
    db_module.init_db()
    User.create(
        db_module.get_db(), username="leonie", display_name="Leonie", email="leonie@example.com",
        password_hash=generate_password_hash("x"), trust_level=10, mood_level=5,
        system_messages=0, type="roomie", is_active=1,
    )
    get_db = db_module.get_db
    return UserManager(get_db), get_db

def test_link_account_accepts_int32_user_id(tmp_path):
    """Regression: get_user_by_id() must accept the int32 proto user_id and find the
    just-cached user — used to KeyError because the cache is int-keyed but a
    digit-string slipped through before user_id became int32 on the wire."""
    user_manager, _get_db = _make_user_manager_with_leonie(tmp_path)
    user = user_manager.get_user_by_username("leonie")
    servicer = _make_server(user_manager=user_manager)

    request = LinkAccountRequest(user_id=user.id, service="telegram", account_id="99999")
    response = servicer.LinkAccount(request, MagicMock())

    assert response.ok is True

def test_link_account_with_json_provider_payload_round_trips_as_dict(tmp_path):
    """Regression: the webui sends provider_payload pre-serialized as a JSON string
    (proto has no open-ended object type). LinkAccount used to pass that string straight
    to LinkedAccount.create(), which double-JSON-encodes it (the model's __json_fields__
    already does its own json.dumps()/json.loads()) — on read back, provider_payload was
    still a string, not a dict, and UserManager._resident_link() crashed the whole boot
    with AttributeError: 'str' object has no attribute 'get' (#206 follow-up)."""
    user_manager, get_db = _make_user_manager_with_leonie(tmp_path)
    user = user_manager.get_user_by_username("leonie")
    servicer = _make_server(user_manager=user_manager)

    payload = json.dumps({"resident_type": "roomie", "roomie_id": "leonie"})
    request = LinkAccountRequest(user_id=user.id, service="residents", account_id="leonie", provider_payload=payload)
    response = servicer.LinkAccount(request, MagicMock())
    assert response.ok is True

    fresh = User.get(get_db(), id=user.id)
    la = fresh.get_linked_account("residents")
    assert isinstance(la.provider_payload, dict)
    assert la.provider_payload["roomie_id"] == "leonie"

def test_link_account_accepts_chat_provider(tmp_path):
    """hannah-chat's /login self-links the roomie to provider "chat" with their own
    user_id as account_id (gessinger/voice/hannah#332) — must not be rejected as an
    unknown provider like an arbitrary made-up service name would be."""
    user_manager, _get_db = _make_user_manager_with_leonie(tmp_path)
    user = user_manager.get_user_by_username("leonie")
    servicer = _make_server(user_manager=user_manager)

    request = LinkAccountRequest(user_id=user.id, service="chat", account_id=str(user.id))
    response = servicer.LinkAccount(request, MagicMock())

    assert response.ok is True

def test_link_account_relinking_same_user_and_provider_is_skipped(tmp_path):
    """Regression (#332, revised #333): linked_accounts has UNIQUE(user_id, provider), but
    LinkAccount only guarded against a conflict with a *different* user and then always
    INSERTed — relinking the same user to the same provider a second time (e.g. every
    hannah-chat /login, or running Telegram's /link flow twice) raised an unhandled
    IntegrityError. LinkAccount must skip the repeated link instead of crashing, reporting
    success since the desired end state already holds — and the original account_id must
    be left untouched (no upsert)."""
    user_manager, get_db = _make_user_manager_with_leonie(tmp_path)
    user = user_manager.get_user_by_username("leonie")
    servicer = _make_server(user_manager=user_manager)

    first = servicer.LinkAccount(
        LinkAccountRequest(user_id=user.id, service="telegram", account_id="111"), MagicMock()
    )
    assert first.ok is True

    second = servicer.LinkAccount(
        LinkAccountRequest(user_id=user.id, service="telegram", account_id="222"), MagicMock()
    )
    assert second.ok is True

    fresh = User.get(get_db(), id=user.id)
    assert fresh.get_linked_account("telegram").external_id == "111"

def test_resident_link_self_heals_malformed_string_provider_payload(tmp_path):
    """A legacy/corrupted provider_payload (from the double-encoding bug above, before it
    was fixed) decodes to a plain string instead of a dict. Root-caused for #281: a roomie
    stuck in this state fell out of get_roomie_ids() entirely, so the OTA-presence-gate
    reported "nobody home" regardless of any actual presence data. _resident_link() now
    parses the string a second time and self-heals — never crashes even if that second
    parse also fails (#206 follow-up, #281)."""
    user_manager, get_db = _make_user_manager_with_leonie(tmp_path)
    user = user_manager.get_user_by_username("leonie")
    # Simulate a pre-existing double-encoded row: the raw text stored via the old buggy
    # path decodes (once) to a JSON *string*, not a dict.
    user.link_account("residents", "leonie", provider_payload='{"resident_type": "roomie", "roomie_id": "leonie"}')

    fresh = User.get(get_db(), id=user.id)
    assert user_manager._resident_link(fresh) == ("leonie", "roomie")

def test_user_to_pb_with_linked_account(tmp_path):
    """Regression: _user_to_pb crashed with AttributeError on acc.service (the model
    attribute is .provider) for any user with a linked account; also covers
    provider_payload="" round-tripping without a JSONDecodeError."""
    user_manager, get_db = _make_user_manager_with_leonie(tmp_path)
    user = user_manager.get_user_by_username("leonie")
    user.link_account("telegram", "99999")

    fresh = User.get(get_db(), id=user.id)
    pb_user = _user_to_pb(fresh)

    assert pb_user.linked_accounts["telegram"] == "99999"


# ------------------------------------------------------------------
# Channels + Link-Tokens (#334)

_TELEGRAM_TEMPLATE = "https://t.me/HannahBot?start={token}"

def _register_channel(servicer, service="telegram", template=_TELEGRAM_TEMPLATE):
    sub = _ChannelSub()
    servicer._register_channel(sub, pb.ChannelRegister(
        service=service, display_name=service.capitalize(), link_url_template=template, version="1.0.0",
    ))
    return sub

def _run_channel_stream(servicer, messages):
    """Runs a ChannelConnect call to completion: the request iterator ends after
    `messages`, which closes the stream once all queued commands are yielded."""
    context = MagicMock()
    context.is_active.return_value = True
    return list(servicer.ChannelConnect(iter(messages), context))

def _redeem(servicer, token, account_id="99999", service="telegram"):
    return servicer._redeem_link_token(service, pb.RedeemLinkToken(request_id="r1", token=token, account_id=account_id))

class TestChannels:
    def test_register_acknowledged_and_listed_until_disconnect(self):
        servicer = _make_server()
        context = MagicMock()
        context.is_active.return_value = True
        stream = servicer.ChannelConnect(
            iter([pb.ChannelMessage(register=pb.ChannelRegister(service="telegram", display_name="Telegram", link_url_template=_TELEGRAM_TEMPLATE))]),
            context,
        )
        first = next(stream)
        assert first.WhichOneof("command") == "registered"

        channels = servicer.GetChannels(pb.Empty(), MagicMock()).channels
        assert [(c.service, c.display_name, c.supports_link) for c in channels] == [("telegram", "Telegram", True)]
        assert channels[0].connected_since > 0

        assert list(stream) == []  # request iterator exhausted → stream ends
        assert servicer.GetChannels(pb.Empty(), MagicMock()).channels == []

    def test_channel_without_template_is_not_linkable(self):
        servicer = _make_server()
        _register_channel(servicer, service="teams", template="")
        channels = servicer.GetChannels(pb.Empty(), MagicMock()).channels
        assert [(c.service, c.supports_link) for c in channels] == [("teams", False)]

    def test_second_registration_displaces_first(self):
        servicer = _make_server()
        first = _register_channel(servicer)
        second = _register_channel(servicer)

        assert servicer._registry.get(KIND_CHANNEL, "telegram") is second
        assert first.get(timeout=0.1).WhichOneof("command") == "registered"
        assert first.get(timeout=0.1) is None  # close sentinel → old stream ends

    def test_the_channel_role_hangs_on_the_instance_of_the_component(self):
        """#398: Telegram is a component, "channel" is a role it plays; the role points to the
        instance through x-component-id."""
        servicer = _make_server()
        servicer.components.seen(CallerIdentity("telegram", "1.0.0", "t1"))
        servicer.components.seen(CallerIdentity("telegram", "1.0.0", "t2"))
        context = MagicMock()
        context.is_active.return_value = True
        context.invocation_metadata.return_value = (
            ("x-component", "telegram"), ("x-component-version", "1.0.0"), ("x-component-id", "t1"))
        stream = servicer.ChannelConnect(
            iter([pb.ChannelMessage(register=pb.ChannelRegister(service="telegram", display_name="Telegram"))]), context)
        next(stream)

        roles = {c["instance_id"]: c["roles"] for c in servicer.components.snapshot()}

        assert roles == {"t1": [{"kind": KIND_CHANNEL, "name": "telegram"}], "t2": []}
        list(stream)
        assert {c["instance_id"]: c["roles"] for c in servicer.components.snapshot()} == {"t1": [], "t2": []}


# ------------------------------------------------------------------
# Infrastructure: LogCollectorConnect + SubscribeInfrastructure (#335)

def _register_log_collector(servicer, instance="main", host="10.0.0.5", port=50060, peer="ipv4:10.0.0.9:41234",
                            syslog_port=0):
    sub = _LogCollectorSub()
    servicer._register_log_collector(sub, pb.LogCollectorRegister(
        instance=instance, host=host, port=port, version="0.1.0", syslog_port=syslog_port,
    ), peer)
    return sub

def _subscribe_infrastructure(servicer, kinds=()):
    context = MagicMock()
    context.is_active.return_value = True
    return servicer.SubscribeInfrastructure(pb.InfrastructureFilter(kinds=list(kinds)), context)

def _endpoints(msg):
    return [(s.kind, s.instance, s.host, s.port) for s in msg.snapshot.services]

class TestInfrastructure:
    def test_log_collector_register_acknowledged_and_unregistered_on_disconnect(self):
        servicer = _make_server()
        context = MagicMock()
        context.is_active.return_value = True
        context.peer.return_value = "ipv4:10.0.0.9:41234"
        stream = servicer.LogCollectorConnect(
            iter([pb.LogCollectorMessage(register=pb.LogCollectorRegister(instance="main", host="10.0.0.5", port=50060))]),
            context,
        )
        assert next(stream).WhichOneof("command") == "registered"
        assert servicer._registry.get(KIND_LOG_COLLECTOR, "main") is not None

        assert list(stream) == []  # request iterator exhausted → stream ends
        assert servicer._registry.get(KIND_LOG_COLLECTOR, "main") is None

    def test_the_log_collector_role_hangs_on_the_instance_of_the_component(self):
        servicer = _make_server()
        servicer.components.seen(CallerIdentity("logcollector", "0.4.0", "l1"))
        context = MagicMock()
        context.is_active.return_value = True
        context.peer.return_value = "ipv4:10.0.0.9:41234"
        context.invocation_metadata.return_value = (("x-component", "logcollector"), ("x-component-id", "l1"))
        stream = servicer.LogCollectorConnect(
            iter([pb.LogCollectorMessage(register=pb.LogCollectorRegister(instance="main", host="10.0.0.5", port=50060))]),
            context,
        )
        next(stream)

        assert servicer.components.snapshot()[0]["roles"] == [{"kind": KIND_LOG_COLLECTOR, "name": "main"}]

    def test_empty_host_falls_back_to_peer_address(self):
        servicer = _make_server()
        _register_log_collector(servicer, host="", peer="ipv4:10.0.0.9:41234")
        stream = _subscribe_infrastructure(servicer)
        assert _endpoints(next(stream)) == [(pb.SERVICE_KIND_LOG_COLLECTOR, "main", "10.0.0.9", 50060)]

    def test_syslog_port_of_the_collector_reaches_the_subscribers(self):
        """#417: der Collector meldet den UDP-Port seines Syslog-Empfängers, Core reicht ihn weiter."""
        servicer = _make_server()
        stream = _subscribe_infrastructure(servicer)
        next(stream)  # empty snapshot

        _register_log_collector(servicer, syslog_port=5514)

        assert next(stream).available.service.syslog_port == 5514
        late = next(_subscribe_infrastructure(servicer))
        assert [s.syslog_port for s in late.snapshot.services] == [5514]

    def test_collector_without_a_syslog_receiver_announces_port_zero(self):
        servicer = _make_server()
        sub = _register_log_collector(servicer)

        assert sub.syslog_port == 0
        assert next(_subscribe_infrastructure(servicer)).snapshot.services[0].syslog_port == 0

    def test_hannah_v1_collector_has_no_syslog_port(self):
        """hannah.v1 is frozen and has no field for it: its registration reaches the registry as 0."""
        from hannah_proto.v1 import hannah_pb2 as v1pb
        from hannah_grpc.translate import translate
        register = translate(v1pb.LogCollectorRegister(instance="main", host="10.0.0.5", port=50060), "v2")
        servicer = _make_server()
        sub = _LogCollectorSub()
        servicer._register_log_collector(sub, register, "ipv4:10.0.0.9:41234")

        assert sub.syslog_port == 0

    def test_peer_host_parsing(self):
        assert _peer_host("ipv4:10.0.0.9:41234") == "10.0.0.9"
        assert _peer_host("ipv6:[::1]:41234") == "::1"
        assert _peer_host("unix:/tmp/sock") == ""
        assert _peer_host("") == ""

    def test_late_subscriber_gets_collector_in_snapshot(self):
        servicer = _make_server()
        _register_log_collector(servicer)
        stream = _subscribe_infrastructure(servicer)

        first = next(stream)
        assert first.WhichOneof("payload") == "snapshot"
        assert _endpoints(first) == [(pb.SERVICE_KIND_LOG_COLLECTOR, "main", "10.0.0.5", 50060)]

    def test_subscriber_gets_available_and_unavailable_deltas(self):
        servicer = _make_server()
        stream = _subscribe_infrastructure(servicer)
        assert _endpoints(next(stream)) == []

        sub = _register_log_collector(servicer)
        available = next(stream)
        assert available.WhichOneof("payload") == "available"
        assert available.available.service.host == "10.0.0.5"

        servicer._registry.unregister(KIND_LOG_COLLECTOR, "main", sub)
        unavailable = next(stream)
        assert unavailable.WhichOneof("payload") == "unavailable"
        assert (unavailable.unavailable.kind, unavailable.unavailable.instance) == (pb.SERVICE_KIND_LOG_COLLECTOR, "main")

    def test_displacement_sends_new_endpoint_and_no_unavailable(self):
        servicer = _make_server()
        first = _register_log_collector(servicer, host="10.0.0.5")
        stream = _subscribe_infrastructure(servicer)
        next(stream)  # snapshot

        _register_log_collector(servicer, host="10.0.0.6")
        assert next(stream).available.service.host == "10.0.0.6"
        assert first.get(timeout=0.1).WhichOneof("command") == "registered"
        assert first.get(timeout=0.1) is None  # close sentinel → old stream ends

        # The displaced stream ending late must not announce the successor as gone
        assert servicer._registry.unregister(KIND_LOG_COLLECTOR, "main", first) is False
        late = _subscribe_infrastructure(servicer)
        assert _endpoints(next(late)) == [(pb.SERVICE_KIND_LOG_COLLECTOR, "main", "10.0.0.6", 50060)]

    def test_channels_are_not_announced(self):
        servicer = _make_server()
        _register_channel(servicer)
        stream = _subscribe_infrastructure(servicer)
        assert _endpoints(next(stream)) == []

    def test_kind_filter(self):
        servicer = _make_server()
        _register_log_collector(servicer)

        matching = _subscribe_infrastructure(servicer, kinds=[pb.SERVICE_KIND_LOG_COLLECTOR])
        assert len(_endpoints(next(matching))) == 1

        other = _subscribe_infrastructure(servicer, kinds=[pb.SERVICE_KIND_UNSPECIFIED])
        assert _endpoints(next(other)) == []

    def test_closed_subscription_stops_listening(self):
        servicer = _make_server()
        stream = _subscribe_infrastructure(servicer)
        next(stream)
        stream.close()  # runs the generator's finally → unsubscribe
        assert servicer._registry._listeners == []


class TestCreateLinkToken:
    def test_rejected_without_connected_adapter(self, tmp_path):
        user_manager, _ = _make_user_manager_with_leonie(tmp_path)
        user = user_manager.get_user_by_username("leonie")
        servicer = _make_server(user_manager=user_manager)

        resp = servicer.CreateLinkToken(pb.CreateLinkTokenRequest(user_id=user.id, service="telegram"), MagicMock())
        assert resp.ok is False

    def test_rejected_when_adapter_cannot_link(self, tmp_path):
        user_manager, _ = _make_user_manager_with_leonie(tmp_path)
        user = user_manager.get_user_by_username("leonie")
        servicer = _make_server(user_manager=user_manager)
        _register_channel(servicer, template="")

        resp = servicer.CreateLinkToken(pb.CreateLinkTokenRequest(user_id=user.id, service="telegram"), MagicMock())
        assert resp.ok is False

    def test_rejected_for_unknown_provider(self, tmp_path):
        user_manager, _ = _make_user_manager_with_leonie(tmp_path)
        user = user_manager.get_user_by_username("leonie")
        servicer = _make_server(user_manager=user_manager)

        resp = servicer.CreateLinkToken(pb.CreateLinkTokenRequest(user_id=user.id, service="myspace"), MagicMock())
        assert resp.ok is False

    def test_returns_filled_link(self, tmp_path):
        user_manager, _ = _make_user_manager_with_leonie(tmp_path)
        user = user_manager.get_user_by_username("leonie")
        servicer = _make_server(user_manager=user_manager)
        _register_channel(servicer)

        resp = servicer.CreateLinkToken(pb.CreateLinkTokenRequest(user_id=user.id, service="telegram"), MagicMock())
        assert resp.ok is True
        assert resp.link_url == f"https://t.me/HannahBot?start={resp.token}"
        assert resp.expires_at > time.time()


class TestRedeemLinkToken:
    def _setup(self, tmp_path):
        user_manager, get_db = _make_user_manager_with_leonie(tmp_path)
        user = user_manager.get_user_by_username("leonie")
        servicer = _make_server(user_manager=user_manager)
        token = servicer._link_tokens.issue(user.id, "telegram").token
        return servicer, user, get_db, token

    def test_redeem_over_stream_links_account(self, tmp_path):
        servicer, user, get_db, token = self._setup(tmp_path)

        commands = _run_channel_stream(servicer, [
            pb.ChannelMessage(register=pb.ChannelRegister(service="telegram", link_url_template=_TELEGRAM_TEMPLATE)),
            pb.ChannelMessage(redeem=pb.RedeemLinkToken(request_id="abc", token=token, account_id="99999")),
        ])

        result = commands[1].redeem_result
        assert result.request_id == "abc"
        assert result.result == pb.REDEEM_OK
        assert result.user_id == user.id
        assert result.display_name == "Leonie"
        assert User.get(get_db(), id=user.id).get_linked_account("telegram").external_id == "99999"

    def test_token_is_single_use(self, tmp_path):
        servicer, _user, _get_db, token = self._setup(tmp_path)
        assert _redeem(servicer, token).result == pb.REDEEM_OK
        assert _redeem(servicer, token).result == pb.REDEEM_UNKNOWN_TOKEN

    def test_redeem_before_register_is_rejected(self, tmp_path):
        servicer, _user, _get_db, token = self._setup(tmp_path)
        assert _redeem(servicer, token, service=None).result == pb.REDEEM_UNKNOWN_TOKEN

    def test_expired_token(self, tmp_path):
        servicer, user, _get_db, _token = self._setup(tmp_path)
        servicer._link_tokens._clock = lambda: 0.0
        token = servicer._link_tokens.issue(user.id, "telegram").token
        servicer._link_tokens._clock = time.time
        assert _redeem(servicer, token).result == pb.REDEEM_EXPIRED

    def test_user_with_other_telegram_account_is_rejected_and_token_stays_valid(self, tmp_path):
        servicer, user, get_db, token = self._setup(tmp_path)
        user.link_account("telegram", "11111")

        assert _redeem(servicer, token, account_id="99999").result == pb.REDEEM_ALREADY_LINKED
        assert User.get(get_db(), id=user.id).get_linked_account("telegram").external_id == "11111"
        # Not consumed: the user can unlink in the WebUI and retry with the same link.
        user.unlink_account("telegram")
        assert _redeem(servicer, token, account_id="99999").result == pb.REDEEM_OK

    def test_same_account_already_linked_counts_as_ok(self, tmp_path):
        servicer, user, _get_db, token = self._setup(tmp_path)
        user.link_account("telegram", "99999")
        assert _redeem(servicer, token, account_id="99999").result == pb.REDEEM_OK

    def test_account_linked_to_other_user_is_rejected(self, tmp_path):
        servicer, _user, get_db, token = self._setup(tmp_path)
        other = User.create(
            get_db(), username="anna", display_name="Anna", email="anna@example.com",
            password_hash=generate_password_hash("x"), trust_level=5, mood_level=5,
            system_messages=0, type="roomie", is_active=1,
        )
        other.link_account("telegram", "99999")
        assert _redeem(servicer, token, account_id="99999").result == pb.REDEEM_ACCOUNT_LINKED_ELSEWHERE

def _connect_fake_timer_service(servicer):
    """Simulates a connected Timer Service by directly wiring the internal queue —
    bypasses the real TimerConnect stream, which the sync unary bridge below doesn't
    otherwise interact with."""
    servicer._timer_queue = queue.Queue()

def _respond_with_timer_list(servicer, timers, delay=0.05):
    """Simulates the Timer Service pushing back a TimerListResponse after `delay`
    seconds, exactly like TimerConnect's drain loop would on a real "list" message."""
    def _respond():
        time.sleep(delay)
        with servicer._timer_lock:
            waiters, servicer._timer_list_waiters = servicer._timer_list_waiters, []
        for waiter in waiters:
            waiter.put(timers)
    threading.Thread(target=_respond, daemon=True).start()

def test_get_timers_without_timer_service_returns_empty():
    servicer = _make_server()
    response = servicer.GetTimers(GetTimersRequest(user_id=1), MagicMock())
    assert list(response.timers) == []

def test_get_timers_filters_by_user_and_computes_remaining_seconds():
    servicer = _make_server()
    _connect_fake_timer_service(servicer)
    now = int(time.time())
    timers = [
        TimerInfo(timer_id="a", label="Kaffee", fire_at=now + 600, metadata={"user_id": "1", "room": "kueche"}),
        TimerInfo(timer_id="b", label="Wäsche", fire_at=now + 60, metadata={"user_id": "2", "room": "keller"}),
    ]
    _respond_with_timer_list(servicer, timers)

    response = servicer.GetTimers(GetTimersRequest(user_id=1), MagicMock())

    assert len(response.timers) == 1
    result = response.timers[0]
    assert result.timer_id == "a"
    assert result.room_id == "kueche"
    assert result.user_id == 1
    assert 590 <= result.seconds <= 600

def test_get_timers_times_out_without_response():
    servicer = _make_server()
    _connect_fake_timer_service(servicer)
    # No _respond_with_timer_list call — nothing ever answers the list request.
    timers = servicer._request_timer_list(timeout=0.1)
    assert timers is None

def test_delete_timer_without_timer_service_returns_not_ok():
    servicer = _make_server()
    response = servicer.DeleteTimer(DeleteTimerRequest(timer_id="a", requestor_id=1), MagicMock())
    assert response.ok is False

def test_delete_timer_pushes_cancel_command():
    servicer = _make_server()
    _connect_fake_timer_service(servicer)

    response = servicer.DeleteTimer(DeleteTimerRequest(timer_id="a", requestor_id=1), MagicMock())

    assert response.ok is True
    cmd = servicer._timer_queue.get_nowait()
    assert cmd.cancel.timer_id == "a"


def _connect_fake_collector(servicer):
    """Simulates a connected Voice Collector by directly wiring the internal queue —
    bypasses the real CollectorConnect stream, same approach as _connect_fake_timer_service."""
    servicer._collector_queue = queue.Queue()


def test_collector_connected_false_without_collector():
    servicer = _make_server()
    assert servicer.collector_connected() is False


def test_collector_connected_true_after_fake_connect():
    servicer = _make_server()
    _connect_fake_collector(servicer)
    assert servicer.collector_connected() is True


def test_collector_send_command_without_collector_returns_false():
    servicer = _make_server()
    ok = servicer.collector_send_command(CaptureCommand(device_id="Flur01", stop=True))
    assert ok is False


def test_collector_send_command_pushes_to_queue():
    servicer = _make_server()
    _connect_fake_collector(servicer)

    ok = servicer.collector_send_command(CaptureCommand(device_id="Flur01", stop=True))

    assert ok is True
    cmd = servicer._collector_queue.get_nowait()
    assert cmd.device_id == "Flur01"
    assert cmd.stop is True


def test_trigger_collector_capture_without_collector_returns_not_ok():
    servicer = _make_server()
    response = servicer.TriggerCollectorCapture(CaptureCommand(device_id="Flur01"), MagicMock())
    assert response.ok is False


def test_trigger_collector_capture_pushes_command_when_connected():
    servicer = _make_server()
    _connect_fake_collector(servicer)

    response = servicer.TriggerCollectorCapture(CaptureCommand(device_id="Flur01"), MagicMock())

    assert response.ok is True
    cmd = servicer._collector_queue.get_nowait()
    assert cmd.device_id == "Flur01"


class TestActivityLogRpcs:
    """#228 — reine Verdrahtung auf ActivityLogManager (Auth-Logik dort getestet,
    siehe test_activity_log.py); hier nur die pb-Mapping/Fehlerpfad-Verdrahtung."""

    def test_list_activity_log_maps_manager_result_to_pb(self):
        entries = [{
            "id": 1, "ts": "2026-08-12 10:00:00", "channel_type": "satellite", "channel_id": "dev1",
            "user_id": 1, "raw_text": "Mach das Licht an", "intent_name": "TurnOn",
            "intent_meta": {"device": "Licht"}, "answer_text": "OK.", "audio_path": "/tmp/x.wav",
        }]
        list_activity = MagicMock(return_value=(entries, True))
        servicer = HannahServicer(
            user_manager=MagicMock(), satellite_manager=MagicMock(), handle_text=MagicMock(),
            handle_voice=MagicMock(), announce=MagicMock(), notificate=MagicMock(),
            get_satellites=MagicMock(), get_car_state=MagicMock(), list_activity=list_activity,
        )

        response = servicer.ListActivityLog(
            ListActivityLogRequest(requestor_id=1, filter_user_id=0, page_size=10, before_id=0), MagicMock()
        )

        list_activity.assert_called_once_with(1, 0, 10, 0)
        assert response.has_more is True
        assert len(response.entries) == 1
        entry = response.entries[0]
        assert entry.id == 1
        assert entry.intent_name == "TurnOn"
        assert json.loads(entry.intent_meta_json) == {"device": "Licht"}
        assert entry.has_audio is True

    def test_stream_activity_audio_yields_chunks(self):
        stream_activity_audio = MagicMock(return_value=iter([(b"abc", 16000), (b"def", 16000)]))
        servicer = HannahServicer(
            user_manager=MagicMock(), satellite_manager=MagicMock(), handle_text=MagicMock(),
            handle_voice=MagicMock(), announce=MagicMock(), notificate=MagicMock(),
            get_satellites=MagicMock(), get_car_state=MagicMock(),
            stream_activity_audio=stream_activity_audio,
        )

        chunks = list(servicer.StreamActivityAudio(
            StreamActivityAudioRequest(requestor_id=1, activity_log_id=42), MagicMock()
        ))

        stream_activity_audio.assert_called_once_with(1, 42)
        assert [c.pcm for c in chunks] == [b"abc", b"def"]
        assert all(c.sample_rate == 16000 for c in chunks)

    def test_stream_activity_audio_denies_when_manager_returns_none(self):
        servicer = HannahServicer(
            user_manager=MagicMock(), satellite_manager=MagicMock(), handle_text=MagicMock(),
            handle_voice=MagicMock(), announce=MagicMock(), notificate=MagicMock(),
            get_satellites=MagicMock(), get_car_state=MagicMock(),
            stream_activity_audio=MagicMock(return_value=None),
        )
        context = MagicMock()

        chunks = list(servicer.StreamActivityAudio(
            StreamActivityAudioRequest(requestor_id=1, activity_log_id=42), context
        ))

        assert chunks == []
        context.set_code.assert_called_once()


class TestStartVoiceEnrollment:
    """hannah#8 — reine Verdrahtung auf VoiceEnrollmentManager.start (dessen Trust-
    Gate/Dialog-Logik in test_voice_enrollment.py getestet ist)."""

    def test_delegates_to_callback_and_maps_result(self):
        start_voice_enrollment = MagicMock(return_value=(True, "Enrollment gestartet."))
        servicer = HannahServicer(
            user_manager=MagicMock(), satellite_manager=MagicMock(), handle_text=MagicMock(),
            handle_voice=MagicMock(), announce=MagicMock(), notificate=MagicMock(),
            get_satellites=MagicMock(), get_car_state=MagicMock(),
            start_voice_enrollment=start_voice_enrollment,
        )

        response = servicer.StartVoiceEnrollment(
            StartVoiceEnrollmentRequest(requestor_id=1, user_id=2, satellite_id="dev1"), MagicMock()
        )

        start_voice_enrollment.assert_called_once_with(1, 2, "dev1")
        assert response.ok is True
        assert response.message == "Enrollment gestartet."

    def test_defaults_to_not_configured_without_callback(self):
        servicer = HannahServicer(
            user_manager=MagicMock(), satellite_manager=MagicMock(), handle_text=MagicMock(),
            handle_voice=MagicMock(), announce=MagicMock(), notificate=MagicMock(),
            get_satellites=MagicMock(), get_car_state=MagicMock(),
        )

        response = servicer.StartVoiceEnrollment(
            StartVoiceEnrollmentRequest(requestor_id=1, user_id=1, satellite_id="dev1"), MagicMock()
        )

        assert response.ok is False

# ------------------------------------------------------------------
# ControlDevice: Trust-Level pro State (#366)

class TestControlDeviceTrustLevel:
    from hannah.iobroker import TrustLevelDenied as _Denied

    def _servicer(self, user=None, deny=False):
        user_manager = MagicMock(get_user_by_linked_account=MagicMock(return_value=user))
        servicer = _make_server(user_manager=user_manager)
        control = MagicMock(side_effect=self._Denied("x") if deny else None, return_value=True)
        servicer._control_device = control
        return servicer, control, user_manager

    def test_linked_user_trust_level_is_passed(self):
        servicer, control, user_manager = self._servicer(user=SimpleNamespace(id=1, trust_level=8))

        response = servicer.ControlDevice(
            pb.ControlDeviceRequest(device_id="d", slot_id="on", value=pb.SlotValue(boolean=True),
                                    source_service="telegram", source_user_id="42"),
            MagicMock(),
        )

        user_manager.get_user_by_linked_account.assert_called_once_with("telegram", "42")
        control.assert_called_once_with("d", "on", "true", 8)
        assert response.ok is True

    def test_request_without_source_counts_as_guest(self):
        servicer, control, user_manager = self._servicer()

        servicer.ControlDevice(pb.ControlDeviceRequest(device_id="d", slot_id="on", value=pb.SlotValue(boolean=True)), MagicMock())

        user_manager.get_user_by_linked_account.assert_not_called()
        control.assert_called_once_with("d", "on", "true", 0)

    def test_unlinked_account_counts_as_guest(self):
        servicer, control, _ = self._servicer(user=None)

        servicer.ControlDevice(
            pb.ControlDeviceRequest(device_id="d", slot_id="on", value=pb.SlotValue(boolean=True),
                                    source_service="telegram", source_user_id="99"),
            MagicMock(),
        )

        control.assert_called_once_with("d", "on", "true", 0)

    def test_denied_returns_rejection_message(self):
        servicer, _, _ = self._servicer(deny=True)

        response = servicer.ControlDevice(pb.ControlDeviceRequest(device_id="d", slot_id="on", value=pb.SlotValue(boolean=True)), MagicMock())

        assert response.ok is False
        assert response.message == "Das darfst du leider nicht steuern."


# ------------------------------------------------------------------
# AgentConnect: AgentAck mit unbekannten Feldern (#367)

class TestAgentConnectAck:
    UNKNOWN_20 = bytes([0xA0, 0x01, 0x07])

    def _run(self, *messages):
        servicer = _make_server()
        servicer._on_agent_typed_snapshot = MagicMock()
        context = MagicMock(is_active=MagicMock(return_value=True))
        return list(servicer.AgentConnect(iter(messages), context)), servicer

    def test_ack_reports_exactly_the_unknown_field(self):
        msg = pb.AgentMessage(ack_id=7)
        msg.typed_snapshot.devices.add().MergeFromString(
            pb.TypedDevice(device_id="a").SerializeToString() + self.UNKNOWN_20
        )

        commands, servicer = self._run(msg)

        servicer._on_agent_typed_snapshot.assert_called_once()
        assert len(commands) == 1
        ack = commands[0].ack
        assert ack.ack_id == 7
        assert [(u.message_type, list(u.field_numbers)) for u in ack.unknown_fields] == [
            ("hannah.v2.TypedDevice", [20])
        ]

    def test_known_fields_only_give_empty_ack(self):
        msg = pb.AgentMessage(ack_id=1)
        msg.typed_snapshot.devices.add(device_id="a")

        commands, _ = self._run(msg)

        assert [c.ack.ack_id for c in commands] == [1]
        assert list(commands[0].ack.unknown_fields) == []

    def test_no_ack_without_ack_id(self):
        msg = pb.AgentMessage()
        msg.typed_snapshot.devices.add(device_id="a")

        commands, _ = self._run(msg)

        assert commands == []


class TestSatelliteRoomFollowsAssignment:
    """#519: the room of a connected satellite is the current DB assignment, not the one it
    had at registration. A room change used to be picked up only after the next registration."""

    def _servicer(self, rooms, **kwargs):
        servicer = _make_server(resolve_satellite_room=lambda d: rooms.get(d), **kwargs)
        servicer.NotifySatelliteRegistered(SatelliteRegistration(device_id="wz-sat", address="192.168.1.50"), None)
        return servicer

    def test_proxy_satellites_follow_a_room_change(self):
        rooms = {"wz-sat": "wohnzimmer"}
        servicer = self._servicer(rooms)

        rooms["wz-sat"] = "buero"

        assert servicer.proxy_satellites() == {"wz-sat": "buero"}
        assert servicer.proxy_satellites_full() == {"wz-sat": {"room": "buero", "addr": "192.168.1.50"}}

    def test_a_removed_assignment_leaves_the_satellite_without_a_room(self):
        rooms = {"wz-sat": "wohnzimmer"}
        servicer = self._servicer(rooms)

        rooms["wz-sat"] = None

        assert servicer.proxy_satellites() == {"wz-sat": ""}

    def test_gone_notification_snapshot_carries_the_current_room_of_the_others(self):
        rooms = {"wz-sat": "wohnzimmer", "bad-sat": "bad"}
        on_satellite_change = MagicMock()
        servicer = _make_server(on_satellite_change=on_satellite_change, resolve_satellite_room=lambda d: rooms.get(d))
        servicer.NotifySatelliteRegistered(SatelliteRegistration(device_id="wz-sat", address="192.168.1.50"), None)
        servicer.NotifySatelliteRegistered(SatelliteRegistration(device_id="bad-sat", address="192.168.1.51"), None)
        rooms["wz-sat"] = "buero"
        time.sleep(0.1)  # callbacks run in daemon threads
        on_satellite_change.reset_mock()

        servicer.NotifySatelliteGone(SatelliteRegistration(device_id="bad-sat"), None)
        time.sleep(0.1)

        on_satellite_change.assert_called_once_with({"wz-sat": "buero"})

    def test_heartbeat_pushes_the_current_room_to_the_adapter(self):
        """The whole-state push of every heartbeat must not write the old room back to the adapter."""
        rooms = {"wz-sat": "wohnzimmer"}
        servicer = self._servicer(
            rooms, get_db_satellites=lambda: [{"device_id": "wz-sat", "display_name": "W", "room_id": rooms["wz-sat"]}],
        )
        rooms["wz-sat"] = "buero"
        servicer.agent_satellite_update = MagicMock()

        list(servicer.RegisterProxy(iter([ProxyHeartbeat(proxy_id="proxy-1")]), _OneHeartbeatContext()))

        servicer.agent_satellite_update.assert_called_once_with(
            "wz-sat", "buero", "192.168.1.50", True, display_name="W",
        )


class _ProxyContext:
    """A call of one proxy instance, identified the way hannah-grpc-lib does it."""

    def __init__(self, instance):
        self._metadata = (("x-component", "proxy"), ("x-component-id", instance)) if instance else ()

    def invocation_metadata(self):
        return self._metadata


class TestSeveralProxies:
    """#591/#592: only a proxy with a UDP address replaces Core's UDP server, and every
    satellite belongs to the proxy instance that reported it."""

    def _servicer(self, **kwargs):
        servicer = _make_server(resolve_satellite_room=lambda _d: "wohnzimmer", **kwargs)
        servicer._disable_udp = MagicMock()
        servicer._enable_udp = MagicMock()
        servicer._on_proxy_discovery = MagicMock()
        return servicer

    def _open(self, servicer, instance, udp):
        stream = grpc_server._ProxyStream(grpc_server._caller_of(_ProxyContext(instance)))
        servicer._proxy_streams.append(stream)
        if udp:
            servicer._proxy_takes_over_udp(stream)
        return stream

    def _register(self, servicer, device, instance):
        servicer.NotifySatelliteRegistered(SatelliteRegistration(device_id=device), _ProxyContext(instance))

    def test_a_heartbeat_without_udp_address_leaves_udp_alone(self):
        servicer = self._servicer()

        replies = list(servicer.RegisterProxy(iter([ProxyHeartbeat(proxy_id="gw")]), _OneHeartbeatContext()))

        assert replies[0].ack.udp_disabled is False
        servicer._disable_udp.assert_not_called()
        servicer._on_proxy_discovery.assert_not_called()

    def test_a_heartbeat_with_udp_address_disables_udp(self):
        servicer = self._servicer()
        heartbeat = ProxyHeartbeat(proxy_id="p", udp_host="192.168.1.2", udp_port=7775)

        replies = list(servicer.RegisterProxy(iter([heartbeat]), _OneHeartbeatContext()))

        assert replies[0].ack.udp_disabled is True
        servicer._disable_udp.assert_called_once_with()
        servicer._on_proxy_discovery.assert_called_once_with("192.168.1.2", 7775)

    def test_audio_goes_only_to_the_proxy_of_the_satellite(self):
        servicer = self._servicer()
        a, b = self._open(servicer, "a", True), self._open(servicer, "b", False)
        self._register(servicer, "sat-b", "b")

        servicer.stream_audio_to_proxy("sat-b", b"\x00\x00", 16000)

        assert a.q.empty() and b.q.qsize() == 1

    def test_native_satellite_stays_on_udp_next_to_a_proxy_without_udp(self):
        servicer = self._servicer()
        self._open(servicer, "gw", False)
        self._register(servicer, "esphome-sat", "gw")

        assert servicer.routes_to_proxy("esphome-sat")
        assert not servicer.routes_to_proxy("native-sat")

    def test_a_proxy_that_leaves_takes_only_its_own_satellites(self):
        on_change = MagicMock()
        servicer = self._servicer(on_satellite_change=on_change)
        a = self._open(servicer, "a", True)
        self._open(servicer, "b", False)
        self._register(servicer, "sat-a", "a")
        self._register(servicer, "sat-b", "b")

        with patch.object(grpc_server.threading, "Timer"):
            servicer._proxy_stream_closed(a)
        servicer._drop_orphaned_satellites("a")

        assert servicer.proxy_satellites() == {"sat-b": "wohnzimmer"}

    def test_gone_from_the_previous_proxy_is_ignored(self):
        servicer = self._servicer()
        self._register(servicer, "sat", "a")
        self._register(servicer, "sat", "b")

        servicer.NotifySatelliteGone(SatelliteRegistration(device_id="sat"), _ProxyContext("a"))

        assert servicer.proxy_satellites() == {"sat": "wohnzimmer"}

