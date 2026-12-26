"""LLM-Client für Hannah — Smalltalk-Backend.

Abstraktion über verschiedene Anbieter. Aktuell implementiert:
  - OpenAICompatibleLLM : OpenAI-API-Format — deckt Ollama (self-hosted),
                          OpenAI, Mistral, Groq, Together AI, u.v.m.
  - DummyLLM            : Feste Fallback-Antwort ohne API-Aufruf.
                          Aktiv wenn LLM nicht konfiguriert oder deaktiviert.

Konfiguration (config.yaml):

    llm:
      enabled: true
      base_url: "http://localhost:11434/v1"   # Ollama lokal
      model: "llama3.2"
      api_key: ""                              # leer bei Ollama
      timeout: 10.0
      system_prompt: "Du bist Hannah ..."
      fallback_response: "Das kann ich leider nicht beantworten."

Für OpenAI: base_url: "https://api.openai.com/v1", api_key: "sk-..."
Für Groq:   base_url: "https://api.groq.com/openai/v1", api_key: "gsk_..."
"""
from __future__ import annotations

import datetime
import logging
import re
import time
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

import requests

if TYPE_CHECKING:
    from .iobroker import IoBrokerClient

_WEEKDAYS_DE = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]


def prepare_prompt(raw: str, iobroker: "IoBrokerClient | None" = None) -> str:
    """
    Ersetzt Variablen im System-Prompt:
      {{TIME}}    → aktuelle Uhrzeit ("14:32 Uhr")
      {{DATE}}    → aktuelles Datum ("21.04.2026")
      {{WEEKDAY}} → Wochentag auf Deutsch ("Montag")
      {{KW}}      → ISO-Kalenderwoche ("17")
      {{iob.STATE_ID}} → ioBroker-State per REST (z.B. {{iob.javascript.0.foo.bar}})

    Unbekannte oder nicht auflösbare Variablen werden unverändert gelassen.
    """
    now = datetime.datetime.now()
    static_vars = {
        "{{TIME}}":    now.strftime("%H:%M Uhr"),
        "{{DATE}}":    now.strftime("%d.%m.%Y"),
        "{{WEEKDAY}}": _WEEKDAYS_DE[now.weekday()],
        "{{KW}}":      str(now.isocalendar()[1]),
    }
    for placeholder, value in static_vars.items():
        raw = raw.replace(placeholder, value)

    if iobroker is not None:
        for m in re.finditer(r"\{\{iob\.([^}]+)\}\}", raw):
            value = iobroker.get_state_raw(m.group(1))
            if value is not None:
                raw = raw.replace(m.group(0), value)

    return raw

log = logging.getLogger(__name__)


def _log_call(model: str, kind: str, seconds: float, **fields) -> None:
    """Eine Zeile pro LLM-Aufruf (#403): Dauer plus das, was das Backend an Token-Zahlen
    liefert. Felder ohne Wert fehlen in der Zeile."""
    parts = [f"model={model}", f"kind={kind}", f"ms={round(seconds * 1000)}"]
    parts += [f"{key}={value}" for key, value in fields.items() if value is not None]
    log.info("llm_call " + " ".join(parts))


def _openai_fields(data: dict, message: dict, seconds: float) -> dict:
    """Felder für _log_call aus einer OpenAI-kompatiblen Antwort. tok_s rechnet über die
    ganze Wartezeit (inkl. Laden und Prefill) und ist damit eine Untergrenze der Decode-Rate.
    Liegt completion_tokens weit über dem, was content_chars hergibt, hat das Modell Tokens
    erzeugt, die nie in der Antwort ankommen (Denken)."""
    usage = data.get("usage") or {}
    completion = usage.get("completion_tokens")
    reasoning = message.get("reasoning") or message.get("reasoning_content")
    return {
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": completion,
        "tok_s": round(completion / seconds, 1) if completion and seconds > 0 else None,
        "content_chars": len(message.get("content") or ""),
        "reasoning_chars": len(reasoning) if reasoning else None,
    }


def _ns_to_ms(value) -> int | None:
    return round(value / 1_000_000) if value is not None else None


DEFAULT_FALLBACK = "Das kann ich leider nicht beantworten."
# Satellites pick up TV, videos and radio, so the prompt names them (#576). Commands and direct
# questions come first, otherwise the model also drops what was meant for Hannah.
CLASSIFY_PROMPT = (
    "Du bist Hannah, ein Sprachassistent in einer Wohnung. Dein Mikrofon nimmt oft versehentlich auf, was "
    "im Raum läuft: Fernseher, Videos, Radio, Podcasts, Gespräche anderer.\n"
    "Antworte ausschließlich mit COMMAND, SMALLTALK oder NOT_ADDRESSED — kein anderes Wort.\n"
    "Prüfe in dieser Reihenfolge:\n"
    "1. COMMAND: ein kurzer Befehl an ein Gerät, auch nur Gerät und Aktion ohne Verb, oder eine Frage nach "
    "dem Status von Geräten oder Sensoren.\n"
    "2. SMALLTALK: eine vollständige, direkte Frage oder Bitte (auch Wissensfragen und ernste Themen), eine "
    "Begrüßung, ein kurzer Satz, in dem jemand dir etwas über sich erzählt, oder eine Antwort auf das, was du "
    "zuletzt gesagt hast.\n"
    "3. NOT_ADDRESSED: alles, was nach Mitgehörtem klingt: Erzähl-, Nachrichten-, Doku- oder Werbeton; Bericht "
    "über fremde Personen oder Ereignisse ohne Frage an dich; Anrede anderer Personen oder eines Publikums; "
    "der Satz beginnt oder endet mitten im Gedanken; wirres Deutsch.\n"
    "Falls ein Gesprächsverlauf mitgeschickt wird, nutze ihn, um zu beurteilen, ob die neue Äußerung den "
    "Dialog mit dir fortsetzt."
)


def parse_classification(raw: str | None) -> str:
    """Wertet die Antwort eines Classifier-Aufrufs aus: "COMMAND" (→ NLU), "SMALLTALK" (→ LLM)
    oder "NOT_ADDRESSED" (#159). Keine Antwort (None/leer) → "COMMAND": NLU funktioniert ohne
    LLM, SMALLTALK würde nur in einen zweiten, ebenso scheiternden Aufruf laufen (#318)."""
    if not raw:
        log.warning("LLM-Classifier ohne Antwort — Fallback auf COMMAND (NLU)")
        return "COMMAND"
    result = raw.upper()
    if "NOT_ADDRESSED" in result:
        return "NOT_ADDRESSED"
    if "COMMAND" in result:
        return "COMMAND"
    return "SMALLTALK"


# Up to this many words a recording is never dropped: "Hallo.", "Ja, bitte." or "Leiser." look like
# fragments to a small model, and overheard speech is hardly ever that short.
SHORT_UTTERANCE_WORDS = 3


def is_short_utterance(text: str) -> bool:
    return len(text.split()) <= SHORT_UTTERANCE_WORDS


def resolve_addressee(verdict: str, text: str, *, device_command: bool, satellite: bool) -> str:
    """Corrects a classifier verdict with what Core knows better than a small model (#576).

    A device command recognised by the NLU always wins (#434). Only a satellite can overhear
    something: a written message is always addressed to Hannah, and so is a short utterance."""
    if verdict != "COMMAND" and device_command:
        return "COMMAND"
    if verdict == "NOT_ADDRESSED" and (not satellite or is_short_utterance(text)):
        return "SMALLTALK"
    return verdict


class LLMClient(ABC):
    """Gemeinsame Schnittstelle für alle LLM-Backends."""

    # True, wenn chat_with_tools() echtes Function-Calling kann. Der Default delegiert nur an
    # chat() und verliert dabei die Nutzer-Nachrichten der Historie.
    supports_tools = False

    @abstractmethod
    def chat(
        self,
        user_message: str,
        system_prompt: str = "",
        history: list[dict] | None = None,
    ) -> str | None:
        """
        Schickt eine Nachricht und gibt die Antwort als String zurück.
        history: optionale Nachrichtenhistorie [{role, content}, ...] vor user_message.
        Gibt None zurück wenn die Anfrage fehlschlägt (Timeout/Fehler) — Aufrufer
        entscheiden selbst über ihr Fallback-Verhalten, statt einen Fehlschlag
        ungewollt als valide Antwort zu behandeln (#215).
        """

    def classify(self, text: str, history: list[dict] | None = None) -> str:
        """Gibt "COMMAND" (→ NLU), "SMALLTALK" (→ LLM-Chat) oder "NOT_ADDRESSED" (#159 —
        Äußerung erkennbar nicht an Hannah gerichtet, z.B. Fremdgespräch im offenen
        Smalltalk-Follow-up-Mic-Fenster) zurück. history: optionaler Gesprächsverlauf
        (#159), damit die Entscheidung den bisherigen Dialogkontext einbeziehen kann.
        LLM-Fehlschlag (None/leer) → "COMMAND", siehe parse_classification()."""
        return parse_classification(self.chat(text, system_prompt=CLASSIFY_PROMPT, history=history))

    def match(self, text: str, category: str) -> bool:
        """True wenn 'text' inhaltlich zur Kategorie passt (z.B. 'Zustimmung', 'Verneinung')."""
        prompt = (
            f"Gehört die folgende Antwort zur Kategorie '{category}'? "
            "Antworte ausschließlich mit JA oder NEIN.\n"
            f"Antwort: {text!r}"
        )
        result = self.chat("", system_prompt=prompt) or ""
        return "JA" in result.upper()

    def chat_with_tools(self, messages: list[dict], tools: list[dict]) -> dict:  # pyright: ignore[reportUnusedParameter]
        """
        Tool-Use-Aufruf. Gibt dict mit 'content', 'tool_calls', 'finish_reason' zurück.

        Default-Implementierung delegiert an chat() ohne Tool-Support —
        ausreichend für DummyLLM und Backends ohne Function-Calling.
        """
        user_msg = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
        system = next((m["content"] for m in messages if m.get("role") == "system"), "")
        history = [m for m in messages if m.get("role") not in ("system", "user")]
        return {
            "content": self.chat(user_msg, system_prompt=system, history=history or None) or "",
            "tool_calls": [],
            "finish_reason": "stop",
        }


class DummyLLM(LLMClient):
    """Gibt eine feste Antwort zurück — kein API-Aufruf."""

    def __init__(self, response: str = DEFAULT_FALLBACK) -> None:
        self._response = response
        log.info("LLM: DummyLLM aktiv (kein LLM konfiguriert)")

    def chat(
        self,
        user_message: str,       # pyright: ignore[reportUnusedParameter]
        system_prompt: str = "", # pyright: ignore[reportUnusedParameter]
        history: list[dict] | None = None,  # pyright: ignore[reportUnusedParameter]
    ) -> str:
        return self._response

    def classify(self, text: str, history: list[dict] | None = None) -> str:  # pyright: ignore[reportUnusedParameter]
        return "COMMAND"  # Kein LLM → immer als Command routen

    def match(self, text: str, category: str) -> bool:  # pyright: ignore[reportUnusedParameter,reportUnusedParameter]
        return False  # Kein LLM → kein Matching möglich


class OpenAICompatibleLLM(LLMClient):
    """
    HTTP-Client für alle OpenAI-kompatiblen APIs.

    Kompatibel mit: Ollama, OpenAI, Mistral, Groq, Together AI, vLLM,
    LM Studio, llama.cpp Server, LocalAI, ...

    Alle Antworten sind blocking (requests) — passt zur synchronen Hannah-Pipeline.
    """

    supports_tools = True

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout: float = 10.0,
        max_tokens: int = 300,
        reasoning_effort: str = "",
    ) -> None:
        self._url       = base_url.rstrip("/") + "/chat/completions"
        self._model     = model
        self._api_key   = api_key
        self._timeout   = timeout
        self._max_tokens = max_tokens
        # Leer = nicht mitschicken (Standard): Anbieter ohne den Parameter lehnen ihn ab.
        self._reasoning_effort = reasoning_effort
        log.info("LLM: OpenAICompatibleLLM → %s (model=%s%s)", base_url, model,
                 f", reasoning_effort={reasoning_effort}" if reasoning_effort else "")

    def chat(
        self,
        user_message: str,
        system_prompt: str = "",
        history: list[dict] | None = None,
    ) -> str | None:
        messages: list[dict] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        if history:
            messages.extend(history)
        messages.append({"role": "user", "content": user_message})

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        payload: dict = {
            "model":      self._model,
            "messages":   messages,
            "max_tokens": self._max_tokens,
        }
        if self._reasoning_effort:
            payload["reasoning_effort"] = self._reasoning_effort

        try:
            t0 = time.monotonic()
            resp = requests.post(self._url, json=payload, headers=headers, timeout=self._timeout)
            elapsed = time.monotonic() - t0
            resp.raise_for_status()
            data = resp.json()
            message = data["choices"][0]["message"]
            _log_call(self._model, "chat", elapsed, **_openai_fields(data, message, elapsed))
            return message["content"].strip()
        except requests.exceptions.Timeout:
            log.warning("LLM-Anfrage: Timeout nach %.1fs", self._timeout)
            return None
        except Exception as exc:
            log.error("LLM-Anfrage fehlgeschlagen: %s", exc)
            return None

    def chat_with_tools(self, messages: list[dict], tools: list[dict]) -> dict:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        payload: dict = {
            "model":      self._model,
            "messages":   messages,
            "max_tokens": self._max_tokens,
            "stream":     False,
        }
        if tools:
            payload["tools"] = tools
        if self._reasoning_effort:
            payload["reasoning_effort"] = self._reasoning_effort

        try:
            t0 = time.monotonic()
            resp = requests.post(self._url, json=payload, headers=headers, timeout=(10, self._timeout))
            elapsed = time.monotonic() - t0
            resp.raise_for_status()
            data = resp.json()
            choice = data["choices"][0]
            msg = choice["message"]
            _log_call(
                self._model, "tools", elapsed,
                tool_calls=len(msg.get("tool_calls") or []), **_openai_fields(data, msg, elapsed),
            )
            return {
                "content":      msg.get("content") or "",
                "tool_calls":   msg.get("tool_calls") or [],
                "finish_reason": choice.get("finish_reason", "stop"),
            }
        except requests.exceptions.Timeout:
            log.warning("LLM tool call: Timeout nach %.1fs", self._timeout)
            return {"content": DEFAULT_FALLBACK, "tool_calls": [], "finish_reason": "stop", "error": True}
        except Exception as exc:
            log.error("LLM tool call fehlgeschlagen: %s", exc)
            return {"content": DEFAULT_FALLBACK, "tool_calls": [], "finish_reason": "stop", "error": True}


class OllamaLLM(LLMClient):
    """
    Client für die native Ollama API (/api/chat).
    Verwenden wenn Ollama < 0.1.24 oder die OpenAI-kompatible API nicht
    funktioniert. Für neuere Ollama-Versionen reicht OpenAICompatibleLLM.

    provider: ollama
    base_url: "http://localhost:11434"
    """

    def __init__(
        self, base_url: str, model: str, timeout: float = 10.0, max_tokens: int = 300,
        reasoning_effort: str = "",
    ) -> None:
        self._url        = base_url.rstrip("/") + "/api/chat"
        self._model      = model
        self._timeout    = timeout
        self._max_tokens = max_tokens
        # Die native API kennt nur "denken an/aus" (think): "none" schaltet es ab.
        self._think_off  = reasoning_effort == "none"
        if reasoning_effort and not self._think_off:
            log.warning("LLM: reasoning_effort=%s wird vom Provider ollama nicht unterstützt (nur \"none\") "
                        "— ignoriert", reasoning_effort)
        log.info("LLM: OllamaLLM → %s (model=%s%s)", base_url, model, ", think=false" if self._think_off else "")

    def chat(
        self,
        user_message: str,
        system_prompt: str = "",
        history: list[dict] | None = None,
    ) -> str | None:
        messages: list[dict] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        if history:
            messages.extend(history)
        messages.append({"role": "user", "content": user_message})

        payload: dict = {"model": self._model, "messages": messages, "stream": False,
                         "options": {"num_predict": self._max_tokens}}
        if self._think_off:
            payload["think"] = False

        try:
            t0 = time.monotonic()
            resp = requests.post(self._url, json=payload, timeout=self._timeout)
            elapsed = time.monotonic() - t0
            resp.raise_for_status()
            data = resp.json()
            message = data["message"]
            # Die native API liefert die Zeiten selbst (Nanosekunden): Laden, Prefill, Decode.
            thinking = message.get("thinking")
            decode_ns = data.get("eval_duration")
            completion = data.get("eval_count")
            _log_call(
                self._model, "chat", elapsed,
                prompt_tokens=data.get("prompt_eval_count"), completion_tokens=completion,
                load_ms=_ns_to_ms(data.get("load_duration")),
                prefill_ms=_ns_to_ms(data.get("prompt_eval_duration")),
                decode_ms=_ns_to_ms(decode_ns),
                tok_s=round(completion / (decode_ns / 1e9), 1) if completion and decode_ns else None,
                content_chars=len(message.get("content") or ""),
                reasoning_chars=len(thinking) if thinking else None,
            )
            return message["content"].strip()
        except requests.exceptions.Timeout:
            log.warning("LLM-Anfrage: Timeout nach %.1fs", self._timeout)
            return None
        except Exception as exc:
            log.error("LLM-Anfrage fehlgeschlagen: %s", exc)
            return None


def load(cfg: dict) -> LLMClient:
    """
    Erstellt einen LLMClient aus dem 'llm'-Block der config.yaml.
    Gibt DummyLLM zurück wenn LLM deaktiviert, nicht konfiguriert oder
    nicht erreichbar (Verbindungsfehler werden abgefangen).

    provider: ollama       → OllamaLLM        (/api/chat, Ollama nativ)
    provider: openai_compat → OpenAICompatibleLLM (/v1/chat/completions)
      → kompatibel mit Ollama ≥ 0.1.24, GPT4All, LM Studio, Groq, ...
    """
    if not cfg or not cfg.get("enabled", False):
        fallback = (cfg or {}).get("fallback_response", DEFAULT_FALLBACK)
        return DummyLLM(fallback)

    base_url = cfg.get("base_url", "").strip()
    if not base_url:
        log.warning("LLM: enabled=true aber base_url fehlt — DummyLLM als Fallback")
        return DummyLLM(cfg.get("fallback_response", DEFAULT_FALLBACK))

    provider = cfg.get("provider", "openai_compat")
    timeout   = float(cfg.get("timeout", 10.0))
    max_tokens = int(cfg.get("max_tokens", 300))
    model     = cfg.get("model", "llama3.2")
    reasoning_effort = str(cfg.get("reasoning_effort") or "").strip()

    if provider == "ollama":
        return OllamaLLM(base_url=base_url, model=model, timeout=timeout, max_tokens=max_tokens,
                         reasoning_effort=reasoning_effort)

    return OpenAICompatibleLLM(
        base_url=base_url,
        model=model,
        api_key=cfg.get("api_key", ""),
        timeout=timeout,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
    )
