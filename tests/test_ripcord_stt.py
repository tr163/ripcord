import asyncio
import sys
import types

import pytest

from freefall.audio.stt import make_stt, voice_stays_local
from freefall.config import Config
from freefall.ripcord.stt import (
    SenseVoiceSTT,
    SherpaBatchSTT,
    SherpaStreamingSTT,
    TranscriptEvent,
    open_local_stt,
    pcm16_to_float,
)


class FakeResult:
    def __init__(self, text):
        self.text = text


class FakeStream:
    def __init__(self):
        self.accepted = []

    def accept_waveform(self, sample_rate, samples):
        self.accepted.append((sample_rate, list(samples)))


class FakeRecognizer:
    """One scripted decode step per accept_waveform call."""

    def __init__(self, steps):
        self.steps = list(steps)  # list of (text, endpoint)
        self.current = ("", False)
        self.resets = 0
        self._decoded = False

    def create_stream(self):
        return FakeStream()

    def is_ready(self, stream):
        return bool(self.steps) and not self._decoded

    def decode_stream(self, stream):
        self.current = self.steps.pop(0)
        self._decoded = True

    def get_result(self, stream):
        self._decoded = False
        return FakeResult(self.current[0])

    def is_endpoint(self, stream):
        return self.current[1]

    def reset(self, stream):
        self.resets += 1
        self.current = ("", False)


def test_accept_samples_emits_partial_and_final_on_endpoint():
    rec = FakeRecognizer([("你", False), ("你好", True), ("", False)])
    stt = SherpaStreamingSTT(rec, clock=lambda: 1.5)
    s1 = stt.accept_samples([0.1] * 160)
    assert s1 == [TranscriptEvent("partial", "你", 1, 1.5)]
    s2 = stt.accept_samples([0.1] * 160)
    assert s2 == [TranscriptEvent("partial", "你好", 2, 1.5), TranscriptEvent("final", "你好", 3, 1.5)]
    assert rec.resets == 1
    assert stt.accept_samples([0.0] * 160) == []
    assert stt.finish() is None


def test_repeated_text_does_not_emit_duplicate_partial():
    rec = FakeRecognizer([("打开", False), ("打开", False), ("打开记事本", False)])
    stt = SherpaStreamingSTT(rec)
    stt.accept_samples([0.1])
    assert stt.accept_samples([0.1]) == []
    events = stt.accept_samples([0.1])
    assert [e.kind for e in events] == ["partial"]
    assert events[0].text == "打开记事本" and events[0].revision == 2


def test_finish_flushes_trailing_partial_as_final():
    rec = FakeRecognizer([("搜索bilbil", False)])
    stt = SherpaStreamingSTT(rec, clock=lambda: 2.0)
    stt.accept_samples([0.2])
    final = stt.finish()
    assert final == TranscriptEvent("final", "搜索bilbil", 2, 2.0)
    assert stt.finish() is None


def test_empty_audio_is_noop():
    rec = FakeRecognizer([])
    stt = SherpaStreamingSTT(rec)
    assert stt.accept_samples([]) == []


def test_from_model_dir_validates_files(tmp_path):
    with pytest.raises(ValueError, match="missing"):
        SherpaStreamingSTT.from_model_dir(tmp_path)


def test_from_model_dir_builds_recognizer(tmp_path, monkeypatch):
    for name in ("tokens.txt", "encoder-epoch-1.onnx", "decoder-epoch-1.onnx", "joiner-epoch-1.onnx"):
        (tmp_path / name).write_bytes(b"x")
    calls = {}

    class FakeOnlineRecognizer:
        @staticmethod
        def from_transducer(**kwargs):
            calls.update(kwargs)
            return FakeRecognizer([])

    fake = types.SimpleNamespace(OnlineRecognizer=FakeOnlineRecognizer)
    monkeypatch.setitem(sys.modules, "sherpa_onnx", fake)
    stt = SherpaStreamingSTT.from_model_dir(tmp_path, num_threads=3, provider="cpu")
    assert isinstance(stt, SherpaStreamingSTT)
    assert calls["num_threads"] == 3 and calls["sample_rate"] == 16000
    assert calls["tokens"].endswith("tokens.txt") and calls["encoder"].endswith("encoder-epoch-1.onnx")


def test_pcm16_to_float_scales_samples():
    samples = pcm16_to_float(b"\x00\x00\xff\x7f\x00\x80")
    assert len(samples) == 3
    assert samples[0] == 0.0 and samples[1] > 0.99 and samples[2] == -1.0


def test_sherpa_batch_transcribe_returns_utterance_text():
    rec = FakeRecognizer([("打开记事本", True)])
    stt = SherpaBatchSTT(rec, name="sherpa:test")
    assert stt.key_missing is False
    assert asyncio.run(stt.transcribe(b"\x00\x10" * 1600, 16000)) == "打开记事本"
    assert rec.resets == 0  # batch transcribe uses a fresh stream, no reset


def test_make_stt_sherpa_requires_model_folder(monkeypatch):
    monkeypatch.delenv("RIPCORD_SHERPA_DIR", raising=False)
    with pytest.raises(ValueError, match="RIPCORD_SHERPA_DIR"):
        make_stt("sherpa:local", Config())
    assert voice_stays_local(Config(stt="sherpa:local")) is True


def test_make_stt_sherpa_from_env_model_dir(tmp_path, monkeypatch):
    for name in ("tokens.txt", "encoder-1.onnx", "decoder-1.onnx", "joiner-1.onnx"):
        (tmp_path / name).write_bytes(b"x")

    class FakeOnlineRecognizer:
        @staticmethod
        def from_transducer(**kwargs):
            return FakeRecognizer([("搜bilbil", True)])

    monkeypatch.setitem(sys.modules, "sherpa_onnx", types.SimpleNamespace(OnlineRecognizer=FakeOnlineRecognizer))
    monkeypatch.setenv("RIPCORD_SHERPA_DIR", str(tmp_path))
    stt = make_stt("sherpa:local", Config())
    assert isinstance(stt, SherpaBatchSTT) and stt.name == "sherpa:local"
    assert asyncio.run(stt.transcribe(b"\x00\x10" * 800, 16000)) == "搜bilbil"


class FakeOfflineStream:
    def __init__(self):
        self.accepted = []
        self.result = types.SimpleNamespace(text="")

    def accept_waveform(self, sample_rate, samples):
        self.accepted.append((sample_rate, len(samples)))


class FakeSenseVoiceRecognizer:
    def __init__(self, text):
        self.text = text
        self.streams = 0

    def create_stream(self):
        self.streams += 1
        return FakeOfflineStream()

    def decode_stream(self, stream):
        stream.result.text = self.text


def test_make_stt_sensevoice_auto_detects_offline_model(tmp_path, monkeypatch):
    (tmp_path / "model.int8.onnx").write_bytes(b"x")
    (tmp_path / "tokens.txt").write_text("x", encoding="utf-8")
    calls = {}

    class FakeOfflineRecognizer:
        @staticmethod
        def from_sense_voice(**kwargs):
            calls.update(kwargs)
            return FakeSenseVoiceRecognizer("打开设置")

    monkeypatch.setitem(
        sys.modules, "sherpa_onnx", types.SimpleNamespace(OfflineRecognizer=FakeOfflineRecognizer)
    )
    monkeypatch.setenv("RIPCORD_SENSEVOICE_DIR", str(tmp_path))
    stt = make_stt("sensevoice:local", Config(stt_language="zh"))
    assert isinstance(stt, SenseVoiceSTT) and stt.name == "sensevoice:local"
    assert calls["language"] == "zh" and calls["use_itn"] is True
    assert calls["model"].endswith("model.int8.onnx")
    assert asyncio.run(stt.transcribe(b"\x00\x10" * 800, 16000)) == "打开设置"
    assert asyncio.run(stt.transcribe(b"\x00\x10" * 10, 16000)) == ""  # too short: skipped
    assert voice_stays_local(Config(stt="sensevoice:local")) is True
    picked = open_local_stt(tmp_path, name="sherpa:local", language="zh")
    assert isinstance(picked, SenseVoiceSTT)
