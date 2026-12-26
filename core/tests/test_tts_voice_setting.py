"""Tests for the TTS voice from the settings (#582)."""
from pathlib import Path

import pytest

from hannah.tts import _PiperBackend, resolve_piper_voice

CONFIG = {"backend": "piper", "model": "/opt/voices/from-config.onnx"}


def _store(directory: Path, name: str):
    (directory / f"{name}.onnx").write_bytes(b"model")
    (directory / f"{name}.onnx.json").write_text("{}")


@pytest.fixture
def downloads(monkeypatch):
    """Replaces the HuggingFace download; `files` says what arrives."""
    state = {"calls": [], "files": (".onnx", ".onnx.json")}

    def fake(model_path: Path):
        state["calls"].append(model_path.stem)
        for suffix in state["files"]:
            (model_path.parent / f"{model_path.stem}{suffix}").write_bytes(b"x")

    monkeypatch.setattr(_PiperBackend, "_download_voice", staticmethod(fake))
    return state


@pytest.mark.parametrize("voice", ["", "   ", None, 5])
def test_without_a_voice_the_configuration_applies(tmp_path, downloads, voice):
    assert resolve_piper_voice(CONFIG, voice, str(tmp_path)) == CONFIG
    assert downloads["calls"] == []


def test_stored_voice_wins_over_the_configuration(tmp_path, downloads):
    _store(tmp_path, "de_DE-kerstin-medium")
    cfg = resolve_piper_voice(CONFIG, "de_DE-kerstin-medium", str(tmp_path))
    assert Path(cfg["model"]) == tmp_path / "de_DE-kerstin-medium.onnx"
    assert downloads["calls"] == []


def test_missing_voice_is_downloaded(tmp_path, downloads):
    voices = tmp_path / "voices"
    cfg = resolve_piper_voice({}, "de_DE-thorsten-medium", str(voices))
    assert Path(cfg["model"]) == voices / "de_DE-thorsten-medium.onnx"
    assert sorted(p.name for p in voices.iterdir()) == [
        "de_DE-thorsten-medium.onnx", "de_DE-thorsten-medium.onnx.json"]


def test_incomplete_download_leaves_nothing_and_keeps_the_configuration(tmp_path, downloads):
    downloads["files"] = (".onnx",)
    assert resolve_piper_voice(CONFIG, "de_DE-kerstin-medium", str(tmp_path)) == CONFIG
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("voice", ["../secret", "a/b", "a\\b", "voice.onnx"])
def test_names_with_paths_are_rejected(tmp_path, downloads, voice):
    assert resolve_piper_voice(CONFIG, voice, str(tmp_path)) == CONFIG
    assert downloads["calls"] == []
