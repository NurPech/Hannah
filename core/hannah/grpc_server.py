"""
Hannah gRPC Server

Exposes HannahService to external services (Telegram bot, web UI, …).
Runs in its own thread pool alongside the main event loop.
"""
import json
import logging
import queue
import re
import sqlite3
import threading
import time
from concurrent import futures
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

import grpc
from werkzeug.security import generate_password_hash

from hannah.iobroker import GUEST_TRUST_LEVEL, TRUST_DENIED_TEXT, TrustLevelDenied
from hannah.log_shipping import TRANSCRIPT
from hannah.typed_devices import device_info_to_pb, slot_value_from_pb
from hannah.unknown_fields import collect_unknown_fields
from hannah.satellite_manager import SatelliteManager, SatellitePermissionError
from hannah.user_manager import UserManager
from hannah_proto.v2 import hannah_pb2 as pb
from hannah_proto.v2 import hannah_pb2_grpc as pb_grpc
from hannah_grpc.translate import translate
from hannah.models.user import User
from hannah.models.satellite import Satellite
from hannah.grpc_interceptors import (
    ProtocolVersionInterceptor, OutdatedComponentInterceptor, read_caller, read_proto_version,
)
from hannah import grpc_v1, version_check
from hannah.link_tokens import LinkTokenStore, LOOKUP_EXPIRED, LOOKUP_OK
from hannah.component_registry import (
    ComponentRegistry, ComponentTracker, KIND_CHANNEL, KIND_LOG_COLLECTOR, EVENT_REGISTERED,
)
from hannah_proto.interceptor.compat_interceptor import CompatVersionInterceptor

log = logging.getLogger(__name__)

_KNOWN_PROVIDERS = {"residents", "telegram", "entra", "chat", "webchat"}

# Proxy retries RegisterProxy every 5s (proxy/internal/hannah/client.go) — grace
# period must exceed that so a quick reconnect doesn't flip UDP/discovery back
# and forth (#140).
_PROXY_REVERT_GRACE_SECONDS = 10


class _ProxyStream:
    """One open RegisterProxy stream."""

    def __init__(self, caller):
        self.q: queue.Queue = queue.Queue()
        self.caller = caller
        # Random per proxy process, None for a proxy that sends no caller metadata
        self.instance = (caller.instance_id if caller else "") or None
        # True once a heartbeat carried a UDP address: only such a proxy replaces Core's UDP server
        self.serves_udp = False


def _caller_of(context):
    metadata = getattr(context, "invocation_metadata", None)
    return read_caller(dict(metadata() or ())) if metadata else None

# ------------------------------------------------------------------
# Event subscriber (one per connected SubscribeEvents call)

class _Subscriber:
    def __init__(self, event_types: list[str]):
        # Empty list = subscribe to all
        self._filter: Optional[set[str]] = set(event_types) if event_types else None
        self._queue: queue.Queue = queue.Queue()

    def put(self, event: pb.HannahEvent):
        if self._filter is None or event.event_type in self._filter:
            self._queue.put(event)

    def close(self):
        self._queue.put(None)  # sentinel — ends the generator

    def get(self, timeout: float = 1.0) -> Optional[pb.HannahEvent]:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return queue.Empty  # sentinel-like, caller checks


# ------------------------------------------------------------------
# Automation subscriber (one per connected AutomationConnect call)

class _AutomationSub:
    def __init__(self):
        # Set once the register message arrives; unset connections receive nothing.
        self.automation: Optional[str] = None
        self._queue: queue.Queue = queue.Queue()

    def put(self, command: pb.AutomationCommand):
        self._queue.put(command)

    def close(self):
        self._queue.put(None)  # sentinel — ends the generator

    def get(self, timeout: float = 1.0) -> Optional[pb.AutomationCommand]:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return queue.Empty  # sentinel-like, caller checks


# ------------------------------------------------------------------
# Channel adapter (one per connected ChannelConnect call, #334)

class _ChannelSub:
    def __init__(self):
        # Set once the register message arrives.
        self.service: Optional[str] = None
        self.display_name: str = ""
        self.link_url_template: str = ""  # empty = service cannot link accounts
        self.connected_since: int = 0
        # Which instance of which component holds this stream (x-component, x-component-id, #398)
        self.caller = None
        self._queue: queue.Queue = queue.Queue()

    def put(self, command: pb.ChannelCommand):
        self._queue.put(command)

    def close(self):
        self._queue.put(None)  # sentinel — ends the generator

    def get(self, timeout: float = 1.0) -> Optional[pb.ChannelCommand]:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return queue.Empty  # sentinel-like, caller checks


# ------------------------------------------------------------------
# Log collector (one per connected LogCollectorConnect call, #335)

class _LogCollectorSub:
    def __init__(self):
        # Set once the register message arrives (an empty instance name is valid).
        self.instance: Optional[str] = None
        self.host: str = ""
        self.port: int = 0
        self.version: str = ""
        # UDP port of the collector's syslog receiver on `host`, 0 = none (#417). Only a
        # hannah.v2 collector can announce one.
        self.syslog_port: int = 0
        # Which instance of which component holds this stream (x-component, x-component-id, #398)
        self.caller = None
        self._queue: queue.Queue = queue.Queue()

    def put(self, command: pb.LogCollectorCommand):
        self._queue.put(command)

    def close(self):
        self._queue.put(None)  # sentinel — ends the generator

    def get(self, timeout: float = 1.0) -> Optional[pb.LogCollectorCommand]:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return queue.Empty  # sentinel-like, caller checks


# Registry kinds announced over SubscribeInfrastructure
_INFRASTRUCTURE_KINDS = {
    KIND_LOG_COLLECTOR: pb.SERVICE_KIND_LOG_COLLECTOR,
}


def _agent_ack(msg) -> "pb.AgentAck":
    """AgentAck für eine AgentMessage mit ack_id (#367): welche Felder Core nicht kennt."""
    unknown = collect_unknown_fields(msg)
    if unknown:
        details = ", ".join(f"{t} {sorted(n)}" for t, n in sorted(unknown.items()))
        log.warning(
            f"[grpc] Adapter schickt Felder, die dieser Hannah Core nicht kennt ({details})"
            " — Hannah Core aktualisieren"
        )
    return pb.AgentAck(
        ack_id=msg.ack_id,
        unknown_fields=[
            pb.UnknownFields(message_type=t, field_numbers=sorted(n)) for t, n in sorted(unknown.items())
        ],
    )


class _V2AgentSession:
    """Ein verbundener hannah.v2-Adapter. Gleiche Schnittstelle wie grpc_v1.V1AgentSession:
    Core legt v2-Befehle mit `put()` ab, `get()` liefert sie in der Generation des Adapters."""

    generation = "v2"

    def __init__(self):
        self._queue: queue.Queue = queue.Queue()

    def put(self, command, presence_state=None) -> None:
        # presence_state gibt es in v2 nicht mehr (AgentSetResident kennt nur `action`)
        self._queue.put(command)

    def get(self, timeout: float):
        return self._queue.get(timeout=timeout)

    def close(self) -> None:
        self._queue.put(None)

    def decode(self, msg):
        which = msg.WhichOneof("payload")
        return which, (getattr(msg, which) if which else None)


def _peer_host(peer: str) -> str:
    """Host part of a gRPC peer string ("ipv4:1.2.3.4:5678", "ipv6:[::1]:5678"), else ""."""
    scheme, _, address = peer.partition(":")
    if scheme == "ipv4":
        return address.rpartition(":")[0]
    if scheme == "ipv6":
        return address.rpartition(":")[0].strip("[]")
    return ""


def _to_endpoint(kind: str, handle: _LogCollectorSub) -> pb.ServiceEndpoint:
    return pb.ServiceEndpoint(
        kind=_INFRASTRUCTURE_KINDS[kind],
        instance=handle.instance,
        host=handle.host,
        port=handle.port,
        version=handle.version,
        syslog_port=handle.syslog_port,
    )


# ------------------------------------------------------------------
# Servicer

class HannahServicer(pb_grpc.HannahServiceServicer):
    """
    gRPC service implementation.

    All heavy work is delegated to callbacks passed in from main.py so this
    class stays free of business logic and is easy to test in isolation.
    """

    def __init__(
        self,
        user_manager: UserManager,
        satellite_manager: SatelliteManager,
        handle_text: Callable[[str], tuple[str, str]],
        handle_voice: Callable[[bytes], tuple[str, str, str, bytes]],
        announce: Callable[..., None],  # (device, text, *, room_id="", user_id=0) — siehe AnnounceRequest #31
        notificate: Callable[[str, str], None],
        get_satellites: Callable[[], dict],
        get_car_state: Callable[[], Optional[object]],      # → CarState | None (erster Tracker)
        get_all_cars: Optional[Callable[[], list]] = None,  # → [(CarState, home_address)]
        handle_satellite_audio: Optional[Callable] = None,  # (device, pcm) → (transcript, answer, intent, pcm, rate)
        disable_udp: Optional[Callable[[], None]] = None,
        enable_udp: Optional[Callable[[], None]] = None,
        on_proxy_discovery: Optional[Callable[[str, int], None]] = None,  # (host, port) — None args = restore own address
        control_device: Optional[Callable[[str, str, str, int], bool]] = None,  # (device_id, state, value, trust_level) → bool, wirft TrustLevelDenied
        control_slot: Optional[Callable[[str, str, object, int], object]] = None,  # (device_id, slot_id, value, trust_level) → SlotWrite, wirft TrustLevelDenied/ValueError (#386)
        get_typed_devices: Optional[Callable[[], list]] = None,     # () → [TypedDevice] der Registry (#386)
        enroll_voiceprint: Optional[Callable[[str, bytes, int], tuple]] = None,  # (user_id, pcm, rate) → (ok, msg)
        start_voice_enrollment: Optional[Callable[[int, int, str], tuple]] = None,  # (requestor_id, user_id, satellite_id) → (ok, msg)
        on_satellite_change: Optional[Callable[[dict], None]] = None,           # ({device: room}) bei Register/Disconnect via Proxy
        on_agent_state: Optional[Callable[[str, str, bool, int], None]] = None,      # (state_id, value, ack, ts)
        on_agent_state_initial: Optional[Callable[[str, str], None]] = None,         # (state_id, value) — Startwert auf WatchMore (AgentStateUpdate.initial), still
        on_agent_resident: Optional[Callable[[str, Optional[str], Optional[int], pb.ResidentType, Optional[int]], None]] = None,   # (roomie_id, name, presence_state, type, mood_level) — name/presence_state/mood_level None wenn im Update nicht gesetzt (proto3 optional, #206)
        on_agent_text_command: Optional[Callable[[str], tuple[str, str]]] = None,    # (text) → (answer, intent)
        on_agent_connect: Optional[Callable[[], None]] = None,                       # called on each new adapter connection
        on_agent_set_resident: Optional[Callable[[str, int, pb.ResidentType], None]] = None,    # (resident_id, presence_state, type)
        on_agent_satellite_control: Optional[Callable[[str, str, object], None]] = None,  # (room, key, value)
        on_agent_device_snapshot: Optional[Callable[[Iterable], None]] = None,          # hannah.v1-AgentDevice (State-basierter Pfad der v1-Adapter)
        on_agent_typed_snapshot: Optional[Callable[[Iterable[pb.TypedDevice]], None]] = None,  # typisierte Geräte eines v2-Adapters (#385)
        on_agent_slot_update: Optional[Callable[[pb.SlotUpdate], None]] = None,
        on_agent_device_availability: Optional[Callable[[pb.DeviceAvailability], None]] = None,
        on_agent_send_residents: Optional[Callable[[Iterable[pb.AgentResident]], None]] = None,
        on_agent_room_snapshot: Optional[Callable[[Iterable[pb.AgentRoom]], None]] = None,
        on_weather_update: Optional[Callable[[pb.AgentWeatherUpdate], None]] = None,
        on_trigger_firmware_update: Optional[Callable[[str], None]] = None,  # (device)
        on_trigger_satellite_restart: Optional[Callable[[str], None]] = None,  # (device)
        on_led_brightness: Optional[Callable[[str, int], None]] = None,        # (device, percent) — nach SetSatelliteLedBrightness gespeichert: an den Satelliten und den Adapter weiterreichen (#453)
        on_timer_fired: Optional[Callable[[str, str, dict], None]] = None,     # (timer_id, label, metadata)
        on_timer_list: Optional[Callable[[list], None]] = None,               # (list[TimerInfo])
        on_timer_connected: Optional[Callable[[], None]] = None,
        on_timer_cancelled: Optional[Callable[[str], None]] = None,          # (timer_id)
        on_set_capture: Optional[Callable[[str, bool, str], None]] = None,     # (device_id, enabled, sample_type) — set DND + satellite MQTT
        on_trigger_plink: Optional[Callable[[str, float], None]] = None,       # (device_id, record_duration_s)
        on_agent_ask_resident: Optional[Callable[[str, str, str], None]] = None,  # (correlation_id, room, question)
        provision_satellite: Optional[Callable[[str, str, str], bool]] = None,   # (seed, display_name, room_id) → bool
        pair_satellite: Optional[Callable[[str, str], bool]] = None,             # (device_id, seed) → bool
        resolve_satellite_room: Optional[Callable[[str], Optional[str]]] = None,  # (device_id) → room_id | None
        upsert_satellite: Optional[Callable[[str], None]] = None,                # (device_id) → refresh last_seen
        get_rooms: Optional[Callable[[], list]] = None,                          # () → [{room_id, display_name}]
        get_groups: Optional[Callable[[], list]] = None,                         # () → [{group_id, display_name, satellites}]
        create_group: Optional[Callable[[str, str], bool]] = None,               # (group_id, display_name) → bool
        update_group: Optional[Callable[[str, str], bool]] = None,               # (group_id, display_name) → bool
        delete_group: Optional[Callable[[str], bool]] = None,                    # (group_id) → bool
        set_group_satellites: Optional[Callable[[str, list], None]] = None,      # (group_id, device_ids), #56
        get_db_satellites: Optional[Callable[[], list]] = None,                  # () → [{device_id, display_name, room_id, last_seen, room_display_name}]
        set_satellite_room: Optional[Callable[[str, Optional[str]], bool]] = None,         # (device_id, room_id) → bool
        set_satellite_display_name: Optional[Callable[[str, str], bool]] = None,          # (device_id, display_name) → bool
        set_satellite_owner: Optional[Callable[[str, Optional[int]], bool]] = None,        # (device_id, user_id) → bool, #31
        get_trigger_records: Optional[Callable[[], list]] = None,                # () → [{id, when, cancel_when, on_response, say, ask, rephrase, room, cooldown, delay}]
        create_trigger: Optional[Callable[..., bool]] = None,                    # (id, when, cancel_when, on_response, say, ask, rephrase, room, cooldown, delay) → bool
        update_trigger: Optional[Callable[..., bool]] = None,                    # gleiche Signatur wie create_trigger → bool
        delete_trigger: Optional[Callable[[str], bool]] = None,                  # (id) → bool
        get_alarm_records: Optional[Callable[[], list]] = None,                  # () → [{id, satellite_id, time, weekdays, skip_dates, one_shot_date, enabled, label, user_id}]
        create_alarm: Optional[Callable[..., dict]] = None,                      # (satellite_id, time, weekdays, one_shot_date, user_id, label) → dict
        update_alarm: Optional[Callable[..., bool]] = None,                      # (id, satellite_id, time, weekdays, skip_dates, one_shot_date, enabled, label) → bool
        delete_alarm: Optional[Callable[[int], bool]] = None,                    # (id) → bool
        get_categories: Optional[Callable[[], list]] = None,                     # () → [{id, name, parent}]
        get_settings_records: Optional[Callable[[], list]] = None,               # () → [{id, category, name, value}]
        update_setting_value: Optional[Callable[[int, object], bool]] = None,    # (setting_id, value) → bool
        get_ble_tag_records: Optional[Callable[[], list]] = None,                # () → [{id, mac_address, label, user_id}]
        create_ble_tag: Optional[Callable[..., Optional[dict]]] = None,          # (mac_address, label, user_id) → dict | None
        update_ble_tag: Optional[Callable[..., bool]] = None,                    # (id, mac_address, label, user_id) → bool
        delete_ble_tag: Optional[Callable[[int], bool]] = None,                  # (id) → bool
        get_car_records: Optional[Callable[[], list]] = None,                    # () → [{id, topic_prefix, home_address, owner_user_ids}]
        create_car: Optional[Callable[..., Optional[dict]]] = None,              # (topic_prefix, home_address, owner_user_ids) → dict | None
        update_car: Optional[Callable[..., bool]] = None,                        # (id, topic_prefix, home_address, owner_user_ids) → bool
        delete_car: Optional[Callable[[int], bool]] = None,                      # (id) → bool
        get_presence_source_records: Optional[Callable[[], list]] = None,        # () → [{id, user_id, source_type, reference, home_confidence, away_confidence, enabled}]
        create_presence_source: Optional[Callable[..., Optional[dict]]] = None,  # (user_id, source_type, reference, home_confidence, away_confidence, enabled) → dict | None
        update_presence_source: Optional[Callable[..., bool]] = None,            # (id, user_id, source_type, reference, home_confidence, away_confidence, enabled) → bool
        delete_presence_source: Optional[Callable[[int], bool]] = None,          # (id) → bool
        get_residents: Optional[Callable[[], list]] = None,                      # () → [Resident]
        on_automation_register: Optional[Callable[[str], list]] = None,          # (automation) → [user_id] currently enabled
        list_activity: Optional[Callable[..., tuple]] = None,                    # (requestor_id, filter_user_id, page_size, before_id) → (list[dict], has_more)
        stream_activity_audio: Optional[Callable[..., object]] = None,           # (requestor_id, activity_log_id) → Iterator[(pcm, sample_rate)] | None
        create_message: Optional[Callable[..., dict]] = None,                    # (user_id, content, source) → dict
        list_messages: Optional[Callable[..., list]] = None,                     # (requestor_id, filter_user_id) → [{id, user_id, content, source, created_at}]
        delete_message: Optional[Callable[[int, int], bool]] = None,             # (requestor_id, id) → bool
        public_versions: Optional[Callable[[], object]] = None,                  # () → version_check.PublicVersions
    ):
        self._user_manager          = user_manager
        self._satellite_manager     = satellite_manager
        self._handle_text           = handle_text
        self._handle_voice          = handle_voice
        self._announce              = announce
        self._notificate            = notificate
        self._get_satellites        = get_satellites
        self._get_car_state         = get_car_state
        self._get_all_cars          = get_all_cars or (lambda: [])
        self._handle_satellite_audio = handle_satellite_audio
        self._disable_udp           = disable_udp or (lambda: None)
        self._enable_udp            = enable_udp or (lambda: None)
        self._on_proxy_discovery    = on_proxy_discovery or (lambda *_: None)
        self._control_device        = control_device or (lambda *_: False)
        self._control_slot          = control_slot
        self._get_typed_devices     = get_typed_devices
        self._enroll_voiceprint     = enroll_voiceprint
        self._start_voice_enrollment = start_voice_enrollment or (lambda *_: (False, "Nicht konfiguriert."))
        self._on_satellite_change   = on_satellite_change
        self._on_agent_state        = on_agent_state
        self._on_agent_state_initial = on_agent_state_initial
        self._on_agent_resident     = on_agent_resident
        self._on_agent_text_command = on_agent_text_command
        self._on_agent_connect           = on_agent_connect
        self._on_agent_set_resident      = on_agent_set_resident
        self._on_agent_satellite_control = on_agent_satellite_control
        self._on_agent_device_snapshot    = on_agent_device_snapshot
        self._on_agent_typed_snapshot     = on_agent_typed_snapshot
        self._on_agent_slot_update        = on_agent_slot_update
        self._on_agent_device_availability = on_agent_device_availability
        self._warned_typed_unconsumed     = False
        self._on_agent_send_residents     = on_agent_send_residents
        self._on_agent_room_snapshot      = on_agent_room_snapshot
        self._on_weather_update           = on_weather_update
        self._on_trigger_firmware_update  = on_trigger_firmware_update or (lambda _: None)
        self._on_trigger_satellite_restart = on_trigger_satellite_restart or (lambda _: None)
        self._on_led_brightness = on_led_brightness or (lambda *_: None)
        self._on_timer_fired    = on_timer_fired
        self._on_timer_list     = on_timer_list
        self._on_timer_connected = on_timer_connected
        self._on_timer_cancelled = on_timer_cancelled
        self._on_set_capture          = on_set_capture or (lambda *_: None)
        self._on_trigger_plink        = on_trigger_plink or (lambda *_: None)
        self._on_agent_ask_resident   = on_agent_ask_resident
        self._provision_satellite     = provision_satellite or (lambda *_: False)
        self._pair_satellite          = pair_satellite or (lambda *_: False)
        self._resolve_satellite_room  = resolve_satellite_room or (lambda *_: None)
        self._upsert_satellite        = upsert_satellite or (lambda *_: None)
        self._get_rooms                = get_rooms or (lambda: [])
        self._get_groups               = get_groups or (lambda: [])
        self._create_group             = create_group or (lambda *_: False)
        self._update_group             = update_group or (lambda *_: False)
        self._delete_group             = delete_group or (lambda *_: False)
        self._set_group_satellites      = set_group_satellites or (lambda *_: None)
        self._get_db_satellites        = get_db_satellites or (lambda: [])
        self._set_satellite_room       = set_satellite_room or (lambda *_: False)
        self._set_satellite_display_name = set_satellite_display_name or (lambda *_: False)
        self._set_satellite_owner      = set_satellite_owner or (lambda *_: False)
        self._get_trigger_records       = get_trigger_records or (lambda: [])
        self._create_trigger            = create_trigger or (lambda *_: False)
        self._update_trigger            = update_trigger or (lambda *_: False)
        self._delete_trigger            = delete_trigger or (lambda *_: False)
        self._get_alarm_records         = get_alarm_records or (lambda: [])
        self._create_alarm              = create_alarm or (lambda *_a, **_k: None)
        self._update_alarm              = update_alarm or (lambda *_: False)
        self._delete_alarm              = delete_alarm or (lambda *_: False)
        self._create_message            = create_message or (lambda *_a, **_k: None)
        self._list_messages             = list_messages or (lambda *_: [])
        self._delete_message            = delete_message or (lambda *_: False)
        self._get_categories            = get_categories or (lambda: [])
        self._get_settings_records      = get_settings_records or (lambda: [])
        self._update_setting_value      = update_setting_value or (lambda *_: False)
        self._get_ble_tag_records       = get_ble_tag_records or (lambda: [])
        self._create_ble_tag            = create_ble_tag or (lambda *_a, **_k: None)
        self._update_ble_tag            = update_ble_tag or (lambda *_: False)
        self._delete_ble_tag            = delete_ble_tag or (lambda *_: False)
        self._get_car_records           = get_car_records or (lambda: [])
        self._create_car                = create_car or (lambda *_a, **_k: None)
        self._update_car                = update_car or (lambda *_: False)
        self._delete_car                = delete_car or (lambda *_: False)
        self._get_presence_source_records = get_presence_source_records or (lambda: [])
        self._create_presence_source      = create_presence_source or (lambda *_a, **_k: None)
        self._update_presence_source      = update_presence_source or (lambda *_: False)
        self._delete_presence_source      = delete_presence_source or (lambda *_: False)
        self._get_residents             = get_residents or (lambda: [])
        self._on_automation_register    = on_automation_register or (lambda _automation: [])
        self._list_activity             = list_activity or (lambda *_: ([], False))
        self._stream_activity_audio     = stream_activity_audio or (lambda *_: None)
        self._public_versions           = public_versions or (lambda: version_check.PublicVersions({}, False, 0))

        self._subscribers: list[_Subscriber] = []
        self._subs_lock = threading.Lock()


        # Satelliten die der Proxy gemeldet hat: {device_id: {"room": str, "addr": str}}
        self._proxy_satellites: dict[str, dict] = {}
        self._proxy_sat_lock = threading.Lock()

        # Which proxy instance reported each satellite: {device_id: instance_id}. Runtime only.
        # Guarded by _proxy_sat_lock.
        self._satellite_proxy: dict[str, str] = {}

        # Active proxy streams
        self._proxy_streams: list[_ProxyStream] = []
        self._proxy_lock = threading.Lock()
        self._proxy_revert_timer: Optional[threading.Timer] = None
        self._proxy_gone_timers: dict[str, threading.Timer] = {}

        # Per-connection command queues for active agent streams
        self._agent_sessions: list = []  # _V2AgentSession | grpc_v1.V1AgentSession
        self._agent_lock = threading.Lock()

        # Single queue for the connected Timer Service (at most one at a time)
        self._timer_queue: Optional[queue.Queue] = None
        self._timer_lock = threading.Lock()
        # One-shot queues waiting on the next TimerListResponse — see GetTimers()/_request_timer_list()
        self._timer_list_waiters: list[queue.Queue] = []

        # Captured satellites: device_id → audio queue (SatelliteAudioChunk)
        self._captured_satellites: dict[str, queue.Queue] = {}
        self._capture_lock = threading.Lock()

        # Single queue for the connected Voice Collector (at most one at a time)
        self._collector_queue: Optional[queue.Queue] = None
        self._collector_lock = threading.Lock()

        # Per-connection subs for active AutomationConnect streams
        self._automation_subs: list[_AutomationSub] = []
        self._automation_lock = threading.Lock()

        # Connected components (channel adapters, #334), one per (kind, name) — a new
        # registration displaces the old one
        self._registry = ComponentRegistry()
        # All components talking to Core, whatever the way they connected (#398)
        self._components = ComponentTracker(self._registry)
        self._link_tokens = LinkTokenStore()

    @property
    def registry(self) -> ComponentRegistry:
        """Connected components — e.g. for main.py to follow the log collector (#341)."""
        return self._registry

    @property
    def components(self) -> ComponentTracker:
        """Which components in which version are connected right now (#398)."""
        return self._components

    # ------------------------------------------------------------------
    # Public: proxy helpers (called from main.py)

    def routes_to_proxy(self, device_id: str) -> bool:
        """True if audio for this satellite goes through a proxy: its own proxy is connected,
        or a proxy has replaced Core's UDP server."""
        with self._proxy_sat_lock:
            owner = self._satellite_proxy.get(device_id)
        with self._proxy_lock:
            return any(st.serves_udp or (owner and st.instance == owner) for st in self._proxy_streams)

    def _proxy_queues_for(self, device_id: str) -> list[queue.Queue]:
        """The stream of the proxy that reported the satellite, all streams if that is unknown."""
        with self._proxy_sat_lock:
            owner = self._satellite_proxy.get(device_id)
        with self._proxy_lock:
            own = [st.q for st in self._proxy_streams if owner and st.instance == owner]
            return own or [st.q for st in self._proxy_streams]

    def _live_room(self, device: str) -> str:
        """Aktuelle Raum-Zuweisung eines Satelliten aus der DB (#519). Der bei der Registrierung
        gespeicherte Raum ist nur ein Schnappschuss und wird bei einer Raumänderung nicht
        nachgezogen; ohne Zuweisung ist der Satellit raumlos ("")."""
        return self._resolve_satellite_room(device) or ""

    def proxy_satellites(self) -> dict[str, str]:
        """Aktuell vom Proxy gemeldete Satelliten: {device: room_id}. Der Raum ist die
        aktuelle DB-Zuweisung, nicht der Stand bei der Registrierung (#519)."""
        with self._proxy_sat_lock:
            devices = list(self._proxy_satellites)
        return {dev: self._live_room(dev) for dev in devices}

    def proxy_satellites_full(self) -> dict[str, dict]:
        """Aktuell vom Proxy gemeldete Satelliten: {device: {"room": str, "addr": str}}
        (Raum: aktuelle DB-Zuweisung, #519)."""
        with self._proxy_sat_lock:
            known = {dev: dict(info) for dev, info in self._proxy_satellites.items()}
        return {dev: {**info, "room": self._live_room(dev)} for dev, info in known.items()}

    def push_audio_to_proxy(self, device_id: str, pcm: bytes, sample_rate: int):
        """Push a single PlayAudioCommand (full PCM, is_last=True) to the satellite's proxy."""
        cmd = pb.ProxyCommand(
            play_audio=pb.PlayAudioCommand(
                device_id=device_id,
                audio_pcm=pcm,
                sample_rate=sample_rate,
                is_last=True,
            )
        )
        for q in self._proxy_queues_for(device_id):
            q.put(cmd)

    def stream_audio_to_proxy(self, target: str, pcm: bytes, sample_rate: int,
                               chunk_size: int = 4800):
        """Slice PCM into chunks and push one PlayAudioCommand per chunk.

        target is the satellite device_id. Chunks arrive at the proxy in order;
        the proxy forwards each to the satellite immediately so playback can start
        before the full TTS response is sent.
        chunk_size=4800 ≈ 100ms @ 24kHz 16-bit mono.
        """
        if not pcm:
            return
        proxy_device_id = target
        queues = self._proxy_queues_for(target)
        if not queues:
            return
        offset = 0
        total = len(pcm)
        while offset < total:
            end = min(offset + chunk_size, total)
            chunk = pcm[offset:end]
            is_last = end >= total
            cmd = pb.ProxyCommand(
                play_audio=pb.PlayAudioCommand(
                    device_id=proxy_device_id,
                    audio_pcm=chunk,
                    sample_rate=sample_rate,
                    is_last=is_last,
                )
            )
            for q in queues:
                q.put(cmd)
            offset = end

    # ------------------------------------------------------------------
    # Public: push an event to all matching subscribers

    def publish_event(self, event: pb.HannahEvent):
        """Called by Hannah core when something notable happens."""
        with self._subs_lock:
            for sub in list(self._subscribers):
                sub.put(event)

    # ------------------------------------------------------------------
    # User Registry

    def GetUsers(self, request, _context):
        users = self._user_manager.users(include_inactive=request.include_inactive)
        return pb.GetUsersResponse(users=[_user_to_pb(u) for u in users])

    def GetUser(self, request, context):
        lookup = request.WhichOneof("lookup")
        match lookup:
            case "user_name":
                raw: User = self._user_manager.get_user_by_username(request.user_name)
            case "id":
                raw: User = self._user_manager.get_user_by_id(request.id)
            case "linked_account":
                la = request.linked_account
                raw: User = self._user_manager.get_user_by_linked_account(la.provider, la.external_id)
        if not raw:
            context.set_code(grpc.StatusCode.NOT_FOUND)
            context.set_details("User nicht gefunden.")
            return pb.UserResponse(found=False)

        return pb.UserResponse(found=True, user=_user_to_pb(raw))

    def LinkAccount(self, request, context):
        if request.service not in _KNOWN_PROVIDERS:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(f"Unbekannter Provider: {request.service}")
            return pb.StatusResponse(ok=False, message=f"Unbekannter Provider: {request.service}")

        user: User = self._user_manager.get_user_by_id(request.user_id)
        if not user:
            context.set_code(grpc.StatusCode.NOT_FOUND)
            context.set_details("User nicht gefunden.")
            return pb.StatusResponse(ok=False, message="User nicht gefunden.")

        outcome = self._link_account(user, request.service, request.account_id, request.provider_payload)
        if outcome == "linked_elsewhere":
            context.set_code(grpc.StatusCode.ALREADY_EXISTS)
            context.set_details("Account bereits mit einem anderen User verknüpft.")
            return pb.StatusResponse(ok=False, message="Account bereits mit einem anderen User verknüpft.")

        # A repeated link for the same (user, provider) is skipped but still reported as
        # success, since the desired end state (linked) already holds.
        if outcome == "already_linked":
            return pb.StatusResponse(ok=True, message="bereits verknüpft")
        return pb.StatusResponse(ok=True, message="verknüpft")

    def _link_account(self, user: User, service: str, account_id: str, provider_payload_json: str) -> str:
        """Verknüpft user mit account_id beim Dienst service. Gemeinsam genutzt von
        LinkAccount und dem Einlösen eines Link-Tokens (#334).

        → "linked" | "already_linked" (User hat schon ein Konto für den Dienst, bleibt
          unverändert) | "linked_elsewhere" (account_id gehört einem anderen User)
        """
        existing = self._user_manager.get_user_by_linked_account(service, account_id)
        if existing and existing.id != user.id:
            return "linked_elsewhere"

        # provider_payload arrives over the wire as a JSON-encoded string (proto has no
        # open-ended object type here); LinkedAccount.provider_payload is a __json_fields__
        # column that itself does its own json.dumps()/json.loads() on write/read, so we must
        # decode into a dict/None first — passing the raw string through double-encodes it,
        # and User Manager's _resident_link() then crashes on `payload.get(...)` at the next
        # boot because the decoded value is still a JSON string, not a dict.
        provider_payload = None
        if provider_payload_json:
            try:
                provider_payload = json.loads(provider_payload_json)
            except json.JSONDecodeError:
                log.warning(f"LinkAccount: provider_payload für user_id={user.id} ist kein gültiges JSON, ignoriert: {provider_payload_json!r}")

        # Prevent IntegrityError: (user_id, provider) is UNIQUE — no upsert/update.
        if user.get_linked_account(service):
            return "already_linked"

        user.link_account(service, account_id, provider_payload=provider_payload)
        return "linked"

    def CreateLinkToken(self, request, context):
        if request.service not in _KNOWN_PROVIDERS:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(f"Unbekannter Provider: {request.service}")
            return pb.CreateLinkTokenResponse(ok=False, message=f"Unbekannter Provider: {request.service}")

        user: User = self._user_manager.get_user_by_id(request.user_id)
        if not user:
            context.set_code(grpc.StatusCode.NOT_FOUND)
            context.set_details("User nicht gefunden.")
            return pb.CreateLinkTokenResponse(ok=False, message="User nicht gefunden.")

        channel = self._registry.get(KIND_CHANNEL, request.service)
        template = channel.link_url_template if channel else ""
        if not template:
            msg = f"Kein verknüpfbarer Adapter für {request.service} verbunden."
            context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
            context.set_details(msg)
            return pb.CreateLinkTokenResponse(ok=False, message=msg)

        entry = self._link_tokens.issue(user.id, request.service)
        return pb.CreateLinkTokenResponse(
            ok=True,
            message="ok",
            token=entry.token,
            link_url=template.replace("{token}", entry.token),
            expires_at=int(entry.expires_at),
        )

    def UnlinkAccount(self, request, context):
        user: User = self._user_manager.get_user_by_id(request.user_id)
        if not user:
            context.set_code(grpc.StatusCode.NOT_FOUND)
            context.set_details("User nicht gefunden.")
            return pb.StatusResponse(ok=False, message="User nicht gefunden.")

        if request.requestor_id:
            requestor = self._user_manager.get_user_by_id(request.requestor_id)
            requestor_trust = requestor.trust_level if requestor else 0
            if request.requestor_id != request.user_id and requestor_trust < 10:
                context.set_code(grpc.StatusCode.PERMISSION_DENIED)
                context.set_details("forbidden")
                return pb.StatusResponse(ok=False, message="forbidden")

        user.unlink_account(request.service)
        return pb.StatusResponse(ok=True, message="entfernt")

    def SetTrustLevel(self, request, context):
        user = self._user_manager.get_user_by_id(request.user_id)
        if not user:
            context.set_code(grpc.StatusCode.NOT_FOUND)
            context.set_details("User nicht gefunden.")
            return pb.StatusResponse(ok=False, message="User nicht gefunden.")
        
        user.trust_level = request.level
        user.save()
        msg = "aktualisiert" if user else f"User {request.user_id!r} nicht gefunden"
        return pb.StatusResponse(ok=(True if user else False), message=msg)

    def SetSystemMessages(self, request, _context):
        # user_id ist immer eindeutig (PRIMARY KEY), wird immer vom User aufgerufen, daher keine Unterscheidung zwischen get und get_or_404 nötig
        user: User = self._user_manager.get_user_by_id(request.user_id)
        user.system_messages = 1 if request.enabled else 0
        user.save()
        msg = "aktualisiert"
        return pb.StatusResponse(ok=True, message=msg)

    def SetAutomation(self, request, context):
        user: User = self._user_manager.get_user_by_id(request.user_id)
        if not user:
            context.set_code(grpc.StatusCode.NOT_FOUND)
            context.set_details("User nicht gefunden.")
            return pb.StatusResponse(ok=False, message="User nicht gefunden.")

        if request.enabled:
            user.enable_automation(request.automation)
        else:
            user.disable_automation(request.automation)

        self.push_automation_update(request.user_id, request.automation, request.enabled)
        return pb.StatusResponse(ok=True, message="aktualisiert")

    def Login(self, request, context):
        user: User = self._user_manager.login_user(request.username, request.password)
        if not user:
            context.set_code(grpc.StatusCode.UNAUTHENTICATED)
            context.set_details("Ungültige Zugangsdaten.")
            return pb.UserResponse(found=False)
        return pb.UserResponse(found=True, user=_user_to_pb(user))

    # ------------------------------------------------------------------
    # User-Verwaltung (Admin-UI, #27 Phase 6)

    def CreateUser(self, request, _context):
        try:
            user: User = self._user_manager.create_user(
                request.username, generate_password_hash(request.password),
                email=request.email, display_name=request.display_name or None,
                type=request.type or "roomie",
            )
        except ValueError as e:
            return pb.CreateUserResponse(ok=False, message=str(e))
        except sqlite3.IntegrityError:
            return pb.CreateUserResponse(ok=False, message="username oder email existiert bereits")
        return pb.CreateUserResponse(ok=True, id=user.id, message="created")

    def UpdateUser(self, request, context):
        user: User = self._user_manager.get_user_by_id(request.user_id)
        if not user:
            context.set_code(grpc.StatusCode.NOT_FOUND)
            context.set_details("User nicht gefunden.")
            return pb.StatusResponse(ok=False, message="User nicht gefunden.")
        if request.HasField("night_end"):
            night_end = request.night_end.strip()
            if night_end and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", night_end):
                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                context.set_details("night_end muss HH:MM oder leer sein.")
                return pb.StatusResponse(ok=False, message="night_end muss HH:MM oder leer sein.")
            user.night_end = night_end
        user.display_name = request.display_name.strip() or user.username
        user.email = request.email.strip() or user.email
        user.type = request.type or user.type
        user.is_active = 1 if request.is_active else 0
        if request.password:
            user.password_hash = generate_password_hash(request.password)
        user.save()
        return pb.StatusResponse(ok=True, message="updated")

    def DeleteUser(self, request, _context):
        ok = self._user_manager.delete_user(request.user_id)
        return pb.StatusResponse(ok=ok, message="deleted" if ok else "not found")

    def GetResidents(self, _request, _context):
        return pb.GetResidentsResponse(residents=[_resident_to_pb(r) for r in self._get_residents()])

    # ------------------------------------------------------------------
    # Control

    def _user_from_request(self, source_service: str, source_user_id: str) -> str:
        """Löst source_service + source_user_id via linked_accounts auf eine roomie_id auf."""
        if not source_service or not source_user_id:
            return ""
        user: User = self._user_manager.get_user_by_linked_account(source_service, source_user_id)

        if not user:
            return ""
        
        return user.id

    def SubmitText(self, request, _context):
        user_id = self._user_from_request(request.source_service, request.source_user_id)
        log.info(
            f"[grpc] SubmitText von {request.source_service}:{request.source_user_id}"
            f" (user={user_id or 'anonym'}) — {request.text!r}",
            extra=TRANSCRIPT,
        )
        # #220: source_service/source_user_id wurden bisher nur für _user_from_request()
        # gelesen und danach verworfen — jetzt zusätzlich als Activity-Log-Kanal durchgereicht.
        answer, intent_name = self._handle_text(
            request.text, user_id,
            channel_type=request.source_service or "grpc_text", channel_id=request.source_user_id,
        )
        return pb.SubmitTextResponse(answer=answer, intent_name=intent_name)

    def SubmitVoice(self, request, _context):
        user_id = self._user_from_request(request.source_service, request.source_user_id)
        log.info(
            f"[grpc] SubmitVoice von {request.source_service}:{request.source_user_id}"
            f" (user={user_id or 'anonym'}, {len(request.audio)} bytes)"
        )
        transcript, answer, intent_name, audio_ogg = self._handle_voice(
            request.audio, user_id,
            channel_type=request.source_service or "grpc_voice", channel_id=request.source_user_id,
        )
        return pb.SubmitVoiceResponse(
            transcript=transcript,
            answer=answer,
            intent_name=intent_name,
            audio_ogg=audio_ogg,
        )

    def Announce(self, request, _context):
        try:
            self._announce(request.device, request.text, room_id=request.room_id, user_id=request.user_id)
            return pb.StatusResponse(ok=True, message="gesendet")
        except Exception as e:
            log.error(f"[grpc] Announce fehlgeschlagen: {e}")
            return pb.StatusResponse(ok=False, message=str(e))

    def Notify(self, request, _context):
        if not self._notificate:
            return pb.StatusResponse(ok=False, message="notification not configured")
        try:
            severity = "direct" if request.direct else (request.severity or "notify")
            log.info(f"[grpc] Notify empfangen: severity={severity!r} text={request.text!r}")
            threading.Thread(
                target=self._notificate, args=(request.text, severity), daemon=True
            ).start()
            return pb.StatusResponse(ok=True, message="queued")
        except Exception as e:
            log.error(f"[grpc] Notify fehlgeschlagen: {e}")
            return pb.StatusResponse(ok=False, message=str(e))

    def GetSatellites(self, _request, _context):
        connected = self._get_satellites()
        db_sats = {s["device_id"]: s for s in self._get_db_satellites()}
        for device_id in connected:
            if device_id not in db_sats:
                self._upsert_satellite(device_id)
        result = []
        seen = set()
        for device_id, sat in db_sats.items():
            seen.add(device_id)
            info = connected.get(device_id)
            room_id = sat.get("room_id") or ""
            kwargs = dict(
                device_id=device_id,
                room=info.get("room", "") if info else "",
                address=info.get("addr", "") if info else "",
                display_name=sat.get("display_name") or "",
                room_id=room_id,
                room_display_name=sat.get("room_display_name") or "",
                last_seen=sat.get("last_seen") or "",
                connected=info is not None,
                room_mismatch=info is not None and info.get("room") != room_id,
                owner_user_id=sat.get("owner_user_id") or 0,
                owner_display_name=sat.get("owner_display_name") or "",
                firmware_version=sat.get("firmware_version") or "",
                update_available=bool(sat.get("update_available")),
                smalltalk_followup_listen=bool(sat.get("smalltalk_followup_listen")),
            )
            if sat.get("new_version"):
                kwargs["new_version"] = sat["new_version"]
            if sat.get("led_brightness") is not None:
                kwargs["led_brightness"] = sat["led_brightness"]
            result.append(pb.Satellite(**kwargs))
        for device_id, info in connected.items():
            if device_id not in seen:
                result.append(pb.Satellite(
                    device_id=device_id,
                    room=info.get("room", ""),
                    address=info.get("addr", ""),
                    connected=True,
                    room_mismatch=True,
                ))
        return pb.GetSatellitesResponse(satellites=result)

    def SetSatelliteRoom(self, request, _context):
        self._upsert_satellite(request.device_id)
        try:
            ok = self._set_satellite_room(request.device_id, request.room_id or None, requestor_id=request.requestor_id)
        except SatellitePermissionError:
            return pb.StatusResponse(ok=False, message="forbidden")
        if ok:
            connected = self._get_satellites().get(request.device_id)
            self.agent_satellite_update(
                request.device_id,
                request.room_id or "",
                connected.get("addr", "") if connected else "",
                connected is not None,
            )
        return pb.StatusResponse(ok=ok, message="set" if ok else "not found")

    def SetSatelliteDisplayName(self, request, _context):
        if not request.display_name:
            return pb.StatusResponse(ok=False, message="display_name required")
        self._upsert_satellite(request.device_id)
        try:
            ok = self._set_satellite_display_name(request.device_id, request.display_name, requestor_id=request.requestor_id)
        except SatellitePermissionError:
            return pb.StatusResponse(ok=False, message="forbidden")
        return pb.StatusResponse(ok=ok, message="set" if ok else "not found")

    def SetSatelliteOwner(self, request, _context):
        self._upsert_satellite(request.device_id)
        try:
            ok = self._set_satellite_owner(request.device_id, request.user_id or None, requestor_id=request.requestor_id)
        except SatellitePermissionError:
            return pb.StatusResponse(ok=False, message="forbidden")
        return pb.StatusResponse(ok=ok, message="set" if ok else "not found")

    def SetSatelliteSmalltalkFollowup(self, request, _context):
        self._upsert_satellite(request.device_id)
        try:
            ok = self._satellite_manager.set_satellite_smalltalk_followup(
                request.device_id, request.enabled, requestor_id=request.requestor_id,
            )
        except SatellitePermissionError:
            return pb.StatusResponse(ok=False, message="forbidden")
        return pb.StatusResponse(ok=ok, message="set" if ok else "not found")

    def SetSatelliteLedBrightness(self, request, _context):
        if not 0 <= request.percent <= 100:
            return pb.StatusResponse(ok=False, message="percent must be 0-100")
        self._upsert_satellite(request.device_id)
        try:
            ok = self._satellite_manager.set_satellite_led_brightness(
                request.device_id, request.percent, requestor_id=request.requestor_id,
            )
        except SatellitePermissionError:
            return pb.StatusResponse(ok=False, message="forbidden")
        if ok:
            self._on_led_brightness(request.device_id, request.percent)
        return pb.StatusResponse(ok=ok, message="set" if ok else "not found")

    def DeleteSatellite(self, request, _context):
        sat: Optional[Satellite] = self._satellite_manager.get_satellite(device_id=request.device_id)
        try:
            ok = self._satellite_manager.delete_satellite(request.device_id, requestor_id=request.requestor_id) if sat else False
        except SatellitePermissionError:
            return pb.StatusResponse(ok=False, message="forbidden")
        if ok:
            self.agent_satellite_deleted(device_id=sat.device_id, room=sat.room_id or "")
        return pb.StatusResponse(ok=ok, message="deleted" if ok else "not found")

    # ------------------------------------------------------------------
    # Rooms/Groups (Admin-UI, #27 Phase 1)

    def GetRooms(self, _request, _context):
        rooms = self._get_rooms()
        return pb.GetRoomsResponse(
            rooms=[pb.Room(room_id=r["room_id"], display_name=r["display_name"]) for r in rooms]
        )

    def GetGroups(self, _request, _context):
        groups = self._get_groups()
        return pb.GetGroupsResponse(groups=[
            pb.Group(
                group_id=g["group_id"],
                display_name=g["display_name"],
                satellites=[
                    pb.GroupSatellite(device_id=s["device_id"], display_name=s["display_name"], room_id=s["room_id"])
                    for s in g["satellites"]
                ],
            )
            for g in groups
        ])

    def CreateGroup(self, request, _context):
        ok = self._create_group(request.group_id, request.display_name)
        return pb.StatusResponse(ok=ok, message="created" if ok else "group_id existiert bereits")

    def UpdateGroup(self, request, _context):
        ok = self._update_group(request.group_id, request.display_name)
        return pb.StatusResponse(ok=ok, message="updated" if ok else "not found")

    def DeleteGroup(self, request, _context):
        ok = self._delete_group(request.group_id)
        return pb.StatusResponse(ok=ok, message="deleted" if ok else "not found")

    def SetGroupSatellites(self, request, _context):
        self._set_group_satellites(request.group_id, list(request.device_ids))
        return pb.StatusResponse(ok=True, message="set")

    # ------------------------------------------------------------------
    # Triggers (Admin-UI, #27 Phase 4; absorbierte vormals separate Routinen, #139)

    def GetTriggers(self, _request, _context):
        return pb.GetTriggersResponse(triggers=[_trigger_to_pb(t) for t in self._get_trigger_records()])

    def _parse_trigger_json(self, request):
        """Gibt (when, cancel_when, on_response, actions) zurück; wirft json.JSONDecodeError bei kaputtem Input."""
        when = json.loads(request.when_json) if request.when_json else {}
        cancel_when = json.loads(request.cancel_when_json) if request.cancel_when_json else None
        on_response = json.loads(request.on_response_json) if request.on_response_json else []
        actions = json.loads(request.actions_json) if request.actions_json else []
        return when, cancel_when, on_response, actions

    def CreateTrigger(self, request, _context):
        try:
            when, cancel_when, on_response, actions = self._parse_trigger_json(request)
        except json.JSONDecodeError as e:
            return pb.StatusResponse(ok=False, message=f"invalid JSON: {e}")
        target = request.target or "all"
        cooldown = request.cooldown if request.cooldown > 0 else 3600
        ok = self._create_trigger(request.id, when, cancel_when, on_response, actions, request.say, request.ask,
                                   request.rephrase, target, cooldown, request.delay)
        return pb.StatusResponse(ok=ok, message="created" if ok else "id existiert bereits")

    def UpdateTrigger(self, request, _context):
        try:
            when, cancel_when, on_response, actions = self._parse_trigger_json(request)
        except json.JSONDecodeError as e:
            return pb.StatusResponse(ok=False, message=f"invalid JSON: {e}")
        target = request.target or "all"
        cooldown = request.cooldown if request.cooldown > 0 else 3600
        ok = self._update_trigger(request.id, when, cancel_when, on_response, actions, request.say, request.ask,
                                   request.rephrase, target, cooldown, request.delay)
        return pb.StatusResponse(ok=ok, message="updated" if ok else "not found")

    def DeleteTrigger(self, request, _context):
        ok = self._delete_trigger(request.id)
        return pb.StatusResponse(ok=ok, message="deleted" if ok else "not found")

    # ------------------------------------------------------------------
    # Alarms (Wecker, #4)

    def GetAlarms(self, _request, _context):
        return pb.GetAlarmsResponse(alarms=[_alarm_to_pb(a) for a in self._get_alarm_records()])

    def CreateAlarm(self, request, _context):
        record = self._create_alarm(request.satellite_id, request.time, list(request.weekdays) or None,
                                     request.one_shot_date or None, request.user_id, request.label)
        if record is None:
            return pb.CreateAlarmResponse(ok=False, message="invalid alarm")
        return pb.CreateAlarmResponse(ok=True, id=record["id"], message="created")

    def UpdateAlarm(self, request, _context):
        ok = self._update_alarm(request.id, request.satellite_id, request.time, list(request.weekdays) or None,
                                 list(request.skip_dates), request.one_shot_date or None, request.enabled,
                                 request.label)
        return pb.StatusResponse(ok=ok, message="updated" if ok else "not found")

    def DeleteAlarm(self, request, _context):
        ok = self._delete_alarm(request.id)
        return pb.StatusResponse(ok=ok, message="deleted" if ok else "not found")

    # ------------------------------------------------------------------
    # Messages (passive Mailbox, dritter Notification-Typ neben Notify/Announce, #234)

    def CreateMessage(self, request, _context):
        # 0 = System/kein Reply-Target, gleiche Sentinel-Konvention wie filter_user_id (#237)
        record = self._create_message(
            request.user_id, request.content, request.source,
            sender_user_id=request.sender_user_id or None,
            reply_to_id=request.reply_to_id or None,
        )
        if record is None:
            return pb.StatusResponse(ok=False, message="invalid message")
        return pb.StatusResponse(ok=True, message="created")

    def ListMessages(self, request, _context):
        records = self._list_messages(request.requestor_id, request.filter_user_id)
        return pb.ListMessagesResponse(messages=[_message_to_pb(m) for m in records])

    def DeleteMessage(self, request, _context):
        ok = self._delete_message(request.requestor_id, request.id)
        return pb.StatusResponse(ok=ok, message="deleted" if ok else "not found")

    # ------------------------------------------------------------------
    # Settings (Admin-UI, #27 Phase 5)

    def GetSettings(self, _request, _context):
        return pb.GetSettingsResponse(
            categories=[_category_to_pb(c) for c in self._get_categories()],
            settings=[_setting_to_pb(s) for s in self._get_settings_records()],
        )

    def UpdateConfig(self, request, _context):
        for u in request.updates:
            try:
                value = json.loads(u.value)
            except json.JSONDecodeError as e:
                return pb.StatusResponse(ok=False, message=f"invalid JSON for setting {u.setting_id}: {e}")
            if not self._update_setting_value(u.setting_id, value):
                return pb.StatusResponse(ok=False, message=f"setting {u.setting_id} not found")
        return pb.StatusResponse(ok=True, message="updated")

    # ------------------------------------------------------------------
    # BLE Tags (Admin-UI, #115)

    def GetBleTags(self, _request, _context):
        return pb.GetBleTagsResponse(tags=[_ble_tag_to_pb(t) for t in self._get_ble_tag_records()])

    def CreateBleTag(self, request, _context):
        result = self._create_ble_tag(request.mac_address, request.label, request.user_id or None)
        if result is None:
            return pb.CreateBleTagResponse(ok=False, message="mac_address existiert bereits")
        return pb.CreateBleTagResponse(ok=True, id=result["id"], message="created")

    def UpdateBleTag(self, request, _context):
        ok = self._update_ble_tag(request.id, request.mac_address, request.label, request.user_id or None)
        return pb.StatusResponse(ok=ok, message="updated" if ok else "not found")

    def DeleteBleTag(self, request, _context):
        ok = self._delete_ble_tag(request.id)
        return pb.StatusResponse(ok=ok, message="deleted" if ok else "not found")

    # ------------------------------------------------------------------
    # Cars (Admin-UI, #115)

    def GetCars(self, _request, _context):
        return pb.GetCarsResponse(cars=[_car_config_to_pb(c) for c in self._get_car_records()])

    def CreateCar(self, request, _context):
        result = self._create_car(request.name, request.topic_prefix, request.home_address, list(request.owner_user_ids))
        if result is None:
            return pb.CreateCarResponse(ok=False, message="topic_prefix existiert bereits")
        return pb.CreateCarResponse(ok=True, id=result["id"], message="created")

    def UpdateCar(self, request, _context):
        ok = self._update_car(request.id, request.name, request.topic_prefix, request.home_address, list(request.owner_user_ids))
        return pb.StatusResponse(ok=ok, message="updated" if ok else "not found")

    def DeleteCar(self, request, _context):
        ok = self._delete_car(request.id)
        return pb.StatusResponse(ok=ok, message="deleted" if ok else "not found")

    # ------------------------------------------------------------------
    # Presence Sources (Admin-UI, hannah#294 — presence fusion)

    def GetPresenceSources(self, _request, _context):
        return pb.GetPresenceSourcesResponse(
            presence_sources=[_presence_source_to_pb(s) for s in self._get_presence_source_records()]
        )

    def CreatePresenceSource(self, request, _context):
        result = self._create_presence_source(
            request.user_id, request.source_type, request.reference,
            request.home_confidence, request.away_confidence, request.enabled,
        )
        if result is None:
            return pb.CreatePresenceSourceResponse(ok=False, message="konnte nicht angelegt werden")
        return pb.CreatePresenceSourceResponse(ok=True, id=result["id"], message="created")

    def UpdatePresenceSource(self, request, _context):
        ok = self._update_presence_source(
            request.id, request.user_id, request.source_type, request.reference,
            request.home_confidence, request.away_confidence, request.enabled,
        )
        return pb.StatusResponse(ok=ok, message="updated" if ok else "not found")

    def DeletePresenceSource(self, request, _context):
        ok = self._delete_presence_source(request.id)
        return pb.StatusResponse(ok=ok, message="deleted" if ok else "not found")

    def TriggerFirmwareUpdate(self, request, _context):
        device = request.device
        if not device:
            return pb.StatusResponse(ok=False, message="device required")
        self._on_trigger_firmware_update(device)
        return pb.StatusResponse(ok=True, message=f"OTA-OK gesendet an {device}")

    def TriggerSatelliteRestart(self, request, _context):
        device = request.device
        if not device:
            return pb.StatusResponse(ok=False, message="device required")
        self._on_trigger_satellite_restart(device)
        return pb.StatusResponse(ok=True, message=f"Neustart-Kommando gesendet an {device}")

    def GetDevices(self, _request, _context):
        # Geräte aus der typisierten Registry (Klasse + Slots mit Werten). Ist sie leer, ist die Liste
        # leer (#522). hannah.v1-Clients bekommen dieselbe Registry in State-Form (devices_response_v1).
        devices = self._get_typed_devices() if self._get_typed_devices else []
        return self._typed_devices_response(devices)

    def devices_response_v1(self):
        """GetDevices für hannah.v1-Clients (Telegram, WebUI, ...): die typisierte Registry, mit den
        Tabellen der Lib in die State-basierte Form übersetzt (#387). Ist die Registry leer, ist die
        Liste leer (#522)."""
        devices = self._get_typed_devices() if self._get_typed_devices else []
        return grpc_v1.with_v1_state_format(
            translate(self._typed_devices_response(devices), "v1", strict=False)
        )

    def _typed_devices_response(self, devices: list) -> "pb.GetDevicesResponse":
        try:
            room_names = {r["room_id"]: r["display_name"] for r in self._get_rooms()}
        except Exception as exc:
            log.warning(f"[grpc] GetDevices: Raumnamen nicht lesbar ({exc}), es gelten die Raum-IDs")
            room_names = {}
        by_room: dict[str, list] = {}
        for device in devices:
            by_room.setdefault(device.room, []).append(device)
        return pb.GetDevicesResponse(rooms=[
            pb.RoomInfo(
                key=room_id, name=room_names.get(room_id) or room_id,
                devices=[device_info_to_pb(d) for d in sorted(by_room[room_id], key=lambda d: d.name)],
            )
            for room_id in sorted(by_room)
        ])

    def _requester_trust(self, source_service: str, source_user_id: str):
        """(User, Trust-Level) des anfragenden Users wie bei SubmitText über linked_accounts (#366);
        ohne source_* (alter Client) oder unverknüpft = Gast."""
        user = None
        if source_service and source_user_id:
            user = self._user_manager.get_user_by_linked_account(source_service, source_user_id)
        return user, (user.trust_level if user else GUEST_TRUST_LEVEL)

    def control_device_state(
        self, device_id: str, state: str, value: str, source_service: str, source_user_id: str,
    ) -> tuple[bool, str]:
        """ControlDevice für beide Generationen: State-Key + Wert als String → (ok, Meldung)."""
        user, trust_level = self._requester_trust(source_service, source_user_id)
        log.info(
            f"[grpc] ControlDevice von {source_service}:{source_user_id}"
            f" (user={user.id if user else 'anonym'}, trust={trust_level}):"
            f" device={device_id!r} state={state!r} value={value!r}"
        )
        try:
            ok = self._control_device(device_id, state, value, trust_level)
        except TrustLevelDenied:
            return False, TRUST_DENIED_TEXT
        return ok, "OK" if ok else "Gerät oder State nicht gefunden"

    def ControlDevice(self, request, _context):
        # Slot-Steuerung von hannah.v2 gegen die typisierte Registry (#386). Kennt sie das Gerät
        # nicht, geht der Aufruf wie der eines v1-Clients durch control_device: die Lib übersetzt
        # Slot-ID + typisierten Wert in State-Key und String-Wert, IoBrokerClient.control_direct
        # löst sie wieder über dieselbe Registry auf.
        if self._control_slot is not None:
            user, trust_level = self._requester_trust(request.source_service, request.source_user_id)
            log.info(
                f"[grpc] ControlDevice von {request.source_service}:{request.source_user_id}"
                f" (user={user.id if user else 'anonym'}, trust={trust_level}):"
                f" device={request.device_id!r} slot={request.slot_id!r}"
            )
            try:
                result = self._control_slot(
                    request.device_id, request.slot_id, slot_value_from_pb(request.value), trust_level,
                )
            except TrustLevelDenied:
                return pb.StatusResponse(ok=False, message=TRUST_DENIED_TEXT)
            except ValueError as exc:
                return pb.StatusResponse(ok=False, message=f"Ungültiger Wert: {exc}")
            if result.found:
                if result.unreachable:
                    return pb.StatusResponse(ok=False, message="Gerät ist gerade nicht erreichbar")
                return pb.StatusResponse(
                    ok=result.sent,
                    message="OK" if result.sent else "Slot nicht schreibbar oder kein Adapter verbunden",
                )
        legacy = translate(request, "v1")
        ok, message = self.control_device_state(
            legacy.device_id, legacy.state, legacy.value, legacy.source_service, legacy.source_user_id,
        )
        return pb.StatusResponse(ok=ok, message=message)

    # ------------------------------------------------------------------
    # Car

    def GetCarState(self, _request, _context):
        cars = self._get_all_cars()
        if cars:
            state, home = cars[0]
            if state is not None and state.available:
                return pb.CarStateResponse(available=True, state=_car_to_pb(state, home))
        return pb.CarStateResponse(available=False)

    def GetAllCarStates(self, _request, _context):
        protos = [
            _car_to_pb(state, home)
            for state, home in self._get_all_cars()
            if state is not None and state.available
        ]
        return pb.GetAllCarStatesResponse(states=protos)

    # ------------------------------------------------------------------
    # Event stream

    def SubscribeEvents(self, request, context):
        sub = _Subscriber(list(request.event_types))
        with self._subs_lock:
            self._subscribers.append(sub)
        log.info(f"[grpc] Neuer Event-Subscriber (filter={list(request.event_types) or 'alle'})")

        try:
            while context.is_active():
                result = sub.get(timeout=1.0)
                if result is None:
                    break           # sentinel: server closed the stream
                if result is queue.Empty:
                    continue        # timeout, check context.is_active() again
                yield result
        finally:
            with self._subs_lock:
                if sub in self._subscribers:
                    self._subscribers.remove(sub)
            log.info("[grpc] Event-Subscriber getrennt")

    # ------------------------------------------------------------------
    # Satellite Proxy

    def RegisterProxy(self, request_iterator, context):
        """
        Bidirectional stream: proxy → heartbeats, Hannah → ProxyCommand.

        A proxy whose heartbeat carries a UDP address replaces Hannah's UDP server: it is
        disabled while at least one such proxy is connected. A proxy without a UDP address
        leaves UDP server and discovery alone.
        """
        stream = _ProxyStream(_caller_of(context))
        q = stream.q
        with self._proxy_lock:
            self._proxy_streams.append(stream)
            # The same instance reconnected within the grace period: keep its satellites
            timer = self._proxy_gone_timers.pop(stream.instance, None)
            if timer is not None:
                timer.cancel()

        proxy_id = "unknown"

        def _drain():
            nonlocal proxy_id
            discovery_published = False
            acknowledged = False
            try:
                for hb in request_iterator:
                    proxy_id = hb.proxy_id
                    log.debug(f"[grpc] Heartbeat von Proxy '{proxy_id}'")
                    if hb.udp_host and hb.udp_port and not stream.serves_udp:
                        self._proxy_takes_over_udp(stream)
                    if not acknowledged:
                        q.put(pb.ProxyCommand(ack=pb.ProxyAck(
                            udp_disabled=stream.serves_udp,
                            message="UDP-Server gestoppt" if stream.serves_udp else "UDP-Server unverändert",
                        )))
                        acknowledged = True
                    # Der Proxy leitet keine Einzel-Heartbeats pro Satellit weiter (nur
                    # einen Stream-Heartbeat für die ganze Verbindung) — bei jedem davon
                    # last_seen für alle aktuell bekannten Proxy-Satelliten mitziehen,
                    # sonst friert er nach der ersten Registrierung für immer ein.
                    # Zusätzlich auch an den Adapter pushen (#185) — GetSatellites liefert
                    # last_seen nur einmalig beim Connect, ohne diesen Push friert es dort
                    # analog ein. Bewusst über den bestehenden agent_satellite_update-Kanal
                    # statt eines neuen Proto-Felds: der Push selbst ist bereits das
                    # "gesehen"-Signal, der Adapter stempelt seine eigene Ankunftszeit.
                    self._push_satellite_states()
                    if not discovery_published and hb.udp_host and hb.udp_port:
                        log.info(
                            f"[grpc] Proxy-Discovery: {hb.udp_host}:{hb.udp_port}"
                            f" → hannah/server wird aktualisiert"
                        )
                        self._on_proxy_discovery(hb.udp_host, hb.udp_port)
                        discovery_published = True
            except Exception as e:
                log.debug(f"[grpc] Proxy-Drain beendet: {e}")
            finally:
                q.put(None)  # signal EOF to yield loop

        drain_thread = threading.Thread(target=_drain, daemon=True, name="proxy-drain")
        drain_thread.start()

        try:
            while context.is_active():
                try:
                    cmd = q.get(timeout=1.0)
                except queue.Empty:
                    continue
                if cmd is None:
                    break  # stream ended
                yield cmd
        finally:
            drain_thread.join(timeout=2)
            self._proxy_stream_closed(stream)
            log.info(f"[grpc] Proxy '{proxy_id}' getrennt")

    def _proxy_takes_over_udp(self, stream: _ProxyStream):
        with self._proxy_lock:
            if stream not in self._proxy_streams:
                return
            is_first = not any(st.serves_udp for st in self._proxy_streams)
            stream.serves_udp = True
            # A proxy reconnected within the grace period — cancel the pending
            # UDP/discovery revert so it never fires.
            if self._proxy_revert_timer is not None:
                self._proxy_revert_timer.cancel()
                self._proxy_revert_timer = None
        if is_first:
            log.info("[grpc] Erster Proxy mit UDP verbunden — UDP-Server wird deaktiviert")
            self._disable_udp()

    def _proxy_stream_closed(self, stream: _ProxyStream):
        with self._proxy_lock:
            if stream not in self._proxy_streams:
                return
            self._proxy_streams.remove(stream)
            revert = stream.serves_udp and not any(st.serves_udp for st in self._proxy_streams)
            if revert:
                self._proxy_revert_timer = threading.Timer(
                    _PROXY_REVERT_GRACE_SECONDS, self._revert_proxy_state
                )
                self._proxy_revert_timer.daemon = True
                self._proxy_revert_timer.start()
            if stream.instance and not any(st.instance == stream.instance for st in self._proxy_streams):
                timer = threading.Timer(
                    _PROXY_REVERT_GRACE_SECONDS, self._drop_orphaned_satellites, args=(stream.instance,)
                )
                timer.daemon = True
                self._proxy_gone_timers[stream.instance] = timer
                timer.start()
        if revert:
            log.info(
                f"[grpc] Kein Proxy mit UDP mehr verbunden — UDP-Server + Discovery werden in "
                f"{_PROXY_REVERT_GRACE_SECONDS}s wiederhergestellt, falls kein Proxy zurückkehrt"
            )

    def _remove_orphaned_satellites(self, instance: Optional[str] = None) -> list[str]:
        """Forgets the satellites whose proxy is no longer connected, optionally only those of
        one instance. Satellites of a proxy without caller metadata have no known owner and are
        only dropped once no proxy at all is connected."""
        with self._proxy_lock:
            connected = {st.instance for st in self._proxy_streams}
            any_stream = bool(self._proxy_streams)
        with self._proxy_sat_lock:
            gone = []
            for device in set(self._proxy_satellites) | set(self._satellite_proxy):
                owner = self._satellite_proxy.get(device)
                if instance is not None and owner != instance:
                    continue
                if owner in connected if owner else any_stream:
                    continue
                self._proxy_satellites.pop(device, None)
                self._satellite_proxy.pop(device, None)
                gone.append(device)
        return gone

    def _drop_orphaned_satellites(self, instance: str):
        """Fired after the grace period once a proxy instance has not come back."""
        with self._proxy_lock:
            self._proxy_gone_timers.pop(instance, None)
        gone = self._remove_orphaned_satellites(instance)
        if not gone:
            return
        log.info(f"[grpc] Proxy kam nicht zurück, Satelliten offline: {', '.join(sorted(gone))}")
        if self._on_satellite_change:
            self._on_satellite_change(self.proxy_satellites())
        self._push_satellite_states()

    def _push_satellite_states(self):
        """Pushes the actual state of every known satellite to the adapter (#422): online for
        the ones connected via the Proxy, offline for all others that have a room.

        Runs on every Proxy heartbeat and is the safety net behind the one-shot events
        (NotifySatelliteRegistered/Gone). The adapter only changes `online` on an incoming
        push, so a lost or overtaken offline event would leave a failed satellite online in
        ioBroker for good. Every cycle therefore states the whole truth again, so ioBroker
        corrects itself within one heartbeat, whichever event got lost.

        The state is only read after the database accesses and the pushes happen under the
        same lock: a NotifySatelliteGone arriving during this cycle either lands before the
        read (the satellite is pushed offline) or after the pushes (its own offline push
        follows). It can no longer be overtaken by an online push from a stale copy."""
        with self._proxy_sat_lock:
            connected_ids = list(self._proxy_satellites)
        for device_id in connected_ids:
            self._upsert_satellite(device_id)
        db_sats = {s["device_id"]: s for s in self._get_db_satellites()}
        # The room is the current DB assignment, read with the other database accesses (#519): the
        # one stored at registration would push the old room back to the adapter after a room change.
        live_rooms = {device_id: self._live_room(device_id) for device_id in connected_ids}

        with self._proxy_sat_lock:
            connected = dict(self._proxy_satellites)
            for device_id, info in connected.items():
                display_name = db_sats.get(device_id, {}).get("display_name") or ""
                self.agent_satellite_update(
                    device_id, live_rooms.get(device_id, info.get("room", "")), info.get("addr", ""), True,
                    display_name=display_name,
                )
            for device_id, sat in db_sats.items():
                room_id = sat.get("room_id") or ""
                if device_id in connected or not room_id:
                    # Without a room the adapter has nowhere to put the satellite
                    continue
                self.agent_satellite_update(
                    device_id, room_id, "", False,
                    display_name=sat.get("display_name") or "",
                )

    def _revert_proxy_state(self):
        """Fired after the grace period once no proxy with UDP has reconnected — restores
        Hannah's own UDP server + MQTT discovery (#140)."""
        with self._proxy_lock:
            still_none = not any(st.serves_udp for st in self._proxy_streams)
            self._proxy_revert_timer = None
        if not still_none:
            return
        log.info("[grpc] Grace-Period abgelaufen, kein Proxy zurück — UDP-Server + Discovery werden wiederhergestellt")
        self._enable_udp()
        self._on_proxy_discovery(None, 0)  # None → Restore Hannah's own address
        if self._on_satellite_change:
            self._remove_orphaned_satellites()
            threading.Thread(
                target=self._on_satellite_change, args=(self.proxy_satellites(),), daemon=True
            ).start()

    def _claim_satellite(self, device: str, context):
        """Remembers which proxy instance reported the satellite."""
        caller = _caller_of(context)
        instance = caller.instance_id if caller else ""
        with self._proxy_sat_lock:
            previous = self._satellite_proxy.get(device)
            if instance:
                self._satellite_proxy[device] = instance
            else:
                self._satellite_proxy.pop(device, None)
        if instance and instance != previous:
            log.info(
                f"[grpc] Satellit '{device}' läuft über {caller.component} {caller.version}"
                f" (Host {caller.host or '?'}, Instanz {instance[:8]})"
            )

    def SubmitSatelliteAudio(self, request, context):
        if self._handle_satellite_audio is None:
            context.set_code(grpc.StatusCode.UNIMPLEMENTED)
            context.set_details("handle_satellite_audio not configured")
            return pb.SubmitSatelliteAudioResponse()

        if request.device_id:
            self._claim_satellite(request.device_id, context)
        with self._proxy_sat_lock:
            known = self._proxy_satellites.get(request.device_id)
        room_id = self._live_room(request.device_id)
        log.info(
            f"[grpc] SubmitSatelliteAudio: device={request.device_id!r}"
            f" room={room_id!r} bytes={len(request.audio_pcm)}"
        )
        if self._on_satellite_change and request.device_id and known is None:
            with self._proxy_sat_lock:
                self._proxy_satellites[request.device_id] = {"room": room_id, "addr": ""}
            snapshot = self.proxy_satellites()
            threading.Thread(
                target=self._on_satellite_change, args=(snapshot,), daemon=True
            ).start()
        if self.is_captured(request.device_id):
            self.push_capture_audio(
                request.device_id, request.audio_pcm,
                request.sample_rate or 16000, end_of_utterance=True,
            )
            log.debug(f"[grpc/capture] Audio von '{request.device_id}' weitergeleitet ({len(request.audio_pcm)} Bytes)")
            return pb.SubmitSatelliteAudioResponse()

        transcript, answer, intent_name, tts_pcm, sample_rate = self._handle_satellite_audio(
            request.device_id,
            request.audio_pcm,
        )
        return pb.SubmitSatelliteAudioResponse(
            transcript=transcript,
            answer=answer,
            intent_name=intent_name,
            audio_pcm=tts_pcm,
            sample_rate=sample_rate,
        )

    def ProvisionSatellite(self, request, _context):
        """Adapter pre-registriert einen Satelliten vor dem WebFlash."""
        ok = self._provision_satellite(request.seed, request.display_name, request.room_id or None)
        return pb.StatusResponse(ok=ok, message="provisioned" if ok else "failed")

    def NotifySatelliteRegistered(self, request, _context):
        """Proxy meldet: Satellit hat sich via UDP registriert."""
        device, address = request.device_id, request.address
        self._upsert_satellite(device)

        paired = False
        if request.seed:
            paired = self._pair_satellite(device, request.seed)
            if paired:
                log.info("Satellite %s paired", device)
            else:
                # Seed nicht (mehr) in der DB — meist kein echter Fehler: die
                # "paired"-Bestätigung an den Satelliten läuft über ein einzelnes,
                # unbestätigtes UDP-Paket (Proxy → Satellit, s. SendPaired()); geht
                # das verloren, löscht der Satellit seinen lokal gespeicherten Seed
                # nie und schickt ihn bei jedem künftigen Neustart erneut mit, obwohl
                # die eigentliche Pairing bereits (beim allerersten Mal) erfolgreich
                # war und die device_id längst korrekt verknüpft ist. Ohne diese
                # Unterscheidung loggt das bei jedem Neustart fälschlich eine
                # WARNING, obwohl der Satellit ganz normal funktioniert (Refs
                # #222-Nebenfund, 2026-08-11). already_paired treat als Erfolg,
                # damit der Proxy die (jetzt verspätete) Bestätigung sendet und der
                # Satellit seinen alten Seed endlich los wird (self-healing).
                # get_satellite() findet jetzt immer eine Zeile (self._upsert_satellite()
                # oben legt sie notfalls an) — das eigentliche Signal ist paired_at, das
                # ausschließlich pair_satellite() bei erfolgreichem Pairing setzt.
                sat = self._satellite_manager.get_satellite(device)
                already_paired = bool(sat and sat.paired_at)
                if already_paired:
                    log.info("Satellite %s: seed already consumed, satellite already paired — resending confirmation", device)
                    paired = True
                else:
                    log.warning("Satellite %s: seed not found, proceeding without pairing", device)

        self._claim_satellite(device, _context)
        room_id = self._resolve_satellite_room(device) or ""
        if not room_id:
            log.warning(f"[grpc] Satellit '{device}' hat keinen Raum in RoomManager — nicht an Adapter weitergeleitet")
            return pb.StatusResponse(ok=True, message="registered without room")
        with self._proxy_sat_lock:
            self._proxy_satellites[device] = {"room": room_id, "addr": address}
        snapshot = self.proxy_satellites()
        log.info(f"[grpc] Satellit registriert via Proxy: '{device}' (Raum: '{room_id}')")
        if self._on_satellite_change:
            threading.Thread(
                target=self._on_satellite_change, args=(snapshot,), daemon=True
            ).start()
        return pb.StatusResponse(ok=True, message="paired" if paired else "registered")

    def NotifySatelliteGone(self, request, _context):
        """Proxy meldet: Satellit hat sich abgemeldet."""
        device = request.device_id
        caller = _caller_of(_context)
        instance = caller.instance_id if caller else ""
        with self._proxy_sat_lock:
            owner = self._satellite_proxy.get(device)
            if owner and instance and owner != instance:
                log.info(f"[grpc] Abmeldung von '{device}' ignoriert: läuft inzwischen über einen anderen Proxy")
                return pb.StatusResponse(ok=True, message="ignored")
            self._proxy_satellites.pop(device, None)
            self._satellite_proxy.pop(device, None)
        snapshot = self.proxy_satellites()
        log.info(f"[grpc] Satellit abgemeldet via Proxy: '{device}'")
        if self._on_satellite_change:
            threading.Thread(
                target=self._on_satellite_change, args=(snapshot,), daemon=True
            ).start()
        return pb.StatusResponse(ok=True, message="gone")

    # ------------------------------------------------------------------
    # ioBroker Adapter

    def agent_connected(self) -> bool:
        """True if at least one adapter stream is active."""
        with self._agent_lock:
            return len(self._agent_sessions) > 0

    def agent_set_state(self, state_id: str, value: str) -> bool:
        """Push SetState command to all connected adapters. Returns True if at least one is active."""
        cmd = pb.AgentCommand(set_state=pb.AgentSetState(state_id=state_id, value=value))
        with self._agent_lock:
            for session in self._agent_sessions:
                session.put(cmd)
            return len(self._agent_sessions) > 0

    def agent_set_slot(self, device_id: str, slot_id: str, value: "pb.SlotValue") -> bool:
        """Push SetSlot to the connected hannah.v2 adapters (#386). A hannah.v1 adapter doesn't
        know typed devices, it is addressed with SetState. Returns True if at least one v2
        adapter is connected."""
        cmd = pb.AgentCommand(set_slot=pb.SetSlot(device_id=device_id, slot_id=slot_id, value=value))
        with self._agent_lock:
            targets = [session for session in self._agent_sessions if session.generation == "v2"]
            for session in targets:
                session.put(cmd)
            return len(targets) > 0

    def agent_watch_more(self, state_ids: list[str]) -> bool:
        """Push WatchMore request to all connected adapters."""
        cmd = pb.AgentCommand(watch_more=pb.AgentWatchMore(state_ids=state_ids))
        with self._agent_lock:
            for session in self._agent_sessions:
                session.put(cmd)
            return len(self._agent_sessions) > 0

    def agent_set_resident(
        self, resident_id: str, presence_state: int, resident_type: pb.ResidentType,
        action: int = pb.RESIDENT_PRESENCE_ACTION_UNSPECIFIED,
    ) -> bool:
        """Push SetResident command to all connected adapters.
        action (hannah-proto#7/hannah#309): single-flag write, the only form hannah.v2 has.
        presence_state is the legacy absolute value, it only reaches hannah.v1 adapters
        (older ones don't understand action and ignore it entirely)."""
        cmd = pb.AgentCommand(set_resident=pb.AgentSetResident(
            resident_id=resident_id,
            type=resident_type,
            action=action,
        ))
        with self._agent_lock:
            for session in self._agent_sessions:
                session.put(cmd, presence_state=presence_state)
            return len(self._agent_sessions) > 0

    def agent_set_resident_mood(self, resident_id: str, mood: int, resident_type: pb.ResidentType) -> bool:
        """Push SetResidentMood command to all connected adapters."""
        cmd = pb.AgentCommand(set_resident_mood=pb.AgentSetResidentMood(
            resident_id=resident_id,
            mood=mood,
            type=resident_type,
        ))
        with self._agent_lock:
            for session in self._agent_sessions:
                session.put(cmd)
            return len(self._agent_sessions) > 0

    def get_proxy_device_id(self, key: str) -> str:
        """Returns the device_id for a proxy satellite key (which IS the device_id now)."""
        return key

    def agent_satellite_update(self, device_id: str, room: str, address: str, online: bool,
                               volume: int = None, mute: bool = None, dnd: bool = None,
                               display_name: str = "", led_brightness: int = None) -> bool:
        """Push a satellite online/offline or state update to all connected adapters."""
        kwargs = dict(device_id=device_id, room=room, address=address, online=online)
        if volume is not None:
            kwargs["volume"] = volume
        if mute is not None:
            kwargs["mute"] = mute
        if dnd is not None:
            kwargs["dnd"] = dnd
        if led_brightness is not None:
            kwargs["led_brightness"] = led_brightness
        if display_name:
            kwargs["display_name"] = display_name
        cmd = pb.AgentCommand(satellite_update=pb.AgentSatelliteUpdate(**kwargs))
        with self._agent_lock:
            for session in self._agent_sessions:
                session.put(cmd)
            return len(self._agent_sessions) > 0

    def agent_firmware_event(self, device: str, version: str, update_available: bool = False) -> bool:
        """Push a firmware version update to all connected adapters."""
        cmd = pb.AgentCommand(firmware_event=pb.AgentFirmwareEvent(
            device=device, version=version, update_available=update_available,
        ))
        with self._agent_lock:
            for session in self._agent_sessions:
                session.put(cmd)
            return len(self._agent_sessions) > 0

    def agent_ble_update(self, label: str, mac: str, room: str, satellite: str, rssi: int) -> bool:
        """Push a BLE tag location update to all connected adapters."""
        cmd = pb.AgentCommand(ble_update=pb.AgentBleUpdate(
            label=label, mac=mac, room=room or "", satellite=satellite or "", rssi=rssi,
        ))
        with self._agent_lock:
            for session in self._agent_sessions:
                session.put(cmd)
            return len(self._agent_sessions) > 0

    def agent_sensor_update(self, device: str, temperature: float, pressure: float,
                            humidity: float, iaq: float = 0.0, iaq_accuracy: int = 0,
                            co2_equiv: float = 0.0, voc_equiv: float = 0.0) -> bool:
        """Push a satellite sensor reading to all connected adapters."""
        cmd = pb.AgentCommand(sensor_update=pb.AgentSensorUpdate(
            device=device,
            temperature=temperature,
            pressure=pressure,
            humidity=humidity,
            iaq=iaq,
            iaq_accuracy=iaq_accuracy,
            co2_equiv=co2_equiv,
            voc_equiv=voc_equiv,
        ))
        with self._agent_lock:
            n = len(self._agent_sessions)
            for session in self._agent_sessions:
                session.put(cmd)
            log.debug(f"agent_sensor_update({device}): pushed to {n} adapter(s)")
            return n > 0

    def agent_satellite_deleted(self, device_id: str, room: str) -> bool:
        """Push a satellite-deleted command to all connected adapters."""
        cmd = pb.AgentCommand(satellite_deleted=pb.AgentSatelliteDeleted(device_id=device_id, room=room))
        with self._agent_lock:
            for session in self._agent_sessions:
                session.put(cmd)
            return len(self._agent_sessions) > 0

    def agent_resident_answered(self, correlation_id: str, answer: str) -> bool:
        """Push AgentResidentAnswered to all connected adapters."""
        cmd = pb.AgentCommand(resident_answered=pb.AgentResidentAnswered(
            correlation_id=correlation_id,
            answer=answer,
        ))
        with self._agent_lock:
            for session in self._agent_sessions:
                session.put(cmd)
            return len(self._agent_sessions) > 0

    # ------------------------------------------------------------------
    # Timer Service (called from main.py)

    def timer_connected(self) -> bool:
        """True if the Timer Service stream is currently active."""
        with self._timer_lock:
            return self._timer_queue is not None

    def timer_send_ready(self) -> bool:
        """Send TimerReady to the connected Timer Service. No-op if not connected."""
        with self._timer_lock:
            if self._timer_queue is None:
                return False
            self._timer_queue.put(pb.TimerCommand(ready=pb.TimerReady()))
        log.info("[grpc] TimerReady gesendet")
        return True

    def timer_create(self, timer_id: str, label: str, fire_at: int,
                     metadata: Optional[dict] = None) -> bool:
        """Send TimerCreate to the Timer Service. Returns False if not connected.
        metadata is opaque to the Timer Service — it's echoed back verbatim on
        TimerFired/TimerListResponse (e.g. "room", "roomie_id", "trigger_id")."""
        cmd = pb.TimerCommand(create=pb.TimerCreate(
            timer_id=timer_id, label=label, fire_at=fire_at, metadata=metadata or {},
        ))
        with self._timer_lock:
            if self._timer_queue is None:
                return False
            self._timer_queue.put(cmd)
        return True

    def timer_cancel(self, timer_id: str) -> bool:
        """Send TimerCancel to the Timer Service. Returns False if not connected."""
        cmd = pb.TimerCommand(cancel=pb.TimerCancel(timer_id=timer_id))
        with self._timer_lock:
            if self._timer_queue is None:
                return False
            self._timer_queue.put(cmd)
        if self._on_timer_cancelled:
            self._on_timer_cancelled(timer_id)
        return True

    def timer_list_request(self) -> bool:
        """Send TimerListRequest to the Timer Service. Returns False if not connected."""
        cmd = pb.TimerCommand(list=pb.TimerListRequest())
        with self._timer_lock:
            if self._timer_queue is None:
                return False
            self._timer_queue.put(cmd)
        return True
    
    def _request_timer_list(self, timeout: float = 5.0) -> Optional[list]:
        """Sends TimerListRequest and blocks for the matching TimerListResponse.

        Bridges the async TimerConnect stream (Timer Service pushes TimerListResponse
        whenever it feels like it) to a synchronous unary caller. Returns None if no
        Timer Service is connected or the response didn't arrive within timeout.
        """
        waiter: queue.Queue = queue.Queue(maxsize=1)
        with self._timer_lock:
            if self._timer_queue is None:
                return None
            self._timer_list_waiters.append(waiter)
        if not self.timer_list_request():
            with self._timer_lock:
                if waiter in self._timer_list_waiters:
                    self._timer_list_waiters.remove(waiter)
            return None
        try:
            return waiter.get(timeout=timeout)
        except queue.Empty:
            with self._timer_lock:
                if waiter in self._timer_list_waiters:
                    self._timer_list_waiters.remove(waiter)
            return None

    # ------------------------------------------------------------------
    # Timer Admin (unary RPCs, independent of the TimerConnect stream — #97)

    def GetTimers(self, request, _context):
        """Returns the requesting user's active timers from the Timer Service."""
        timers = self._request_timer_list()
        if timers is None:
            return pb.GetTimersResponse(timers=[])
        now = int(time.time())
        result = []
        for t in timers:
            if t.metadata.get("user_id") != str(request.user_id):
                continue
            result.append(pb.Timer(
                timer_id=t.timer_id,
                label=t.label,
                seconds=max(0, t.fire_at - now),
                room_id=t.metadata.get("room", ""),
                user_id=request.user_id,
            ))
        return pb.GetTimersResponse(timers=result)

    def DeleteTimer(self, request, _context):
        """Cancels a timer via the Timer Service.

        requestor_id is accepted but not yet enforced against the timer's owner —
        ownership policy is still undecided (#97), so any connected caller can
        currently cancel any timer_id.
        """
        ok = self.timer_cancel(request.timer_id)
        return pb.StatusResponse(ok=ok, message="" if ok else "Timer Service nicht verbunden")

    def AgentConnect(self, request_iterator, context):
        """Bidirektionaler Stream zum ioBroker-Adapter (hannah.v2), siehe run_agent_stream()."""
        yield from self.run_agent_stream(request_iterator, context, _V2AgentSession())

    def run_agent_stream(self, request_iterator, context, session):
        """
        Bidirektionaler Stream: Adapter → State-/Geräte-Updates, Hannah → Geräte-Befehle.

        Der Adapter sendet AgentMessage-Frames (state_update / resident_update /
        text_command / Geräte-Nachrichten); Hannah antwortet mit AgentCommand-Frames
        (set_state / watch_more / ...). Beim Disconnect werden alle gepufferten Befehle
        verworfen.

        Gemeinsam für beide Generationen: `session` (v2-Adapter oder v1-Adapter aus
        grpc_v1) kapselt die Wire-Form. Sie liefert pro eingehender Nachricht
        (Payload-Name, Payload als hannah.v2) und nimmt Befehle als hannah.v2 entgegen.
        Die State-basierten Geräte-Nachrichten eines v1-Adapters heißen `legacy_*`.
        """
        with self._agent_lock:
            self._agent_sessions.append(session)
        log.info(f"[grpc] ioBroker-Adapter connected (hannah.{session.generation})")

        if self._on_agent_connect:
            try:
                self._on_agent_connect()
            except Exception as e:
                log.warning(f"[grpc] on_agent_connect Fehler: {e}")

        def _drain():
            try:
                for msg in request_iterator:
                    which, payload = session.decode(msg)
                    if which == "state_update" and payload.initial:
                        # Startwert auf AgentWatchMore: nur den Trigger-Cache vorbelegen, keine Transition
                        if self._on_agent_state_initial:
                            self._on_agent_state_initial(payload.state_id, payload.value)
                    elif which == "state_update" and self._on_agent_state:
                        self._on_agent_state(payload.state_id, payload.value, payload.ack, payload.ts, "")
                    elif which == "legacy_state_update" and self._on_agent_state:
                        # hannah.v1: State-Update mit canonical_key (Live-Updates der Geräte-States)
                        self._on_agent_state(payload.state_id, payload.value, payload.ack, payload.ts, payload.canonical_key)
                    elif which == "resident_update" and self._on_agent_resident:
                        r = payload
                        self._on_agent_resident(
                            r.roomie_id,
                            r.name if r.HasField("name") else None,
                            r.presence_state if r.HasField("presence_state") else None,
                            r.type,
                            r.mood_level if r.HasField("mood_level") else None,
                        )

                    elif which == "text_command" and self._on_agent_text_command:
                        answer, intent = self._on_agent_text_command(payload.text)
                        session.put(pb.AgentCommand(text_answer=pb.AgentTextAnswer(
                            text=answer, intent=intent,
                        )))
                    elif which == "satellite_control" and self._on_agent_satellite_control:
                        sc = payload
                        ctrl = sc.WhichOneof("control")
                        if ctrl:
                            self._on_agent_satellite_control(
                                sc.room, ctrl, getattr(sc, ctrl),
                                device_id=sc.device_id or "",
                            )
                    elif which == "legacy_snapshot" and self._on_agent_device_snapshot:
                        self._on_agent_device_snapshot(payload.devices)
                    elif which in ("typed_snapshot", "slot_update", "device_availability"):
                        self._on_agent_typed_device_message(which, payload)
                    elif which == "send_residents" and self._on_agent_send_residents:
                        self._on_agent_send_residents(payload.residents)
                    elif which == "send_rooms" and self._on_agent_room_snapshot:
                        self._on_agent_room_snapshot(payload.rooms)
                    elif which == "weather_update" and self._on_weather_update:
                        self._on_weather_update(payload)
                    elif which == "ask_resident" and self._on_agent_ask_resident:
                        ar = payload
                        threading.Thread(
                            target=self._on_agent_ask_resident,
                            args=(ar.correlation_id, ar.room, ar.question),
                            daemon=True, name="agent-ask",
                        ).start()
                    else:
                        log.warning(f"[grpc] Unrecognized AgentMessage payload: {which}")

                    # #367: erst nach der Verarbeitung acken — was nicht als unbekannt
                    # gemeldet wird, ist damit auch ausgewertet (hannah-proto#16).
                    if msg.HasField("ack_id"):
                        session.put(pb.AgentCommand(ack=_agent_ack(msg)))

            except Exception as e:
                log.debug(f"[grpc] Adapter drain ended: {e}")
                log.debug(f"[grpc] Adapter drain ended: {e}", exc_info=True)
            finally:
                session.close()

        drain_thread = threading.Thread(target=_drain, daemon=True, name="agent-drain")
        drain_thread.start()

        try:
            while context.is_active():
                try:
                    cmd = session.get(timeout=1.0)
                except queue.Empty:
                    continue
                if cmd is None:
                    break
                yield cmd
        finally:
            drain_thread.join(timeout=2)
            with self._agent_lock:
                if session in self._agent_sessions:
                    self._agent_sessions.remove(session)
            log.info(f"[grpc] ioBroker-Adapter disconnected (hannah.{session.generation})")

    def _on_agent_typed_device_message(self, which: str, payload) -> None:
        """Typisierte Geräte eines hannah.v2-Adapters (typed_snapshot / slot_update /
        device_availability) an die Callbacks (die Registry, #385). Ohne Empfänger werden
        sie angenommen (und geackt), aber nicht ausgewertet."""
        handler = {
            "typed_snapshot": self._on_agent_typed_snapshot,
            "slot_update": self._on_agent_slot_update,
            "device_availability": self._on_agent_device_availability,
        }[which]
        if handler is None:
            if not self._warned_typed_unconsumed:
                self._warned_typed_unconsumed = True
                log.warning(
                    f"[grpc] Adapter schickt typisierte Geräte ({which}), aber es ist kein Empfänger "
                    "verdrahtet — die Geräte bleiben Hannah unbekannt"
                )
            return
        handler(payload.devices if which == "typed_snapshot" else payload)

    # ------------------------------------------------------------------
    # Automations

    def push_automation_update(self, user_id: int, automation: str, enabled: bool):
        """Fan-out an alle AutomationConnect-Verbindungen, die sich für genau diese
        Automation registriert haben (nicht an alle — jede Verbindung sieht nur ihre eigene)."""
        cmd = pb.AutomationCommand(
            state_changed=pb.AutomationStateChanged(user_id=user_id, enabled=enabled)
        )
        with self._automation_lock:
            for sub in self._automation_subs:
                if sub.automation == automation:
                    sub.put(cmd)

    def AutomationConnect(self, request_iterator, context):
        """
        Bidirektionaler Stream: Automation-Service → AutomationMessage, Hannah → AutomationCommand.

        Der Service meldet sich einmalig mit AutomationRegister{automation}; danach bekommt
        er einen Snapshot aller User, für die diese Automation gerade aktiviert ist, gefolgt
        von Live-Deltas (AutomationStateChanged), sobald sich das über SetAutomation/Sprache
        ändert. Bewusst kein Fan-out an alle Verbindungen wie bei AgentConnect — jede
        Verbindung ist auf genau eine Automation gefiltert (siehe push_automation_update).
        """
        sub = _AutomationSub()
        with self._automation_lock:
            self._automation_subs.append(sub)

        def _drain():
            try:
                for msg in request_iterator:
                    which = msg.WhichOneof("payload")
                    if which == "register":
                        sub.automation = msg.register.automation
                        log.info(f"[grpc] Automation-Service registriert: {sub.automation!r}")
                        user_ids = self._on_automation_register(sub.automation)
                        sub.put(pb.AutomationCommand(
                            snapshot=pb.AutomationSnapshot(user_ids=user_ids)
                        ))
                    else:
                        log.warning(f"[grpc] Unrecognized AutomationMessage payload: {which}")
            except Exception as e:
                log.debug(f"[grpc] Automation drain ended: {e}")
            finally:
                sub.close()

        drain_thread = threading.Thread(target=_drain, daemon=True, name="automation-drain")
        drain_thread.start()

        try:
            while context.is_active():
                cmd = sub.get(timeout=1.0)
                if cmd is None:
                    break
                if cmd is queue.Empty:
                    continue
                yield cmd
        finally:
            drain_thread.join(timeout=2)
            with self._automation_lock:
                if sub in self._automation_subs:
                    self._automation_subs.remove(sub)
            log.info(f"[grpc] Automation-Service getrennt: {sub.automation!r}")

    # ------------------------------------------------------------------
    # Channels (#334)

    def ChannelConnect(self, request_iterator, context):
        """
        Bidirektionaler Stream: Channel-Adapter → ChannelMessage, Hannah → ChannelCommand.

        Der Adapter meldet sich mit ChannelRegister an und gilt als verfügbar, solange
        der Stream offen ist. Eine zweite Anmeldung für denselben Dienst verdrängt die
        erste (wie TimerConnect) — sonst sperrt sich ein Adapter nach einem Netzwerk-
        Hänger selbst aus, solange Hannah den alten Stream noch nicht als tot erkannt hat.
        Link-Tokens werden über denselben Stream eingelöst; der Dienst ergibt sich aus
        der Anmeldung.
        """
        sub = _ChannelSub()
        sub.caller = read_caller(dict(context.invocation_metadata() or ()))

        def _drain():
            try:
                for msg in request_iterator:
                    which = msg.WhichOneof("payload")
                    if which == "register":
                        self._register_channel(sub, msg.register)
                    elif which == "redeem":
                        sub.put(pb.ChannelCommand(redeem_result=self._redeem_link_token(sub.service, msg.redeem)))
                    else:
                        log.warning(f"[grpc] Unrecognized ChannelMessage payload: {which}")
            except Exception as e:
                log.debug(f"[grpc] Channel drain ended: {e}")
            finally:
                sub.close()

        drain_thread = threading.Thread(target=_drain, daemon=True, name="channel-drain")
        drain_thread.start()

        try:
            while context.is_active():
                cmd = sub.get(timeout=1.0)
                if cmd is None:
                    break
                if cmd is queue.Empty:
                    continue
                yield cmd
        finally:
            drain_thread.join(timeout=2)
            if sub.service:
                self._registry.unregister(KIND_CHANNEL, sub.service, sub)
            log.info(f"[grpc] Channel-Adapter getrennt: {sub.service!r}")

    def _register_channel(self, sub: _ChannelSub, register: pb.ChannelRegister):
        if sub.service:
            self._registry.unregister(KIND_CHANNEL, sub.service, sub)
        # Fill in the fields before registering, so GetChannels never sees a half-filled entry
        sub.service = register.service
        sub.display_name = register.display_name
        sub.link_url_template = register.link_url_template
        sub.connected_since = int(time.time())
        old = self._registry.register(KIND_CHANNEL, register.service, sub)
        if old is not None:
            log.warning(f"[grpc] Channel-Adapter {register.service!r} neu angemeldet — bestehende Verbindung wird verdrängt")
            old.close()
        log.info(
            f"[grpc] Channel-Adapter registriert: {register.service!r}"
            f" (version={register.version!r}, verknüpfbar={bool(register.link_url_template)})"
        )
        sub.put(pb.ChannelCommand(registered=pb.ChannelRegistered()))

    def _redeem_link_token(self, service: Optional[str], redeem: pb.RedeemLinkToken) -> pb.RedeemLinkTokenResult:
        result = pb.RedeemLinkTokenResult(request_id=redeem.request_id)
        if not service:
            log.warning("[grpc] RedeemLinkToken vor ChannelRegister — abgelehnt")
            result.result = pb.REDEEM_UNKNOWN_TOKEN
            return result

        status, entry = self._link_tokens.lookup(redeem.token, service)
        if status != LOOKUP_OK:
            result.result = pb.REDEEM_EXPIRED if status == LOOKUP_EXPIRED else pb.REDEEM_UNKNOWN_TOKEN
            return result

        user: User = self._user_manager.get_user_by_id(entry.user_id)
        if not user:
            self._link_tokens.consume(redeem.token)
            result.result = pb.REDEEM_UNKNOWN_TOKEN
            return result

        outcome = self._link_account(user, service, redeem.account_id, redeem.provider_payload)
        if outcome == "linked_elsewhere":
            result.result = pb.REDEEM_ACCOUNT_LINKED_ELSEWHERE
            return result
        if outcome == "already_linked":
            # Same account already linked to this user = desired state holds.
            la = user.get_linked_account(service)
            if la is None or la.external_id != redeem.account_id:
                result.result = pb.REDEEM_ALREADY_LINKED
                return result

        self._link_tokens.consume(redeem.token)
        log.info(f"[grpc] Link-Token eingelöst: user_id={user.id} service={service!r}")
        result.result = pb.REDEEM_OK
        result.user_id = user.id
        result.display_name = user.display_name or ""
        return result

    def GetChannels(self, _request, _context):
        channels = [
            pb.ChannelInfo(
                service=sub.service,
                display_name=sub.display_name,
                supports_link=bool(sub.link_url_template),
                connected_since=sub.connected_since,
            )
            for sub in self._registry.entries(KIND_CHANNEL)
        ]
        return pb.GetChannelsResponse(channels=channels)

    # ------------------------------------------------------------------
    # Component liveness (#398)

    def Heartbeat(self, _request, _context):
        """Liveness signal from a component. Nothing to do here: the component names itself in
        the call metadata, and the OutdatedComponentInterceptor entered it into the registry
        (and refreshed its last sighting) before this handler runs."""
        return pb.HeartbeatResponse()

    def GetComponentVersions(self, _request, _context):
        """Die laufenden Komponenten-Instanzen mit ihrer Version und dem SemVer-Vergleich gegen die
        letzte öffentliche Version (#504). Scheitert nie am Aggregator: ohne öffentliche Versionen
        kommt nur der laufende Stand, latest_available ist dann false."""
        public = self._public_versions()
        comparisons = {
            None: pb.VERSION_COMPARISON_UNSPECIFIED,
            version_check.UP_TO_DATE: pb.VERSION_COMPARISON_UP_TO_DATE,
            version_check.UPDATE_AVAILABLE: pb.VERSION_COMPARISON_UPDATE_AVAILABLE,
            version_check.NEWER_THAN_PUBLIC: pb.VERSION_COMPARISON_NEWER_THAN_PUBLIC,
        }
        instances = version_check.component_versions(self._components.snapshot(), public.versions)
        return pb.GetComponentVersionsResponse(
            components=[
                pb.ComponentVersionInfo(
                    component=i["component"], instance_id=i["instance_id"], version=i["version"],
                    latest_version=i["latest_version"], comparison=comparisons[i["comparison"]],
                )
                for i in instances
            ],
            latest_available=public.available,
            latest_checked_at=public.checked_at,
        )

    # ------------------------------------------------------------------
    # Infrastructure (#335)

    def LogCollectorConnect(self, request_iterator, context):
        """
        Bidirektionaler Stream: Log-Collector → LogCollectorMessage, Hannah → LogCollectorCommand.

        Gleiche Semantik wie ChannelConnect: Der Collector meldet sich mit
        LogCollectorRegister an und gilt als verfügbar, solange der Stream offen ist;
        eine zweite Anmeldung für dieselbe Instanz verdrängt die erste. An- und Abmeldung
        werden über SubscribeInfrastructure an alle Komponenten verteilt.
        Nicht zu verwechseln mit CollectorConnect (Wakeword-Aufnahmen).
        """
        sub = _LogCollectorSub()
        sub.caller = read_caller(dict(context.invocation_metadata() or ()))
        peer = context.peer() or ""

        def _drain():
            try:
                for msg in request_iterator:
                    which = msg.WhichOneof("payload")
                    if which == "register":
                        self._register_log_collector(sub, msg.register, peer)
                    else:
                        log.warning(f"[grpc] Unrecognized LogCollectorMessage payload: {which}")
            except Exception as e:
                log.debug(f"[grpc] Log collector drain ended: {e}")
            finally:
                sub.close()

        drain_thread = threading.Thread(target=_drain, daemon=True, name="log-collector-drain")
        drain_thread.start()

        try:
            while context.is_active():
                cmd = sub.get(timeout=1.0)
                if cmd is None:
                    break
                if cmd is queue.Empty:
                    continue
                yield cmd
        finally:
            drain_thread.join(timeout=2)
            if sub.instance is not None:
                self._registry.unregister(KIND_LOG_COLLECTOR, sub.instance, sub)
            log.info(f"[grpc] Log-Collector getrennt: {sub.instance!r}")

    def _register_log_collector(self, sub: _LogCollectorSub, register: pb.LogCollectorRegister, peer: str):
        if sub.instance is not None:
            self._registry.unregister(KIND_LOG_COLLECTOR, sub.instance, sub)
        # Fill in the fields before registering, so subscribers never see a half-filled endpoint
        sub.instance = register.instance
        sub.host = register.host or _peer_host(peer)
        sub.port = register.port
        sub.version = register.version
        sub.syslog_port = register.syslog_port
        old = self._registry.register(KIND_LOG_COLLECTOR, register.instance, sub)
        if old is not None:
            log.warning(f"[grpc] Log-Collector {register.instance!r} neu angemeldet — bestehende Verbindung wird verdrängt")
            old.close()
        syslog = f", syslog={sub.syslog_port}" if sub.syslog_port else ""
        log.info(
            f"[grpc] Log-Collector registriert: {register.instance!r}"
            f" ({sub.host}:{sub.port}, version={register.version!r}{syslog})"
        )
        sub.put(pb.LogCollectorCommand(registered=pb.LogCollectorRegistered()))

    def SubscribeInfrastructure(self, request, context):
        """
        Server-Stream: zuerst ein InfrastructureSnapshot aller aktuell verfügbaren
        Infrastruktur-Dienste, danach ServiceAvailable/ServiceUnavailable-Deltas.
        request.kinds filtert nach ServiceKind (leer = alle).
        """
        kinds = set(request.kinds)
        q: queue.Queue = queue.Queue()

        def _wanted(kind: str) -> bool:
            return kind in _INFRASTRUCTURE_KINDS and (not kinds or _INFRASTRUCTURE_KINDS[kind] in kinds)

        def _on_change(event, kind, name, handle):
            if not _wanted(kind):
                return
            if event == EVENT_REGISTERED:
                q.put(pb.InfrastructureMessage(available=pb.ServiceAvailable(service=_to_endpoint(kind, handle))))
            else:
                q.put(pb.InfrastructureMessage(unavailable=pb.ServiceUnavailable(
                    kind=_INFRASTRUCTURE_KINDS[kind], instance=name,
                )))

        current = self._registry.subscribe(_on_change)
        log.info(f"[grpc] Neuer Infrastructure-Subscriber (filter={sorted(kinds) or 'alle'})")
        try:
            yield pb.InfrastructureMessage(snapshot=pb.InfrastructureSnapshot(
                services=[_to_endpoint(kind, handle) for kind, _, handle in current if _wanted(kind)],
            ))
            while context.is_active():
                try:
                    msg = q.get(timeout=1.0)
                except queue.Empty:
                    continue
                yield msg
        finally:
            self._registry.unsubscribe(_on_change)
            log.info("[grpc] Infrastructure-Subscriber getrennt")

    def TimerConnect(self, request_iterator, context):
        """
        Bidirektionaler Stream: Timer Service → TimerMessage, Hannah → TimerCommand.

        Nur ein Timer Service kann gleichzeitig verbunden sein. Bei erneutem
        Connect wird die bestehende Verbindung verdrängt.
        """
        q: queue.Queue = queue.Queue()
        with self._timer_lock:
            if self._timer_queue is not None:
                log.warning("[grpc] Timer Service reconnect — bestehende Verbindung wird verdrängt")
                self._timer_queue.put(None)  # EOF für alten Stream
            self._timer_queue = q
        log.info("[grpc] Timer Service connected")

        if self._on_timer_connected:
            try:
                self._on_timer_connected()
            except Exception as e:
                log.warning(f"[grpc] on_timer_connected Fehler: {e}")

        def _drain():
            try:
                for msg in request_iterator:
                    which = msg.WhichOneof("payload")
                    if which == "ack":
                        log.info(
                            f"[grpc] Timer Service Ack: {msg.ack.message!r}"
                            f" ({msg.ack.active_timers} aktive Timer)"
                        )
                    elif which == "fired":
                        fired = msg.fired
                        log.info(f"[grpc] TimerFired: {fired.timer_id!r} ({fired.label!r})")
                        if self._on_timer_fired:
                            try:
                                self._on_timer_fired(fired.timer_id, fired.label, dict(fired.metadata))
                            except Exception as e:
                                log.error(f"[grpc] on_timer_fired Fehler: {e}")
                    elif which == "list":
                        log.debug(f"[grpc] TimerListResponse: {len(msg.list.timers)} Timer")
                        timers = list(msg.list.timers)
                        if self._on_timer_list:
                            try:
                                self._on_timer_list(timers)
                            except Exception as e:
                                log.error(f"[grpc] on_timer_list Fehler: {e}")
                        with self._timer_lock:
                            waiters, self._timer_list_waiters = self._timer_list_waiters, []
                        for waiter in waiters:
                            waiter.put(timers)
                    else:
                        log.warning(f"[grpc] Unbekanntes TimerMessage-Payload: {which!r}")
            except Exception as e:
                log.debug(f"[grpc] Timer Service drain ended: {e}")
            finally:
                q.put(None)

        drain_thread = threading.Thread(target=_drain, daemon=True, name="timer-drain")
        drain_thread.start()

        try:
            while context.is_active():
                try:
                    cmd = q.get(timeout=1.0)
                except queue.Empty:
                    continue
                if cmd is None:
                    break
                yield cmd
        finally:
            drain_thread.join(timeout=2)
            with self._timer_lock:
                if self._timer_queue is q:
                    self._timer_queue = None
            log.info("[grpc] Timer Service disconnected")

    # ------------------------------------------------------------------
    # Wakeword Capture

    def is_captured(self, device_id: str) -> bool:
        with self._capture_lock:
            return device_id in self._captured_satellites

    def push_capture_audio(self, device_id: str, pcm: bytes, sample_rate: int,
                           end_of_utterance: bool = False):
        """Route raw PCM from a captured satellite into its StreamSatelliteAudio queue."""
        with self._capture_lock:
            q = self._captured_satellites.get(device_id)
        if q is not None:
            q.put(pb.SatelliteAudioChunk(
                pcm=pcm,
                sample_rate=sample_rate,
                end_of_utterance=end_of_utterance,
            ))

    def RequestSatelliteCapture(self, request, _context):
        device_id = request.device_id
        all_sats = self._get_satellites()
        if device_id not in all_sats:
            return pb.SatelliteCaptureResponse(ok=False, error=f"Satellit '{device_id}' nicht gefunden")
        with self._capture_lock:
            if device_id in self._captured_satellites:
                return pb.SatelliteCaptureResponse(ok=False, error=f"'{device_id}' bereits belegt")
            self._captured_satellites[device_id] = queue.Queue()
        sample_type = request.sample_type or "noise"
        log.info(f"[grpc/capture] Satellit '{device_id}' in Capture-Modus versetzt (type={sample_type})")
        self._on_set_capture(device_id, True, sample_type)
        return pb.SatelliteCaptureResponse(ok=True)

    def ReleaseSatelliteCapture(self, request, _context):
        device_id = request.device_id
        with self._capture_lock:
            q = self._captured_satellites.pop(device_id, None)
        if q is not None:
            q.put(None)  # EOF für laufenden StreamSatelliteAudio
            log.info(f"[grpc/capture] Satellit '{device_id}' aus Capture-Modus entlassen")
            self._on_set_capture(device_id, False)
        return pb.StatusResponse(ok=True, message="released")

    def TriggerPlink(self, request, _context):
        device_id = request.device_id
        duration  = request.record_duration if request.record_duration > 0 else 3.0
        self._on_trigger_plink(device_id, duration)
        return pb.StatusResponse(ok=True)


    def StreamSatelliteAudio(self, request, context):
        device_id = request.device_id
        with self._capture_lock:
            q = self._captured_satellites.get(device_id)
        if q is None:
            context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
            context.set_details(f"'{device_id}' ist nicht im Capture-Modus — RequestSatelliteCapture zuerst aufrufen")
            return

        log.info(f"[grpc/capture] StreamSatelliteAudio gestartet für '{device_id}'")
        try:
            while context.is_active():
                try:
                    chunk = q.get(timeout=1.0)
                except queue.Empty:
                    continue
                if chunk is None:
                    break  # ReleaseSatelliteCapture wurde aufgerufen
                yield chunk
        finally:
            # Cleanup falls Client trennt ohne ReleaseSatelliteCapture
            with self._capture_lock:
                if self._captured_satellites.get(device_id) is q:
                    self._captured_satellites.pop(device_id, None)
                    self._on_set_capture(device_id, False)
                    log.info(f"[grpc/capture] '{device_id}' auto-released nach Stream-Disconnect")

    # ------------------------------------------------------------------
    # Collector Control (Voice Collector, #230)

    def collector_connected(self) -> bool:
        """True if the Voice Collector's CollectorConnect stream is currently active."""
        with self._collector_lock:
            return self._collector_queue is not None

    def collector_send_command(self, cmd: pb.CaptureCommand) -> bool:
        """Push a CaptureCommand to the connected Collector. False if not connected."""
        with self._collector_lock:
            if self._collector_queue is None:
                return False
            self._collector_queue.put(cmd)
        return True

    def CollectorConnect(self, request_iterator, context):
        """
        Bidirektionaler Stream: Collector → CollectorMessage, Hannah → CaptureCommand.

        Nur ein Collector kann gleichzeitig verbunden sein. Bei erneutem
        Connect wird die bestehende Verbindung verdrängt.
        """
        q: queue.Queue = queue.Queue()
        with self._collector_lock:
            if self._collector_queue is not None:
                log.warning("[grpc] Collector reconnect — bestehende Verbindung wird verdrängt")
                self._collector_queue.put(None)  # EOF für alten Stream
            self._collector_queue = q
        log.info("[grpc] Collector connected")

        def _drain():
            try:
                for msg in request_iterator:
                    which = msg.WhichOneof("payload")
                    if which == "ack":
                        log.info(f"[grpc] Collector Ack: {msg.ack.message!r}")
                    else:
                        log.warning(f"[grpc] Unbekanntes CollectorMessage-Payload: {which!r}")
            except Exception as e:
                log.debug(f"[grpc] Collector drain ended: {e}")
            finally:
                q.put(None)

        drain_thread = threading.Thread(target=_drain, daemon=True, name="collector-drain")
        drain_thread.start()

        try:
            while context.is_active():
                try:
                    cmd = q.get(timeout=1.0)
                except queue.Empty:
                    continue
                if cmd is None:
                    break
                yield cmd
        finally:
            drain_thread.join(timeout=2)
            with self._collector_lock:
                if self._collector_queue is q:
                    self._collector_queue = None
            log.info("[grpc] Collector disconnected")

    def TriggerCollectorCapture(self, request, _context):
        """Unary trigger for callers (e.g. WebUI) that can't hold a CollectorConnect stream."""
        if self.collector_send_command(request):
            return pb.StatusResponse(ok=True)
        return pb.StatusResponse(ok=False, message="Collector nicht erreichbar")

    def EnrollVoiceprint(self, request, _context):
        if self._enroll_voiceprint is None:
            return pb.StatusResponse(
                ok=False,
                message="Kein Voice-ID-Backend konfiguriert.",
            )
        log.info(
            f"[grpc] EnrollVoiceprint: user={request.user_id!r}"
            f" bytes={len(request.audio_pcm)} rate={request.sample_rate}"
        )
        ok, msg = self._enroll_voiceprint(
            request.user_id, request.audio_pcm, request.sample_rate
        )
        return pb.StatusResponse(ok=ok, message=msg)

    def StartVoiceEnrollment(self, request, _context):
        ok, msg = self._start_voice_enrollment(
            request.requestor_id, request.user_id, request.satellite_id
        )
        return pb.StatusResponse(ok=ok, message=msg)

    def ListActivityLog(self, request, _context):
        entries, has_more = self._list_activity(
            request.requestor_id, request.filter_user_id, request.page_size, request.before_id
        )
        return pb.ListActivityLogResponse(
            entries=[_activity_log_entry_to_pb(e) for e in entries],
            has_more=has_more,
        )

    def StreamActivityAudio(self, request, context):
        chunks = self._stream_activity_audio(request.requestor_id, request.activity_log_id)
        if chunks is None:
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details("Kein Zugriff auf dieses Activity-Log-Audio.")
            return
        for pcm, sample_rate in chunks:
            yield pb.ActivityAudioChunk(pcm=pcm, sample_rate=sample_rate)


# ------------------------------------------------------------------
# Server lifecycle

# Worker threads of the synchronous server. Threads are created on demand, so a larger pool
# costs nothing until it is used. Every component holds at least a discovery stream (and the
# long-lived streams of Proxy, Adapter, Timer, Telegram, ... come on top), 32 got tight with
# a dozen components (#398). The server warns at 80 % of the pool, see OutdatedComponentInterceptor.
DEFAULT_MAX_WORKERS = 64

# Server-side keepalive (#398): without it a peer that vanished without closing the TCP
# connection (power cut, WLAN gone) keeps its streams "open" forever, and the registry would
# keep the component. A ping every 30 s, no answer within 10 s ends the connection, so a dead
# peer is gone well before the 90 s a component may stay silent. Pings also go out while no call
# is running (a component may only hold its discovery stream), without limit.
KEEPALIVE_OPTIONS = [
    ("grpc.keepalive_time_ms", 30_000),
    ("grpc.keepalive_timeout_ms", 10_000),
    ("grpc.keepalive_permit_without_calls", 1),
    ("grpc.http2.max_pings_without_data", 0),
]


class GrpcServer:
    def __init__(self, cfg: dict, servicer: HannahServicer, outdated_notifier=None):
        self._host = cfg.get("host", "0.0.0.0")
        self._port = int(cfg.get("port", 50051))
        self._server: Optional[grpc.Server] = None
        self._servicer = servicer
        self._outdated_notifier = outdated_notifier
        self._max_workers = int(cfg.get("max_workers", DEFAULT_MAX_WORKERS))
        if "enforce_protocol_version" in cfg:
            # #359: seit Core zwei Generationen parallel bedient (hannah.v2 N,
            # hannah.v1 N−1), regelt der versionierte Methodenpfad die Kompatibilität. Der Key darf in
            # bestehenden config.yaml stehen bleiben, wirkt aber nicht mehr.
            log.warning(
                "[grpc/version] grpc.enforce_protocol_version ist veraltet und wird ignoriert — "
                "x-proto-version wird nur noch geloggt. Key kann aus der config.yaml entfernt werden."
            )
        self._version_interceptor = ProtocolVersionInterceptor(expected_version=read_proto_version())
        # hannah-proto#9/#217: per-method compat_version check. It only rejects
        # on the specific messages a call actually uses, so a breaking change
        # elsewhere doesn't reject clients unaffected by it. A client that
        # never sends x-compat-version is treated as compat_version 1 — same
        # safe default a client predating this mechanism gets.
        # One interceptor for both served generations (#359, #362, #384): without
        # explicit services it covers hannah.v2 and the N−1 hannah.v1, keyed by full
        # method path, so /hannah.v1.HannahService/... is measured against the frozen
        # schema those clients were built on.
        # Enforced by default since #359: with the exact x-proto-version check
        # gone, this is the only gate keeping clients too old for a message
        # they use away from Core. An explicit `false` in config.yaml still wins.
        enforce_compat = cfg.get("enforce_compat_version", True)
        self._compat_interceptor = CompatVersionInterceptor(enforce=enforce_compat)
        # #358, #398: every RPC shows the caller (path + x-proto-version, x-component*, see
        # OutdatedComponentInterceptor): the notifier gets the outdated ones, the tracker all
        # of them and counts their streams.
        self._outdated_interceptor = OutdatedComponentInterceptor(
            outdated_notifier, legacy_prefix=grpc_v1.V1_PREFIX,
            tracker=getattr(servicer, "components", None), stream_limit=self._max_workers,
        )

    def start(self):
        # Der synchrone grpc.server() belegt pro Streaming-RPC (RegisterProxy,
        # AgentConnect, TimerConnect, SubscribeEvents, StreamSatelliteAudio, ...)
        # für dessen gesamte Verbindungsdauer einen Worker-Thread — schon die
        # dauerhaft verbundenen Streams (Proxy/Adapter/Timer-Service) belegen
        # ständig mehrere davon. 8 reichte nicht mehr, sobald mehrere
        # StreamSatelliteAudio-Captures parallel liefen: neue Streams wurden am
        # Transport zwar angenommen, ihr Handler bekam aber nie einen freien
        # Worker zugeteilt und lieferte dadurch nie Daten, ohne jeden Fehler (#229).
        # Der Pool ist auf DEFAULT_MAX_WORKERS (grpc.max_workers) gewachsen (#398).
        interceptors = [self._version_interceptor, self._compat_interceptor, self._outdated_interceptor]
        self._server = grpc.server(
            futures.ThreadPoolExecutor(max_workers=self._max_workers),
            interceptors=interceptors,
            options=KEEPALIVE_OPTIONS,
        )
        pb_grpc.add_HannahServiceServicer_to_server(self._servicer, self._server)
        grpc_v1.add_v1_servicer_to_server(self._servicer, self._server)
        addr = f"{self._host}:{self._port}"
        self._server.add_insecure_port(addr)
        self._server.start()
        log.info(f"gRPC-Server lauscht auf {addr}")

    def stop(self):
        if self._server:
            self._server.stop(grace=2)
            log.info("gRPC-Server beendet.")

    def set_compat_version_enforcement(self, enforce: bool) -> None:
        """Reject-Mode für den per-Message-compat_version-Check gezielt an-/ausschalten (#217).

        Solange kein externer Client x-compat-version mitschickt, muss das
        False bleiben (nur Logging) — sonst lehnt Hannah jeden Call ab, der
        eine Message mit compat_version > 1 nutzt.
        """
        self._compat_interceptor.enforce = enforce
        log.info(f"[grpc/compat_version] Compat-Version-Enforcement: {'AN' if enforce else 'AUS'}")


# ------------------------------------------------------------------
# Event factory helpers (called from main.py)

def make_car_parked_event(state, home_address: str = "") -> pb.HannahEvent:
    return pb.HannahEvent(
        event_type="car.parked",
        timestamp=datetime.now(timezone.utc).isoformat(),
        car_state=_car_to_pb(state, home_address),
    )


def make_resident_event(roomie_id: str, display_name: str, event: str) -> pb.HannahEvent:
    """event: 'arrived' | 'departed'"""
    return pb.HannahEvent(
        event_type=f"resident.{event}",
        timestamp=datetime.now(timezone.utc).isoformat(),
        resident_event=pb.ResidentEventProto(
            roomie_id=roomie_id,
            display_name=display_name,
            event=event,
        ),
    )


def make_firmware_event(
    device: str, version: str, update_available: bool = False, new_version: Optional[str] = None,
) -> pb.HannahEvent:
    kwargs = dict(device=device, version=version, update_available=update_available)
    if new_version:
        kwargs["new_version"] = new_version
    return pb.HannahEvent(
        event_type="satellite.firmware",
        timestamp=datetime.now(timezone.utc).isoformat(),
        firmware_event=pb.FirmwareEventProto(**kwargs),
    )


def make_system_notification_event(text: str) -> pb.HannahEvent:
    return pb.HannahEvent(
        event_type="system.notification",
        timestamp=datetime.now(timezone.utc).isoformat(),
        system_notification=pb.SystemNotificationEvent(text=text),
    )


# ------------------------------------------------------------------
# Conversion helpers

def _user_to_pb(u: User) -> pb.User:
    return pb.User(
        id=u.id or 0,
        user_name=u.username or "",
        display_name=u.display_name or "",
        trust_level=int(u.trust_level or 5),
        active=bool(u.is_active),
        system_messages=bool(u.system_messages),
        linked_accounts={acc.provider: acc.external_id for acc in u.linked_accounts},
        email=u.email or "",
        type=u.type or "",
        enabled_automations=list(u.enabled_automations),
        night_end=u.night_end or "",
    )


def _resident_to_pb(r) -> pb.Resident:
    return pb.Resident(
        id=r.id,
        roomie_id=r.roomie_id,
        display_name=r.display_name or "",
        type=type(r).__name__.lower(),
        home=r.is_home(),
    )


def _trigger_to_pb(t: dict) -> pb.Trigger:
    return pb.Trigger(
        id=t["id"],
        when_json=json.dumps(t.get("when") or {}),
        cancel_when_json=json.dumps(t["cancel_when"]) if t.get("cancel_when") else "",
        on_response_json=json.dumps(t.get("on_response") or []),
        actions_json=json.dumps(t.get("actions") or []),
        say=t.get("say") or "",
        ask=t.get("ask") or "",
        rephrase=bool(t.get("rephrase")),
        target=t.get("room") or "all",  # DB-Spalte heißt weiterhin "room" (kein Schema-Migrationsschritt hier, #295)
        cooldown=int(t.get("cooldown") or 3600),
        delay=t.get("delay") or "",
    )


def _alarm_to_pb(a: dict) -> pb.Alarm:
    return pb.Alarm(
        id=a["id"],
        satellite_id=a.get("satellite_id") or "",
        time=a.get("time") or "",
        weekdays=a.get("weekdays") or [],
        skip_dates=a.get("skip_dates") or [],
        one_shot_date=a.get("one_shot_date") or "",
        enabled=bool(a.get("enabled", True)),
        label=a.get("label") or "",
        user_id=a.get("user_id") or 0,
    )


def _message_to_pb(m: dict) -> pb.Message:
    return pb.Message(
        id=m["id"],
        user_id=m.get("user_id") or 0,
        content=m.get("content") or "",
        source=m.get("source") or "",
        created_at=m.get("created_at") or "",
        sender_user_id=m.get("sender_user_id") or 0,
        reply_to_id=m.get("reply_to_id") or 0,
    )


def _category_to_pb(c: dict) -> pb.Category:
    return pb.Category(
        id=c["id"],
        name=c["name"],
        parent_id=c.get("parent") or 0,
    )


def _setting_to_pb(s: dict) -> pb.Setting:
    return pb.Setting(
        id=s["id"],
        category_id=s["category"],
        name=s["name"],
        value=json.dumps(s.get("value")),
    )


def _activity_log_entry_to_pb(e: dict) -> pb.ActivityLogEntry:
    return pb.ActivityLogEntry(
        id=e["id"],
        ts=str(e.get("ts") or ""),
        channel_type=e.get("channel_type") or "",
        channel_id=e.get("channel_id") or "",
        user_id=e.get("user_id") or 0,
        raw_text=e.get("raw_text") or "",
        intent_name=e.get("intent_name") or "",
        intent_meta_json=json.dumps(e.get("intent_meta")) if e.get("intent_meta") else "",
        answer_text=e.get("answer_text") or "",
        has_audio=bool(e.get("audio_path")),
    )


def _ble_tag_to_pb(t: dict) -> pb.BleTag:
    return pb.BleTag(
        id=t["id"],
        mac_address=t.get("mac_address") or "",
        label=t.get("label") or "",
        user_id=t.get("user_id") or 0,
    )


def _presence_source_to_pb(s: dict) -> pb.PresenceSource:
    return pb.PresenceSource(
        id=s["id"],
        user_id=s.get("user_id") or 0,
        source_type=s.get("source_type") or "",
        reference=s.get("reference") or "",
        home_confidence=s.get("home_confidence") or 0.0,
        away_confidence=s.get("away_confidence") or 0.0,
        enabled=bool(s.get("enabled")),
    )


def _car_config_to_pb(c: dict) -> pb.Car:
    return pb.Car(
        id=c["id"],
        name=c.get("name") or "",
        topic_prefix=c.get("topic_prefix") or "",
        home_address=c.get("home_address") or "",
        owner_user_ids=c.get("owner_user_ids") or [],
    )


def _car_to_pb(state, home_address: str = "") -> pb.CarStateProto:
    return pb.CarStateProto(
        latitude=state.latitude or 0.0,
        longitude=state.longitude or 0.0,
        address=state.address or "",
        is_moving=bool(state.is_moving),
        position_date=state.position_date or 0,
        odometer=state.odometer or 0,
        total_range=state.total_range or 0,
        is_car_locked=bool(state.is_car_locked),
        door_lock_status=state.door_lock_status or "",
        overall_status=state.overall_status or "",
        doors=state.doors or {},
        windows=state.windows or {},
        owner_roomie=state.owner_roomie or "",
        display_name=state.display_name or "",
        plate=state.plate or "",
        vin=state.vin or "",
        home_address=home_address,
    )
