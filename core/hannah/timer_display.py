"""Restzeit laufender Timer für den LED-Ring der Satelliten (#599).

Core schickt jedem Satelliten im Raum eines Timers die Restzeit und das Anzeigefenster,
die Firmware zählt selbst herunter. Die Nachricht ist nicht retained (eine alte Restzeit
wäre falsch), Core wiederholt sie deshalb regelmäßig: so holt sich auch ein neu
gestarteter Satellit seinen Stand.
"""

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

log = logging.getLogger(__name__)


@dataclass
class _Timer:
    fire_at: int
    total_s: int
    room: str


class TimerDisplay:
    def __init__(
        self,
        publish_fn: Callable[[str, int, int], None],
        targets_fn: Callable[[str], list[str]],
        max_seconds_fn: Callable[[], int],
        resend_seconds: float = 30.0,
    ):
        """publish_fn(satellite_id, remaining_s, window_s): remaining_s == 0 löscht die
        Anzeige. targets_fn(room): Satelliten, auf denen der Timer klingeln würde.
        max_seconds_fn(): größtes Anzeigefenster, 0 = keine Anzeige."""
        self._publish_fn = publish_fn
        self._targets_fn = targets_fn
        self._max_seconds_fn = max_seconds_fn
        self._resend_seconds = resend_seconds
        self._lock = threading.Lock()
        self._timers: dict[str, _Timer] = {}
        self._showing: set[str] = set()

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="timer-display").start()

    def add(self, timer_id: str, fire_at: int, total_s: int, room: str) -> None:
        with self._lock:
            self._timers[timer_id] = _Timer(fire_at, total_s, room)
        self.refresh()

    def remove(self, timer_id: str) -> None:
        with self._lock:
            known = self._timers.pop(timer_id, None) is not None
        if known:
            self.refresh()

    def sync(self, timer_infos: list) -> None:
        """Übernimmt die Liste des Timer-Dienstes, z.B. nach einem Core-Neustart.
        Verzögerungs-Timer von Triggern zählen nicht."""
        now = int(time.time())
        timers: dict[str, _Timer] = {}
        for info in timer_infos:
            if info.metadata.get("trigger_id"):
                continue
            try:
                total_s = int(info.metadata.get("total_s", ""))
            except ValueError:
                total_s = info.fire_at - now  # vor #599 angelegt
            timers[info.timer_id] = _Timer(info.fire_at, total_s, info.metadata.get("room", "all"))
        with self._lock:
            self._timers = timers
        self.refresh()

    def refresh(self) -> None:
        """Schickt jedem betroffenen Satelliten den Timer, der als nächster abläuft."""
        now = time.time()
        with self._lock:
            self._timers = {i: t for i, t in self._timers.items() if t.fire_at > now}
            timers = sorted(self._timers.values(), key=lambda t: t.fire_at)
            if not timers and not self._showing:
                return

        max_s = self._max_seconds_fn()
        wanted: dict[str, tuple[int, int]] = {}
        if max_s > 0:
            for timer in timers:
                for satellite_id in self._targets_fn(timer.room):
                    wanted.setdefault(
                        satellite_id,
                        (max(1, round(timer.fire_at - now)), min(timer.total_s, max_s)),
                    )

        with self._lock:
            gone = self._showing - wanted.keys()
            self._showing = set(wanted)
        for satellite_id in gone:
            self._publish_fn(satellite_id, 0, 0)
        for satellite_id, (remaining_s, window_s) in wanted.items():
            self._publish_fn(satellite_id, remaining_s, window_s)

    def _loop(self) -> None:
        while True:
            time.sleep(self._resend_seconds)
            try:
                self.refresh()
            except Exception as e:
                log.error(f"[timer] Anzeige auf den Satelliten fehlgeschlagen: {e}")
