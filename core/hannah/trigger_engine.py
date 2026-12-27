"""
Trigger-Engine — proaktive Ansagen und Fragen aus ioBroker-States und Zeitplänen.

Trigger liegen in der "triggers"-Tabelle (hannah.db, Modell `Trigger`), nicht mehr
in einer YAML-Datei. Spaltenform entspricht 1:1 der früheren YAML-Struktur (Beispiele
unten) — `when`/`cancel_when`/`on_response` sind JSON-Spalten (siehe `Trigger.__json_fields__`),
`delay` entspricht dem früheren `for`-Feld (Python-Keyword, daher umbenannt).

Frühere triggers.yaml-Form, zur Illustration der when/cancel_when/on_response-Struktur:

    triggers:
      # Zeit-Trigger (einmal pro Tag):
      - id: aussentuer_abend
        when:
          time: "23:00"
          days: [mon, tue, wed, thu, fri]   # optional; ohne days: täglich
        say: "Leonie, denk an die Außentüren."
        rephrase: true   # optional: LLM formuliert 'say' vor der Ausgabe um
        room: all

      # State-Trigger mit Zusatzbedingung:
      - id: fenster_kalt
        when:
          state: "javascript.0.virtualDevice.Fenster.Wohnzimmer.open"
          value: true
          also:
            state: "javascript.0.virtualDevice.Temperaturen.Wohnzimmer.Raumtemperatur.current"
            below: 12
          unless:
            state: "0_userdata.0.abwesend"
            value: true
        say: "Das Fenster ist noch offen und es wird kalt draußen."
        cooldown: 3600   # Sekunden, Standard 3600

      # Delay-Trigger — Aktion erst nach Ablauf einer Wartezeit (via Timer Service):
      - id: friteuse_lang_an
        when:
          state: "javascript.0.virtualDevice.Steckdosen.Friteuse.on"
          value: true
        for: "5h"            # Wartezeit: "5h" | "30m" | "90s"
        cancel_when:         # Timer canceln wenn Bedingung vorher nicht mehr zutrifft
          state: "javascript.0.virtualDevice.Steckdosen.Friteuse.on"
          value: false
        ask: "Die Friteuse ist seit 5 Stunden an. Soll ich sie ausschalten?"
        room: all
        on_response:
          - condition: 'llm_match("Zustimmung")'
            say: "Okay, ich schalte die Friteuse aus."
            set_state:       # optional: ioBroker-State direkt setzen
              id: "javascript.0.virtualDevice.Steckdosen.Friteuse.on"
              value: false
          - condition: 'llm_match("Verneinung")'
            say: "Alright, ich lasse sie an."
          - say: "Ich habe dich leider nicht verstanden."   # Fallback (keine condition)

Schlüsselfelder im Überblick:
  when                      — Dict (eine Bedingung) ODER Liste von Dicts (OR-verknüpft —
                              irgendeine reicht). Jedes Dict wie gewohnt: state/value,
                              above/below, time/days, phrase, plus optional also/unless.
  when.state / when.value   — State-Übergang auf exakten Wert
  when.above / when.below   — numerischer Schwellwert
  when.also                 — Dict (eine Bedingung) ODER Liste (UND, Alt-Verhalten) ODER
                              {"op": "and"|"or", "conditions": [...]} (neu, explizit wählbar)
  when.unless               — Sperrbedingung (State oder UND-Liste davon) — bleibt AND-only
  when.time / when.days     — Uhrzeit-Trigger (HH:MM, Wochentage: mon–sun)
  when.phrase                — Sprachphrase (Substring-Match auf normalisierten Text, vor NLU
                              geprüft, siehe match_phrase()). Synchron statt async: feuert nicht
                              über die Engine, sondern liefert die Antwort direkt als Rückgabewert
                              von match_phrase(). Kein Cooldown (#139 — Nachfolger der alten
                              "Routinen", die nie gedrosselt wurden), kein for/ask/on_response.
  for                       — Wartezeit vor Ausführung (Timer Service, SQLite-persistent)
  cancel_when               — bricht den Delay-Timer ab wenn Bedingung eintritt
  cooldown                  — Mindestabstand zwischen zwei Auslösungen (Standard: 3600s)
  say                       — TTS-Ansage (Legacy; ignoriert wenn actions gesetzt ist)
  actions                   — Liste von Aktionen, ersetzt say wenn nicht-leer:
                              [{"say": "...", "target": "..."} | {"set_state": {"id", "value"}}
                               | {"set_presence": {"roomie", "state"}}]
                              ("target" war "room" — hannah-proto#5/hannah#295; "room" wird
                              beim Lesen noch als Fallback akzeptiert für Alt-Daten, die noch
                              nicht über die WebUI neu gespeichert wurden)
  ask                       — Frage per TTS; Antwort wird per on_response ausgewertet
  rephrase                  — LLM formuliert say/ask/actions[].say vor der Ausgabe um
  on_response               — Regeln nach ask; condition: llm_match("Kategorie")
  set_state                 — ioBroker-State in on_response setzen: {id, value}
  set_presence              — Residents-Status eines Roomies setzen (#289): {roomie, state},
                              state ∈ home/away/asleep/awake. Läuft über den getypten
                              Residents-gRPC-Kanal statt einem generischen ioBroker-State —
                              der Adapter filtert direkte Schreibzugriffe auf Residents-States,
                              set_state käme dort nie an. In actions[] und on_response nutzbar.

Reload: triggers-Tabelle wird einmal pro Minute (Tick-Loop) und beim Start neu abgefragt —
SQL-Query ist immer aktuell, kein Hot-Reload-Mechanismus mehr nötig.
"""
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid as _uuid
from datetime import date, datetime
from typing import Any, Callable, Optional

from hannah.log_shipping import TRANSCRIPT
from hannah.models.trigger import Trigger

log = logging.getLogger(__name__)

_UMLAUT_MAP = {"ae": "ä", "oe": "ö", "ue": "ü", "Ae": "Ä", "Oe": "Ö", "Ue": "Ü"}

# Sentinel-Wert für room/action.room: "dieses Gerät" (#295) — löst zur Laufzeit auf das
# auslösende Gerät auf. Nur bei Phrase-Triggern bekannt (match_phrase reicht source_device
# durch); State-/Zeit-Trigger (_fire()) haben kein auslösendes Gerät und überspringen die
# Aktion in dem Fall, statt still auf einen Broadcast zurückzufallen.
SELF_DEVICE = "__self__"

# Persistenter State-Cache (siehe TriggerEngine._load_state_cache/_save_state_cache) —
# überlebt Core-Neustarts, damit when.state-Transitionen und also/unless-Bedingungen
# nicht jedes Mal von Null anfangen (#141).
STATE_CACHE_PATH = os.environ.get("TRIGGER_STATE_CACHE_PATH", "trigger_state_cache.json")


def _normalize(s: str) -> str:
    """Normalisiert Text für den Phrase-Match: lowercase, ae/oe/ue -> Umlaute."""
    s = s.lower()
    return re.sub(r"[AaOoUu]e", lambda m: _UMLAUT_MAP.get(m.group(), m.group()), s)


# Gleiche Grenze wie im Timer Service, ab der er einen Timer nicht mehr zustellt.
_DELAY_OVERDUE_SECS = 300


class TriggerEngine:
    def __init__(
        self,
        db: Callable,
        announce_fn: Callable[[str, str], None],
        rephrase_fn: Callable[[str], str] | None = None,
        ask_fn: Callable[[str, str, Callable[[str], None]], None] | None = None,
        match_fn: Callable[[str, str], bool] | None = None,
        set_state_fn: Callable[[str, Any], None] | None = None,
        set_presence_fn: Callable[[str, str], None] | None = None,
        schedule_timer_fn: Callable[[str, str, int, dict], None] | None = None,  # (timer_id, label, fire_at, metadata)
        cancel_timer_fn: Callable[[str], None] | None = None,                    # (timer_id)
        on_change: Callable[[], None] | None = None,                            # nach Create/Update: WatchMore neu pushen
        state_cache_path: str | None = None,
    ):
        """
        db:            Callable → pyorm.Database (siehe hannah.utils.db.get_db)
        announce_fn:   fn(room, text) — ruft process_announcement() auf
        rephrase_fn:   fn(text) → text — LLM-Umformulierung; None = Feature deaktiviert
        ask_fn:        fn(room, question, callback) — stellt eine Frage per TTS und ruft
                       callback(answer_text) auf wenn der Nutzer antwortet
        match_fn:      fn(text, category) → bool — LLM-Klassifikation für on_response
        set_state_fn:  fn(state_id, value) — setzt einen ioBroker-State; für set_state in on_response
        set_presence_fn: fn(roomie_id, state) — setzt den Residents-Status (home/away/asleep/awake)
                       über den getypten Residents-Kanal statt eines generischen ioBroker-States
                       (#289) — für set_presence in actions/on_response
        on_change:     fn() — nach create_trigger/update_trigger; lässt den Aufrufer die aktuelle
                       Menge referenzierter State-IDs erneut per WatchMore an den Adapter pushen,
                       sonst würde ein frisch angelegter State-Trigger erst beim nächsten
                       Adapter-Reconnect live werden
        state_cache_path: Pfad der persistenten State-Cache-Datei; None = STATE_CACHE_PATH (#141)
        """
        self._db = db
        self._announce = announce_fn
        self._rephrase_fn = rephrase_fn
        self._ask_fn = ask_fn
        self._match_fn = match_fn
        self._set_state_fn = set_state_fn
        self._set_presence_fn = set_presence_fn
        self._schedule_timer_fn = schedule_timer_fn
        self._cancel_timer_fn = cancel_timer_fn
        self._on_change = on_change
        self._triggers: list[dict] = []
        self._state_cache_path = state_cache_path or STATE_CACHE_PATH

        # State-Cache: {state_id: parsed_value} — von on_state_update/seed_from_snapshot
        # befüllt, dient zugleich als "vorheriger Wert" für die Transition-Erkennung
        # (siehe on_state_update) und wird persistiert, damit er einen Core-Neustart
        # überlebt (#141) — sonst gilt nach jedem Neustart der erste beobachtete Wert
        # jedes States fälschlich als Transition.
        self._state_cache: dict[str, object] = {}
        # Cooldown-Tracking: {trigger_id: last_fired_timestamp}
        self._last_fired: dict[str, float] = {}
        # Zeit-Trigger: {trigger_id: last_fired_date} — einmal pro Tag
        self._last_fired_date: dict[str, date] = {}
        # Laufende Delay-Timer: {trigger_id: timer_id} — in-memory, per reconcile nach Restart befüllt
        self._delay_timers: dict[str, str] = {}
        # Fälligkeit dazu: {trigger_id: fire_at}
        self._delay_due: dict[str, float] = {}

        self._lock = threading.Lock()
        self._load_state_cache()
        self._load()

        t = threading.Thread(target=self._tick_loop, daemon=True, name="trigger-engine")
        t.start()
        log.info("TriggerEngine gestartet.")

    # ------------------------------------------------------------------
    # Öffentliche Schnittstelle

    def fire_delayed(self, trigger_id: str) -> None:
        """Aufgerufen wenn ein Delay-Timer des Timer Service gefeuert hat."""
        with self._lock:
            timer_id = self._delay_timers.pop(trigger_id, None)
            triggers = list(self._triggers)

        if timer_id is None:
            log.debug(f"Trigger '{trigger_id}': fire_delayed ohne pending Timer (bereits gecancelt?) — ignoriert.")
            return

        trigger = next((t for t in triggers if t.get("id") == trigger_id), None)
        if trigger is None:
            log.warning(f"Trigger '{trigger_id}': fire_delayed aber Trigger nicht mehr in YAML — ignoriert.")
            return

        room = trigger.get("room", "all")
        log.info(f"Trigger '{trigger_id}': Delay abgelaufen → Aktion ausführen")
        self._execute_trigger_action(trigger, room)

    def reconcile_timers(self, timer_infos: list) -> None:
        """
        Verarbeitet TimerListResponse nach Reconnect zum Timer Service.
        Trigger-Timer werden im RAM wiederhergestellt oder gecancelt.
        """
        with self._lock:
            triggers_by_id = {t.get("id", ""): t for t in self._triggers}
            state_cache = dict(self._state_cache)

        for info in timer_infos:
            trigger_id = info.metadata.get("trigger_id")
            if not trigger_id:
                continue
            timer_id = info.timer_id

            trigger = triggers_by_id.get(trigger_id)
            if trigger is None:
                log.info(f"Reconcile: Timer '{timer_id}' (trigger_id={trigger_id!r}) — Trigger nicht mehr vorhanden → canceln")
                if self._cancel_timer_fn:
                    try:
                        self._cancel_timer_fn(timer_id)
                    except Exception as e:
                        log.error(f"Reconcile: cancel_timer_fn fehlgeschlagen: {e}")
                continue

            state_conds = [c for c in self._as_or_list(trigger.get("when", {}))
                           if c.get("state") and c["state"] in state_cache]
            if state_conds:
                condition_met = any(self._state_condition_matches(c, state_cache[c["state"]]) for c in state_conds)
            else:
                condition_met = True  # State unbekannt → konservativ behalten

            if condition_met:
                log.info(f"Reconcile: Trigger '{trigger_id}' Bedingung noch erfüllt → Timer wiederherstellen")
                with self._lock:
                    self._delay_timers[trigger_id] = timer_id
                    self._delay_due[trigger_id] = info.fire_at
            else:
                log.info(f"Reconcile: Trigger '{trigger_id}' Bedingung nicht mehr erfüllt → Timer canceln")
                if self._cancel_timer_fn:
                    try:
                        self._cancel_timer_fn(timer_id)
                    except Exception as e:
                        log.error(f"Reconcile: cancel_timer_fn fehlgeschlagen: {e}")

    def get_referenced_state_ids(self) -> set[str]:
        """Gibt alle in Triggern referenzierten ioBroker-State-IDs zurück.
        Wird vom gRPC-Agent genutzt um den Adapter per WatchMore zu informieren."""
        ids: set[str] = set()
        with self._lock:
            for t in self._triggers:
                for cond in self._as_or_list(t.get("when", {})):
                    if "state" in cond:
                        ids.add(cond["state"])
                    self._collect_condition_state_ids(cond.get("unless"), ids)
                    self._collect_condition_state_ids(cond.get("also"), ids)
                cancel_when = t.get("cancel_when")
                if isinstance(cancel_when, dict) and "state" in cancel_when:
                    ids.add(cancel_when["state"])
        return ids

    def get_trigger_records(self) -> list[dict]:
        """Alle Trigger als rohe DB-Dicts (id, when, cancel_when, on_response, say, ask,
        rephrase, room, cooldown, delay) — fürs Admin-UI."""
        return [t.to_dict() for t in Trigger.select(self._db()).all()]

    def create_trigger(self, id: str, when: dict, cancel_when: Optional[dict], on_response: list, actions: list,
                        say: str, ask: str, rephrase: bool, room: str, cooldown: int, delay: str) -> bool:
        """Legt einen neuen Trigger an. Gibt False zurück wenn die ID bereits existiert."""
        try:
            Trigger.create(self._db(), id=id, when=when, cancel_when=cancel_when, on_response=on_response,
                            actions=actions, say=say, ask=ask, rephrase=rephrase, room=room, cooldown=cooldown,
                            delay=delay)
        except sqlite3.IntegrityError:
            return False
        self._load()
        if self._on_change:
            self._on_change()
        return True

    def update_trigger(self, id: str, when: dict, cancel_when: Optional[dict], on_response: list, actions: list,
                        say: str, ask: str, rephrase: bool, room: str, cooldown: int, delay: str) -> bool:
        t = Trigger.get(self._db(), id=id)
        if not t:
            return False
        t.update(when=when, cancel_when=cancel_when, on_response=on_response, actions=actions, say=say, ask=ask,
                  rephrase=rephrase, room=room, cooldown=cooldown, delay=delay)
        self._load()
        if self._on_change:
            self._on_change()
        return True

    def delete_trigger(self, id: str) -> bool:
        t = Trigger.get(self._db(), id=id)
        if not t:
            return False
        t.delete()
        self._load()
        return True

    @staticmethod
    def _collect_condition_state_ids(condition, ids: set[str]) -> None:
        if not condition:
            return
        if isinstance(condition, list):
            for c in condition:
                TriggerEngine._collect_condition_state_ids(c, ids)
        elif isinstance(condition, dict):
            if "conditions" in condition:
                TriggerEngine._collect_condition_state_ids(condition["conditions"], ids)
            elif "state" in condition:
                ids.add(condition["state"])

    @staticmethod
    def _as_or_list(when: dict | list) -> list[dict]:
        """Normalisiert 'when' auf eine Liste von Bedingungs-Dicts (OR-verknüpft).
        Alt-Format (einzelnes Dict) wird zur Einer-Liste — Verhalten bleibt identisch.

        Enthält 'when' sowohl time- als auch state-Bedingungen, werden die
        state-Bedingungen (untereinander weiterhin OR-verknüpft über eine
        {"op": "or", ...}-Gruppe) als 'also' an JEDE time-Bedingung angehängt,
        statt als eigene, unabhängige OR-Alternative behandelt zu werden — Zeit
        ist immer UND mit den Zustands-Bedingungen im selben when verknüpft,
        nie eine unabhängige ODER-Alternative dazu (#147). Andere Typen (z.B.
        phrase) sind davon nicht betroffen und bleiben normale OR-Alternativen.
        """
        conds = when if isinstance(when, list) else ([when] if when else [])
        time_conds = [c for c in conds if "time" in c]
        state_conds = [c for c in conds if "time" not in c and "state" in c]
        if not (time_conds and state_conds):
            return conds

        state_group = {"op": "or", "conditions": state_conds}
        merged = []
        for tc in time_conds:
            tc = dict(tc)
            existing_also = tc.get("also")
            also_list = list(existing_also) if isinstance(existing_also, list) else ([existing_also] if existing_also else [])
            also_list.append(state_group)
            tc["also"] = also_list
            merged.append(tc)

        leftover = [c for c in conds if c not in time_conds and c not in state_conds]
        return merged + leftover

    def on_state_update(self, state_id: str, raw: str) -> None:
        """Vom mqtt_handler aufgerufen wenn sich ein ioBroker-State ändert."""
        value = self._parse(raw)
        with self._lock:
            prev = self._state_cache.get(state_id)
            self._state_cache[state_id] = value
            if prev == value:
                return  # kein Übergang, nichts prüfen
            triggers = list(self._triggers)
            cache_copy = dict(self._state_cache)
        self._save_state_cache(cache_copy)

        for trigger in triggers:
            tid = trigger.get("id", "")

            cancel_when = trigger.get("cancel_when")
            if cancel_when and cancel_when.get("state") == state_id:
                if self._state_condition_matches(cancel_when, value):
                    self._cancel_delay(tid)

            for cond in self._as_or_list(trigger.get("when", {})):
                if cond.get("state") != state_id:
                    continue
                if not self._state_condition_matches(cond, value):
                    continue
                if not self._also_condition_matches(cond.get("also")):
                    continue
                if not self._unless_condition_matches(cond.get("unless")):
                    continue
                self._fire(trigger)
                break

    def match_phrase(self, text: str, source_device: str = "") -> Optional[str]:
        """
        Prüft, ob text eine when.phrase-Bedingung trifft — vom Sprach-/Text-Pfad synchron
        aufgerufen, VOR NLU (Nachfolger von RoutineManager.match(), #139).

        Bei Treffer werden die Trigger-Actions sofort ausgeführt (Seiteneffekte: Announce/
        set_state in anderen Räumen) und 'say' wird — anders als beim async _fire()-Pfad —
        nicht announced, sondern direkt als Antworttext zurückgegeben. Kein Cooldown: ein
        bewusst gesprochener Befehl soll jedes Mal wirken, nicht gedrosselt werden.

        source_device: Satellit, auf dem die Phrase gesprochen wurde (leer wenn unbekannt,
        z.B. Telegram/Text-Kanäle ohne Satelliten-Bezug) — löst room=SELF_DEVICE ("dieses
        Gerät", #295) in den Actions auf.
        """
        norm = _normalize(text)
        with self._lock:
            triggers = list(self._triggers)

        for trigger in triggers:
            for cond in self._as_or_list(trigger.get("when", {})):
                phrase = cond.get("phrase")
                if not phrase or _normalize(phrase) not in norm:
                    continue
                if not self._also_condition_matches(cond.get("also")):
                    continue
                if not self._unless_condition_matches(cond.get("unless")):
                    continue

                tid = trigger.get("id", "?")
                log.info(f"Trigger '{tid}' per Phrase getriggert: '{phrase}'")

                for action in (trigger.get("actions") or []):
                    self._execute_trigger_action_entry(action, tid, trigger.get("room", "all"),
                                                          bool(trigger.get("rephrase")), source_device)

                say = trigger.get("say", "").strip()
                if say and trigger.get("rephrase") and self._rephrase_fn:
                    try:
                        say = self._rephrase_fn(say) or say
                    except Exception as e:
                        log.warning(f"Trigger '{tid}': LLM-Rephrase fehlgeschlagen, nutze Original: {e}")
                return say or "Ok."
        return None

    # ------------------------------------------------------------------
    # Tick-Loop für Zeit-Trigger

    def _tick_loop(self) -> None:
        while True:
            now = datetime.now()
            sleep_secs = 60 - now.second + 1
            time.sleep(sleep_secs)
            self._load()
            self._check_time_triggers()

    _DAYS_MAP = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}

    def _check_time_triggers(self) -> None:
        now = datetime.now()
        now_str = now.strftime("%H:%M")
        today = now.date()
        today_wd = now.weekday()
        with self._lock:
            triggers = list(self._triggers)

        for trigger in triggers:
            matched = False
            for cond in self._as_or_list(trigger.get("when", {})):
                if cond.get("time") != now_str:
                    continue
                allowed_days = cond.get("days")
                if allowed_days is not None:
                    allowed_wds = [self._DAYS_MAP.get(str(d).lower(), -1) for d in allowed_days]
                    if today_wd not in allowed_wds:
                        continue
                if not self._also_condition_matches(cond.get("also")):
                    continue
                if not self._unless_condition_matches(cond.get("unless")):
                    continue
                matched = True
                break
            if not matched:
                continue
            tid = trigger.get("id", "")
            with self._lock:
                if self._last_fired_date.get(tid) == today:
                    continue
                self._last_fired_date[tid] = today
            self._fire(trigger)

    # ------------------------------------------------------------------
    # Trigger auslösen

    def _fire(self, trigger: dict) -> None:
        tid = trigger.get("id", "?")
        cooldown = float(trigger.get("cooldown", 3600))
        now = time.monotonic()

        with self._lock:
            last = self._last_fired.get(tid, 0.0)
            if now - last < cooldown:
                log.debug(f"Trigger '{tid}' im Cooldown, übersprungen.")
                return
            self._last_fired[tid] = now

        room = trigger.get("room", "all")
        if trigger.get("for"):
            self._schedule_delay(trigger, room)
        else:
            self._execute_trigger_action(trigger, room)

    def _resolve_self_target(self, room: str, source_device: str, tid: str) -> Optional[str]:
        """Löst SELF_DEVICE ("dieses Gerät", #295) auf das auslösende Gerät auf. Gibt room
        unverändert zurück wenn kein Sentinel, None wenn Sentinel aber kein auslösendes Gerät
        bekannt ist (State-/Zeit-Trigger) — der Aufrufer überspringt die Aktion in dem Fall,
        statt still auf einen Broadcast zurückzufallen."""
        if room != SELF_DEVICE:
            return room
        if source_device:
            return source_device
        log.warning(f"Trigger '{tid}': Ziel 'dieses Gerät' ohne auslösendes Gerät (State-/Zeit-Trigger) — Aktion übersprungen.")
        return None

    def _execute_trigger_action(self, trigger: dict, room: str, source_device: str = "") -> None:
        """Führt die ask/actions/say-Aktion eines Triggers aus (ohne Cooldown-Prüfung)."""
        tid = trigger.get("id", "?")
        ask = trigger.get("ask", "").strip()
        say = trigger.get("say", "").strip()

        if ask:
            target = self._resolve_self_target(room, source_device, tid)
            if target is None:
                return
            if not self._ask_fn:
                log.warning(f"Trigger '{tid}': 'ask' definiert aber ask_fn fehlt — Fallback auf say.")
                if say:
                    self._announce(target, say)
                return
            text = ask
            if trigger.get("rephrase") and self._rephrase_fn:
                try:
                    text = self._rephrase_fn(ask) or ask
                except Exception as e:
                    log.warning(f"Trigger '{tid}': LLM-Rephrase fehlgeschlagen, nutze Original: {e}")
            on_response = trigger.get("on_response", [])
            log.info(f"Trigger '{tid}' fragt → [{target}] \"{text}\"")
            try:
                self._ask_fn(target, text, lambda answer, _tid=tid, _room=target, _rules=on_response:
                             self._process_response(answer, _tid, _room, _rules))
            except Exception as e:
                log.error(f"Trigger '{tid}': ask_fn fehlgeschlagen: {e}")
            return

        actions = trigger.get("actions") or []
        if actions:
            rephrase = bool(trigger.get("rephrase"))
            for action in actions:
                self._execute_trigger_action_entry(action, tid, room, rephrase, source_device)
            return

        if not say:
            log.warning(f"Trigger '{tid}': weder 'say'/'actions' noch 'ask' definiert.")
            return

        target = self._resolve_self_target(room, source_device, tid)
        if target is None:
            return

        text = say
        if trigger.get("rephrase") and self._rephrase_fn:
            try:
                text = self._rephrase_fn(say) or say
            except Exception as e:
                log.warning(f"Trigger '{tid}': LLM-Rephrase fehlgeschlagen, nutze Original: {e}")

        log.info(f"Trigger '{tid}' ausgelöst → [{target}] \"{text}\"")
        try:
            self._announce(target, text)
        except Exception as e:
            log.error(f"Trigger '{tid}': Announcement fehlgeschlagen: {e}")

    def _execute_trigger_action_entry(self, action: dict, tid: str, room: str, rephrase: bool,
                                       source_device: str = "") -> None:
        """Führt einen einzelnen Eintrag aus trigger['actions'] aus (say und/oder set_state)."""
        say = (action.get("say") or "").strip()
        if say:
            action_room = action.get("target") or action.get("room") or room
            target = self._resolve_self_target(action_room, source_device, tid)
            if target is not None:
                text = say
                if rephrase and self._rephrase_fn:
                    try:
                        text = self._rephrase_fn(say) or say
                    except Exception as e:
                        log.warning(f"Trigger '{tid}': LLM-Rephrase fehlgeschlagen, nutze Original: {e}")
                log.info(f"Trigger '{tid}' Aktion → [{target}] \"{text}\"")
                try:
                    self._announce(target, text)
                except Exception as e:
                    log.error(f"Trigger '{tid}': Announcement fehlgeschlagen: {e}")

        set_state = action.get("set_state")
        if set_state:
            if not self._set_state_fn:
                log.warning(f"Trigger '{tid}': set_state definiert aber set_state_fn fehlt — übersprungen.")
            elif isinstance(set_state, dict):
                state_id = (set_state.get("id") or "").strip()
                value = set_state.get("value")
                if state_id:
                    log.info(f"Trigger '{tid}' set_state → {state_id} = {value!r}")
                    try:
                        self._set_state_fn(state_id, value)
                    except Exception as e:
                        log.error(f"Trigger '{tid}': set_state fehlgeschlagen: {e}")

        self._execute_set_presence(action.get("set_presence"), tid)

    _PRESENCE_STATES = {"home", "away", "asleep", "awake"}

    def _execute_set_presence(self, set_presence: Optional[dict], tid: str) -> None:
        """Führt eine set_presence-Action aus (#289): {roomie, state}, state ∈ home/away/asleep/awake.

        Läuft über den getypten Residents-Kanal (set_presence_fn) statt einem generischen
        ioBroker-State — der Adapter filtert direkte Schreibzugriffe auf Residents-States
        ohnehin, ein set_state käme dort also nie an."""
        if not set_presence or not isinstance(set_presence, dict):
            return
        if not self._set_presence_fn:
            log.warning(f"Trigger '{tid}': set_presence definiert aber set_presence_fn fehlt — übersprungen.")
            return
        roomie = (set_presence.get("roomie") or "").strip()
        state = (set_presence.get("state") or "").strip()
        if not roomie or state not in self._PRESENCE_STATES:
            log.warning(f"Trigger '{tid}': ungültige set_presence-Angabe (roomie={roomie!r}, state={state!r}) — übersprungen.")
            return
        log.info(f"Trigger '{tid}' set_presence → {roomie} = {state!r}")
        try:
            self._set_presence_fn(roomie, state)
        except Exception as e:
            log.error(f"Trigger '{tid}': set_presence fehlgeschlagen: {e}")

    def _schedule_delay(self, trigger: dict, room: str) -> None:
        """Registriert einen Delay-Timer beim Timer Service statt sofortiger Ausführung."""
        tid = trigger.get("id", "?")
        for_str = str(trigger.get("for", ""))

        if not self._schedule_timer_fn:
            log.warning(f"Trigger '{tid}': 'for' definiert aber schedule_timer_fn fehlt — sofortige Ausführung.")
            self._execute_trigger_action(trigger, room)
            return

        try:
            delay_secs = self._parse_duration(for_str)
        except (ValueError, TypeError) as e:
            log.error(f"Trigger '{tid}': Ungültiger 'for'-Wert {for_str!r}: {e} — übersprungen.")
            return

        with self._lock:
            # Ein lange überfälliger Timer wurde nie zugestellt (der Timer Service verwirft
            # ihn) und darf den Trigger nicht blockieren (#586).
            overdue = time.time() - self._delay_due.get(tid, float("inf")) > _DELAY_OVERDUE_SECS
            if tid in self._delay_timers and not overdue:
                log.debug(f"Trigger '{tid}': Delay-Timer läuft bereits, übersprungen.")
                return

        timer_id = str(_uuid.uuid4())
        fire_at = int(time.time()) + delay_secs
        label = f"Trigger: {tid}"
        log.info(f"Trigger '{tid}': Delay-Timer für {delay_secs}s registriert (timer_id={timer_id!r})")
        try:
            self._schedule_timer_fn(timer_id, label, fire_at, {"trigger_id": tid, "room": room})
        except Exception as e:
            log.error(f"Trigger '{tid}': schedule_timer_fn fehlgeschlagen: {e}")
            return

        with self._lock:
            self._delay_timers[tid] = timer_id
            self._delay_due[tid] = fire_at

    def _cancel_delay(self, trigger_id: str) -> None:
        """Cancelt einen laufenden Delay-Timer (cancel_when erfüllt)."""
        with self._lock:
            timer_id = self._delay_timers.pop(trigger_id, None)
        if timer_id is None:
            return
        log.info(f"Trigger '{trigger_id}': Delay-Timer gecancelt (cancel_when erfüllt), timer_id={timer_id!r}")
        if self._cancel_timer_fn:
            try:
                self._cancel_timer_fn(timer_id)
            except Exception as e:
                log.error(f"Trigger '{trigger_id}': cancel_timer_fn fehlgeschlagen: {e}")

    def _process_response(self, answer: str, tid: str, room: str, rules: list) -> None:
        """Wertet on_response-Regeln aus und führt die erste passende Aktion aus."""
        log.info(f"Trigger '{tid}' Antwort erhalten für Raum '{room}': {answer!r}", extra=TRANSCRIPT)
        fallback: Optional[dict] = None
        for rule in rules:
            condition = rule.get("condition", "").strip()
            if not condition:
                if fallback is None:
                    fallback = rule  # letzte Regel ohne Condition = Fallback
                continue
            m = re.match(r"""llm_match\(['"](.+)['"]\)""", condition)
            if not m:
                log.warning(f"Trigger '{tid}': unbekannte Condition {condition!r} — übersprungen.")
                continue
            category = m.group(1)
            if self._match_fn:
                if not self._match_fn(answer, category):
                    continue
            else:
                log.warning(f"Trigger '{tid}': llm_match benötigt match_fn — übersprungen.")
                continue
            self._execute_response_action(rule, tid, room)
            return
        if fallback is not None:
            self._execute_response_action(fallback, tid, room)

    def _execute_response_action(self, rule: dict, tid: str, room: str) -> None:
        say = rule.get("say", "").strip()
        if say:
            log.info(f"Trigger '{tid}' on_response → [{room}] \"{say}\"")
            try:
                self._announce(room, say)
            except Exception as e:
                log.error(f"Trigger '{tid}': on_response Announcement fehlgeschlagen: {e}")

        set_state = rule.get("set_state")
        if set_state:
            if not self._set_state_fn:
                log.warning(f"Trigger '{tid}': set_state definiert aber set_state_fn fehlt — übersprungen.")
            elif isinstance(set_state, dict):
                state_id = set_state.get("id", "").strip()
                value = set_state.get("value")
                if state_id:
                    log.info(f"Trigger '{tid}' set_state → {state_id} = {value!r}")
                    try:
                        self._set_state_fn(state_id, value)
                    except Exception as e:
                        log.error(f"Trigger '{tid}': set_state fehlgeschlagen: {e}")

        self._execute_set_presence(rule.get("set_presence"), tid)

    # ------------------------------------------------------------------
    # Bedingungen prüfen

    def _state_condition_matches(self, when: dict, value: object) -> bool:
        if "value" in when:
            expected = self._parse(str(when["value"]))
            return value == expected
        if "above" in when:
            try:
                return float(value) > float(when["above"])  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return False
        if "below" in when:
            try:
                return float(value) < float(when["below"])  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return False
        # Kein Wert-Filter → jeder Wechsel reicht
        return True

    def _also_condition_matches(self, also: Optional[dict | list]) -> bool:
        if not also:
            return True
        if isinstance(also, list):
            return all(self._also_condition_matches(a) for a in also)
        if "conditions" in also:
            conditions = also.get("conditions") or []
            combine = any if also.get("op") == "or" else all
            return combine(self._also_condition_matches(c) for c in conditions)
        state_id = also.get("state")
        if not state_id:
            return True
        with self._lock:
            current = self._state_cache.get(state_id)
        if current is None:
            return False
        return self._state_condition_matches(also, current)

    def _unless_condition_matches(self, unless: Optional[dict | list]) -> bool:
        """Gibt True zurück wenn der Trigger feuern darf (unless-Bedingung NICHT erfüllt)."""
        if not unless:
            return True
        if isinstance(unless, list):
            return all(self._unless_condition_matches(u) for u in unless)
        state_id = unless.get("state")
        if not state_id:
            return True
        with self._lock:
            current = self._state_cache.get(state_id)
        if current is None:
            return True  # State unbekannt → nicht blockieren
        return not self._state_condition_matches(unless, current)

    # ------------------------------------------------------------------
    # Laden

    def _load(self) -> None:
        try:
            rows = Trigger.select(self._db()).all()
            triggers = []
            for row in rows:
                d = row.to_dict()
                d["for"] = d.pop("delay", None)
                # NULL-Spalten (say/ask/on_response) sollen wie fehlende YAML-Keys
                # behandelt werden, nicht als None durchgereicht werden — sonst
                # crasht z.B. ask.strip() oder on_response wird nicht-iterierbar.
                d["say"] = d.get("say") or ""
                d["ask"] = d.get("ask") or ""
                d["on_response"] = d.get("on_response") or []
                d["actions"] = d.get("actions") or []
                triggers.append(d)
            with self._lock:
                changed = triggers != self._triggers
                self._triggers = triggers
            if changed:
                log.info(f"TriggerEngine: {len(triggers)} Trigger aus der Datenbank geladen")
            else:
                log.debug(f"TriggerEngine: {len(triggers)} Trigger aus der Datenbank geladen (unverändert)")
        except Exception as e:
            log.error(f"TriggerEngine: Fehler beim Laden der Trigger aus der Datenbank: {e}")

    def _load_state_cache(self) -> None:
        """Lädt den persistierten State-Cache beim Start, damit ein Core-Neustart nicht
        jeden State auf 'unbekannt' zurücksetzt (#141)."""
        try:
            with open(self._state_cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except Exception as e:
            log.warning(f"TriggerEngine: State-Cache '{self._state_cache_path}' konnte nicht geladen werden: {e}")
            return
        if not isinstance(data, dict):
            log.warning(f"TriggerEngine: State-Cache '{self._state_cache_path}' hat unerwartetes Format, ignoriert.")
            return
        with self._lock:
            self._state_cache = data
        log.info(f"TriggerEngine: {len(data)} States aus persistentem Cache geladen ({self._state_cache_path})")

    def _save_state_cache(self, data: dict) -> None:
        """Schreibt den State-Cache atomar (write-then-rename) nach jeder echten Änderung
        oder jedem Snapshot-Abgleich (#141)."""
        tmp_path = f"{self._state_cache_path}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp_path, self._state_cache_path)
        except Exception as e:
            log.warning(f"TriggerEngine: State-Cache '{self._state_cache_path}' konnte nicht geschrieben werden: {e}")

    def seed_state(self, state_id: str, raw: str) -> None:
        """
        Setzt den Cache-Wert eines einzelnen States still, ohne Trigger zu feuern — für den
        Startwert, den ein hannah.v2-Adapter auf AgentWatchMore hin schickt (AgentStateUpdate.initial).
        Anders als seed_from_snapshot() kommt hier ein State pro Nachricht, deshalb wird nur bei
        einer Änderung geschrieben und nur auf debug geloggt.

        raw: roher Wert als String (JSON-kodiert, wie von on_state_update erwartet)
        """
        value = self._parse(raw)
        with self._lock:
            if state_id in self._state_cache and self._state_cache[state_id] == value:
                return
            self._state_cache[state_id] = value
            cache_copy = dict(self._state_cache)
        self._save_state_cache(cache_copy)
        log.debug(f"TriggerEngine: Startwert für '{state_id}' übernommen (kein Trigger gefeuert)")

    def seed_from_snapshot(self, state_values: dict[str, str]) -> None:
        """
        Aktualisiert den State-Cache anhand eines frischen ioBroker-Snapshots — OHNE
        Trigger zu feuern. Ein Snapshot ist ein Realitätsabgleich, keine Transition
        (#141): ein Neustart soll nicht jeden Trigger einmal für seinen aktuellen,
        oft unveränderten Wert auslösen.

        Deckt nur States ab, die im Snapshot enthalten sind (enum-discovered States +
        Extra-Prefixes) — reine WatchMore-States (z.B. 0_userdata-Flags in einer
        'unless'-Bedingung) tauchen im Snapshot nie auf und bleiben unangetastet, ihr
        letzter bekannter Wert kommt ausschließlich aus dem persistenten Cache.

        state_values: {state_id: roher Wert als String (JSON-kodiert, wie von
                       on_state_update erwartet)}
        """
        if not state_values:
            return
        with self._lock:
            for state_id, raw in state_values.items():
                self._state_cache[state_id] = self._parse(raw)
            cache_copy = dict(self._state_cache)
        self._save_state_cache(cache_copy)
        log.info(f"TriggerEngine: {len(state_values)} States aus ioBroker-Snapshot übernommen (kein Trigger gefeuert)")

    # ------------------------------------------------------------------
    # Helpers

    @staticmethod
    def _parse_duration(s: str) -> int:
        """Parst Dauer-Strings wie '5h', '30m', '90s' in Sekunden."""
        s = s.strip()
        if s.endswith("h"):
            return int(s[:-1]) * 3600
        if s.endswith("m"):
            return int(s[:-1]) * 60
        if s.endswith("s"):
            return int(s[:-1])
        return int(s)

    @staticmethod
    def _parse(raw: str) -> object:
        s = str(raw).strip()
        if s.lower() == "true":
            return True
        if s.lower() == "false":
            return False
        try:
            return int(s)
        except ValueError:
            pass
        try:
            return float(s)
        except ValueError:
            pass
        return s
