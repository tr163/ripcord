import sys
import types

import pytest

from freefall.ripcord.stt import SherpaStreamingSTT, TranscriptEvent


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
