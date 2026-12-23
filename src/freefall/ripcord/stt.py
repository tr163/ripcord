"""Local streaming speech-to-text adapter (sherpa-onnx).

The adapter accepts 16 kHz mono PCM chunks and returns `TranscriptEvent`s as
they become available. A partial event fires whenever the decoded text changes;
an endpoint emits a final event and resets the stream for the next utterance.
`sherpa_onnx` is an optional dependency, imported only by `from_model_dir`.
"""

from __future__ import annotations

import array
import asyncio
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class TranscriptEvent:
    kind: str  # "partial" | "final"
    text: str
    revision: int = 0
    t: float = 0.0


def _first(directory: Path, *patterns: str) -> Path | None:
    for pattern in patterns:
        hits = sorted(directory.glob(pattern))
        if hits:
            return hits[0]
    return None


def load_recognizer(
    model_dir,
    *,
    sample_rate: int = 16000,
    num_threads: int = 2,
    decoding_method: str = "greedy_search",
    provider: str = "cpu",
):
    """Build a sherpa-onnx OnlineRecognizer from a streaming model folder."""
    directory = Path(model_dir)
    tokens = _first(directory, "tokens*.txt")
    encoder = _first(directory, "encoder*.onnx")
    decoder = _first(directory, "decoder*.onnx")
    joiner = _first(directory, "joiner*.onnx")
    found = (("tokens*.txt", tokens), ("encoder*.onnx", encoder), ("decoder*.onnx", decoder), ("joiner*.onnx", joiner))
    missing = [name for name, path in found if path is None]
    if missing:
        raise ValueError(f"sherpa-onnx streaming model folder {directory} is missing: {', '.join(missing)}")
    try:
        import sherpa_onnx  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("sherpa-onnx is not installed; run: pip install sherpa-onnx") from exc
    return sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(tokens),
        encoder=str(encoder),
        decoder=str(decoder),
        joiner=str(joiner),
        num_threads=num_threads,
        sample_rate=sample_rate,
        feature_dim=80,
        decoding_method=decoding_method,
        provider=provider,
    )


class SherpaStreamingSTT:
    """Thin wrapper over sherpa-onnx OnlineRecognizer with event emission."""

    def __init__(self, recognizer, *, sample_rate: int = 16000, clock=time.monotonic) -> None:
        self._rec = recognizer
        self.sample_rate = int(sample_rate)
        self._clock = clock
        self._stream = recognizer.create_stream()
        self._last = ""
        self._revision = 0

    @classmethod
    def from_model_dir(
        cls,
        model_dir,
        *,
        sample_rate: int = 16000,
        num_threads: int = 2,
        decoding_method: str = "greedy_search",
        provider: str = "cpu",
        clock=time.monotonic,
    ) -> SherpaStreamingSTT:
        recognizer = load_recognizer(
            model_dir,
            sample_rate=sample_rate,
            num_threads=num_threads,
            decoding_method=decoding_method,
            provider=provider,
        )
        return cls(recognizer, sample_rate=sample_rate, clock=clock)

    def accept_samples(self, samples) -> list[TranscriptEvent]:
        """Feed a chunk of float32 mono samples; return zero or more events."""
        events: list[TranscriptEvent] = []
        if len(samples) == 0:
            return events
        self._stream.accept_waveform(self.sample_rate, samples)
        while self._rec.is_ready(self._stream):
            self._rec.decode_stream(self._stream)
        result = self._rec.get_result(self._stream)
        text = str(getattr(result, "text", result) or "").strip()
        now = self._clock()
        if text and text != self._last:
            self._last = text
            self._revision += 1
            events.append(TranscriptEvent("partial", text, self._revision, now))
        if self._rec.is_endpoint(self._stream):
            if text:
                self._revision += 1
                events.append(TranscriptEvent("final", text, self._revision, now))
            self._rec.reset(self._stream)
            self._last = ""
        return events

    def finish(self) -> TranscriptEvent | None:
        """Flush a trailing partial as a final event when no endpoint arrived."""
        if not self._last:
            return None
        text, self._last = self._last, ""
        self._revision += 1
        return TranscriptEvent("final", text, self._revision, self._clock())


def pcm16_to_float(pcm: bytes) -> list[float]:
    """Signed 16-bit little-endian mono PCM bytes -> float32-range samples."""
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if sys.byteorder == "big":
        samples.byteswap()
    return [s / 32768.0 for s in samples]


class SherpaBatchSTT:
    """Freefall STT-protocol adapter (batch `transcribe`) backed by sherpa-onnx.

    Each call runs a fresh recognizer stream over the whole utterance, so it
    fits Freefall's partial/final voice pipeline (`--stt sherpa:<model-dir>` or
    `--stt sherpa:local` with RIPCORD_SHERPA_DIR). The audio stays local.
    """

    key_missing = False

    def __init__(self, recognizer, *, name: str = "sherpa:local", sample_rate: int = 16000) -> None:
        self._rec = recognizer
        self.name = name
        self.sample_rate = int(sample_rate)

    @classmethod
    def from_model_dir(cls, model_dir, *, name: str = "sherpa:local", sample_rate: int = 16000, **kw) -> SherpaBatchSTT:
        recognizer = load_recognizer(model_dir, sample_rate=sample_rate, **kw)
        return cls(recognizer, name=name, sample_rate=sample_rate)

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        if rate != self.sample_rate:
            from ..audio.sources import resample

            pcm = resample(pcm, rate, self.sample_rate)
        samples = pcm16_to_float(pcm)
        if not samples:
            return ""
        stream = self._rec.create_stream()
        stream.accept_waveform(self.sample_rate, samples)
        while self._rec.is_ready(stream):
            self._rec.decode_stream(stream)
        result = self._rec.get_result(stream)
        return str(getattr(result, "text", result) or "").strip()


def load_sense_voice_recognizer(model_dir, *, num_threads: int = 0, language: str = "", use_itn: bool = True):
    """Build a sherpa-onnx SenseVoice offline recognizer (bilingual zh/en/...).

    Model folder needs `model.int8.onnx` (preferred) or `model.onnx`, plus `tokens.txt`,
    e.g. csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17.
    """
    directory = Path(model_dir)
    model = directory / "model.int8.onnx"
    if not model.is_file():
        model = directory / "model.onnx"
    tokens = directory / "tokens.txt"
    if not model.is_file() or not tokens.is_file():
        raise ValueError(
            f"SenseVoice model folder {directory} needs model.int8.onnx (or model.onnx) and tokens.txt"
        )
    try:
        import sherpa_onnx  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("sherpa-onnx is not installed; run: pip install sherpa-onnx") from exc
    threads = int(num_threads) if num_threads else max(2, min(4, os.cpu_count() or 4))
    return sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model),
        tokens=str(tokens),
        num_threads=threads,
        language=language,
        use_itn=use_itn,
        debug=False,
    )


class SenseVoiceSTT:
    """Local SenseVoice-Small STT (batch transcribe, sherpa-onnx).

    Inspired by MiniSkydive's built-in on-device ASR: partial calls simply
    transcribe the growing utterance buffer, so the existing Freefall voice
    pipeline gets local zh/en partials with no API key and no hosted audio.
    """

    key_missing = False

    def __init__(self, recognizer, *, name: str = "sensevoice:local", sample_rate: int = 16000) -> None:
        self._rec = recognizer
        self.name = name
        self.sample_rate = int(sample_rate)

    @classmethod
    def from_model_dir(
        cls,
        model_dir,
        *,
        name: str = "sensevoice:local",
        sample_rate: int = 16000,
        language: str = "",
        num_threads: int = 0,
        use_itn: bool = True,
    ) -> SenseVoiceSTT:
        recognizer = load_sense_voice_recognizer(
            model_dir, num_threads=num_threads, language=language, use_itn=use_itn
        )
        return cls(recognizer, name=name, sample_rate=sample_rate)

    def _transcribe_sync(self, pcm: bytes, rate: int) -> str:
        if len(pcm) < 320:
            return ""
        if rate != self.sample_rate:
            from ..audio.sources import resample

            pcm = resample(pcm, rate, self.sample_rate)
        samples = pcm16_to_float(pcm)
        if not samples:
            return ""
        stream = self._rec.create_stream()
        stream.accept_waveform(self.sample_rate, samples)
        self._rec.decode_stream(stream)
        result = getattr(stream, "result", None)
        text = getattr(result, "text", None)
        if text is None:
            res = self._rec.get_result(stream) if hasattr(self._rec, "get_result") else None
            text = getattr(res, "text", res)
        return str(text or "").strip()

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        return await asyncio.to_thread(self._transcribe_sync, pcm, rate)


def open_local_stt(model_dir, *, name: str = "sherpa:local", language: str = ""):
    """Pick SenseVoice (model*.onnx) or a streaming transducer (encoder/decoder/joiner) by folder contents."""
    directory = Path(model_dir)
    if (directory / "model.int8.onnx").is_file() or (directory / "model.onnx").is_file():
        return SenseVoiceSTT.from_model_dir(model_dir, name=name, language=language)
    return SherpaBatchSTT.from_model_dir(model_dir, name=name)
