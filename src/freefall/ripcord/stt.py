"""Local streaming speech-to-text adapter (sherpa-onnx).

The adapter accepts 16 kHz mono PCM chunks and returns `TranscriptEvent`s as
they become available. A partial event fires whenever the decoded text changes;
an endpoint emits a final event and resets the stream for the next utterance.
`sherpa_onnx` is an optional dependency, imported only by `from_model_dir`.
"""

from __future__ import annotations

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
        recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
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
