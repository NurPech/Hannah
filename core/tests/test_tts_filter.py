import pytest

from hannah import tts as tts_module
from hannah.tts import TTS, _remove_unspeakable


class _FakeBackend:
    name = "fake"
    sample_rate = 16000

    def __init__(self):
        self.calls = []

    def synthesize(self, text):
        self.calls.append(text)
        return b"\0\0"

    def synthesize_ssml(self, ssml):
        return self.synthesize(ssml)


def _tts(monkeypatch, tmp_path, **cfg):
    backend = _FakeBackend()
    monkeypatch.setattr(tts_module, "_build_backend", lambda *_: backend)
    return TTS({"backend": "fake", "cache_dir": str(tmp_path), **cfg}), backend


@pytest.mark.parametrize("text", [
    "Die Küche hat 21,5 °C, für Straße und Café: 40 % / 3 € + 5 µg/m³.",
    "Er sagte „Hallo“ – dann ‚Tschüss‘ … (vielleicht)!",
    "Zeile eins\nZeile zwei",
    "Curaçao, Dvořák, Łódź",
])
def test_latin_text_is_unchanged(text):
    assert _remove_unspeakable(text) == text


@pytest.mark.parametrize("text, expected", [
    ("Gern geschehen! 😊", "Gern geschehen!"),
    ("Das Licht 💡 ist an 👍🏽.", "Das Licht ist an."),
    ("Hallo 你好。Wie geht's?", "Hallo Wie geht's?"),
    ("Das heißt Katze (猫).", "Das heißt Katze."),
    ("Ja ❤️, 👨‍👩‍👧 klar.", "Ja, klar."),
    ("😊 Привет, Leonie", "Leonie"),
])
def test_unspeakable_characters_are_removed(text, expected):
    assert _remove_unspeakable(text) == expected


@pytest.mark.parametrize("text", ["😊👍", "你好！", "🎉 ...", "<speak>😊</speak>"])
def test_nothing_speakable_left(text):
    assert _remove_unspeakable(text) == ""


def test_backend_is_not_called_for_empty_result(monkeypatch, tmp_path):
    tts, backend = _tts(monkeypatch, tmp_path)
    assert tts.synthesize("😊") is None
    assert tts.synthesize_ssml("<speak>😊</speak>") is None
    assert backend.calls == []


def test_cache_entry_is_shared(monkeypatch, tmp_path):
    tts, backend = _tts(monkeypatch, tmp_path)
    tts.synthesize("Ok, mache ich. 👍")
    tts.synthesize("Ok, mache ich.")
    assert backend.calls == ["Ok, mache ich."]


def test_filter_can_be_disabled(monkeypatch, tmp_path):
    tts, backend = _tts(monkeypatch, tmp_path, filter_unspeakable=False)
    tts.synthesize("こんにちは 😊")
    assert backend.calls == ["こんにちは 😊"]
