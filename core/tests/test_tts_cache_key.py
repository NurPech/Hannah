"""Tests for the key of the TTS disk cache (#581)."""
from types import SimpleNamespace

from hannah.tts import _PiperBackend, _PollyBackend, _tts_cache_key


def _piper() -> _PiperBackend:
    backend = _PiperBackend.__new__(_PiperBackend)
    backend._voice = SimpleNamespace(config=SimpleNamespace(sample_rate=22050))
    return backend


def _polly() -> _PollyBackend:
    backend = _PollyBackend.__new__(_PollyBackend)
    backend._voice = "Vicki"
    return backend


def test_piper_voices_do_not_share_a_cache():
    kerstin = _tts_cache_key(_piper(), {"model": "/data/de_DE-kerstin-medium.onnx"})
    thorsten = _tts_cache_key(_piper(), {"model": "/data/de_DE-thorsten-medium.onnx"})
    assert kerstin != thorsten
    assert "de_DE-kerstin-medium" in kerstin


def test_piper_key_does_not_depend_on_the_model_directory():
    native = _tts_cache_key(_piper(), {"model": "/opt/voices/de_DE-kerstin-medium.onnx"})
    docker = _tts_cache_key(_piper(), {"model": "/app/data/de_DE-kerstin-medium.onnx"})
    assert native == docker


def test_polly_engines_do_not_share_a_cache():
    neural = _tts_cache_key(_polly(), {"polly_engine": "neural"})
    standard = _tts_cache_key(_polly(), {"polly_engine": "standard"})
    assert neural != standard
