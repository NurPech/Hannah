#!/usr/bin/env python3
"""
hannah — Voice-Assistant Middleware
Empfängt Audio via UDP oder gRPC-Proxy, transkribiert mit Whisper,
erkennt Intents anhand ioBroker-Räumen/Functions
und steuert Geräte via ioBroker REST-API.
"""
import argparse
import datetime
import io
import json
import time
import uuid
import logging
import os
import signal
import socket
import sys
import threading
from typing import Callable, Optional

import av
import numpy as np

from hannah.models.linked_account import LinkedAccount
from hannah.user_manager import UserManager
from hannah.utils.db import DB_PATH, get_db, init_db
from hannah import activity_log
from hannah.utils.activity_db import init_activity_db
from hannah.residents import Roomie, Guest, Pet, Resident, AWAY_PRESENCE_STATE, HOME_PRESENCE_STATE, NIGHT_PRESENCE_STATE
from hannah import audio as audio_mod
from hannah import config as config_mod
from hannah import latency
from hannah import responses
from hannah import log_shipping
from hannah.log_shipping import TRANSCRIPT
from hannah.syslog_target import SyslogTarget
from hannah.car_tracker import CarManager, CarTracker
from hannah.car_registry import CarRegistry
from hannah.ble_tags import BleTagManager
from hannah.presence_sources import PresenceSourceManager
from hannah.presence_manager import PresenceManager
from hannah.grpc_server import GrpcServer, HannahServicer, make_car_parked_event, make_firmware_event, make_resident_event, make_system_notification_event, pb
from hannah.iobroker import GUEST_TRUST_LEVEL, TRUST_DENIED_TEXT, IoBrokerClient
from hannah import legacy_devices
from hannah import device_answers, nlu_devices
from hannah.dnd import dnd_control_targets, global_dnd_targets
from hannah.device_control import DeviceController
from hannah.typed_devices import DeviceRegistry
from hannah.mqtt_handler import MQTTHandler
from hannah.nlu import NLU, Intent, build_category_clarification_question, build_clarification_question, build_device_clarification_question, resolve_clarification_answer, resolve_yes_no
from hannah.residents_manager import ResidentsClient
from hannah.stt import STT
from hannah.tts import TTS, resolve_piper_voice
from hannah.udp_server import UDPServer
from hannah.conversation import ConversationContext
from hannah.llm import DEFAULT_FALLBACK, load as load_llm, prepare_prompt, is_short_utterance, resolve_addressee
from hannah.voiceid import load as load_voiceid, is_hannah_self
from hannah.voice_enrollment import VoiceEnrollmentManager
from hannah.tool_agent import ToolAgent
from hannah.memory import LongTermMemory
from hannah.room_manager import RoomManager
from hannah.satellite_manager import SatelliteManager
from hannah.settings_manager import DEFAULT_RINGING_SETTINGS, SettingsManager
from hannah.version_check import VersionChecker
from hannah.weather import WeatherCache
from hannah.timer_display import TimerDisplay
from hannah.trigger_engine import TriggerEngine
from hannah.ble_location import BleLocationEngine, BleTag
from hannah.alarms import AlarmManager, format_duration
from hannah.ask_chime import ASSET_ID as ASK_CHIME_ASSET_ID, AskChime
from hannah.messages import MessageManager
from hannah.outdated_components import OutdatedComponentNotifier
from hannah.pending_updates import PendingUpdateNotifier
from hannah.__version__ import VERSION as HANNAH_VERSION
from hannah_grpc import identity as hannah_identity

# Asset-IDs, die Core per play_asset anfordern könnte (#170) — Grundlage für die
# Relevanzliste, die hannah_asset auf dem Satelliten reaktiv statt blind alles im
# Manifest lädt. Core braucht dafür nicht das satellite-Namespace-Manifest zu lesen.
RELEVANT_ASSET_IDS = ["alarm_ring", "timer_jingle", "message_chime", ASK_CHIME_ASSET_ID]

# TimeQuery/DateQuery: rein regelbasiert aus datetime, kein LLM nötig
_WEEKDAYS_DE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]


def _time_answer() -> str:
    return f"Es ist {datetime.datetime.now().strftime('%H:%M')} Uhr."


def _date_answer() -> str:
    now = datetime.datetime.now()
    return f"Heute ist {_WEEKDAYS_DE[now.weekday()]}, der {now.strftime('%d.%m.%Y')}."


# Opus unterstützt nur 8/12/16/24/48kHz — TTS-Ausgaben (Piper 22050Hz, Azure
# 24000Hz) werden dafür beim Encode auf diese Rate resampled (#244).
_OPUS_ENCODE_RATE = 48000

# Abstand der Prüfung auf länger ausstehende Komponenten-Updates (#507)
PENDING_UPDATES_CHECK_INTERVAL_S = 900


def _ogg_opus_to_pcm16k(audio_ogg: bytes) -> bytes:
    """Dekodiert OGG/Opus-Bytes zu mono 16kHz PCM s16le (ersetzt den ffmpeg-Subprocess, #244)."""
    resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
    chunks = []
    with av.open(io.BytesIO(audio_ogg)) as container:
        stream = container.streams.audio[0]
        for frame in container.decode(stream):
            for resampled in resampler.resample(frame):
                chunks.append(bytes(resampled.to_ndarray()))
        for resampled in resampler.resample(None):
            chunks.append(bytes(resampled.to_ndarray()))
    return b"".join(chunks)


def _pcm_to_ogg_opus(pcm: bytes, sample_rate: int) -> bytes:
    """Encodiert mono s16le PCM zu OGG/Opus (ersetzt den ffmpeg-Subprocess, #244)."""
    resampler = av.AudioResampler(format="s16", layout="mono", rate=_OPUS_ENCODE_RATE)
    out_buf = io.BytesIO()
    with av.open(out_buf, mode="w", format="ogg") as out_container:
        out_stream = out_container.add_stream("libopus", rate=_OPUS_ENCODE_RATE)
        out_stream.layout = "mono"
        samples = np.frombuffer(pcm, dtype=np.int16).reshape(1, -1)
        in_frame = av.AudioFrame.from_ndarray(samples, format="s16", layout="mono")
        in_frame.sample_rate = sample_rate
        for resampled in resampler.resample(in_frame):
            for packet in out_stream.encode(resampled):
                out_container.mux(packet)
        for resampled in resampler.resample(None):
            for packet in out_stream.encode(resampled):
                out_container.mux(packet)
        for packet in out_stream.encode(None):
            out_container.mux(packet)
    return out_buf.getvalue()


def setup_logging(level: str):
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def main():
    parser = argparse.ArgumentParser(description="hannah Voice Middleware")
    parser.add_argument("-c", "--config", default="config.yaml", help="Pfad zur config.yaml")
    parser.add_argument("-l", "--log-level", default="INFO", help="Log-Level (DEBUG|INFO|WARNING)")
    args = parser.parse_args()

    setup_logging(args.log_level)
    # Buffers from here on; shipping starts once a log collector registers (#341)
    log_shipper = log_shipping.install(HANNAH_VERSION)
    log = logging.getLogger("hannah.main")
    log.info(f"Hannah Core {HANNAH_VERSION}")

    try:
        cfg = config_mod.load(args.config)
    except (FileNotFoundError, ValueError) as e:
        log.error(str(e))
        sys.exit(1)
    for secret in log_shipping.config_secrets(cfg):
        log_shipper.add_secret(secret)

    # User-Registry (SQLite, Hannah-eigene Quelle der Wahrheit statt ioBroker)
    init_db()
    _user_manager = UserManager(get_db)

    # Activity-Log (#220) — separate MySQL-DB, No-op wenn nicht konfiguriert
    activity_log_cfg = cfg.get("activity_log", {})
    activity_log.configure(activity_log_cfg.get("audio_dir", "activity_audio"))
    init_activity_db(activity_log_cfg)
    activity_log_manager = activity_log.ActivityLogManager(_user_manager)

    def _resolve_roomie_id(speaker_user_id: str) -> str:
        """Löst eine Hannah-User-ID auf die verlinkte ioBroker-Roomie-ID auf (sofern verlinkt).

        Roomie-IDs leben in residents/car_tracker (ioBroker-Welt), die User-ID ist Hannahs
        eigene, davon entkoppelte Identität — hier wird zwischen beiden vermittelt.
        Delegiert an UserManager.resolve_roomie_id(), damit es nur eine (defensive,
        #281-fixte) Implementierung der Payload-Auflösung gibt statt einer zweiten,
        divergierenden Kopie hier (#290).
        """
        return _user_manager.resolve_roomie_id(speaker_user_id)

    # Settings (nlu.*/llm.system_prompt — #27 Phase 5, aus config.yaml migriert via
    # deploy/migrate_config_settings.py). Fällt auf cfg/Code-Defaults zurück, solange eine
    # Kategorie noch nicht migriert ist. iobroker.state_names war hier bis #257 auch dabei und
    # ist seit #522 ganz entfallen (der Adapter liefert die Rolle als canonical_key).
    # ble.tags/cars haben seit #115 eigene Modelle (BleTagManager/CarRegistry) statt hier
    # als JSON-Blob zu laufen.
    settings_manager = SettingsManager(get_db)
    ble_tag_manager = BleTagManager(get_db)
    car_registry = CarRegistry(get_db)
    presence_source_manager = PresenceSourceManager(get_db)
    # nlu/llm.system_prompt automatisch mit generischen Defaults befüllen, falls die
    # Kategorie noch leer ist (Neuinstallation, #114/#115).
    settings_manager.seed_defaults()
    # Neue Default-Werte einmalig in bestehende Installationen nachziehen (#317) — nach
    # seed_defaults(), damit eine frische DB nur den Marker bekommt.
    settings_manager.run_data_migrations()
    # Karteileichen aus früher migrierten, inzwischen nicht mehr gelesenen Settings
    # entfernen (aktuell: iobroker.state_names, seit #522 ganz entfallen) — sonst bleiben sie
    # wirkungslos editierbar in der Admin-UI stehen.
    settings_manager.cleanup_legacy_settings()

    # Presence-Fusion (#294): WLAN-/BLE-Rohsignale statt zwei unkoordinierter Presence-
    # Schreiber (Residents-Adapter per Foreign-State + Hannah per BLE-Sichtung, siehe
    # main.py's _on_ble_location_change/_on_state_update weiter unten für die Signal-Einspeisung).
    _presence_cfg = settings_manager.get_settings_dict("presence")
    presence_manager = PresenceManager(
        get_db,
        user_lookup=_user_manager.get_user_by_id,
        grace_period_seconds=_presence_cfg.get("grace_period_seconds", 120),
    )

    # Hannah selbst als Roomie verlinken (für Trust-Level/Announcements über die
    # residents-Bridge) — einmalig, danach bereits über linked_accounts auffindbar.
    # external_id ist typ-qualifiziert (siehe Roomie.id) — vermeidet Kollisionen mit
    # einem gleichnamigen Guest/Pet; provider_payload trägt den Typ zurück, den die
    # ioBroker-Bridge für AgentSetResident braucht.
    _hannah_roomie = cfg.get("user_registry", {}).get("hannah_roomie", "hannah")
    _hannah_external_id = f"{_hannah_roomie}_roomie"
    if not _user_manager.get_user_by_linked_account("residents", _hannah_external_id):
        _hannah_user = _user_manager.get_user_by_username("hannah")
        if _hannah_user:
            _hannah_user.link_account(
                "residents", _hannah_external_id,
                provider_payload={"resident_type": "roomie", "roomie_id": _hannah_roomie},
            )

    # ioBroker — state_names gibt es nicht mehr: der Adapter liefert die Rolle eines States als
    # canonical_key (#257), ein Fallback über den State-Suffix entfiel mit #522.
    iobroker_cfg = {**cfg.get("iobroker", {})}
    iobroker = IoBrokerClient(iobroker_cfg)
    # Typisierte Geräte (#385): gefüllt von hannah.v2-Adaptern direkt und von hannah.v1-Adaptern
    # über die Legacy-Klassifikation. Einen eigenen Gerätebaum in iobroker gibt es seit #522 nicht mehr.
    typed_devices = DeviceRegistry()

    # Room Manager (Räume, Gruppen) + Satellite Manager (Provisioning, Raum-/Owner-Zuweisung) —
    # teilen sich hannah.db mit der User-Registry
    room_manager = RoomManager(get_db)
    satellite_manager = SatelliteManager(
        get_db, cfg.get("satellite_manager", {}), user_manager=_user_manager,
        is_device_free=lambda d: _is_device_free(d),
        trigger_restart=lambda d: mqtt_handler.publish_restart(d),
    )

    # STT + NLU + TTS
    stt = STT(cfg.get("stt", {}))
    nlu_cfg = settings_manager.get_settings_dict("nlu") or cfg.get("nlu", {})
    # Wortliste "automations" entkoppelt gesprochene Phrase ("Autoresponder") vom internen
    # Automation-Key ("telegram_autoresponder") — gleiches Muster wie category_words. Auch an
    # ToolAgent gereicht (unten), damit der LLM-Pfad (Smalltalk-Lock/Unknown) dieselbe Quelle
    # kennt, statt nur über die NLU-Wortliste erreichbar zu sein (#138 Nachfassrunde).
    automation_words = settings_manager.get_settings_dict("automations")
    nlu_cfg["automation_words"] = automation_words
    # Fragen-Pool/Ziel-Sprechzeit/Max-Fragenanzahl für den Voice-Enrollment-Dialog (hannah#8)
    # — dank seed_defaults() nie leer, siehe hannah.settings_manager.
    voice_enrollment_cfg = settings_manager.get_settings_dict("voice_enrollment")
    # Die NLU sucht Geräte in der typisierten Registry (#387), nicht mehr im State-basierten
    # Baum. Der Suchindex wird bei jedem Snapshot (v1 klassifiziert oder v2) neu gebaut.
    # Die Räume kommen mit den ersten Geräten (`_refresh_nlu_devices`), beim Start ist die Registry leer.
    nlu = NLU(nlu_cfg, {}, nlu_devices.build_index(typed_devices),
              satellites={s["device_id"]: s["display_name"] for s in satellite_manager.get_satellites()})

    def _nlu_rooms() -> dict:
        """Die Räume, die die NLU erkennt (siehe `nlu_devices.rooms_for_nlu`): Räume mit Geräten in der
        Registry, mit den Anzeigenamen aus dem Raum-Katalog, dazu die Raum-Gruppen."""
        return nlu_devices.rooms_for_nlu(
            typed_devices,
            {r["room_id"]: r["display_name"] for r in room_manager.get_rooms()},
            {g["group_id"]: g["display_name"] for g in room_manager.get_groups()},
        )

    def _refresh_nlu_devices() -> None:
        nlu._devices = nlu_devices.build_index(typed_devices)
        nlu._rooms = _nlu_rooms()

    typed_devices.add_listener(_refresh_nlu_devices)
    # Geräte-Abfragen ("wie warm ist es", "ist das Fenster offen") beantwortet die Registry (#387)
    iobroker.set_answerer(device_answers.DeviceAnswers(typed_devices, lambda: nlu._rooms).answer)
    # Die Stimme aus den Settings geht vor tts.model (#582); Core legt sie neben hannah.db ab.
    tts = TTS(resolve_piper_voice(
        cfg.get("tts", {}),
        (settings_manager.get_settings_dict("tts").get("voices") or {}).get("piper"),
        os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "voices"),
    ))
    voiceid_client = load_voiceid(cfg.get("voice_id", {}))

    # Kontinuierliches Self-Talk-Enrollment (#216): jede frisch synthetisierte TTS-Antwort
    # (min. Länge, sonst verwässern kurze Bestätigungen das Profil) fließt als Stimmprobe
    # unter einem reservierten Profil pro Backend zurück in VoiceID. Fire-and-forget, damit
    # die TTS-Auslieferung an den Satelliten nie auf den Enroll-Request wartet.
    _MIN_ENROLL_DURATION_S = 2.5

    def _enroll_hannah_voice(pcm: bytes, sample_rate: int, backend: str):
        duration_s = len(pcm) / (2 * sample_rate)
        if duration_s < _MIN_ENROLL_DURATION_S:
            return

        def _do():
            ok, msg = voiceid_client.enroll(f"hannah_self_{backend}", pcm, sample_rate)
            if not ok:
                log.debug(f"Hannah-Selbst-Enrollment ({backend}) fehlgeschlagen: {msg}")

        threading.Thread(target=_do, daemon=True, name="hannah-self-enroll").start()

    tts.set_audio_handler(_enroll_hannah_voice)

    llm = load_llm(cfg.get("llm", {}))
    llm_system_prompt: str = settings_manager.get_settings_dict("llm").get(
        "system_prompt"
    ) or cfg.get("llm", {}).get("system_prompt", "")
    tool_agent = ToolAgent(
        llm, iobroker, user_manager=_user_manager, automations=automation_words,
        # grpc_servicer ist erst weiter unten definiert — Lambda löst das Forward-Reference-
        # Problem (gleiches Muster wie get_satellites/get_residents oben).
        push_automation_update=lambda user_id, automation, enabled: grpc_servicer.push_automation_update(user_id, automation, enabled),
        # Geräte liest und schreibt der Agent über die typisierte Registry (#387); den
        # DeviceController bekommt er weiter unten, sobald der existiert.
        registry=typed_devices, room_names=lambda: nlu._rooms,
    )

    mem_cfg = cfg.get("memory", {})
    memory = LongTermMemory(
        db_path=mem_cfg.get("db", "memory.db"),
        recent_limit=int(mem_cfg.get("recent_limit", 10)),
    )

    _SUMMARY_PROMPT = (
        "Fasse das folgende Gespräch in einem einzigen, natürlichen deutschen Satz zusammen. "
        "Konzentriere dich auf das Wesentliche: worüber wurde gesprochen, was hat die Person "
        "erwähnt oder gefragt. Antworte nur mit dem Satz, ohne Einleitung."
    )
    _ANON_SOURCES = {"anon", "grpc-voice"}

    def _on_conversation_end(source: str, history: list):
        if source in _ANON_SOURCES or not history:
            return
        try:
            # #218 — ohne echten Namen im Prompt erfindet das LLM sonst einen Platzhalter-
            # namen für die zusammenfassende Erinnerung, statt "der Nutzer" zu schreiben.
            resolved_user = _user_manager.get_user_by_id(source) or _user_manager.get_user_by_username(source)
            speaker_label = resolved_user.display_name if resolved_user else "Nutzer"
            history_text = "\n".join(
                f"{speaker_label if m['role'] == 'user' else 'Hannah'}: {m['content']}"
                for m in history
            )
            summary_prompt = _SUMMARY_PROMPT + (
                f" Die Person heißt {resolved_user.display_name} — nutze ausschließlich diesen Namen, erfinde keinen anderen."
                if resolved_user else
                " Der Name der Person ist dir nicht bekannt — erfinde keinen Namen, "
                "formuliere stattdessen ohne Namensnennung (z.B. 'der Nutzer')."
            )
            summary = llm.chat(history_text, system_prompt=summary_prompt)
            if summary and summary.strip():
                memory.add(source, summary.strip())
        except Exception as e:
            log.warning(f"[memory] Zusammenfassung fehlgeschlagen für {source!r}: {e}")

    llm_cfg = cfg.get("llm", {})
    conv_ctx = ConversationContext(
        ttl=float(llm_cfg.get("context_ttl", 120.0)),
        max_history_turns=int(llm_cfg.get("history_turns", 3)),
        on_conversation_end=_on_conversation_end,
    )

    weather = WeatherCache()

    # Auto-Tracker: cars-Tabelle (CarRegistry, #115) mit Owner-User-IDs → Roomie-IDs
    # übersetzt (car_tracker.py kennt nur Roomie-IDs).
    _car_cfgs = car_registry.get_tracker_configs(_resolve_roomie_id) or [{}]
    car_manager = CarManager([CarTracker(c) for c in _car_cfgs])

    audio_cfg = cfg.get("audio", {})

    # ------------------------------------------------------------------
    # Wecker-Attribuierung (#4): Sprecher (Voice-ID) → Satelliten-Owner → System-User "hannah".
    # Ohne erkannten Sprecher (VoiceID läuft auf UDP- und Proxy-Pfad) landet ein Wecker
    # beim Owner/System-User.

    _hannah_system_user_id: Optional[int] = None

    # Trust-Level pro State (#366): nur der sicher erkannte Sprecher/verknüpfte Account
    # zählt — bewusst kein Satelliten-Owner-Fallback wie bei Wecker/Timer/Messages, sonst
    # bekäme jeder am Satelliten der Owner-Person deren Trust-Level. Unbekannt = Gast.
    def _resolve_requester(speaker_user_id):
        return speaker_user_id and (
            _user_manager.get_user_by_id(speaker_user_id)
            or _user_manager.get_user_by_username(speaker_user_id)
        )

    def _requester_trust(speaker_user_id, speaker_trusted: bool = True) -> int:
        """speaker_trusted=False: a weak VoiceID match, which gets guest rights (#578)."""
        user = speaker_trusted and _resolve_requester(speaker_user_id)
        return user.trust_level if user else GUEST_TRUST_LEVEL

    def _requester_name(speaker_user_id) -> str:
        """Anzeigename des aufgelösten Sprechers für Antwort-Varianz (#373), leer wenn
        unbekannt/Gast — unabhängig davon ob VoiceID oder ein linked Account (z.B. Telegram)
        aufgelöst hat, beides läuft über denselben User-Lookup."""
        user = _resolve_requester(speaker_user_id)
        return user.display_name if user else ""

    def _denied_answer(denied: list[str], count: int, name: str = "") -> str:
        if count == 0:
            return responses.denied(TRUST_DENIED_TEXT, name)
        return f"{', '.join(denied)} darfst du leider nicht steuern."

    def _resolve_alarm_user_id(speaker_user_id, device: str) -> int:
        nonlocal _hannah_system_user_id
        if speaker_user_id:
            try:
                return int(speaker_user_id)
            except (TypeError, ValueError):
                pass
        owner = satellite_manager.get_satellite_owner(device)
        if owner:
            return owner
        if _hannah_system_user_id is None:
            hannah_user = _user_manager.get_user_by_username("hannah")
            _hannah_system_user_id = hannah_user.id if hannah_user else 0
        return _hannah_system_user_id

    # Timer-Attribuierung (#97): dieselbe Kette wie bei Alarmen — Sprecher (Voice-ID) →
    # Satelliten-Owner — aber ohne System-User-Fallback: ein Timer ohne auflösbaren
    # Besitzer bleibt None (unbekannt/anonym), statt ihn "hannah" zuzuschreiben.
    def _resolve_timer_user_id(speaker_user_id, device: Optional[str]) -> Optional[int]:
        if speaker_user_id:
            try:
                return int(speaker_user_id)
            except (TypeError, ValueError):
                pass
        if device:
            owner = satellite_manager.get_satellite_owner(device)
            if owner:
                return owner
        return None

    # Message-Attribuierung (#234): dieselbe Kette wie bei Timern — Sprecher (Voice-ID)
    # → Satelliten-Owner, ohne System-User-Fallback (eine Message ohne auflösbaren
    # Adressaten bleibt unbekannt/anonym statt Hannah zugeschrieben zu werden).
    def _resolve_message_user_id(speaker_user_id, device: Optional[str]) -> Optional[int]:
        if speaker_user_id:
            try:
                return int(speaker_user_id)
            except (TypeError, ValueError):
                pass
        if device:
            owner = satellite_manager.get_satellite_owner(device)
            if owner:
                return owner
        return None

    def _source_device(source: str) -> Optional[str]:
        """Validiert source als tatsächlich registrierten (UDP-direkten oder
        proxy-verbundenen) Satelliten, sonst None — gleiche Prüfung wie bei der
        Message-Attribuierung oben (#234), wiederverwendet für SendMessage (#237)."""
        return source if source in {**udp_server.registered_devices(), **grpc_servicer.proxy_satellites()} else None

    def _resolve_username(name: Optional[str]) -> Optional["User"]:
        """Exakter, aber case-insensitiver Username-Match (#237) — NLU liefert den
        Kandidaten bereits kleingeschrieben, echte Usernamen aber nicht notwendigerweise.
        Bewusst kein Fuzzy-/Display-Name-Matching."""
        if not name:
            return None
        for u in _user_manager.users():
            if u.username.lower() == name.lower():
                return u
        return None

    _WEEKDAY_NAMES_DE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]

    def _next_alarm_date(time_str: str) -> datetime.date:
        """Ersetzt next_alarm_dt() aus der alten JSON-AlarmManager-Implementierung —
        nächstes Datum (heute oder morgen) für eine Uhrzeit ohne Wochentagsangabe."""
        h, m = map(int, time_str.split(":"))
        now = datetime.datetime.now()
        dt = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if dt <= now:
            dt += datetime.timedelta(days=1)
        return dt.date()

    def _alarm_weekday_to_date(weekday: int) -> datetime.date:
        today = datetime.date.today()
        return today + datetime.timedelta(days=(weekday - today.weekday()) % 7)

    def _format_alarm_date(d: datetime.date) -> str:
        today = datetime.date.today()
        if d == today:
            return "heute"
        if d == today + datetime.timedelta(days=1):
            return "morgen"
        return _WEEKDAY_NAMES_DE[d.weekday()]

    def _format_alarm_list(records: list[dict], requesting_device: str) -> str:
        if not records:
            return "Du hast keine Wecker gestellt."
        parts = []
        for r in records:
            if r["weekdays"]:
                when = ", ".join(_WEEKDAY_NAMES_DE[w] for w in r["weekdays"])
            else:
                when = _format_alarm_date(datetime.date.fromisoformat(r["one_shot_date"]))
            loc = f" auf {r['satellite_id']}" if r["satellite_id"] != requesting_device else ""
            parts.append(f"{when} um {r['time']} Uhr{loc}")
        return "Deine Wecker: " + "; ".join(parts) + "."

    def _resolve_alarm_confirmation(kind: str, payload: dict, text: str) -> str:
        """Antwortet auf die Ja/Nein-Rückfragen aus SetAlarm/DeleteAlarm (#4)."""
        answer = resolve_yes_no(text)
        if kind == "alarm_expand":
            if answer is True:
                weekday = payload["weekday"]
                alarm_manager.update_alarm(
                    payload["alarm_id"], payload["satellite_id"], payload["time"],
                    weekdays=list(range(weekday, 5)), skip_dates=[], one_shot_date=None, enabled=True,
                )
                return f"Ok, Wecker von {_WEEKDAY_NAMES_DE[weekday]} bis Freitag angelegt."
            return "Ok, bleibt bei dem einen Termin."
        if kind == "alarm_delete_series":
            if answer is True:
                alarm_manager.delete_alarm(payload["alarm_id"])
                return "Ok, den ganzen Wecker gelöscht."
            return "Ok, der Rest der Serie bleibt bestehen."
        return ""

    def _play_message_queue(remaining: list[dict], _source: str) -> str:
        """Liest bereits konsumierte (aus der DB gelöschte) Messages aus remaining
        sequenziell vor, bis die Queue leer ist oder eine reply-fähige (User-)Message
        auftaucht — Systemnachrichten (sender_user_id None) werden ohne Rückfrage
        einfach angehängt, bei der ersten User-Message wird gestoppt und eine
        Reply-Rückfrage samt Rest-Queue im Clarification-Payload vorbereitet (#237)."""
        parts = []
        while remaining:
            m = remaining.pop(0)
            suffix = f" von {m['source']}" if m.get("source") else ""
            parts.append(f"{m['content']}{suffix}")
            if m.get("sender_user_id"):
                conv_ctx.set_clarification(_source, None, [], kind="message_reply_prompt",
                                            payload={"sender_user_id": m["sender_user_id"], "message_id": m["id"],
                                                      "remaining": remaining})
                prefix = "Hier sind deine Benachrichtigungen: " if len(parts) > 1 else ""
                return f"{prefix}{' '.join(parts)} Möchtest du antworten?"
        if not parts:
            return "Du hast keine offenen Benachrichtigungen."
        return "Hier sind deine Benachrichtigungen: " + " ".join(parts)

    def _read_and_consume_messages(user_id, _source: str) -> str:
        """Holt alle offenen Messages eines Users (konsumiert = gelöscht, gilt weiterhin
        als "tatsächlich vorgelesen" statt schon beim Erzeugen, #234) und spielt sie
        über _play_message_queue ab."""
        if not user_id:
            return "Ich kann dich gerade nicht zuordnen."
        messages = message_manager.consume_all(user_id)
        return _play_message_queue(messages, _source)

    def _resolve_message_confirmation(payload: dict, text: str, _source: str) -> str:
        """Antwortet auf die Ja/Nein-Rückfrage aus dem Message-Trailer (#234)."""
        if resolve_yes_no(text) is True:
            return _read_and_consume_messages(payload["user_id"], _source)
        return "Ok."

    def _resolve_message_reply_prompt(payload: dict, text: str, _source: str) -> str:
        """Antwortet auf "möchtest du antworten?" nach einer User-Message (#237).
        Nein → Rest-Queue fortsetzen, Ja → Compose-Kontext für die Antwort öffnen."""
        if resolve_yes_no(text) is True:
            conv_ctx.set_clarification(_source, None, [], kind="message_compose",
                                        payload={"recipient_id": payload["sender_user_id"],
                                                 "reply_to_id": payload["message_id"], "remaining": payload["remaining"]})
            return "Was möchtest du ausrichten?"
        return _play_message_queue(payload["remaining"], _source)

    def _resolve_message_compose(payload: dict, text: str, speaker_user_id, device: str, source: str, _source: str) -> str:
        """Legt die gerade angesagte Nachricht an — Send (Schritt 4) und Reply (Schritt 5)
        laufen beide hierüber, unterschieden nur durch reply_to_id (#237). Sender = aktueller
        Sprecher, gleiche Attribuierungs-Kette wie MessageQuery/Send (#234)."""
        sender_id = _resolve_message_user_id(speaker_user_id, device or _source_device(source))
        if not sender_id:
            return "Ich konnte dich gerade nicht zuordnen, deshalb kann ich die Nachricht nicht senden."
        message_manager.create_message(
            user_id=payload["recipient_id"], content=text, source="",
            sender_user_id=sender_id, reply_to_id=payload.get("reply_to_id"),
        )
        remaining = payload.get("remaining") or []
        if remaining:
            return "Ok, ausgerichtet. " + _play_message_queue(remaining, _source)
        return "Ok, ausgerichtet."

    # ------------------------------------------------------------------
    # Kern-Pipeline: numpy-Array → Intent → Gerät schalten (Sprach-Pfad)

    def pipeline(device: str, audio_array, publish_error, publish_answer,
                 speaker_user_id: str = "", speaker_trusted: bool = True):
        # Activity-Log (#220): kein Return-Wert in dieser Funktion (Callback-basiert),
        # daher Erfassung über lokale Wrapper statt Umbau der Dispatch-Logik. publish_answer
        # ist ein Parameter (Shadowing ohne UnboundLocalError-Risiko); _feedback ist der
        # oben umbenannte, bisher globale _handle_feedback-Aufruf — bewusst umbenannt statt
        # geshadowt, da ein lokales "def _handle_feedback" den Zugriff auf die äußere
        # Funktion (gebraucht für den eigentlichen Aufruf) unmöglich gemacht hätte.
        _orig_publish_answer = publish_answer
        _captured_answer = [None]
        intent = None

        def publish_answer(text):
            _captured_answer[0] = text
            _orig_publish_answer(text)

        def _feedback(satellite_device, is_success, text):
            if text:
                _captured_answer[0] = text
            _handle_feedback(satellite_device, is_success, text)

        def _log_pipeline_activity():
            resolved_user = speaker_user_id and (
                _user_manager.get_user_by_id(speaker_user_id)
                or _user_manager.get_user_by_username(speaker_user_id)
            )
            activity_log.log_activity(
                channel_type="satellite", channel_id=device, raw_text=locals_text[0],
                user_id=str(resolved_user.id) if resolved_user else "",
                intent=intent, answer_text=_captured_answer[0] or "", audio_array=audio_array,
            )

        locals_text = [""]

        # STT
        try:
            text, no_speech_prob = stt.transcribe(audio_array)
        except Exception as e:
            log.error(f"[{device}] STT fehlgeschlagen: {e}")
            publish_error(f"STT: {e}")
            _log_pipeline_activity()
            return

        locals_text[0] = text

        if not text:
            log.debug(f"[{device}] Keine Sprache erkannt (no_speech={no_speech_prob:.2f})")
            _log_pipeline_activity()
            return

        log.info(f"[{device}] Text: '{text}'", extra=TRANSCRIPT)

        # Phrase-Trigger-Check vor NLU (#139, Nachfolger des alten Routine-Checks)
        phrase_reply = trigger_engine.match_phrase(text, source_device=device)
        if phrase_reply is not None:
            _feedback(device, True, phrase_reply)
            _log_pipeline_activity()
            return

        # Offene Rückfrage auflösen
        answering = conv_ctx.has_clarification(device)
        if answering:
            clarification = conv_ctx.get_clarification(device)
            kind = clarification.get("type", "room")
            if kind in ("alarm_expand", "alarm_delete_series"):
                conv_ctx.clear_clarification(device)
                reply = _resolve_alarm_confirmation(kind, clarification["payload"], text)
                _feedback(device, True, reply)
                _log_pipeline_activity()
                return
            resolved = resolve_clarification_answer(text, clarification["candidates"])
            if resolved:
                conv_ctx.clear_clarification(device)
                orig: Intent = clarification["intent"]
                if kind == "category":
                    # Kategorie-Rückfrage (#272): welche Bedeutung/welches Gerät war gemeint
                    # (z.B. "Rolladen" vs. "Klimaanlage" bei "Küche hoch") — payload trägt den
                    # fertigen Intent pro Kategorie, Raum/Gerät des ursprünglichen Intents bleiben.
                    name, value, unit, is_open_close = clarification["payload"]["options"][resolved[0]]
                    orig.name, orig.value, orig.unit = name, value, unit
                    orig.category_filter = resolved[0]
                    orig.is_open_close = is_open_close
                elif kind == "device":
                    # Geräte-Rückfrage (#261): Fuzzy-Match hatte mehrere Geräte im selben
                    # Raum gefunden (z.B. "Rolladen Seite 1" vs. "Rolladen Seite 2") —
                    # Raum/Kategorie des ursprünglichen Intents bleiben unverändert.
                    orig.device_id = resolved[0]
                    orig.device    = resolved[1]
                else:
                    orig.room    = resolved[1]
                    orig.room_id = resolved[0]
                    if orig.device_id is None:
                        # Geräte-Suche im jetzt bekannten Raum wiederholen (#274) — beim
                        # ersten parse()-Durchlauf war der Raum noch mehrdeutig, die
                        # Geräte-Suche lief deshalb nur im (evtl. falsch) geratenen Raum
                        # und hatte dort ggf. nichts gefunden.
                        device_key, dev = nlu.resolve_device_in_room(orig.raw_text, orig.room_id)
                        if dev is not None:
                            orig.device     = dev.name
                            orig.device_id  = dev.id
                            orig.device_key = device_key
                if orig.name == "Query":
                    # Rückfrage kam von einer Statusabfrage, nicht einem Steuerbefehl —
                    # muss nach der Raum-Auflösung weiter answer_query() durchlaufen statt
                    # execute() (#264, sonst "Keine Geräte gefunden." statt einer Antwort).
                    answer = iobroker.answer_query(orig) or "Keine Antwort verfügbar."
                    conv_ctx.update_from_intent(device, orig)
                    _feedback(device, True, answer)
                else:
                    denied: list[str] = []
                    unsupported: list[str] = []
                    name = _requester_name(speaker_user_id)
                    count = iobroker.execute(
                        orig, satellite_device=device,
                        trust_level=_requester_trust(speaker_user_id, speaker_trusted), denied=denied,
                        requester_name=name, unsupported=unsupported,
                    )
                    conv_ctx.update_from_intent(device, orig)
                    if denied:
                        _feedback(device, False, _denied_answer(denied, count, name))
                    elif count == 0:
                        _feedback(device, False, " ".join(unsupported) or "Tut mir leid, ich weiß nicht was du meinst.")
                intent = orig
                _log_pipeline_activity()
                return
            # Keine Übereinstimmung → Rückfrage verwerfen, normal weiterverarbeiten
            conv_ctx.clear_clarification(device)

        # NLU
        intent = nlu.parse(text)

        # Satelliten-Fallback-Raum vorab ermitteln — bei Query-Intents bewusst nicht,
        # dort soll ohne Raumangabe im Text die globale Abfrage greifen statt des
        # Satelliten-Standorts.
        satellite_room = (
            satellite_manager.get_satellite_room(device)
            if intent.name not in ("Query", "CarQuery") else None
        )

        # Gesprächskontext: fehlende Felder ergänzen + Aktion erben. Ein bekannter
        # Satelliten-Raum hat Vorrang vor einem geerbten Kontext-Raum (#370).
        conv_ctx.fill_intent(device, intent, satellite_room=satellite_room)
        conv_ctx.inherit_action(device, intent)

        # Raum-Fallback: zugewiesener Raum aus SatelliteManager
        if satellite_room and intent.room is None:
            log.debug(f"[{device}] Raum-Fallback: '{satellite_room}'")
            # Ohne Raum im Text lief die Geräte-Suche in parse() raumübergreifend —
            # die Geräte-Auflösung mit dem Fallback-Raum macht die NLU nachträglich (#411).
            nlu.apply_room_fallback(intent, satellite_room)

        log.info(
            f"[{device}] Intent: {intent.name} | "
            f"Raum: {intent.room} | Gerät: {intent.device} | Wert: {intent.value}"
        )

        if intent.name in ("Smalltalk", "Unknown") and not answering and _overheard(text, device, speaker_user_id):
            _log_pipeline_activity()
            return

        # Mehrdeutige Kategorie (z.B. "Küche hoch" mit Rolladen UND Klimaanlage) → Rückfrage (#272)
        if intent.category_candidates:
            question = build_category_clarification_question(intent.category_candidates)
            category_candidates = [(cat, label) for cat, label, *_ in intent.category_candidates]
            options = {cat: (name, value, unit, is_open_close)
                       for cat, _, name, value, unit, is_open_close in intent.category_candidates}
            conv_ctx.set_clarification(device, intent, category_candidates, kind="category", payload={"options": options})
            _feedback(device, True, question)
            _log_pipeline_activity()
            return

        # Mehrdeutiger Raum → Rückfrage stellen
        if intent.candidates:
            question = build_clarification_question(intent.candidates)
            conv_ctx.set_clarification(device, intent, intent.candidates)
            _feedback(device, True, question)
            _log_pipeline_activity()
            return

        # Mehrdeutiges Gerät im selben Raum, per Fuzzy-Match gefunden → Rückfrage (#261)
        if intent.device_candidates:
            question = build_device_clarification_question(intent.device_candidates)
            conv_ctx.set_clarification(device, intent, intent.device_candidates, kind="device")
            _feedback(device, True, question)
            _log_pipeline_activity()
            return

        if intent.name == "DeviceNotFound":
            room_suffix = f" im {intent.room}" if intent.room else ""
            _feedback(device, False, f"Ich kenne kein Gerät mit diesem Namen{room_suffix}.")
            _log_pipeline_activity()
            return

        if intent.name == "CarQuery":
            answer = car_manager.answer_for_roomie(scope=intent.value or "all")
            publish_answer(answer)
        elif intent.name == "WeatherQuery":
            publish_answer(weather.build_answer(scope=intent.value or "today"))
        elif intent.name == "TimeQuery":
            publish_answer(_time_answer())
        elif intent.name == "DateQuery":
            publish_answer(_date_answer())
        elif intent.name == "SetPresence":
            if intent.value == "away":
                _set_speaker_presence(speaker_user_id, "away", device)
                _feedback(device, True, "Tschüss! Bis bald.")
            else:
                _set_speaker_presence(speaker_user_id, "home", device)
                _feedback(device, True, "Willkommen zuhause!")
        elif intent.name == "SetSleep":
            if intent.value == "asleep":
                _set_speaker_presence(speaker_user_id, "asleep", device)
                _feedback(device, True, "Gute Nacht!")
            else:
                _set_speaker_presence(speaker_user_id, "awake", device)
                _feedback(device, True, "Guten Morgen!")
        elif intent.name in ("StopIntent", "PauseIntent", "ResumeIntent"):
            cmd_type = {"StopIntent": "stop", "PauseIntent": "pause", "ResumeIntent": "resume"}[intent.name]
            targets = _resolve_targets(intent.room_id or device)
            if intent.name == "StopIntent":
                for t in targets:
                    if alarm_manager.is_ringing(t):
                        alarm_manager.stop_ringing(t)
            for t in targets:
                udp_server.send_command(t, {"type": cmd_type})
        elif intent.name == "SetVolume":
            targets = _resolve_targets(intent.room_id or device)
            if not targets:
                _feedback(device, False, "Keinen Satelliten gefunden.")
            else:
                _apply_volume(targets, intent.value, intent.unit)
                # No text: the confirmation tone, already at the new volume (#573).
                _captured_answer[0] = "OK."
                _feedback(device, True, "")
        elif intent.name == "SetTimer":
            seconds = int(intent.value)
            label = intent.label or format_duration(seconds)
            timer_id = str(uuid.uuid4())
            fire_at = int(time.time()) + seconds
            room_id = intent.room_id or "all"
            metadata = {"room": room_id, "total_s": str(seconds)}
            user_id = _resolve_timer_user_id(speaker_user_id, device)
            if user_id:
                metadata["user_id"] = str(user_id)
            if grpc_servicer.timer_create(timer_id, label, fire_at, metadata):
                timer_display.add(timer_id, fire_at, seconds, room_id)
            reply = f"Timer für {format_duration(seconds)} gesetzt."
            if intent.label:
                reply = f"Timer für {format_duration(seconds)} gesetzt: {intent.label}."
            _feedback(device, True, reply)
        elif intent.name == "SetAlarm":
            user_id = _resolve_alarm_user_id(speaker_user_id, device)
            weekday = intent.weekdays[0] if intent.weekdays else None
            if weekday is not None:
                target_date = _alarm_weekday_to_date(weekday)
                record = alarm_manager.create_alarm(device, intent.value, None, target_date.isoformat(), user_id)
                weekday_name = _WEEKDAY_NAMES_DE[weekday]
                conv_ctx.set_clarification(device, None, [], kind="alarm_expand", payload={
                    "alarm_id": record["id"], "satellite_id": device, "time": intent.value, "weekday": weekday,
                })
                _feedback(device, True, (
                    f"Wecker für {weekday_name} um {intent.value} Uhr gestellt. "
                    f"Soll ich den Wecker von {weekday_name} bis Freitag anlegen?"
                ))
            else:
                target_date = _next_alarm_date(intent.value)
                alarm_manager.create_alarm(device, intent.value, None, target_date.isoformat(), user_id)
                label = _format_alarm_date(target_date)
                _feedback(device, True, f"Wecker gestellt für {label} um {intent.value} Uhr.")
        elif intent.name == "DeleteAlarm":
            if intent.resolved_date is None:
                _feedback(device, False, "Für welchen Tag soll ich den Wecker löschen?")
            else:
                matches = alarm_manager.find_occurrences(None, intent.resolved_date)
                if intent.value:
                    matches = [m for m in matches if m["time"] == intent.value]
                if not matches:
                    _feedback(device, False, "Ich habe dafür keinen Wecker gefunden.")
                else:
                    series_matches = [m for m in matches if m["weekdays"]]
                    for m in matches:
                        if m["weekdays"]:
                            alarm_manager.skip_occurrence(m["id"], intent.resolved_date.isoformat())
                        else:
                            alarm_manager.delete_alarm(m["id"])
                    reply = f"Ok, habe den Wecker für {_format_alarm_date(intent.resolved_date)} gelöscht."
                    if len(series_matches) == 1:
                        weekday_name = _WEEKDAY_NAMES_DE[intent.resolved_date.weekday()]
                        conv_ctx.set_clarification(device, None, [], kind="alarm_delete_series",
                                                    payload={"alarm_id": series_matches[0]["id"]})
                        reply += f" Soll ich den Wecker für {weekday_name} bis Freitag löschen?"
                    _feedback(device, True, reply)
        elif intent.name == "QueryAlarms":
            _feedback(device, True, _format_alarm_list(alarm_manager.get_alarm_records(), device))
        elif intent.name == "SetDND":
            active = intent.value == "on"
            _apply_global_dnd(active)
            _feedback(device, True, "Nicht stören aktiv." if active else "Nicht stören deaktiviert.")
        elif intent.name == "SetMute":
            active = intent.value == "on"
            _apply_global_mute(active)
            _feedback(device, True, "Mikrofone stumm." if active else "Mikrofone wieder aktiv.")
        elif intent.name == "StartCapture":
            target = intent.satellite_id
            if not grpc_servicer.collector_connected():
                _feedback(device, False, "Der Collector ist nicht erreichbar.")
            else:
                if target == device:
                    # Self-Target-Race (#230): die einsetzende Sampling-Mode blockt den
                    # Speaker — erst die eigene "ok"-Antwort fertig abspielen lassen,
                    # bevor das Capture-Command an den Collector geht (Muster wie TriggerPlink).
                    mqtt_handler.reset_playback_done(device)
                    _feedback(device, True, "")
                    if not mqtt_handler.wait_for_playback_done(device, timeout=3.0):
                        log.warning(f"[{device}] Kein playback_done erhalten (alte Firmware?) — Fallback-Sleep")
                        time.sleep(1.0)
                else:
                    _feedback(device, True, "")
                _start_collector_capture(target, intent.capture_sample_type or "noise", intent.capture_mode)
        elif intent.name == "StopCapture":
            target = intent.satellite_id
            if not grpc_servicer.collector_connected():
                _feedback(device, False, "Der Collector ist nicht erreichbar.")
            else:
                _feedback(device, True, "")
                _stop_collector_capture(target)
        elif intent.name == "Smalltalk":
            history = conv_ctx.get_llm_history(device)
            sp = prepare_prompt(llm_system_prompt, iobroker) + _speaker_context(speaker_user_id, speaker_trusted)
            answer = llm.chat(text, system_prompt=sp, history=history)
            answer = (answer or "").strip() or DEFAULT_FALLBACK  # never stay silent (#571)
            conv_ctx.add_llm_exchange(device, text, answer)
            if "?" not in answer:  # a question opens the mic anyway (#569)
                _maybe_reopen_smalltalk_mic(device)
            _feedback(device, True, answer)
        elif intent.name == "Query":
            answer = iobroker.answer_query(intent)
            if answer:
                conv_ctx.update_from_intent(device, intent)
                publish_answer(answer)
            else:
                log.warning(f"[{device}] Keine Antwort auf Query möglich.")
        else:
            denied: list[str] = []
            unsupported: list[str] = []
            name = _requester_name(speaker_user_id)
            count = iobroker.execute(
                intent, satellite_device=device,
                trust_level=_requester_trust(speaker_user_id, speaker_trusted), denied=denied,
                requester_name=name, unsupported=unsupported,
            )
            conv_ctx.update_from_intent(device, intent)
            if intent.name == "Unknown":
                _feedback(device, False, "Tut mir leid, ich habe dich nicht verstanden.")
            elif denied:
                _feedback(device, False, _denied_answer(denied, count, name))
            elif count == 0:
                log.warning(f"[{device}] Keine States gesetzt — Intent nicht auflösbar.")
                _feedback(device, False, " ".join(unsupported) or "Tut mir leid, ich weiß nicht was du meinst.")

        _log_pipeline_activity()

    # ------------------------------------------------------------------
    def _speaker_context(speaker_user_id: str, speaker_trusted: bool = True) -> str:
        """Gibt einen Zusatz-Abschnitt für den System-Prompt zurück der Sprecher-Info enthält."""
        if not speaker_user_id:
            return ""
        user = _user_manager.get_user_by_id(speaker_user_id)
        if not user:
            return f"\n\nDie Person die gerade mit dir spricht heißt {speaker_user_id}."
        name        = user.display_name
        trust_level = _requester_trust(speaker_user_id, speaker_trusted)
        # relationship_level: noch nicht implementiert, Platzhalter für spätere Erweiterung
        mem = memory.format_for_prompt(speaker_user_id) if speaker_trusted else ""
        return (
            f"\n\nDie Person die gerade mit dir spricht heißt {name}."
            f" Vertrauenslevel: {trust_level}/10."
            " (Nur für dich: Sprich nie über Vertrauenslevel oder darüber, wer was darf.)"
            f"{mem}"
        )

    def _overheard(text: str, source: str, speaker_user_id: str) -> bool:
        """True if a satellite recording that would go to the language model is not addressed
        to Hannah, e.g. speech from a video (#576). Asked for the first sentence, too."""
        if is_short_utterance(text):
            return False  # never dropped, so the call can be saved
        verdict = _classify_addressee(text, source)
        verdict = resolve_addressee(verdict, text, device_command=nlu.is_device_command(text), satellite=True)
        if verdict != "NOT_ADDRESSED":
            return False
        log.info(f"[{source}] Classifier: not addressed to Hannah, ignored: {text!r}", extra=TRANSCRIPT)
        return True

    def _classify_addressee(text: str, source: str) -> str:
        """The classifier is its own short call: behind the agent's prompt the model often called
        `speak` instead of giving a verdict (#576). The price is the agent's prompt cache (#407)."""
        with latency.stage("llm"):
            return llm.classify(text, history=conv_ctx.get_llm_history(source))

    def _handle_text(
        text: str, speaker_user_id: str = "", source: str = "", device: str = "",
        channel_type: str = "", channel_id: str = "", audio_array=None, sample_rate: int = 16000,
        speaker_trusted: bool = True,
    ) -> tuple[str, str]:
        """
        Verarbeitet einen Text-Befehl durch NLU und gibt (Antwort, Intent-Name) zurück.
        Kein TTS — reines Text-in/Text-out.
        Wird vom gRPC-Server (Telegram/Satelliten/ioBroker-Adapter) genutzt.

        speaker_user_id: optionale Hannah-User-ID aus Voice-ID-Erkennung.
        source: Kontext-Schlüssel (Gerät, Roomie-ID, Kanal). Leer = speaker_user_id oder "anon".
        device: Satelliten-Device-ID für Raum-Fallback (nur gesetzt bei Satelliten-Audio).
        channel_type/channel_id: Activity-Log-Kanal (#220), vom Aufrufer explizit gesetzt
        (z.B. "telegram"/"satellite"/"iobroker") statt aus source/device zurückgeraten.
        audio_array: Roh-Audio fürs Activity-Log (nur bei Voice-Kanälen vorhanden).
        """
        _source = source or speaker_user_id or "anon"
        # #366: ioBroker-textCommand bleibt ungeprüft (None) — wer den State schreiben kann,
        # kann das Gerät in ioBroker ohnehin direkt schalten. Alle anderen Kanäle: Sprecher/
        # verknüpfter Account, sonst Gast.
        trust_level = None if channel_type == "iobroker" else _requester_trust(speaker_user_id, speaker_trusted)

        def _logged(answer: str, intent_name: str, intent=None) -> tuple[str, str]:
            # activity_log.user_id ist INTEGER — speaker_user_id kommt vom VoiceID-Pfad
            # aber ungeprüft durch (VoiceID kennt nur ein beim Enrollment frei gewähltes
            # String-Label, siehe #220-Folgefehler); Fallback auf Username-Lookup löst
            # z.B. ein versehentlich mit Klarnamen statt User-ID enrolltes Profil auf.
            resolved_user = speaker_user_id and (
                _user_manager.get_user_by_id(speaker_user_id)
                or _user_manager.get_user_by_username(speaker_user_id)
            )
            # Proaktiver Message-Trailer (#234): nur bei sicher aufgelöstem Sprecher
            # (kein Satelliten-Owner-Fallback wie bei MessageQuery selbst — sonst würde
            # eine fremde Person am falschen Satelliten die Nachrichten eines anderen
            # angeboten bekommen), nicht leere Antworten (Stop/Pause/...), und nicht
            # erneut auf die eigene MessageQuery-Antwort. SendMessage ebenfalls ausgeschlossen,
            # sonst würde der Trailer die gerade gesetzte message_compose-Clarification aus
            # dem Send-/Reply-Flow (#237) mit einer message_playback-Clarification überschreiben.
            if resolved_user and answer and intent_name not in ("MessageQuery", "SendMessage", "Trigger", "Ignored"):
                pending = message_manager.count_pending(resolved_user.id)
                if pending > 0:
                    plural = "" if pending == 1 else "en"
                    answer = f"{answer} Übrigens, du hast {pending} offene Benachrichtigung{plural}, möchtest du sie hören?"
                    conv_ctx.set_clarification(_source, None, [], kind="message_playback",
                                                payload={"user_id": resolved_user.id})
            activity_log.log_activity(
                channel_type=channel_type or "grpc_text", channel_id=channel_id,
                user_id=str(resolved_user.id) if resolved_user else "", raw_text=text, intent=intent,
                answer_text=answer, audio_array=audio_array, sample_rate=sample_rate,
            )
            if answer:
                log.info(f"[{_source}] Antwort ({intent_name}): {answer!r}", extra=TRANSCRIPT)
            return answer, intent_name

        phrase_reply = trigger_engine.match_phrase(text, source_device=device)
        if phrase_reply is not None:
            return _logged(phrase_reply, "Trigger")

        # An answer to a pending question is never classified as overheard (#576).
        answering = conv_ctx.has_clarification(_source)
        classified = False

        # Smalltalk-Modus: LLM-Classifier vor NLU schalten
        if conv_ctx.is_smalltalk_active(_source) and not answering:
            history = conv_ctx.get_llm_history(_source)
            sp = prepare_prompt(llm_system_prompt, iobroker) + _speaker_context(speaker_user_id, speaker_trusted)
            verdict = _classify_addressee(text, _source)
            classified = True
            # Ein kleines Modell hält auch "Balkon an." für Smalltalk (#434). Erkennt die NLU
            # einen echten Gerätebefehl, gewinnt sie.
            raw_verdict = verdict
            verdict = resolve_addressee(
                verdict, text, device_command=verdict != "COMMAND" and nlu.is_device_command(text),
                satellite=channel_type == "satellite",
            )
            if verdict != raw_verdict:
                log.info(f"[{_source}] Classifier → {raw_verdict}, korrigiert auf {verdict}")
            if verdict == "SMALLTALK":
                log.debug(f"[{_source}] Classifier → SMALLTALK (Modus aktiv)")
                with latency.stage("llm"):
                    if llm.supports_tools:
                        answer = tool_agent.run(
                            text, system_prompt=sp, history=history, user_id=speaker_user_id, trust_level=trust_level,
                        )
                    else:
                        answer = llm.chat(text, system_prompt=sp, history=history)
                answer = (answer or "").strip() or DEFAULT_FALLBACK
                conv_ctx.add_llm_exchange(_source, text, answer)
                return _logged(answer, "Smalltalk")
            if verdict == "NOT_ADDRESSED":
                # #159 — erkennbar nicht an Hannah gerichtet (z.B. Fremdgespräch im offenen
                # Follow-up-Mic-Fenster). Bewusst kein Fallthrough in die NLU-Verarbeitung,
                # sonst würde zufällig aufgenommenes Gespräch als Gerätebefehl interpretiert.
                log.debug(f"[{_source}] Classifier → NOT_ADDRESSED (Modus aktiv, ignoriert)")
                return _logged("", "Ignored")
            log.debug(f"[{_source}] Classifier → COMMAND (Modus aktiv, weiter mit NLU)")

        if conv_ctx.has_clarification(_source):
            clarification = conv_ctx.get_clarification(_source)
            kind = clarification.get("type", "room")
            if kind in ("alarm_expand", "alarm_delete_series"):
                conv_ctx.clear_clarification(_source)
                return _logged(_resolve_alarm_confirmation(kind, clarification["payload"], text), "Alarm")
            if kind == "message_playback":
                conv_ctx.clear_clarification(_source)
                return _logged(_resolve_message_confirmation(clarification["payload"], text, _source), "MessageQuery")
            if kind == "message_reply_prompt":
                conv_ctx.clear_clarification(_source)
                return _logged(_resolve_message_reply_prompt(clarification["payload"], text, _source), "MessageQuery")
            if kind == "message_compose":
                conv_ctx.clear_clarification(_source)
                return _logged(
                    _resolve_message_compose(clarification["payload"], text, speaker_user_id, device, source, _source),
                    "SendMessage",
                )
            resolved = resolve_clarification_answer(text, clarification["candidates"])
            if resolved:
                conv_ctx.clear_clarification(_source)
                orig: Intent = clarification["intent"]
                if kind == "category":
                    # Kategorie-Rückfrage (#272), siehe pipeline() für Details.
                    name, value, unit, is_open_close = clarification["payload"]["options"][resolved[0]]
                    orig.name, orig.value, orig.unit = name, value, unit
                    orig.category_filter = resolved[0]
                    orig.is_open_close = is_open_close
                elif kind == "device":
                    # Geräte-Rückfrage (#261), siehe pipeline() für Details.
                    orig.device_id = resolved[0]
                    orig.device    = resolved[1]
                else:
                    orig.room    = resolved[1]
                    orig.room_id = resolved[0]
                    if orig.device_id is None:
                        # Geräte-Suche im jetzt bekannten Raum wiederholen (#274), siehe
                        # pipeline() für Details.
                        device_key, dev = nlu.resolve_device_in_room(orig.raw_text, orig.room_id)
                        if dev is not None:
                            orig.device     = dev.name
                            orig.device_id  = dev.id
                            orig.device_key = device_key
                if orig.name == "Query":
                    # Rückfrage kam von einer Statusabfrage, nicht einem Steuerbefehl —
                    # muss nach der Raum-Auflösung weiter answer_query() durchlaufen statt
                    # execute() (#264, sonst "Keine Geräte gefunden." statt einer Antwort).
                    answer = iobroker.answer_query(orig) or "Keine Antwort verfügbar."
                    conv_ctx.update_from_intent(_source, orig)
                    return _logged(answer, "Query", orig)
                denied: list[str] = []
                offline: list[str] = []
                unsupported: list[str] = []
                name = _requester_name(speaker_user_id)
                with latency.stage("exec"):
                    count = iobroker.execute(
                        orig, trust_level=trust_level, denied=denied,
                        requester_name=name, wait_confirm=True, offline=offline,
                        unsupported=unsupported,
                    )
                conv_ctx.update_from_intent(_source, orig)
                if denied:
                    return _logged(_denied_answer(denied, count, name), orig.name, orig)
                if count == 0:
                    return _logged(" ".join(unsupported) or "Keine Geräte gefunden.", orig.name, orig)
                if offline:
                    default = f"{', '.join(offline)} antwortet nicht — möglicherweise offline."
                    return _logged(responses.offline(default), orig.name, orig)
                return _logged(responses.success("OK.", name), orig.name, orig)
            conv_ctx.clear_clarification(_source)

        with latency.stage("nlu"):
            intent = nlu.parse(text)

        # Satelliten-Fallback-Raum vorab ermitteln — bei Query-Intents bewusst nicht,
        # dort soll ohne Raumangabe im Text die globale Abfrage greifen statt des
        # Satelliten-Standorts.
        satellite_room = (
            satellite_manager.get_satellite_room(device)
            if device and intent.name not in ("Query", "CarQuery") else None
        )

        # Gesprächskontext: fehlende Felder ergänzen + Aktion erben. Ein bekannter
        # Satelliten-Raum hat Vorrang vor einem geerbten Kontext-Raum (#370).
        conv_ctx.fill_intent(_source, intent, satellite_room=satellite_room)
        conv_ctx.inherit_action(_source, intent)

        # Raum-Fallback: zugewiesener Raum des Satelliten, falls kein Raum im Text genannt wurde
        # (analog zum UDP-direkt-Pfad in pipeline() — ging im gRPC/Proxy-Pfad verloren)
        if satellite_room and intent.room is None:
            log.debug(f"[{device}] Raum-Fallback: '{satellite_room}'")
            # Ohne Raum im Text lief die Geräte-Suche in parse() raumübergreifend —
            # die Geräte-Auflösung mit dem Fallback-Raum macht die NLU nachträglich (#411).
            nlu.apply_room_fallback(intent, satellite_room)

        log.info(
            f"[textcmd] Text: '{text}' → Intent: {intent.name} | "
            f"Raum: {intent.room} | Gerät: {intent.device} | Wert: {intent.value} | SpeakerUser: {speaker_user_id}",
            extra=TRANSCRIPT,
        )

        if (channel_type == "satellite" and intent.name in ("Smalltalk", "Unknown")
                and not answering and not classified
                and _overheard(text, _source, speaker_user_id)):
            return _logged("", "Ignored", intent)

        if intent.category_candidates:
            question = build_category_clarification_question(intent.category_candidates)
            category_candidates = [(cat, label) for cat, label, *_ in intent.category_candidates]
            options = {cat: (name, value, unit, is_open_close)
                       for cat, _, name, value, unit, is_open_close in intent.category_candidates}
            conv_ctx.set_clarification(_source, intent, category_candidates, kind="category", payload={"options": options})
            return _logged(question, "Clarification", intent)

        if intent.candidates:
            question = build_clarification_question(intent.candidates)
            conv_ctx.set_clarification(_source, intent, intent.candidates)
            return _logged(question, "Clarification", intent)

        # Mehrdeutiges Gerät im selben Raum, per Fuzzy-Match gefunden → Rückfrage (#261)
        if intent.device_candidates:
            question = build_device_clarification_question(intent.device_candidates)
            conv_ctx.set_clarification(_source, intent, intent.device_candidates, kind="device")
            return _logged(question, "Clarification", intent)

        if intent.name == "DeviceNotFound":
            room_suffix = f" im {intent.room}" if intent.room else ""
            return _logged(f"Ich kenne kein Gerät mit diesem Namen{room_suffix}.", "DeviceNotFound", intent)

        if intent.name == "CarQuery":
            answer = car_manager.answer_for_roomie(scope=intent.value or "all", roomie_id=_resolve_roomie_id(speaker_user_id))
        elif intent.name == "WeatherQuery":
            answer = weather.build_answer(scope=intent.value or "today")
        elif intent.name == "TimeQuery":
            answer = _time_answer()
        elif intent.name == "DateQuery":
            answer = _date_answer()
        elif intent.name == "SetPresence":
            if intent.value == "away":
                _set_speaker_presence(speaker_user_id, "away", source)
                answer = "Tschüss!"
            else:
                _set_speaker_presence(speaker_user_id, "home", source)
                answer = "Willkommen zuhause!"
        elif intent.name == "SetSleep":
            if intent.value == "asleep":
                _set_speaker_presence(speaker_user_id, "asleep", source)
                answer = "Gute Nacht!"
            else:
                _set_speaker_presence(speaker_user_id, "awake", source)
                answer = "Guten Morgen!"
        elif intent.name in ("StopIntent", "PauseIntent", "ResumeIntent"):
            cmd_type = {"StopIntent": "stop", "PauseIntent": "pause", "ResumeIntent": "resume"}[intent.name]
            source_device = source if source in {**udp_server.registered_devices(), **grpc_servicer.proxy_satellites()} else None
            targets = _resolve_targets(intent.room_id or source_device or "all")
            if intent.name == "StopIntent":
                for t in targets:
                    if alarm_manager.is_ringing(t):
                        alarm_manager.stop_ringing(t)
            for t in targets:
                udp_server.send_command(t, {"type": cmd_type})
            answer = ""
        elif intent.name == "SetDND":
            active = intent.value == "on"
            _apply_global_dnd(active)
            answer = "Nicht stören aktiv." if active else "Nicht stören deaktiviert."
        elif intent.name == "SetMute":
            active = intent.value == "on"
            _apply_global_mute(active)
            answer = "Mikrofone stumm." if active else "Mikrofone wieder aktiv."
        elif intent.name == "StartCapture":
            # Kein Self-Target-Race-Handling hier (anders als im UDP-Voice-Pfad oben) —
            # dieser Text-in/Text-out-Pfad hat keine Kontrolle über TTS-Timing beim Aufrufer.
            if not grpc_servicer.collector_connected():
                answer = "Der Collector ist nicht erreichbar."
            else:
                _start_collector_capture(intent.satellite_id, intent.capture_sample_type or "noise", intent.capture_mode)
                answer = "OK."
        elif intent.name == "StopCapture":
            if not grpc_servicer.collector_connected():
                answer = "Der Collector ist nicht erreichbar."
            else:
                _stop_collector_capture(intent.satellite_id)
                answer = "OK."
        elif intent.name == "SetAutomation":
            automation = intent.value.get("automation")
            enabled = intent.value.get("enabled", True)
            user = _user_manager.get_user_by_id(speaker_user_id) if speaker_user_id else None
            if not user:
                answer = "Ich weiß nicht, wer du bist — das kann ich so nicht einstellen."
            else:
                user.enable_automation(automation) if enabled else user.disable_automation(automation)
                grpc_servicer.push_automation_update(user.id, automation, enabled)
                answer = "Automation aktiviert." if enabled else "Automation deaktiviert."
        elif intent.name == "SetVolume":
            source_device = source if source in {**udp_server.registered_devices(), **grpc_servicer.proxy_satellites()} else None
            targets = _resolve_targets(intent.room_id or source_device or "all")
            if not targets:
                answer = "Keinen Satelliten gefunden."
            else:
                _apply_volume(targets, intent.value, intent.unit)
                answer = "OK."
        elif intent.name == "SetTimer":
            seconds = int(intent.value)
            label = intent.label or format_duration(seconds)
            timer_id = str(uuid.uuid4())
            fire_at = int(time.time()) + seconds
            room_id = intent.room_id or "all"
            source_device = source if source in {**udp_server.registered_devices(), **grpc_servicer.proxy_satellites()} else None
            metadata = {"room": room_id, "total_s": str(seconds)}
            user_id = _resolve_timer_user_id(speaker_user_id, source_device)
            if user_id:
                metadata["user_id"] = str(user_id)
            if grpc_servicer.timer_create(timer_id, label, fire_at, metadata):
                timer_display.add(timer_id, fire_at, seconds, room_id)
            answer = f"Timer für {format_duration(seconds)} gesetzt."
            if intent.label:
                answer = f"Timer für {format_duration(seconds)} gesetzt: {intent.label}."
        elif intent.name == "SetAlarm":
            target = source if source in {**udp_server.registered_devices(), **grpc_servicer.proxy_satellites()} else None
            if target is None:
                answer = "Einen Wecker kann ich nur auf einem Satelliten stellen."
            else:
                user_id = _resolve_alarm_user_id(speaker_user_id, target)
                weekday = intent.weekdays[0] if intent.weekdays else None
                if weekday is not None:
                    target_date = _alarm_weekday_to_date(weekday)
                    record = alarm_manager.create_alarm(target, intent.value, None, target_date.isoformat(), user_id)
                    weekday_name = _WEEKDAY_NAMES_DE[weekday]
                    conv_ctx.set_clarification(_source, None, [], kind="alarm_expand", payload={
                        "alarm_id": record["id"], "satellite_id": target, "time": intent.value, "weekday": weekday,
                    })
                    answer = (
                        f"Wecker für {weekday_name} um {intent.value} Uhr gestellt. "
                        f"Soll ich den Wecker von {weekday_name} bis Freitag anlegen?"
                    )
                else:
                    target_date = _next_alarm_date(intent.value)
                    alarm_manager.create_alarm(target, intent.value, None, target_date.isoformat(), user_id)
                    answer = f"Wecker gestellt für {_format_alarm_date(target_date)} um {intent.value} Uhr."
        elif intent.name == "DeleteAlarm":
            if intent.resolved_date is None:
                answer = "Für welchen Tag soll ich den Wecker löschen?"
            else:
                matches = alarm_manager.find_occurrences(None, intent.resolved_date)
                if intent.value:
                    matches = [m for m in matches if m["time"] == intent.value]
                if not matches:
                    answer = "Ich habe dafür keinen Wecker gefunden."
                else:
                    series_matches = [m for m in matches if m["weekdays"]]
                    for m in matches:
                        if m["weekdays"]:
                            alarm_manager.skip_occurrence(m["id"], intent.resolved_date.isoformat())
                        else:
                            alarm_manager.delete_alarm(m["id"])
                    answer = f"Ok, habe den Wecker für {_format_alarm_date(intent.resolved_date)} gelöscht."
                    if len(series_matches) == 1:
                        weekday_name = _WEEKDAY_NAMES_DE[intent.resolved_date.weekday()]
                        conv_ctx.set_clarification(_source, None, [], kind="alarm_delete_series",
                                                    payload={"alarm_id": series_matches[0]["id"]})
                        answer += f" Soll ich den Wecker für {weekday_name} bis Freitag löschen?"
        elif intent.name == "QueryAlarms":
            answer = _format_alarm_list(alarm_manager.get_alarm_records(), source)
        elif intent.name == "MessageQuery":
            answer = _read_and_consume_messages(_resolve_message_user_id(speaker_user_id, device or _source_device(source)), _source)
        elif intent.name == "SendMessage":
            target = _resolve_username(intent.value)
            if not target:
                answer = "Ich kenne diesen Namen nicht."
            elif not _resolve_message_user_id(speaker_user_id, device or _source_device(source)):
                answer = "Ich konnte dich gerade nicht zuordnen, deshalb kann ich keine Nachricht senden."
            else:
                conv_ctx.set_clarification(_source, None, [], kind="message_compose",
                                            payload={"recipient_id": target.id, "reply_to_id": None, "remaining": []})
                answer = "Was möchtest du ausrichten?"
        elif intent.name == "Smalltalk":
            sp = prepare_prompt(llm_system_prompt, iobroker) + _speaker_context(speaker_user_id, speaker_trusted)
            history = conv_ctx.get_llm_history(_source)
            with latency.stage("llm"):
                answer = tool_agent.run(
                    text, system_prompt=sp, history=history, user_id=speaker_user_id, trust_level=trust_level,
                )
            answer = (answer or "").strip()
            if answer:
                conv_ctx.add_llm_exchange(_source, text, answer)
                conv_ctx.set_smalltalk_active(_source, True)
            else:
                answer = "Das habe ich leider nicht verstanden."
        elif intent.name == "Query":
            answer = iobroker.answer_query(intent) or "Keine Antwort verfügbar."
            conv_ctx.update_from_intent(_source, intent)
        elif intent.name == "Unknown":
            sp = prepare_prompt(llm_system_prompt, iobroker) + _speaker_context(speaker_user_id, speaker_trusted)
            history = conv_ctx.get_llm_history(_source)
            with latency.stage("llm"):
                answer = tool_agent.run(
                    text, system_prompt=sp, history=history, user_id=speaker_user_id, trust_level=trust_level,
                )
            answer = (answer or "").strip()
            if answer:
                conv_ctx.add_llm_exchange(_source, text, answer)
            else:
                answer = "Das habe ich leider nicht verstanden."
        else:
            denied: list[str] = []
            offline: list[str] = []
            unsupported: list[str] = []
            name = _requester_name(speaker_user_id)
            with latency.stage("exec"):
                count = iobroker.execute(
                    intent, trust_level=trust_level, denied=denied,
                    requester_name=name, wait_confirm=True, offline=offline,
                    unsupported=unsupported,
                )
            if count > 0:
                conv_ctx.set_smalltalk_active(_source, False)
            if denied:
                answer = _denied_answer(denied, count, name)
            elif count == 0:
                answer = " ".join(unsupported) or "Keine Geräte gefunden."
            elif offline:
                answer = responses.offline(f"{', '.join(offline)} antwortet nicht — möglicherweise offline.")
            else:
                answer = responses.success("OK.", name)
            conv_ctx.update_from_intent(_source, intent)

        return _logged(answer, intent.name, intent)

    # ── Satellit-Steuerung: Volume / Mute / DND ───────────────────────────────
    _global_volume: int = 80          # 0-100
    _device_volume: dict[str, int] = {}
    _device_mute:   dict[str, bool] = {}
    _device_dnd:    dict[str, bool] = {}
    _last_spoken:   dict[str, str]  = {}  # last text sent as an answer (direct UDP, #569)

    # Activity-Tracking für den periodischen Rejuvenation-Restart (#162): statt eines
    # echten busy=True/False-Paars (fehleranfällig, da die Smalltalk-Follow-up-Logik
    # in einem eigenen Thread noch lange nach _handle_satellite_audio weiterläuft) wird
    # nur ein Zeitstempel je Gerät aktualisiert — "frei" heißt: seit dem letzten Touch
    # ist das Quiet-Window verstrichen. _device_dnd deckt zusätzlich Capture-/Sampling-
    # Modus ab (_on_set_capture setzt DND bereits).
    _device_last_activity: dict[str, float] = {}
    _FREE_QUIET_WINDOW_S = 60.0

    def _touch_activity(device: str) -> None:
        _device_last_activity[device] = time.monotonic()

    def _is_device_free(device: str) -> bool:
        last = _device_last_activity.get(device, 0.0)
        return (time.monotonic() - last) > _FREE_QUIET_WINDOW_S and not _device_dnd.get(device, False)

    def _send_audio(target: str, pcm: bytes, rate: int, label: str = ""):
        """Sendet PCM an einen Satelliten."""
        if grpc_servicer.routes_to_proxy(target):
            grpc_servicer.stream_audio_to_proxy(target, pcm, rate)
            log.info(f"{label}Announcement → {target} (via Proxy, streamed)")
        else:
            udp_server.send_tts(target, pcm, sample_rate=rate)
            log.info(f"{label}Announcement → {target} (via UDP)")

    # ── Playback-Busy-Gate (#304) ────────────────────────────────────────────
    # Einziger Punkt, über den TTS/Announcement-Audio an einen Satelliten geht:
    # verwirft, wenn der Satellit laut Busy-Flag gerade etwas anderes abspielt,
    # statt es zu überlagern (#304/#305). Busy wird beim Senden gesetzt und per
    # Hintergrund-Thread wieder freigegeben, sobald playback_done kommt — mit
    # einem generösen Timeout als Sicherheitsnetz falls das Ack mal verloren geht
    # (Paketverlust/Neustart), sonst bliebe der Satellit für immer stumm.
    _PLAYBACK_SAFETY_MARGIN_S = 5.0

    def _pcm_duration_s(pcm: bytes, rate: int) -> float:
        return (len(pcm) / 2 / rate) if rate else 0.0

    def _release_busy_after_playback(device: str, pcm: bytes, rate: int):
        timeout = _pcm_duration_s(pcm, rate) + _PLAYBACK_SAFETY_MARGIN_S
        mqtt_handler.wait_for_playback_done(device, timeout=timeout)
        mqtt_handler.clear_busy(device)

    def _begin_playback(device: str, pcm: bytes, rate: int):
        """Markiert `device` als beschäftigt und startet den Wartethread, der das
        Busy-Flag nach dem echten Wiedergabe-Ende (playback_done) wieder freigibt."""
        mqtt_handler.reset_playback_done(device)
        mqtt_handler.mark_busy(device)
        threading.Thread(target=_release_busy_after_playback, args=(device, pcm, rate),
                          daemon=True, name="playback-busy-release").start()

    def _dispatch_audio(target: str, pcm: bytes, rate: int, label: str = "") -> bool:
        """Gate-Funktion für alle TTS/Announcement-Sends (#304): verwirft, statt zu
        überlagern, wenn der Satellit bereits beschäftigt ist. Gibt False zurück wenn
        verworfen wurde."""
        if mqtt_handler.is_busy(target):
            log.info(f"{label}Announcement → {target} verworfen (Satellit spielt bereits etwas ab).")
            return False
        _begin_playback(target, pcm, rate)
        _send_audio(target, pcm, rate, label)
        return True

    def _resolve_targets(device: str = "", label: str = "", *, room_id: str = "", user_id: int = 0) -> list[str]:
        """Löst device/room/group/'all' auf eine Liste von Ziel-Geräten auf.

        room_id/user_id (#31) sind der neue, eindeutige Pfad über die DB-Zuweisung
        (Raum und/oder Person, AND-Verknüpfung wenn beide gesetzt) — wenn gesetzt,
        hat das Vorrang vor der alten device-String-Auflösung (Device-ID/Raumname/
        Gruppenname/"all").
        """
        all_devices = {**udp_server.registered_devices(), **grpc_servicer.proxy_satellites()}

        if room_id or user_id:
            if user_id:
                candidates = {s["device_id"] for s in satellite_manager.get_user_satellites(user_id)}
                if room_id:
                    candidates &= set(satellite_manager.get_room_satellite_ids(room_id))
            else:
                candidates = set(satellite_manager.get_room_satellite_ids(room_id))
            targets = [d for d in candidates if d in all_devices]
            if not targets:
                log.warning(f"{label}kein verbundener Satellit für room_id={room_id!r} user_id={user_id} — ignoriert.")
            return targets

        if device == "all":
            return list(all_devices.keys())
        if device in all_devices:
            return [device]
        room_lower = device.lower()

        # DB-Raum-Overrides laden (eine Query für alle Satelliten)
        db_room_map = satellite_manager.get_satellite_room_map()

        def _satellite_room(d: str, self_reported: str) -> str:
            return db_room_map.get(d, self_reported).lower()

        # Raum-Match: DB-Zuweisung hat Vorrang vor Eigenangabe
        targets = [d for d, r in all_devices.items() if _satellite_room(d, r) == room_lower]

        if not targets:
            # Gruppen referenzieren Satelliten direkt (#56)
            db_groups = room_manager.get_group_satellite_map()
            if room_lower in db_groups:
                targets = [d for d in db_groups[room_lower] if d in all_devices]

        if not targets:
            log.warning(f"{label}kein Satellit in Raum/Gruppe '{device}' — ignoriert.")
        return targets

    # ── Volume/Mute/DND Callbacks ─────────────────────────────────────────────

    def _on_volume(device: Optional[str], level: int):
        nonlocal _global_volume
        if device:
            _device_volume[device] = level
            log.info(f"Lautstärke {device}: {level}%")
            all_devices = {**udp_server.registered_devices(), **grpc_servicer.proxy_satellites()}
            room = all_devices.get(device, "")
            display_name = satellite_manager.resolve_satellite_name(device) or ""
            grpc_servicer.agent_satellite_update(device, room, "", True, volume=level, display_name=display_name)
        else:
            _global_volume = level
            for d in _resolve_targets("all"):
                _device_volume[d] = level
                mqtt_handler.publish_volume_set(d, level)
            log.info(f"Lautstärke global: {level}%")

    def _on_mute(device: str, muted: bool):
        if _device_mute.get(device) == muted:
            return
        _device_mute[device] = muted
        log.info(f"Mute {device}: {muted}")
        # Physischer Mute-Taster als Stop-Trigger für eine laufende Collector-Capture (#230) —
        # reine Einbahnstraße, Un-mute startet nichts automatisch neu.
        if muted and grpc_servicer.is_captured(device):
            _stop_collector_capture(device)
        all_devices = {**udp_server.registered_devices(), **grpc_servicer.proxy_satellites()}
        room = all_devices.get(device, "")
        display_name = satellite_manager.resolve_satellite_name(device) or ""
        grpc_servicer.agent_satellite_update(device, room, "", True, mute=muted, display_name=display_name)
        # #235 hat mute/set retained gemacht, damit Satelliten ihren Mute-State über
        # Reboots hinweg behalten — das setzt aber voraus, dass mute/set immer den
        # zuletzt bekannten Ist-Zustand trägt. Ein physischer Tastendruck ändert nur
        # mute/state, nie mute/set; ohne dieses Echo bleibt der retained set-Topic auf
        # dem alten Core-Kommando stehen und wird bei jedem Resubscribe erneut auf den
        # Satelliten angewendet, der sich damit gerade selbst entmutet hat (#239).
        mqtt_handler.publish_mute_set(device, muted)
        if room:
            for sibling, sibling_room in all_devices.items():
                if sibling != device and sibling_room.lower() == room.lower():
                    mqtt_handler.publish_mute_set(sibling, muted)
                    _device_mute[sibling] = muted

    def _on_dnd(device: str, active: bool):
        _device_dnd[device] = active
        mqtt_handler.publish_dnd_state(device, active)
        all_devices = {**udp_server.registered_devices(), **grpc_servicer.proxy_satellites()}
        room = all_devices.get(device, "")
        display_name = satellite_manager.resolve_satellite_name(device) or ""
        grpc_servicer.agent_satellite_update(device, room, "", True, dnd=active, display_name=display_name)
        log.info(f"DND {device}: {active}")

    def _push_led_brightness(device: str, percent: int):
        """Reicht die gespeicherte LED-Helligkeit eines Satelliten weiter: retained `set` an den
        Satelliten (er bekommt sie auch nach einem eigenen Neustart) und Meldung an den Adapter,
        solange der Satellit verbunden ist (#453)."""
        mqtt_handler.publish_led_brightness_set(device, percent)
        all_devices = {**udp_server.registered_devices(), **grpc_servicer.proxy_satellites()}
        if device in all_devices:
            grpc_servicer.agent_satellite_update(device, all_devices[device], "", True, led_brightness=percent)
        log.info(f"LED-Helligkeit {device}: {percent}%")

    def _on_led_brightness_state(device: str, percent: int):
        """Der Satellit meldet seine LED-Helligkeit (z.B. nach einem manuellen MQTT-Befehl). Weicht sie
        vom gespeicherten Wert ab, gewinnt der letzte Schreiber: Core übernimmt sie, damit Core und
        Satellit nicht gegeneinander arbeiten (#453)."""
        if satellite_manager.adopt_reported_led_brightness(device, percent):
            _push_led_brightness(device, percent)

    def _apply_global_dnd(active: bool):
        """Setzt DND auf allen bekannten Satelliten und publiziert den globalen State."""
        all_devices = {**udp_server.registered_devices(), **grpc_servicer.proxy_satellites()}
        for device in global_dnd_targets(active, _resolve_targets("all"), _device_dnd):
            _device_dnd[device] = active
            mqtt_handler.publish_dnd_state(device, active)
            # Offline satellites get no adapter update: it would report them as online.
            if device in all_devices:
                grpc_servicer.agent_satellite_update(device, all_devices[device], "", True, dnd=active)
        log.info(f"Globales DND: {active}")

    def _apply_global_mute(active: bool):
        """Setzt Mute auf allen bekannten Satelliten."""
        for device in _resolve_targets("all"):
            _device_mute[device] = active
            mqtt_handler.publish_mute_set(device, active)
        log.info(f"Globales Mute: {active}")

    def _apply_volume(targets: list[str], value: float, unit: str) -> int:
        """Setzt die Lautstärke auf den gegebenen Zielen — absolut (unit='%') oder
        relativ (unit='relative', value als vorzeichenbehaftetes Delta). Gibt den
        resultierenden Level des ersten Ziels zurück (für die Sprachantwort)."""
        result = _global_volume
        for d in targets:
            current = _device_volume.get(d, _global_volume)
            new_level = current + int(value) if unit == "relative" else int(value)
            new_level = max(0, min(100, new_level))
            _device_volume[d] = new_level
            mqtt_handler.publish_volume_set(d, new_level)
            result = new_level
        log.info(f"Lautstärke {targets}: {result}%")
        return result

    # ── Announcements ─────────────────────────────────────────────────────────

    def process_announcement(device: str, text: str, *, ssml: bool = False, room_id: str = "", user_id: int = 0):
        """Synthetisiert Text/SSML per TTS und sendet ihn an Raum/Person/Gerät/alle Satelliten."""
        if not tts.enabled:
            log.warning("Announcement ignoriert — TTS ist nicht konfiguriert.")
            return
        result = tts.synthesize_ssml(text) if ssml else tts.synthesize(text)
        if not result:
            return
        pcm, rate = _resample_to_16k(*result)
        targets = _resolve_targets(device, room_id=room_id, user_id=user_id)
        for target in targets:
            if _device_dnd.get(target):
                log.info(f"Announcement → {target} unterdrückt (DND aktiv).")
                continue
            if not _dispatch_audio(target, pcm, rate):
                continue
            if not ssml:
                # #253: proaktive Announcements/Notifications laufen nie über
                # add_llm_exchange() (kein User-Turn davor) — ohne das hier würde eine
                # kurz danach eintreffende Folge-Äußerung (z.B. durch den ungeklärten
                # Selbst-Trigger-Bug erneut geöffnetes Mikrofon, #226/#252) komplett ohne
                # Kontext beim LLM landen. SSML bewusst ausgenommen, sonst landet Markup
                # statt Sprachtext in der History.
                conv_ctx.record_tts(target, text)

    def process_room_announce(room: str, text: str):
        process_announcement(room, text)

    def process_ssml_announcement(room: str, ssml: str):
        process_announcement(room, ssml, ssml=True)

    mqtt_handler = MQTTHandler(cfg.get("mqtt", {}), audio_cfg)
    mqtt_handler.set_announcement_handler(process_announcement)
    mqtt_handler.set_room_announce_handler(process_room_announce)
    mqtt_handler.set_room_announce_ssml_handler(process_ssml_announcement)
    mqtt_handler.set_volume_handler(_on_volume)
    mqtt_handler.set_mute_handler(_on_mute)
    mqtt_handler.set_dnd_handler(_on_dnd)
    mqtt_handler.set_led_brightness_handler(_on_led_brightness_state)

    # BLE-Lokalisierung: Tags kommen aus der ble_tags-Tabelle (BleTagManager, #115) mit
    # user_id bereits aufgelöst.
    ble_cfg = {**cfg.get("ble", {}), "tags": ble_tag_manager.get_tag_records()}

    def _get_satellite_room(device: str) -> Optional[str]:
        all_devices = {**udp_server.registered_devices(), **grpc_servicer.proxy_satellites()}
        return all_devices.get(device)

    ble_engine = BleLocationEngine(ble_cfg, _get_satellite_room)
    alarm_manager = AlarmManager(
        db=get_db,
        on_fire=lambda record: _on_alarm_fire(record),
        play_asset_fn=mqtt_handler.publish_play_asset,
        set_volume_fn=mqtt_handler.publish_volume_set,
        get_volume_fn=lambda d: _device_volume.get(d, _global_volume),
        # TTS-Fallback, falls ein play_asset-Versuch nackt (#116) — _dispatch_alarm_tts/
        # grpc_servicer sind erst weiter unten definiert, gleiches Forward-Reference-
        # Muster wie _on_alarm_fire oben. Bewusst nicht _handle_feedback (#307/#308):
        # Alarme sollen durch DND klingeln, aber während Capture-Modus pausieren.
        announce_fn=lambda d, text: _dispatch_alarm_tts(d, text),
        is_captured_fn=lambda d: grpc_servicer.is_captured(d),
        reset_playback_done_fn=mqtt_handler.reset_playback_done,
        wait_playback_done_fn=mqtt_handler.wait_for_playback_done,
        ring_timeout_fn=lambda: _ringing_timeout("alarm_timeout_s"),
    )

    def _ringing_timeout(name: str) -> float:
        value = settings_manager.get_settings_dict("ringing").get(name)
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            return float(DEFAULT_RINGING_SETTINGS[name])

    # PTT an einem klingelnden Satelliten beendet das Klingeln (#595). Die Aufnahme,
    # die derselbe Tastendruck startet, ist dann meist leer und bleibt unbeantwortet.
    _ptt_dismissed: dict[str, float] = {}

    def _on_ptt_pressed(device: str) -> None:
        if alarm_manager.stop_ringing(device):
            _ptt_dismissed[device] = time.monotonic()

    mqtt_handler.set_ptt_pressed_handler(_on_ptt_pressed)

    # Restzeit laufender Timer auf dem LED-Ring (#599) — auf denselben Satelliten, auf
    # denen der Timer klingeln würde.
    timer_display = TimerDisplay(
        publish_fn=mqtt_handler.publish_timer,
        targets_fn=lambda room: [d for d in _resolve_targets(room) if not _device_dnd.get(d)],
        max_seconds_fn=lambda: int(_ringing_timeout("timer_display_max_s")),
    )
    timer_display.start()

    ask_chime = AskChime(
        play_asset_fn=mqtt_handler.publish_play_asset,
        reset_playback_done_fn=mqtt_handler.reset_playback_done,
        wait_playback_done_fn=mqtt_handler.wait_for_playback_done,
        end_wait_fn=mqtt_handler.signal_playback_done,
        is_busy_fn=mqtt_handler.is_busy,
        mark_busy_fn=mqtt_handler.mark_busy,
        clear_busy_fn=mqtt_handler.clear_busy,
        is_dnd_fn=lambda device: bool(_device_dnd.get(device)),
    )

    def _on_play_asset_result(device: str, asset_id: str, ok: bool) -> None:
        alarm_manager.on_play_result(device, asset_id, ok)
        ask_chime.on_play_result(device, asset_id, ok)

    mqtt_handler.set_play_asset_result_handler(_on_play_asset_result)

    # Messages (#234): Signalton + gelbes LED gehen nur an die eigenen Satelliten
    # des Users (owner_user_id), kein Broadcast wie bei Notify/Announce.
    def _on_message_created(user_id) -> None:
        user = _user_manager.get_user_by_id(user_id)
        if not user:
            return
        for sat in user.satellites:
            mqtt_handler.publish_play_asset(sat.device_id, "message_chime")
            mqtt_handler.publish_notifications_pending(sat.device_id, True)

    def _on_messages_all_consumed(user_id) -> None:
        user = _user_manager.get_user_by_id(user_id)
        if not user:
            return
        for sat in user.satellites:
            mqtt_handler.publish_notifications_pending(sat.device_id, False)

    message_manager = MessageManager(
        db=get_db,
        user_manager=_user_manager,
        on_created=_on_message_created,
        on_all_consumed=_on_messages_all_consumed,
    )
    mqtt_handler.set_message_handler(message_manager.create_message)

    def _on_ble_location_change(tag : BleTag, room, satellite, rssi):
        room_str = room or ""
        sat_str = satellite or ""
        payload = json.dumps({"label": tag.label, "mac": tag.mac, "room": room_str,
                              "satellite": sat_str, "rssi": rssi}, ensure_ascii=False)
        mqtt_handler.publish_raw(f"hannah/ble/{tag.label}/location", payload)
        grpc_servicer.agent_ble_update(tag.label, tag.mac, room_str, sat_str, rssi)

    def _on_ble_sighting(tag : BleTag):
        # BLE-Sichtung geht seit #294 durch die Presence-Fusion statt direkt
        # user.presence_state zu setzen — dort wird sie mit anderen Quellen (z.B. WLAN) gegeneinander gewichtet
        # statt bedingungslos "home" zu erzwingen. Kein explizites "weg" von hier aus
        # (schwacher Empfang ≠ Haus verlassen). Pro Report statt nur bei einem Standortwechsel,
        # sonst gilt ein durchgehend gesehener Tag nach ble_staleness_seconds als weg (#437).
        if tag.user_id:
            presence_manager.on_ble_sighting(tag.user_id)

    ble_engine.set_location_change_handler(_on_ble_location_change)
    ble_engine.set_sighting_handler(_on_ble_sighting)
    mqtt_handler.set_ble_report_handler(ble_engine.on_report)

    # Satellite-Online-Tracking: diff berechnen und per-device online/offline publishen
    _known_satellites: set[str] = set()
    _prev_satellite_map: dict[str, str] = {}

    def _on_satellite_change(satellite_map: dict[str, str]):
        nonlocal _known_satellites, _prev_satellite_map
        current = set(satellite_map.keys())
        ble_macs = ble_engine.get_all_macs()
        for device_id in current - _known_satellites:
            display_name = satellite_manager.resolve_satellite_name(device_id) or ""
            led_brightness = satellite_manager.get_satellite_led_brightness(device_id)
            grpc_servicer.agent_satellite_update(
                device_id, satellite_map[device_id], "", True,
                display_name=display_name, led_brightness=led_brightness,
            )
            # Core ist die Quelle der Wahrheit für die LED-Helligkeit (#453): der Satellit bekommt
            # sie beim Verbinden als retained `set`.
            mqtt_handler.publish_led_brightness_set(device_id, led_brightness)
            if not grpc_servicer.is_captured(device_id):
                # Stelle sicher, dass kein retained Capture-Modus aus einer
                # vorherigen Hannah-Session am Satelliten hängen geblieben ist.
                mqtt_handler.publish_sampling_mode(device_id, False)
            if ble_macs:
                mqtt_handler.publish_ble_watchlist(device_id, ble_macs)
            mqtt_handler.publish_asset_relevant(device_id, RELEVANT_ASSET_IDS)
        for device_id in _known_satellites - current:
            # Aktueller DB-Raum statt dem Raum vom Verbinden (#519): sonst überschreibt die
            # Offline-Meldung eine zwischenzeitliche Raumänderung beim Adapter mit dem alten Raum.
            grpc_servicer.agent_satellite_update(
                device_id,
                satellite_manager.get_satellite_room(device_id) or _prev_satellite_map.get(device_id, ""),
                "", False,
            )
        _known_satellites = current
        _prev_satellite_map = dict(satellite_map)
        nlu._satellites = {s["device_id"]: s["display_name"] for s in satellite_manager.get_satellites()}
    def _rephrase_text(text: str) -> str:
        """Lässt Hannah (LLM) einen Announcement-Text frei umformulieren.
        Gibt den Originaltext zurück wenn kein LLM verfügbar oder ein Fehler auftritt."""
        if llm is None:
            return text
        try:
            prompt = (
                "Du bist Hannah, eine 24-jährige Mitbewohnerin. "
                "Formuliere den folgenden Satz kurz und natürlich um — "
                "du redest mit deiner Mitbewohnerin, nicht mit einem Kunden. "
                "Behalte alle konkreten Details bei. "
                "Antworte nur mit dem umformulierten Satz, ohne Erklärung."
            )
            result = llm.chat(text, system_prompt=prompt)
            return result.strip() if result and result.strip() else text
        except Exception as e:
            log.warning(f"LLM-Rephrase fehlgeschlagen, nutze Original: {e}")
            return text

    def _maybe_reopen_smalltalk_mic(device: str) -> None:
        """Öffnet nach einer Smalltalk-Antwort das Mic des Satelliten erneut, wenn
        dieser das Follow-up-Listening-Setting aktiviert hat (#158). Das Silence-
        Timeout dafür lebt bereits in der Satelliten-Firmware (hannah_audio.c,
        8s-Fenster nach `listen`) — Core muss den Trigger nur erneut schicken,
        sobald die aktuelle TTS-Wiedergabe fertig abgespielt ist."""
        if _device_mute.get(device):
            return
        if not satellite_manager.get_satellite_smalltalk_followup(device):
            return
        mqtt_handler.reset_playback_done(device)

        def _reopen():
            mqtt_handler.wait_for_playback_done(device, timeout=15.0)
            mqtt_handler.publish_listen(device)
            _touch_activity(device)

        threading.Thread(target=_reopen, daemon=True, name="smalltalk-followup").start()

    def _listen_after_question(device: str, clarification_before: dict | None, answer: str) -> bool:
        """Opens the satellite's microphone once a question Hannah just asked has been
        played (#569). A question is a spoken answer with a question mark (also the ones
        the language model asks) or a clarification that was not pending before. Only call this when the answer was actually sent to the satellite:
        _begin_playback() has then cleared the playback_done event for it.
        Returns True if this turn asked a question."""
        pending = conv_ctx.get_clarification(device)
        if "?" not in answer and (pending is None or pending is clarification_before):
            return False
        if _device_mute.get(device):
            return True

        def _reopen():
            # Unlike the smalltalk follow-up this never listens without the ack: a long
            # message readout must not be recorded while it is still playing.
            if not mqtt_handler.wait_for_playback_done(device, timeout=120.0):
                log.warning(f"[{device}] Kein playback_done nach Rückfrage — Mikrofon bleibt zu.")
                return
            mqtt_handler.publish_listen(device)
            _touch_activity(device)

        threading.Thread(target=_reopen, daemon=True, name="question-followup").start()
        return True

    # Pending-Fragen: {room: (callback, timeout_timer)}
    # Wenn Hannah eine Frage stellt, wird die nächste Äußerung aus dem Raum
    # als Antwort gewertet und direkt an den Callback übergeben statt an NLU.
    _pending_questions: dict[str, tuple[Callable, threading.Timer]] = {}
    _pending_lock = threading.Lock()

    def _ask_fn(room: str, question: str, callback: Callable[[str], None]) -> None:
        targets = _resolve_targets(room)

        def _on_timeout():
            with _pending_lock:
                _pending_questions.pop(room, None)
            log.info(f"Pending-Frage für Raum '{room}' abgelaufen (keine Antwort in 60s).")

        def _ask_and_open_mics():
            # Gong vor der Frage (#587) — im Thread, damit der Aufrufer nicht wartet.
            if tts.enabled:
                ask_chime.play(targets)
            process_announcement(room, question)

            # Mic erst öffnen, wenn die Frage wirklich fertig abgespielt ist (#306) —
            # sonst hört der Satellit sich noch selbst reden. 60s-Antwort-Timeout
            # startet bewusst erst ab hier, nicht schon beim Senden der Frage.
            for target in targets:
                mqtt_handler.wait_for_playback_done(target, timeout=15.0)
                mqtt_handler.publish_listen(target)

            timer = threading.Timer(60.0, _on_timeout)
            with _pending_lock:
                old = _pending_questions.pop(room, None)
                if old:
                    old[1].cancel()
                _pending_questions[room] = (callback, timer)
            timer.start()

        threading.Thread(target=_ask_and_open_mics, daemon=True, name="ask-mic-open").start()

    # Voice-Enrollment-Dialog (hannah#8): eigener, Audio-basierter Turn-Taking-Mechanismus,
    # bewusst getrennt von _pending_questions oben (Transkript-basiert, für Trigger-Engine-
    # "ask"). _ask_enrollment_question dupliziert bewusst nur die zwei Zeilen aus _ask_fn statt
    # diesen wiederzuverwenden — sonst bliebe pro Turn ein unnötiger 60s-Zombie-Eintrag in
    # _pending_questions liegen, den niemand konsumiert.
    def _ask_enrollment_question(device_id: str, question: str) -> None:
        process_announcement(device_id, question)

        def _open_mic_when_ready():
            mqtt_handler.wait_for_playback_done(device_id, timeout=15.0)
            mqtt_handler.publish_listen(device_id)

        threading.Thread(target=_open_mic_when_ready, daemon=True, name="ask-mic-open").start()

    voice_enrollment = VoiceEnrollmentManager(
        _user_manager, voiceid_client,
        questions=voice_enrollment_cfg["questions"],
        target_speech_s=voice_enrollment_cfg["target_speech_s"],
        max_questions=voice_enrollment_cfg["max_questions"],
        ask_fn=_ask_enrollment_question,
        confirm_fn=lambda d, t: process_announcement(d, t),
    )

    def _on_start_voice_enrollment(requestor_id: int, user_id: int, device_id: str) -> tuple[bool, str]:
        if _get_satellite_room(device_id) is None:
            return False, f"Satellit '{device_id}' nicht verbunden."
        return voice_enrollment.start(requestor_id, user_id, device_id)

    def _try_answer_pending(device: str, room: str, transcript: str) -> bool:
        """Prüft ob eine offene Frage für diesen Raum wartet und leitet die Antwort weiter.
        Gibt True zurück wenn die Äußerung als Antwort konsumiert wurde."""
        with _pending_lock:
            entry = _pending_questions.pop(room, None)
        if not entry:
            return False
        callback, timer = entry
        timer.cancel()
        log.info(f"[{device}] Antwort auf offene Frage im Raum '{room}': {transcript!r}", extra=TRANSCRIPT)
        threading.Thread(target=callback, args=(transcript,), daemon=True, name="trigger-answer").start()
        return True

    def _trigger_set_state(state_id: str, value: object) -> None:
        grpc_servicer.agent_set_state(state_id, value)

    _PRESENCE_SETTERS = {
        "home": lambda roomie: residents.set_user_home(roomie),
        "away": lambda roomie: residents.set_user_away(roomie),
        "asleep": lambda roomie: residents.set_user_asleep(roomie),
        "awake": lambda roomie: residents.set_user_awake(roomie),
    }

    def _set_user_presence(user, state: str) -> None:
        """An explicit statement (voice command, trigger): stored on the Hannah user and, if
        linked, sent to Residents as well, even if nothing changes on Hannah's side (#574)."""
        user.presence_state = "home" if state == "awake" else state
        roomie_id = _user_manager.resolve_roomie_id(user.id)
        if roomie_id:
            _PRESENCE_SETTERS[state](roomie_id)

    def _set_speaker_presence(speaker_user_id: str, state: str, source: str) -> None:
        user = _user_manager.get_user_by_id(speaker_user_id)
        if not user:
            log.info(f"[{source}] Presence '{state}' not stored: speaker unknown.")
            return
        _set_user_presence(user, state)

    def _trigger_set_presence(roomie_id: str, state: str) -> None:
        # A trigger names a roomie. Without a Residents link the user of that name is meant.
        user = (_user_manager.get_user_by_linked_account("residents", f"{roomie_id}_roomie")
                or _user_manager.get_user_by_username(roomie_id))
        if user:
            _set_user_presence(user, state)
        else:
            _PRESENCE_SETTERS[state](roomie_id)

    def _schedule_trigger_timer(timer_id: str, label: str, fire_at: int, metadata: dict) -> None:
        grpc_servicer.timer_create(timer_id, label, fire_at, metadata)

    def _cancel_trigger_timer(timer_id: str) -> None:
        grpc_servicer.timer_cancel(timer_id)

    def _refresh_watch_more() -> None:
        grpc_servicer.agent_watch_more(list(trigger_engine.get_referenced_state_ids() | presence_manager.get_referenced_state_ids()))

    # PresenceSource-CRUD muss _refresh_watch_more() genauso anstoßen wie eine Trigger-
    # Änderung — sonst sieht ein bereits verbundener Adapter eine neu angelegte
    # iobroker_state-Quelle erst beim nächsten Reconnect (#294).
    def _create_presence_source(*args, **kwargs):
        result = presence_source_manager.create_source(*args, **kwargs)
        if result is not None:
            _refresh_watch_more()
        return result

    def _update_presence_source(*args, **kwargs):
        ok = presence_source_manager.update_source(*args, **kwargs)
        if ok:
            _refresh_watch_more()
        return ok

    def _delete_presence_source(*args, **kwargs):
        ok = presence_source_manager.delete_source(*args, **kwargs)
        if ok:
            _refresh_watch_more()
        return ok

    # Syslog-Ziel der Satelliten (#417): erst beim Start des gRPC-Servers angelegt, aber die
    # Settings-Änderung unten muss es schon kennen — der Closure löst es zur Laufzeit auf.
    syslog_target: Optional[SyslogTarget] = None

    def _update_setting_value(*args, **kwargs):
        ok = settings_manager.update_setting_value(*args, **kwargs)
        if ok and syslog_target is not None:
            syslog_target.refresh()  # ein geänderter Fallback gilt sofort
        return ok

    trigger_engine = TriggerEngine(
        db=get_db,
        announce_fn=process_announcement,
        rephrase_fn=_rephrase_text,
        ask_fn=_ask_fn,
        match_fn=llm.match,
        set_state_fn=_trigger_set_state,
        set_presence_fn=_trigger_set_presence,
        schedule_timer_fn=_schedule_trigger_timer,
        cancel_timer_fn=_cancel_trigger_timer,
        on_change=_refresh_watch_more,
    )

    def _on_state_update(state_id: str, raw: str) -> None:
        # Die Registry zuerst: sie ist die Datenquelle für NLU, Abfragen und Steuern (#387), und eine
        # Bestätigung (handle_state_update) soll schon den neuen Wert sehen.
        try:
            legacy_devices.apply_state_update(typed_devices, state_id, raw)
        except Exception:
            # Ein Fehler hier darf Bestätigungen, Trigger und Anwesenheit nicht stoppen.
            log.exception(f"[devices] Live-Update für {state_id} nicht in die Registry übernommen")
        iobroker.handle_state_update(state_id, raw)
        trigger_engine.on_state_update(state_id, raw)
        presence_manager.on_state_update(state_id, raw)

    def _json_to_raw(json_value: str) -> str:
        """Decode a JSON-encoded gRPC state value to a plain string for legacy handlers."""
        import json as _json
        try:
            parsed = _json.loads(json_value)
            if isinstance(parsed, bool):
                return "true" if parsed else "false"
            return str(parsed)
        except (ValueError, TypeError):
            return json_value

    # ------------------------------------------------------------------
    # Voice-Pipeline für gRPC: OGG/Opus → STT → NLU → TTS → OGG/Opus
    # Wird von SubmitVoice (Telegram, zukünftige Services) genutzt.

    def _handle_voice(
        audio_ogg: bytes, speaker_user_id: str = "", channel_type: str = "", channel_id: str = "",
    ) -> tuple[str, str, str, bytes]:
        """OGG/Opus bytes → (transcript, answer, intent_name, audio_ogg_out)"""
        # OGG → raw PCM (16kHz, mono, s16le)
        try:
            pcm_in = _ogg_opus_to_pcm16k(audio_ogg)
        except Exception as e:
            log.error(f"[grpc/voice] OGG→PCM-Decode fehlgeschlagen: {e}")
            return "", "Ich konnte die Sprachnachricht nicht verarbeiten.", "Unknown", b""

        audio_array = np.frombuffer(pcm_in, dtype=np.int16).astype(np.float32) / 32768.0

        try:
            transcript, _ = stt.transcribe(audio_array)
        except Exception as e:
            log.error(f"[grpc/voice] STT fehlgeschlagen: {e}")
            return "", "Ich konnte dich leider nicht verstehen.", "Unknown", b""

        if not transcript:
            return "", "Ich konnte dich leider nicht verstehen.", "Unknown", b""

        log.info(f"[grpc/voice] Transkript: {transcript!r}", extra=TRANSCRIPT)
        answer, intent_name = _handle_text(
            transcript, speaker_user_id, source=speaker_user_id or "grpc-voice",
            channel_type=channel_type or "grpc_voice", channel_id=channel_id, audio_array=audio_array,
        )

        # TTS → PCM → OGG/Opus
        audio_ogg_out = b""
        if tts.enabled and answer:
            result = tts.synthesize(answer)
            if result:
                pcm, sample_rate = result
                try:
                    audio_ogg_out = _pcm_to_ogg_opus(pcm, sample_rate)
                except Exception as e:
                    log.warning(f"[grpc/voice] PCM→OGG-Encode fehlgeschlagen: {e}")

        return transcript, answer, intent_name, audio_ogg_out

    def _resample_to_16k(pcm: bytes, rate: int) -> tuple[bytes, int]:
        if rate == 16000:
            return pcm, rate
        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        new_len = int(len(samples) * 16000 / rate)
        resampled = np.interp(
            np.linspace(0, len(samples) - 1, new_len),
            np.arange(len(samples)),
            samples,
        ).astype(np.int16)
        return resampled.tobytes(), 16000

    def _handle_satellite_audio(device: str, pcm_bytes: bytes) -> tuple[str, str, str, bytes, int]:
        """Misst die Stufen-Zeiten der Äußerung (#402) und verarbeitet sie in _process_satellite_audio."""
        timer = latency.start(device, len(pcm_bytes))
        result = None
        try:
            result = _process_satellite_audio(device, pcm_bytes)
            return result
        finally:
            timer.finish(result[2] if result else "Error")

    def _process_satellite_audio(device: str, pcm_bytes: bytes) -> tuple[str, str, str, bytes, int]:
        """
        Verarbeitet eine vollständige Satellit-Aufnahme via Go-Proxy:
        Raw PCM → STT → NLU → TTS → (transcript, answer, intent_name, tts_pcm, sample_rate)

        Löst den Sprecher selbst per VoiceID auf (#210) — unabhängig vom Proxy,
        der das Feld nicht mehr befüllt.
        """
        _touch_activity(device)
        with latency.stage("voiceid"):
            speaker_user_id, speaker_trusted = voiceid_client.identify(pcm_bytes)
        if is_hannah_self(speaker_user_id):
            log.info(f"[{device}] Audio als Hannahs eigene Stimme erkannt ({speaker_user_id}) — verworfen (#216).")
            return "", "", "Ignored", b"", 0
        try:
            audio_array = audio_mod.from_raw_pcm(pcm_bytes, audio_cfg)
        except Exception as e:
            log.error(f"[{device}] Satellit-Audio-Konvertierung fehlgeschlagen: {e}")
            return "", "Fehler bei der Audio-Verarbeitung.", "Unknown", b"", 0

        # Offene Voice-Enrollment-Frage für dieses Gerät? Dann Rohaudio direkt an den
        # Dialog liefern statt STT/NLU zu belasten — der Text wird dort nie gebraucht.
        if voice_enrollment.try_consume(device, audio_array, 16000):
            return "", "", "VoiceEnrollmentAnswer", b"", 0

        # Ad-hoc-Debug-Dump (Refs #226, 2026-08-19): Core bekam bei mehreren
        # Wakeword-Captures heute Nacht leere STT-Transkripte, obwohl die lokale
        # Satelliten-Debug-WAV (/debug/wav/capture, vor Proxy/Core) sauber klang.
        # Speichert exakt das, was hier ankommt -- direkter Vergleich gegen die
        # Satelliten-seitige WAV, um Proxy-Forwarding/Core-Konvertierung als
        # Fehlerquelle zu bestaetigen oder auszuschliessen. Best-effort, nie
        # blockierend. Ueber Env-Var HANNAH_DEBUG_AUDIO_DEVICE_ID gescoped statt
        # hart codiert -- sonst wuerde das jede echte Unterhaltung im Haushalt
        # mitschneiden, UND jede Aenderung des Zielgeraets (oder Abschalten)
        # braeuchte ihrerseits einen neuen Release-Zyklus, obwohl der ganze Punkt
        # ist, das hier nur kurzlebig zu brauchen. Standardmaessig leer = aus,
        # kein Deploy-Risiko. Temporaer, wieder rausnehmen sobald geklaert.
        _debug_dump_device_id = os.environ.get("HANNAH_DEBUG_AUDIO_DEVICE_ID", "")
        if _debug_dump_device_id and device == _debug_dump_device_id:
            try:
                stem = f"{int(time.time() * 1000)}_{device}"
                dbg_path = activity_log.save_audio_wav(audio_array, 16000, stem, subdir="debug_capture")
                log.info(f"[{device}] Debug-Aufnahme gespeichert: {dbg_path}")
            except Exception as e:
                log.warning(f"[{device}] Debug-Aufnahme fehlgeschlagen: {e}")

        try:
            with latency.stage("stt"):
                transcript, _ = stt.transcribe(audio_array)
        except Exception as e:
            log.error(f"[{device}] STT fehlgeschlagen: {e}")
            return "", "Ich konnte dich leider nicht verstehen.", "Unknown", b"", 0

        if not transcript:
            if time.monotonic() - _ptt_dismissed.pop(device, float("-inf")) < 15:
                return "", "", "Unknown", b"", 0  # PTT hat nur das Klingeln beendet (#595)
            return "", "Ich konnte dich leider nicht verstehen.", "Unknown", b"", 0

        log.info(f"[{device}] Satellit-Transkript: {transcript!r}"
                 + (f" (Sprecher: {speaker_user_id})" if speaker_user_id else ""), extra=TRANSCRIPT)

        # Offene Trigger-Frage? Dann Äußerung als Antwort konsumieren statt NLU-Routing.
        room = _get_satellite_room(device) or ""
        if room and _try_answer_pending(device, room, transcript):
            return transcript, "", "AnswerPending", b"", 0

        clarification_before = conv_ctx.get_clarification(device)
        answer, intent_name = _handle_text(
            transcript, speaker_user_id=speaker_user_id, source=device, device=device,
            channel_type="satellite", channel_id=device, audio_array=audio_array,
            speaker_trusted=speaker_trusted,
        )

        tts_pcm = b""
        sample_rate = 0
        if tts.enabled and answer:
            with latency.stage("tts"):
                # A volume change is acknowledged by the tone, not in words (#573). An error or an
                # answer with something added to it (pending messages) is still spoken.
                if intent_name == "SetVolume" and answer == "OK.":
                    result = tts.confirmation_tone()
                else:
                    result = tts.synthesize(answer)
            if result:
                tts_pcm, sample_rate = result
                tts_pcm, sample_rate = _resample_to_16k(tts_pcm, sample_rate)
                # Proxy-Pfad: Audio geht als Werte zurück statt über _dispatch_audio zu
                # laufen (der Proxy spielt es ab, nicht wir) — Busy-Gate (#304) daher
                # hier direkt geprüft/gesetzt statt über _send_audio.
                if mqtt_handler.is_busy(device):
                    log.info(f"[{device}] TTS-Antwort verworfen (Satellit spielt bereits etwas ab).")
                    tts_pcm, sample_rate = b"", 0
                else:
                    _begin_playback(device, tts_pcm, sample_rate)
                    log.info(f"[{device}] TTS: {len(tts_pcm)} Bytes @ {sample_rate} Hz")
            else:
                log.warning(f"[{device}] TTS: synthesize() lieferte kein Ergebnis für Antwort: {answer!r}", extra=TRANSCRIPT)
        elif not answer:
            log.debug(f"[{device}] Keine Antwort (z.B. Ignored) — kein TTS")
        else:
            log.debug(f"[{device}] TTS deaktiviert — keine Audio-Antwort")

        asked = bool(tts_pcm) and _listen_after_question(device, clarification_before, answer)
        if not asked and intent_name == "Smalltalk" and tts_pcm:
            _maybe_reopen_smalltalk_mic(device)

        return transcript, answer, intent_name, tts_pcm, sample_rate

    udp_cfg = cfg.get("udp", {})
    _discovery_topic   = udp_cfg.get("discovery_topic", "hannah/server")
    _own_advertise_host = udp_cfg.get("advertise_host", "")
    _own_udp_port      = int(udp_cfg.get("port", 7775))

    def _on_proxy_discovery(host, port: int):
        """
        Wird vom RegisterProxy-Handler aufgerufen:
        - Proxy verbunden:  host/port sind die UDP-Adresse des Proxys → an Satelliten publizieren
        - Proxy getrennt:   host=None → eigene UDP-Adresse wiederherstellen
        """
        if host:
            log.info(f"Discovery: Proxy-Adresse publizieren → {host}:{port}")
            mqtt_handler.publish_discovery(udp_host=host, udp_port=port, topic=_discovery_topic)
        else:
            log.info("Discovery: eigene Hannah-Adresse wiederherstellen")
            mqtt_handler.publish_discovery(udp_host=_own_advertise_host, udp_port=_own_udp_port, topic=_discovery_topic)

    # ── ioBroker-Adapter gRPC-Callbacks ──────────────────────────────────────

    def _on_agent_state_initial(state_id: str, value: str) -> None:
        # Startwert eines beobachteten States: nur der Trigger-Cache wird still vorbelegt. Registry,
        # Bestätigungen, Anwesenheit und Auto-Handler sehen keine Änderung, denn es gab keine.
        trigger_engine.seed_state(state_id, value)

    def _on_agent_state(state_id: str, value: str, _ack=None, _ts=None, _canonical_key: str = ""):
        # Der canonical_key des Adapters wird nicht mehr gebraucht: die Registry findet den Slot über die state_id.
        _on_state_update(state_id, value)
        # Route to handlers that expect slash-notation topics and plain string values
        topic = state_id.replace(".", "/")
        raw = _json_to_raw(value)
        for _ct in car_manager:
            if topic.startswith(_ct.topic_prefix):
                _ct.update(topic, raw)

    def _on_weather_update(update: pb.AgentWeatherUpdate) -> None:
        weather.apply_update(update)

    _RESIDENT_TYPE_CLASSES = {
        pb.ResidentType.ROOMIE: Roomie,
        pb.ResidentType.GUEST: Guest,
        pb.ResidentType.PET: Pet,
    }
    _RESIDENT_TYPE_BY_SEGMENT = {
        "roomie": pb.ResidentType.ROOMIE,
        "guest": pb.ResidentType.GUEST,
        "pet": pb.ResidentType.PET,
    }

    def _on_agent_resident(roomie_id: str, display_name: str | None, presence_state: int | None, resident_type: pb.ResidentType, mood_level: int | None = None):
        # Residents-Update via gRPC. residents ist per late-binding sichtbar
        # (wird kurz nach grpc_servicer gesetzt). display_name/presence_state/mood_level
        # sind None, wenn das AgentResident-Update das jeweilige Feld nicht gesetzt hatte
        # (proto3 optional) — Resident.update() lässt in dem Fall den bisherigen Wert stehen (#206).
        cls = _RESIDENT_TYPE_CLASSES.get(resident_type)
        if cls is None:
            log.warning(f"Unbekannter/unspezifizierter resident_type '{resident_type}' für {roomie_id}")
            return
        resident = residents.get_or_create(roomie_id, cls)
        first_report = resident.presence_state is None
        resident.update(display_name, presence_state, mood_level)
        # The first report raises no arrival/departure, so hand it to the user here (#574).
        if first_report and presence_state is not None and cls is Roomie:
            user = _user_manager.get_user_by_linked_account("residents", resident.id)
            if user and not user.presence_known:
                user.presence_state = _user_presence_state(resident)

    def _on_agent_send_residents(residents_list):
        # Initial-Snapshot beim Adapter-Connect: alle Residents in einem Schwung
        # nachziehen, statt auf das nächste Einzel-Update pro Resident zu warten.
        for r in residents_list:
            _on_agent_resident(
                r.roomie_id,
                r.name if r.HasField("name") else None,
                r.presence_state if r.HasField("presence_state") else None,
                r.type,
                r.mood_level if r.HasField("mood_level") else None,
            )

    def _on_agent_text_command(text: str) -> tuple[str, str]:
        log.info(f"[iobroker] Anfrage: {text!r}", extra=TRANSCRIPT)
        return _handle_text(text, source="iobroker", channel_type="iobroker")

    def _on_agent_set_resident(resident_id: str, presence_state: int, resident_type: pb.ResidentType):
        residents.set_presence(resident_id, presence_state, resident_type)

    def _on_agent_satellite_control(room: str, key: str, value: object, device_id: str = ""):
        all_devices = {**udp_server.registered_devices(), **grpc_servicer.proxy_satellites()}
        if device_id:
            targets = [device_id] if device_id in all_devices else []
        else:
            targets = _resolve_targets(room, label="[satellite_control] ")
        if key == "mute":
            for d in targets:
                _device_mute[d] = bool(value)
                mqtt_handler.publish_mute_set(d, bool(value))
        elif key == "dnd":
            targets = dnd_control_targets(device_id, targets)
            for d in targets:
                _device_dnd[d] = bool(value)
                mqtt_handler.publish_dnd_state(d, bool(value))
                # Offline satellites get no adapter update: it would report them as online.
                if d in all_devices:
                    grpc_servicer.agent_satellite_update(d, all_devices[d], "", True, dnd=bool(value))
        elif key == "volume":
            for d in targets:
                _device_volume[d] = int(value)
                mqtt_handler.publish_volume_set(d, int(value))
        elif key == "led_brightness":
            percent = int(value)
            if not 0 <= percent <= 100:
                log.warning(f"[satellite_control] led_brightness {percent} außerhalb von 0-100 — ignoriert.")
                return
            for d in targets:
                if satellite_manager.set_satellite_led_brightness(d, percent):
                    _push_led_brightness(d, percent)
        elif key == "capture":
            # capture ist immer device_id-gebunden (nie Raum-Broadcast, #230) —
            # targets ist hier trotzdem eine Liste, weil device_id oben nicht immer gesetzt sein muss.
            for d in targets:
                _send_capture_command(pb.CaptureCommand(
                    device_id=d,
                    sample_type=value.sample_type,
                    capture_mode=value.capture_mode,
                    stop=value.stop,
                ))
        elif key in ("announcement", "announcement_ssml", "announcement_rephrase"):
            if tts.enabled:
                text = str(value)
                if key == "announcement_rephrase":
                    text = _rephrase_text(text)
                result = (tts.synthesize_ssml(text) if key == "announcement_ssml"
                          else tts.synthesize(text))
                if result:
                    pcm, rate = _resample_to_16k(*result)
                    for d in targets:
                        _dispatch_audio(d, pcm, rate, label="[satellite_control] ")
        via = f"device_id={device_id!r}" if device_id else f"room={room!r}"
        log.info(f"[satellite_control] {via} {key}={value!r} → {len(targets)} Satelliten")

    _iobroker_ready: bool = False

    def _on_alarm_fire(record: dict):
        """AlarmManager.on_fire — TTS-Ansage beim Auslösen. Der eigentliche Klingel-Loop
        (Weckton + alternierende Lautstärke) läuft separat in AlarmManager selbst (#4)."""
        label = record.get("label")
        text = f"Wecker! {label}." if label else "Wecker! Guten Morgen!"
        _dispatch_alarm_tts(record["satellite_id"], text)

    def _on_timer_fired(timer_id: str, label: str, metadata: dict):
        trigger_id = metadata.get("trigger_id")
        if trigger_id:
            log.info(f"[timer] Delay-Timer gefeuert für Trigger '{trigger_id}'")
            trigger_engine.fire_delayed(trigger_id)
            return

        timer_display.remove(timer_id)
        room = metadata.get("room", "all")
        targets = [d for d in _resolve_targets(room) if not _device_dnd.get(d)]
        if not targets:
            return

        # TTS vorab synthetisieren damit Jingle + TTS nahtlos aufeinanderfolgen
        text = f"Dein Timer ist abgelaufen: {label}."
        tts_pcm: Optional[tuple] = None
        if tts.enabled:
            result = tts.synthesize(text)
            if result:
                tts_pcm = _resample_to_16k(*result)

        def _announce_label(device: str) -> None:
            pcm, rate = tts_pcm
            mqtt_handler.reset_playback_done(device)
            _send_audio(device, pcm, rate, label="[timer] ")
            mqtt_handler.wait_for_playback_done(device, timeout=_pcm_duration_s(pcm, rate) + _PLAYBACK_SAFETY_MARGIN_S)

        # Klingelt wie ein Wecker bis Stopp, PTT oder Timeout (#596)
        alarm_manager.start_ringing(
            targets, "timer_jingle", text, _ringing_timeout("timer_timeout_s"),
            intro=_announce_label if tts_pcm else None,
        )

    def _on_timer_list(timers: list) -> None:
        trigger_engine.reconcile_timers(timers)
        timer_display.sync(timers)

    def _on_timer_connected():
        if _iobroker_ready:
            grpc_servicer.timer_send_ready()
            grpc_servicer.timer_list_request()

    def _on_set_capture(device_id: str, enabled: bool, sample_type: str = "noise"):
        _device_dnd[device_id] = enabled
        mqtt_handler.publish_sampling_mode(device_id, enabled, sample_type)
        log.info(f"[capture] Satellit '{device_id}' Capture-Modus: {'an' if enabled else 'aus'} type={sample_type} (DND={'an' if enabled else 'aus'})")

    # ------------------------------------------------------------------
    # Voice Collector Control (#230) — Hannah-initiierte Start/Stop-Befehle an den
    # Collector über den CollectorConnect-Stream (nicht zu verwechseln mit dem
    # bestehenden Collector-initiierten RequestSatelliteCapture-Pfad oben).

    # CAPTURE_MODE_MANUAL (hannah-proto) ist deprecated — deckungsgleich mit PTT,
    # NLU mappt "manuell" bereits auf "ptt", hier taucht der String "manual" nie auf.
    _CAPTURE_MODE_MAP = {
        "ptt":    pb.CaptureMode.CAPTURE_MODE_PTT,
        "plink":  pb.CaptureMode.CAPTURE_MODE_PLINK,
    }

    def _make_sample_type(sample_type: str) -> pb.SampleType:
        if sample_type == "hey_hannah":
            return pb.SampleType(hey_hannah=pb.HeyHannahSample())
        return pb.SampleType(noise=pb.NoiseSample())

    def _send_capture_command(cmd: pb.CaptureCommand) -> bool:
        ok = grpc_servicer.collector_send_command(cmd)
        log.info(f"[collector] {'Stop' if cmd.stop else 'Start'}-Command für '{cmd.device_id}': {'gesendet' if ok else 'Collector nicht verbunden'}")
        return ok

    def _start_collector_capture(device_id: str, sample_type: str, capture_mode: Optional[str] = None) -> bool:
        return _send_capture_command(pb.CaptureCommand(
            device_id=device_id,
            sample_type=_make_sample_type(sample_type),
            capture_mode=_CAPTURE_MODE_MAP.get(capture_mode, pb.CaptureMode.CAPTURE_MODE_UNSPECIFIED),
        ))

    def _stop_collector_capture(device_id: str) -> bool:
        return _send_capture_command(pb.CaptureCommand(device_id=device_id, stop=True))

    def _on_trigger_plink(device_id: str, record_duration: float):
        import time
        from hannah.plink import get_plink_pcm
        _touch_activity(device_id)
        plink_wav = cfg.get("plink_wav_path", "")
        pcm, plink_duration = get_plink_pcm(plink_wav)
        mqtt_handler.reset_playback_done(device_id)
        _send_audio(device_id, pcm, 16000, label="[plink] ")
        if not mqtt_handler.wait_for_playback_done(device_id, timeout=plink_duration + 1.0):
            log.warning(f"[plink] Kein playback_done von '{device_id}' erhalten (alte Firmware?) — Fallback-Sleep")
            time.sleep(plink_duration + 0.1)
        mqtt_handler.publish_virtual_ptt(device_id, True)
        log.info(f"[plink] Virtual PTT AN für {record_duration}s → {device_id}")
        time.sleep(record_duration)
        mqtt_handler.publish_virtual_ptt(device_id, False)
        log.info(f"[plink] Virtual PTT AUS → {device_id}")
        _touch_activity(device_id)

    def _on_agent_device_snapshot(devices):
        iobroker.handle_device_snapshot(devices)
        try:
            legacy_devices.load_snapshot(typed_devices, devices)
        except Exception:
            log.exception("[devices] v1-Snapshot nicht in die Registry klassifiziert")
        # Trigger-State-Cache still nachziehen (kein Feuern) — sonst kennt die
        # TriggerEngine nach einem Core-Neustart also/unless-States erst nach der
        # nächsten echten Änderung (#141).
        trigger_engine.seed_from_snapshot({d.state_id: d.value.value for d in devices})
        # Kein sync_rooms() hier: der Snapshot enthält nur Räume mit mindestens einem Gerät —
        # Räume ohne Gerät (z.B. nur ein Satellit drin) würden fälschlich als verschwunden
        # behandelt und gelöscht.
        # Raum-Lebenszyklus läuft ausschließlich über _on_agent_room_snapshot() (siehe
        # dort), das den vollständigen, geräteunabhängigen enum.rooms.*-Katalog bekommt (#134).
        nlu._rooms = _nlu_rooms()
        _mark_iobroker_ready()

    def _on_agent_typed_snapshot(devices):
        typed_devices.handle_typed_snapshot(devices)
        _mark_iobroker_ready()

    def _mark_iobroker_ready():
        # Ein Snapshot beider API-Generationen zählt: ohne TimerReady stellt der
        # Timer Service keinen abgelaufenen Timer zu (#586).
        nonlocal _iobroker_ready
        _iobroker_ready = True
        grpc_servicer.timer_send_ready()
        grpc_servicer.timer_list_request()

    def _on_agent_room_snapshot(rooms):
        # Full enum.rooms.* catalog, independent of devices — keeps RoomManager
        # aware of rooms that don't have any device (and thus no AgentDeviceSnapshot
        # entry) yet, e.g. right before provisioning the first satellite into them.
        orphaned = room_manager.sync_rooms({r.room_id: dict(r.display_names).get("de") or r.room_id for r in rooms})
        for device_id, room_id in orphaned:
            grpc_servicer.agent_satellite_deleted(device_id, room_id)
        # Die Anzeigenamen der NLU-Räume stammen aus diesem Katalog (#387): ein v2-Adapter liefert
        # Geräte und Räume getrennt, die Namen können nach den Geräten ankommen.
        nlu._rooms = _nlu_rooms()

    def _on_agent_connect():
        state_ids = trigger_engine.get_referenced_state_ids() | presence_manager.get_referenced_state_ids()
        if state_ids:
            log.info(f"[grpc] ioBroker-Adapter connected — WatchMore: {len(state_ids)} states (trigger + presence)")
            grpc_servicer.agent_watch_more(list(state_ids))
        for tag, room, satellite, rssi in ble_engine.get_current_locations():
            grpc_servicer.agent_ble_update(tag.label, tag.mac, room or "", satellite or "", rssi)
        # Presence-Updates, die zwischen Core-Start und Adapter-Connect entstanden sind
        # (z.B. eine BLE-Sichtung), wurden beim Push Richtung ioBroker nie zugestellt —
        # hier einmalig nachziehen. Nur "anwesend", nie "weg" (siehe dump_present_users).
        _user_manager.dump_present_users()

    def _on_agent_ask_resident(correlation_id: str, room: str, question: str) -> None:
        log.info(f"[grpc/ask] corr={correlation_id!r} room={room!r} question={question!r}", extra=TRANSCRIPT)
        def _answer_callback(answer: str) -> None:
            log.info(f"[grpc/ask] Antwort corr={correlation_id!r}: {answer!r}", extra=TRANSCRIPT)
            grpc_servicer.agent_resident_answered(correlation_id, answer)
        _ask_fn(room, question, _answer_callback)

    # gRPC-Servicer wird hier erstellt damit _on_arrival/_on_departure Events pushen können.
    # get_satellites und get_car_state sind Lambdas (late binding) — udp_server ist
    # zum Zeitpunkt des Aufrufs bereits gesetzt.
    # Schreiben über die typisierte Registry (#386): SetSlot an v2-Adapter, SetState mit der state_id
    # des Slots an v1-Adapter. grpc_servicer/iobroker sind beim Aufruf gesetzt (late binding).
    device_control = DeviceController(
        typed_devices,
        send_set_slot=lambda device_id, slot_id, value: grpc_servicer.agent_set_slot(device_id, slot_id, value),
        send_set_state=lambda state_id, value: iobroker.set_state(state_id, value),
    )

    # Sprachbefehle steuern über die Registry und den DeviceController (#387)
    iobroker.set_slot_control(typed_devices, device_control, lambda: nlu._rooms)
    tool_agent.set_device_control(device_control)

    def _on_agent_slot_update(update):
        typed_devices.handle_slot_update(update)
        device_control.handle_slot_update(update)
        iobroker.handle_slot_ack(update)

    version_checker = VersionChecker(lambda: settings_manager.get_settings_dict("version_check"))

    grpc_servicer = HannahServicer(
        user_manager=_user_manager,
        satellite_manager=satellite_manager,
        handle_text=_handle_text,
        handle_voice=_handle_voice,
        announce=process_announcement,
        notificate=lambda text, severity: process_notification(text, severity),
        get_satellites=lambda: {
            **udp_server.registered_devices_full(),
            **{dev: {"room": info["room"], "addr": info["addr"]} for dev, info in grpc_servicer.proxy_satellites_full().items()},
        },
        get_car_state=lambda: car_manager.first_state,
        get_all_cars=lambda: [(t.state, t.home_address) for t in car_manager],
        handle_satellite_audio=_handle_satellite_audio,
        enroll_voiceprint=voiceid_client.enroll,
        start_voice_enrollment=_on_start_voice_enrollment,
        disable_udp=lambda: udp_server.stop(),
        enable_udp=lambda: udp_server.start(),
        on_proxy_discovery=_on_proxy_discovery,
        on_satellite_change=_on_satellite_change,
        control_device=lambda device_id, state, value, trust_level: iobroker.control_direct(
            device_id, state, value, trust_level=trust_level
        ),
        control_slot=lambda device_id, slot_id, value, trust_level: device_control.set_slot(
            device_id, slot_id, value, trust_level=trust_level
        ),
        get_typed_devices=typed_devices.devices,
        on_agent_state=_on_agent_state,
        on_agent_state_initial=_on_agent_state_initial,
        on_agent_resident=_on_agent_resident,
        on_agent_text_command=_on_agent_text_command,
        on_agent_connect=_on_agent_connect,
        on_agent_set_resident=_on_agent_set_resident,
        on_agent_satellite_control=_on_agent_satellite_control,
        on_agent_device_snapshot=_on_agent_device_snapshot,
        on_agent_typed_snapshot=_on_agent_typed_snapshot,
        on_agent_slot_update=_on_agent_slot_update,
        on_agent_device_availability=typed_devices.handle_device_availability,
        on_agent_send_residents=_on_agent_send_residents,
        on_agent_room_snapshot=_on_agent_room_snapshot,
        on_weather_update=_on_weather_update,
        on_trigger_firmware_update=lambda device: mqtt_handler.publish_ota_ok(device),
        on_trigger_satellite_restart=lambda device: (
            mqtt_handler.publish_restart(device),
            satellite_manager.mark_restarted(device),
        ),
        on_led_brightness=_push_led_brightness,
        on_timer_fired=_on_timer_fired,
        on_timer_list=_on_timer_list,
        on_timer_connected=_on_timer_connected,
        on_timer_cancelled=lambda timer_id: timer_display.remove(timer_id),
        on_set_capture=_on_set_capture,
        on_trigger_plink=_on_trigger_plink,
        on_agent_ask_resident=_on_agent_ask_resident,
        provision_satellite=satellite_manager.provision_satellite,
        pair_satellite=satellite_manager.pair_satellite,
        resolve_satellite_room=satellite_manager.get_satellite_room,
        upsert_satellite=satellite_manager.upsert_satellite,
        get_rooms=room_manager.get_rooms,
        get_groups=room_manager.get_groups,
        create_group=room_manager.create_group,
        update_group=room_manager.update_group,
        delete_group=room_manager.delete_group,
        set_group_satellites=room_manager.set_group_satellites,
        get_db_satellites=satellite_manager.get_satellites,
        set_satellite_room=satellite_manager.set_satellite_room,
        set_satellite_display_name=satellite_manager.set_satellite_display_name,
        set_satellite_owner=satellite_manager.set_satellite_owner,
        get_trigger_records=trigger_engine.get_trigger_records,
        create_trigger=trigger_engine.create_trigger,
        update_trigger=trigger_engine.update_trigger,
        delete_trigger=trigger_engine.delete_trigger,
        get_alarm_records=alarm_manager.get_alarm_records,
        create_alarm=alarm_manager.create_alarm,
        update_alarm=alarm_manager.update_alarm,
        delete_alarm=alarm_manager.delete_alarm,
        get_categories=settings_manager.get_categories,
        get_settings_records=settings_manager.get_settings,
        update_setting_value=_update_setting_value,
        get_ble_tag_records=ble_tag_manager.get_tag_records,
        create_ble_tag=ble_tag_manager.create_tag,
        update_ble_tag=ble_tag_manager.update_tag,
        delete_ble_tag=ble_tag_manager.delete_tag,
        get_car_records=car_registry.get_car_records,
        create_car=car_registry.create_car,
        update_car=car_registry.update_car,
        delete_car=car_registry.delete_car,
        get_presence_source_records=presence_source_manager.get_source_records,
        create_presence_source=_create_presence_source,
        update_presence_source=_update_presence_source,
        delete_presence_source=_delete_presence_source,
        # `residents` ist erst weiter unten definiert (ResidentsClient) — Lambda löst das
        # Forward-Reference-Problem (gleiches Muster wie get_satellites oben mit grpc_servicer).
        get_residents=lambda: residents.all_residents(),
        on_automation_register=lambda automation: [
            u.id for u in _user_manager.get_users_with_automation_enabled(automation)
        ],
        list_activity=activity_log_manager.list_activity,
        stream_activity_audio=activity_log_manager.get_audio_chunks,
        public_versions=version_checker.public_versions,
        create_message=message_manager.create_message,
        list_messages=message_manager.get_messages,
        delete_message=message_manager.delete_message,
    )

    iobroker.set_setter(grpc_servicer.agent_set_state)

    # ------------------------------------------------------------------
    # Residents + Callbacks (referenzieren grpc_servicer für Event-Push)
    # Presence-Updates kommen via gRPC (_on_agent_resident); MQTT wird nur noch
    # für das Zurückschreiben von Presence-States in den Residents-Adapter genutzt.

    residents = ResidentsClient(cfg.get("residents", {}))
    residents.set_setter(grpc_servicer.agent_set_resident)
    residents.set_mood_setter(grpc_servicer.agent_set_resident_mood)

    # Rückrichtung: wenn Hannah (nicht ioBroker) als erstes von einer Presence-Änderung
    # eines verlinkten Users erfährt, an den Residents-Adapter zurückpushen.
    def _push_user_presence(roomie_id: str, is_home: bool, resident_type: str):
        known = residents.get_or_null(roomie_id, Guest if resident_type == "guest" else Roomie)
        if known and known.presence_state is not None and known.is_home() == is_home:
            return  # Residents already says so, mostly because the change came from there
        if resident_type == "guest":
            (residents.set_guest_home if is_home else residents.set_guest_away)(roomie_id)
        else:
            (residents.set_user_home if is_home else residents.set_user_away)(roomie_id)

    _user_manager.set_residents_pusher(_push_user_presence)

    def _push_user_mood(roomie_id: str, mood: int, resident_type: str):
        residents.set_mood(roomie_id, mood, _RESIDENT_TYPE_BY_SEGMENT.get(resident_type, pb.ResidentType.ROOMIE))

    _user_manager.set_mood_pusher(_push_user_mood)

    # Ordnet resident.presence_state (Adapter-Tristate-Int) auf Users Tristate-Feld ab —
    # alle drei Pull-Handler (arrival/departure/sleep_changed) schreiben unabhängig von
    # ihrem eigenen Auslöser den vollen, aktuellen Zustand aus resident selbst, statt
    # jeweils nur ihren eigenen Teilaspekt zu setzen (hannah#309, Nachfolger von #298):
    # Resident.update() feuert alle drei Events aus derselben atomaren Aktualisierung,
    # daher konvergieren separat threaded Handler hier immer auf denselben Zielwert,
    # statt sich (wie zuvor bei zwei unabhängigen Booleans) gegenseitig zu überschreiben.
    _RESIDENT_PRESENCE_STATE_MAP = {
        AWAY_PRESENCE_STATE: "away",
        HOME_PRESENCE_STATE: "home",
        NIGHT_PRESENCE_STATE: "asleep",
    }

    def _user_presence_state(resident: Resident) -> str:
        return _RESIDENT_PRESENCE_STATE_MAP.get(resident.presence_state, "away")

    def _on_resident_arrival(resident: Resident):
        if isinstance(resident, Roomie):
            user = _user_manager.get_user_by_linked_account("residents", resident.id)
            if not user:
                log.info(f"Resident '{resident.roomie_id}' ohne Hannah-User-Link — Arrival ignoriert (#287).")
                return
            user.presence_state = _user_presence_state(resident)
        elif isinstance(resident, Guest):
            process_announcement("all", "Es ist Besuch angekommen!")
            grpc_servicer.publish_event(make_resident_event(f"guest:{resident.roomie_id}", resident.roomie_id, "arrived"))

    def _on_firmware_version(device: str, version: str, restart_reason: str = "", restart_count: int = 0):
        log.info(f"Firmware-Version: {device} = {version}")
        satellite_manager.set_satellite_firmware(device, version)
        if restart_count:
            # restart_count == 0 heißt: ältere Firmware ohne #165, keine Neustart-
            # Historie verfügbar — nichts zu speichern. record_restart_report()
            # dedupliziert gegen den retained MQTT-Payload (jeder Core-Neustart
            # liefert sonst den zuletzt gemeldeten Wert erneut) — nur bei einem
            # echten neuen Report loggen, sonst feuert der Alert bei jedem
            # Core-Neustart einmal pro Satellit (#278).
            if satellite_manager.record_restart_report(device, restart_reason, restart_count):
                # Name steht bewusst hinten: die Grafana-Regel liest die Zeile per regexp, die
                # alte Fassung (device, Grund, Zähler) matcht weiter (#427).
                log.warning(
                    f"Satellit neu gestartet: {device}, Grund={restart_reason}, Zähler={restart_count}, "
                    f"Name={satellite_manager.satellite_label(device)}"
                )
        grpc_servicer.publish_event(make_firmware_event(device, version))
        grpc_servicer.agent_firmware_event(device, version)

    def _on_coredump_pending(device: str, pending: bool):
        if satellite_manager.record_coredump_pending(device, pending):
            log.warning(
                f"Coredump verfügbar: {device}, abrufbar via GET /debug/coredump auf dem Satelliten, "
                f"Name={satellite_manager.satellite_label(device)}"
            )

    _ota_pending: set[str] = set()

    def _release_ota_updates():
        for device in list(_ota_pending):
            mqtt_handler.publish_ota_ok(device)
            _ota_pending.discard(device)

    def _on_ota_pending(device: str, version: str):
        log.info(f"OTA-Pending: {device} meldet Version {version}.")
        # version here is the available/target version, not the satellite's
        # current one — AgentFirmwareEvent.version must always report the
        # current version, so send the last known one instead of clobbering
        # it with the pending target (issue found via a resulting ioBroker
        # firmware_version showing the not-yet-installed target version).
        satellite_manager.set_satellite_update_available(device, version)
        current_sat = satellite_manager.get_satellite(device)
        current_version = (current_sat.firmware_version if current_sat else "") or version
        grpc_servicer.agent_firmware_event(device, current_version, update_available=True)
        grpc_servicer.publish_event(
            make_firmware_event(device, current_version, update_available=True, new_version=version)
        )
        if not _user_manager.anyone_home():
            mqtt_handler.publish_ota_ok(device)
        else:
            log.info(f"OTA-Pending: jemand zuhause — {device} wartet auf Freigabe.")
            _ota_pending.add(device)

    def _on_resident_departure(resident: Resident):
        if isinstance(resident, Roomie):
            user = _user_manager.get_user_by_linked_account("residents", resident.id)
            if not user:
                log.info(f"Resident '{resident.roomie_id}' ohne Hannah-User-Link — Departure ignoriert (#287).")
                return
            user.presence_state = _user_presence_state(resident)
        elif isinstance(resident, Guest):
            grpc_servicer.publish_event(make_resident_event(f"guest:{resident.roomie_id}", resident.roomie_id, "departed"))

    def _on_resident_sleep_changed(resident: Resident, is_asleep: bool):
        if isinstance(resident, Roomie):
            user = _user_manager.get_user_by_linked_account("residents", resident.id)
            if not user:
                log.info(f"Resident '{resident.roomie_id}' ohne Hannah-User-Link — Sleep-Status ignoriert (#287).")
                return
            user.presence_state = _user_presence_state(resident)

    def _on_resident_mood_changed(resident: Resident, _old_mood: int, mood: int):
        """Pull-Richtung: ioBroker meldet eine Stimmungsänderung -> auf den verlinkten Hannah-User übertragen.
        Push-Richtung (Hannah-User -> ioBroker) fehlt noch, AgentSetResident hat aktuell kein mood-Feld."""
        user = _user_manager.get_user_by_linked_account("residents", resident.id)
        if user:
            user.mood = mood

    def _on_sensor(device: str, temperature: float, pressure: float,
                   humidity: float, iaq: float, iaq_accuracy: int,
                   co2_equiv: float, voc_equiv: float):
        grpc_servicer.agent_sensor_update(
            device, temperature, pressure, humidity,
            iaq, iaq_accuracy, co2_equiv, voc_equiv,
        )

    def _resident_event(user, event: str):
        roomie_id = _user_manager.resolve_roomie_id(user.id) or user.username
        return make_resident_event(roomie_id, user.display_name, event)

    def _on_user_came_home(user):
        if not _user_manager.is_household_member(user):
            return

        def _welcome():
            process_announcement("all", "Willkommen zuhause!")
            grpc_servicer.publish_event(_resident_event(user, "arrived"))

        # Own thread: speaking takes a while, and whoever set the presence must not wait.
        threading.Thread(target=_welcome, daemon=True).start()

    def _on_user_left_home(user):
        if _user_manager.is_household_member(user):
            grpc_servicer.publish_event(_resident_event(user, "departed"))

    def _on_user_presence_changed(_user):
        if _ota_pending and not _user_manager.anyone_home():
            log.info("Alle weg — OTA-Updates freigeben.")
            _release_ota_updates()

    _user_manager.on_presence("came_home", _on_user_came_home)
    _user_manager.on_presence("left_home", _on_user_left_home)
    _user_manager.on_presence("presence_changed", _on_user_presence_changed)

    mqtt_handler.set_ota_pending_handler(_on_ota_pending)
    mqtt_handler.set_firmware_handler(_on_firmware_version)
    mqtt_handler.set_coredump_pending_handler(_on_coredump_pending)
    mqtt_handler.set_sensor_handler(_on_sensor)
    residents.on_arrival(_on_resident_arrival)
    residents.on_departure(_on_resident_departure)
    residents.on_mood_changed(_on_resident_mood_changed)
    residents.on_sleep_changed(_on_resident_sleep_changed)

    # Auto-Einpark-Event → gRPC-Stream (pro Tracker, damit home_address bekannt ist)
    for _ct in car_manager:
        def _make_parked_cb(tracker=_ct):
            def _cb(state):
                grpc_servicer.publish_event(make_car_parked_event(state, tracker.home_address))
            return _cb
        _ct.on_parked(_make_parked_cb())

    # ------------------------------------------------------------------
    # System-Notification Pipeline (hannah/notification)

    def process_notification(raw_text: str, severity: str = "notify"):
        """
        Empfängt rohen Notification-Text aus ioBroker, formuliert ihn per LLM um,
        spielt ihn auf DND-freien Satelliten ab und pusht ihn per gRPC an Telegram-Nutzer
        mit system_messages=True.

        severity="direct": LLM wird übersprungen, Text wird unverändert weitergeleitet.
        """
        # Direct-Modus: kein LLM, aber TTS + Telegram wie normale Notification
        if severity == "direct":
            log.info(f"Direct-Notification: {raw_text!r}")
            if tts.enabled:
                result = tts.synthesize(raw_text)
                if result:
                    pcm, rate = _resample_to_16k(*result)
                    for target in _resolve_targets("all"):
                        if not _device_dnd.get(target):
                            _dispatch_audio(target, pcm, rate)
            grpc_servicer.publish_event(make_system_notification_event(raw_text))
            return

        # LLM-Reformulierung (optional — wenn kein LLM verfügbar: rohen Text nutzen)
        text = raw_text
        if llm is not None:
            try:
                _tone = {
                    "alert":  "Drücke dich dabei klar und direkt aus, zeig dass es wichtig ist.",
                    "notify": "Drücke dich locker und direkt aus, wie eine Mitbewohnerin die kurz Bescheid gibt.",
                    "info":   "Drücke dich beiläufig aus, als würdest du es nebenbei erwähnen.",
                }.get(severity, "Drücke dich locker und direkt aus.")
                notification_prompt = (
                    "Du bist Hannah, eine 24-jährige Mitbewohnerin. "
                    "Formuliere die folgende Systemmeldung kurz und natürlich um — "
                    "du redest mit deiner Mitbewohnerin, nicht mit einem Kunden. "
                    "Behalte dabei alle konkreten Details wie Adapter-Namen und Versionsnummern bei. "
                    "Datumsangaben im Format M/D/YYYY oder M/D/YYYY, H:MM:SS AM/PM sind Zeitstempel — "
                    "nenne sie als Datum oder Uhrzeit, nicht als Versionsnummer. "
                    "Technische Präfixe wie 'system.host.XYZ: adapter.0:' sind Herkunftsangaben und "
                    "müssen nicht wörtlich übernommen werden. "
                    "Leere Felder wie 'onedrive: {}' bedeuten keine Fehler dort — erwähne sie nur "
                    "wenn es relevant ist. "
                    f"{_tone} "
                    "Antworte nur mit dem umformulierten Satz, ohne Erklärung."
                )
                reformulated = llm.chat(raw_text, system_prompt=notification_prompt)
                if reformulated and reformulated.strip():
                    text = reformulated.strip()
            except Exception as e:
                log.warning(f"LLM-Reformulierung fehlgeschlagen, verwende Originaltext: {e}")

        log.info(f"System-Notification: {text!r}")

        # TTS auf DND-freien Satelliten
        if tts.enabled:
            result = tts.synthesize(text)
            if result:
                pcm, rate = _resample_to_16k(*result)
                for target in _resolve_targets("all"):
                    if not _device_dnd.get(target):
                        _dispatch_audio(target, pcm, rate)

        # gRPC-Event → Telegram
        grpc_servicer.publish_event(make_system_notification_event(text))

    mqtt_handler.set_notification_handler(process_notification)

    mqtt_handler.connect()

    # ------------------------------------------------------------------
    # UDP-Pfad

    def process_audio_udp(device: str, raw_pcm: bytes):
        if grpc_servicer.is_captured(device):
            grpc_servicer.push_capture_audio(
                device, raw_pcm, audio_cfg.get("sample_rate", 16000), end_of_utterance=True,
            )
            log.debug(f"[{device}] Capture-Audio (UDP) weitergeleitet ({len(raw_pcm)} Bytes)")
            return

        try:
            audio_array = audio_mod.from_raw_pcm(raw_pcm, audio_cfg)
        except Exception as e:
            log.error(f"[{device}] UDP Audio-Konvertierung fehlgeschlagen: {e}")
            return

        if len(audio_array) == 0:
            return

        speaker_user_id, speaker_trusted = voiceid_client.identify(raw_pcm)
        if is_hannah_self(speaker_user_id):
            log.info(f"[{device}] Audio als Hannahs eigene Stimme erkannt ({speaker_user_id}) — verworfen (#216).")
            return

        # Offene Voice-Enrollment-Frage für dieses Gerät? Dann Rohaudio direkt an den
        # Dialog liefern statt STT/NLU zu belasten — der Text wird dort nie gebraucht.
        if voice_enrollment.try_consume(device, audio_array, audio_cfg.get("sample_rate", 16000)):
            return

        clarification_before = conv_ctx.get_clarification(device)
        _last_spoken.pop(device, None)
        pipeline(
            device,
            audio_array,
            publish_error   = lambda m: log.error(f"[{device}] {m}"),
            publish_answer  = lambda a: _handle_udp_answer(device, a),
            speaker_user_id = speaker_user_id,
            speaker_trusted = speaker_trusted,
        )
        # Nothing is recorded as spoken under DND, without TTS or while the satellite is busy
        answer = _last_spoken.pop(device, "")
        if answer:
            _listen_after_question(device, clarification_before, answer)

    def _handle_udp_answer(device: str, answer: str):
        if tts.enabled:
            result = tts.synthesize(answer)
            if result:
                pcm, rate = result
                if _dispatch_audio(device, pcm, rate):
                    _last_spoken[device] = answer

    def _handle_feedback(satellite_device: str, is_success: bool, text: str):
        """
        Feedback-Handler für erfolgreiche Steuerung und Fehler:
        - is_success=True + text: Smalltalk (Text sprechen)
        - is_success=True + kein text: Erfolgreiche Steuerung (Confirmation-Ton)
        - is_success=False + text: Fehler (Text sprechen)

        Läuft über _dispatch_audio (#305): wenn der Satellit gerade noch das 'say'
        einer Trigger-Action abspielt, wird die Confirmation verworfen statt sie zu
        überlagern. Respektiert außerdem DND (#307) — deckt auch Capture-/Sampling-
        Modus ab, damit z.B. eine Trigger-Confirmation keine laufende Wakeword-
        Aufnahme kontaminiert. Alarme laufen bewusst NICHT über diese Funktion,
        siehe _dispatch_alarm_tts (#308).
        """
        log.info(f"[{satellite_device}] Feedback: {'✓' if is_success else '✗'} — {text}", extra=TRANSCRIPT)

        if _device_dnd.get(satellite_device):
            log.info(f"[{satellite_device}] Feedback unterdrückt (DND aktiv).")
            return

        if is_success and not text:
            # Erfolgreiche Steuerung: Confirmation-Ton
            if tts.enabled:
                pcm, rate = tts.confirmation_tone()
                _dispatch_audio(satellite_device, pcm, rate)
        elif text and tts.enabled:
            # Smalltalk oder Fehler: Text sprechen
            result = tts.synthesize(text)
            if result:
                pcm, rate = result
                if _dispatch_audio(satellite_device, pcm, rate):
                    _last_spoken[satellite_device] = text

    def _dispatch_alarm_tts(satellite_device: str, text: str):
        """TTS-Pfad für Alarme (#308): bewusst getrennt von _handle_feedback, weil Alarme
        das genau entgegengesetzte DND-/Capture-Verhalten brauchen — sie sollen durch
        manuelles DND klingeln (Sinn eines Weckers), aber während Capture-Modus
        pausieren (Satellit "nicht betriebsbereit", würde sonst die Aufnahme
        kontaminieren). Läuft daher weder über _dispatch_audio (kein Busy-Check) noch
        über den DND-Check aus _handle_feedback."""
        if grpc_servicer.is_captured(satellite_device):
            log.info(f"[{satellite_device}] Alarm-Ansage unterdrückt (Capture-Modus aktiv).")
            return
        if tts.enabled:
            result = tts.synthesize(text)
            if result:
                pcm, rate = result
                _send_audio(satellite_device, pcm, rate, label="[alarm] ")

    feedback_timeout = cfg.get("iobroker", {}).get("feedback_timeout", 3.0)
    iobroker.set_feedback_handler(_handle_feedback, timeout=feedback_timeout)

    tts.warm_cache(cfg.get("tts", {}).get("warm_phrases", []))

    udp_server = UDPServer(
        cfg.get("udp", {}),
        process_audio_udp,
        on_satellite_change=_on_satellite_change,
        resolve_satellite_room=satellite_manager.get_satellite_room,
        upsert_satellite=satellite_manager.upsert_satellite,
        pair_satellite=satellite_manager.pair_satellite,
        satellite_is_paired=lambda d: bool((s := satellite_manager.get_satellite(d)) and s.paired_at),
    )
    udp_server.start()

    # Discovery: eigene UDP-Adresse als retained MQTT-Message publizieren.
    # Wenn später ein Proxy verbindet, überschreibt _on_proxy_discovery diesen Wert.
    mqtt_handler.publish_discovery(
        udp_host=_own_advertise_host,
        udp_port=_own_udp_port,
        topic=_discovery_topic,
    )
    log.info(f"Satelliten finden Hannah über MQTT-Topic: {_discovery_topic}")

    residents.announce_online()
    log.info(f"Residents: Hannah online ({residents.hannah_name})")

    # Presence-Fusion (#294): periodischer Re-Check, damit BLE-Staleness und ablaufende
    # Grace-Perioden auch ohne neu eintreffende Signale zum Tragen kommen.
    def _presence_tick_loop():
        while True:
            time.sleep(15.0)
            try:
                for user in _user_manager.users_whose_night_ended(datetime.datetime.now()):
                    log.info(f"[presence] {user.username}: end of night {user.night_end}, awake")
                    _set_user_presence(user, "awake")
                presence_manager.tick()
            except Exception:
                log.exception("PresenceManager.tick() fehlgeschlagen")

    threading.Thread(target=_presence_tick_loop, daemon=True, name="presence-tick").start()

    # ------------------------------------------------------------------
    # gRPC-Server starten

    # Before the server starts, so no log collector can register unnoticed (#341)
    log_shipping.follow_registry(log_shipper, grpc_servicer.registry)
    # Where the satellites send their syslog: the collector's receiver, else the fallback (#417)
    syslog_target = SyslogTarget(
        grpc_servicer.registry,
        lambda: settings_manager.get_settings_dict("syslog"),
        mqtt_handler.publish_syslog_target,
    )
    syslog_target.start()
    # Core has no stream to itself, so it enters itself into the component registry (#398); the
    # instance ID is the one hannah-grpc-lib names in Core's own calls, the host the one it names
    # as x-component-host (the same name the log collector shows), else the host name (#506)
    own_host = dict(hannah_identity.metadata()).get("x-component-host") or socket.gethostname()
    grpc_servicer.components.register_permanent("core", HANNAH_VERSION, hannah_identity.instance_id(), own_host)
    outdated_notifier = OutdatedComponentNotifier(get_db, _user_manager, message_manager)
    grpc_srv = GrpcServer(cfg.get("grpc", {}), grpc_servicer, outdated_notifier=outdated_notifier)
    grpc_srv.start()

    # ------------------------------------------------------------------
    # Graceful Shutdown

    stop = threading.Event()

    # Ausstehende Komponenten-Updates (#507): alle 15 Minuten prüfen, ob ein Update länger als die
    # Schwelle offen ist, und die Admins per Mailbox informieren. Die öffentlichen Versionen kommen
    # aus dem Cache des VersionChecker (TTL), die Prüfung fragt den Aggregator also nicht öfter.
    pending_updates = PendingUpdateNotifier(
        get_db, _user_manager, message_manager,
        get_instances=grpc_servicer.components.snapshot,
        get_public_versions=version_checker.public_versions,
        get_settings=lambda: settings_manager.get_settings_dict("version_check"),
    )

    def _pending_updates_loop():
        while not stop.wait(PENDING_UPDATES_CHECK_INTERVAL_S):
            try:
                pending_updates.check()
            except Exception:
                log.exception("[pending_updates] Prüfung fehlgeschlagen")

    threading.Thread(target=_pending_updates_loop, name="pending-updates", daemon=True).start()

    def on_signal(sig, frame):
        log.info("Shutdown ...")
        stop.set()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    log.info("hannah läuft. CTRL+C zum Beenden.")
    stop.wait()

    residents.announce_offline()
    syslog_target.stop()
    grpc_srv.stop()
    udp_server.stop()
    mqtt_handler.disconnect()
    log.info("Beendet.")
    log_shipper.close()  # sends what is still buffered


if __name__ == "__main__":
    main()
