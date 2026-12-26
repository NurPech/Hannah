"""VoiceID-Client für Hannah — Speaker-Identification.

HTTP-Client für den self-hosted Voice-ID-Dienst (siehe voiceid/app.py).
Core ruft Identify() selbst auf empfangenem Satelliten-Audio auf — sowohl
im Proxy-Pfad (SubmitSatelliteAudio) als auch im Direct-UDP-Pfad — statt
sich auf einen extern vorgekauten Sprecher zu verlassen (#210).

Konfiguration (config.yaml):

    voice_id:
      enabled: false
      base_url: "http://localhost:8765"
      timeout_sec: 3.0
      trust_threshold: 0.30   # below: guest rights and no memories (#578)
"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod

import requests

from hannah.audio import resample_pcm

log = logging.getLogger(__name__)

# Der Voice-ID-Dienst liest das PCM ungefragt als 16 kHz (X-Sample-Rate wertet er nicht aus),
# also muss der Client vor dem Senden auf diese Rate bringen — sonst entsteht z.B. aus Azure-TTS
# (24 kHz) ein Profil einer um das 1,5-fache verlangsamten Stimme (#439).
VOICEID_SAMPLE_RATE = 16000

# Reservierter user_id-Präfix für Hannahs eigene TTS-Stimme(n) (#216). Getrennt pro
# Backend (z.B. "hannah_self_azure", "hannah_self_piper") statt eines gemeinsamen
# Profils, da unterschiedliche TTS-Engines akustisch unterschiedliche "Stimmen" sind.
HANNAH_SELF_PREFIX = "hannah_self"

# VoiceID names a speaker from a lower score on (its unknown_threshold); below this one the
# match is too weak to act with that user's rights (#578).
DEFAULT_TRUST_THRESHOLD = 0.30


def is_hannah_self(user_id: str) -> bool:
    """True wenn user_id eines der reservierten Hannah-Eigenstimme-Profile ist."""
    return bool(user_id) and user_id.startswith(HANNAH_SELF_PREFIX)


class VoiceID(ABC):
    """Gemeinsame Schnittstelle für Speaker-Identification-Backends."""

    @abstractmethod
    def identify(self, pcm: bytes, sample_rate: int = 16000) -> tuple[str, bool]:
        """Erkennt den Sprecher aus rohem PCM, liefert (user_id, trusted). Leere user_id =
        unbekannt/anonym, trusted=False = der Treffer reicht nicht für die Rechte des Users.
        Nie blockierend — Fehler/Timeouts werden abgefangen und wie "unbekannt" behandelt."""

    @abstractmethod
    def enroll(self, user_id: str, pcm: bytes, sample_rate: int = 16000) -> tuple[bool, str]:
        """Registriert eine Stimmprobe für user_id. Gibt (ok, message) zurück."""


class NullVoiceID(VoiceID):
    """Kein VoiceID-Backend konfiguriert — identify() liefert immer anonym."""

    def identify(self, pcm: bytes, sample_rate: int = 16000) -> tuple[str, bool]:  # pyright: ignore[reportUnusedParameter]
        return "", False

    def enroll(self, user_id: str, pcm: bytes, sample_rate: int = 16000) -> tuple[bool, str]:  # pyright: ignore[reportUnusedParameter]
        return False, "Kein Voice-ID-Backend konfiguriert."


class VoiceIDClient(VoiceID):
    """HTTP-Client für den Voice-ID-Dienst.

    POST /identify → {"user_id": ..., "confidence": ...}; "" oder "unknown" = anonym.
    POST /enroll    → {"ok": true, "message": ...}
    """

    def __init__(self, base_url: str, timeout: float = 3.0,
                 trust_threshold: float = DEFAULT_TRUST_THRESHOLD) -> None:
        self._url = base_url.rstrip("/")
        self._timeout = timeout
        self._trust_threshold = trust_threshold
        log.info("VoiceID: aktiv → %s", self._url)

    def identify(self, pcm: bytes, sample_rate: int = 16000) -> tuple[str, bool]:
        try:
            resp = requests.post(
                f"{self._url}/identify",
                data=resample_pcm(pcm, sample_rate, VOICEID_SAMPLE_RATE),
                headers={
                    "Content-Type": "application/octet-stream",
                    "X-Sample-Rate": str(VOICEID_SAMPLE_RATE),
                },
                timeout=self._timeout,
            )
            resp.raise_for_status()
            body = resp.json()
            user_id = body.get("user_id", "")
            confidence = body.get("confidence")
            # A service that reports no score keeps the old behaviour.
            trusted = confidence is None or float(confidence) >= self._trust_threshold
        except Exception as exc:
            log.warning("VoiceID identify fehlgeschlagen: %s", exc)
            return "", False
        if user_id in ("", "unknown"):
            return "", False
        if not trusted and not is_hannah_self(user_id):
            log.info("VoiceID: weak match for %s (%.4f), guest rights and no memories", user_id, confidence)
        return user_id, trusted

    def enroll(self, user_id: str, pcm: bytes, sample_rate: int = 16000) -> tuple[bool, str]:
        try:
            resp = requests.post(
                f"{self._url}/enroll",
                data=resample_pcm(pcm, sample_rate, VOICEID_SAMPLE_RATE),
                headers={
                    "Content-Type": "application/octet-stream",
                    "X-Sample-Rate": str(VOICEID_SAMPLE_RATE),
                    "X-User-ID": user_id,
                },
                timeout=self._timeout,
            )
            resp.raise_for_status()
            body = resp.json()
            return bool(body.get("ok", True)), body.get("message", "")
        except Exception as exc:
            log.warning("VoiceID enroll fehlgeschlagen: %s", exc)
            return False, str(exc)


def load(cfg: dict) -> VoiceID:
    """
    Erstellt einen VoiceID-Client aus dem 'voice_id'-Block der config.yaml.
    Gibt NullVoiceID zurück wenn deaktiviert, nicht konfiguriert oder base_url fehlt.
    """
    if not cfg or not cfg.get("enabled", False):
        return NullVoiceID()

    base_url = cfg.get("base_url", "").strip()
    if not base_url:
        log.warning("VoiceID: enabled=true aber base_url fehlt — NullVoiceID als Fallback")
        return NullVoiceID()

    return VoiceIDClient(
        base_url=base_url, timeout=float(cfg.get("timeout_sec", 3.0)),
        trust_threshold=float(cfg.get("trust_threshold", DEFAULT_TRUST_THRESHOLD)),
    )
