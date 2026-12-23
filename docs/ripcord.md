# Ripcord

Ripcord is a fork of [Freefall](https://github.com/walidboulanouar/freefall) (MIT, v0.3.0) that turns its
streaming line-command agent into a foundation for **continuous-workflow desktop agents**.

License: **MIT** (same as Freefall). Upstream copyright notices are kept in `LICENSE`.

## What Ripcord adds (v0.1)

| Increment | Where |
|---|---|
| **OpenCode Go provider** (`opencode-go:deepseek-v4.1-flash-fast` / `deepseek-v4.1-flash`) | `src/freefall/providers/opencode_go.py`, registered in `providers/__init__.py` |
| **Shared blackboard** (`WorldBoard`, `IntentBoard`, `ActionLog`, `TaskBoard` via immutable `BoardSnapshot`) | `src/freefall/ripcord/board.py` |
| **Listener** — deterministic typed/voice turn-taking and preemption | `src/freefall/ripcord/listener.py` |
| **WorldObserver** — read-only screen → strict JSON Observation worker | `src/freefall/ripcord/observer.py` |
| **HedgedProvider** — race N provider streams, first usable line wins, losers cancelled | `src/freefall/ripcord/hedge.py` |
| **RequestPool** — priority + in-flight limit + per-minute budget guard | `src/freefall/ripcord/pool.py` |
| **sherpa-onnx streaming STT adapter** (partial/final events) | `src/freefall/ripcord/stt.py` |
| Config/CLI wiring: `hedge`, `max_inflight`, `--hedge` | `src/freefall/config.py`, `src/freefall/cli.py`, `src/freefall/ripcord/factory.py` |

## OpenCode Go (DeepSeek V4.1 Flash 1214)

```bash
export OPENCODE_API_KEY="oc_sk_..."        # personal API key from a workspace with a Go subscription
freefall run --provider opencode-go:deepseek-v4.1-flash-fast --dry-run --text "open notepad and type hi"
```

- Base URL: `https://opencode.ai/inference/go/openai/v1` (override with `FREEFALL_OPENCODE_GO_BASE_URL` or config `[base_urls]`)
- Model input: text + images; Ripcord keeps Freefall's per-line command grammar and 0-1000 coordinate grid for DeepSeek
- Default: thinking disabled (`reasoning_effort: "none"`) for fastest first command line; set `reasoning_effort = "low"` in
  config to trade a little latency for thinking
- Sends `User-Agent: ripcord/0.1` and a stable `x-opencode-session` header (override with `RIPCORD_SESSION_ID`)
- Go subscription usage limits apply; `hedge` multiplies token use per turn

## Hedged concurrent planner streams

Race extra providers on every planner turn; **only the first stream that emits a complete line accepted by the winner
filter is used** — losers are cancelled and closed, and their text never reaches the command parser or executor.

```bash
freefall run \
  --provider opencode-go:deepseek-v4.1-flash-fast \
  --hedge opencode-go:deepseek-v4.1-flash \
  --dry-run --text "..."
```

Or in `~/.freefall/config.toml` / a `--config` file:

```toml
provider = "opencode-go:deepseek-v4.1-flash-fast"
hedge = ["opencode-go:deepseek-v4.1-flash"]
max_inflight = 4
```

`HedgedProvider` also preserves Freefall's `StreamGuard` semantics: chunks are passed through unchanged, and the winner
lock means a second plan can never start executing after the first one won.

## Shared blackboard and agents (library, v0.1)

```python
from freefall.ripcord import Blackboard, FrameMark, ActionRecord, render_context
from freefall.ripcord.listener import Listener
from freefall.ripcord.observer import WorldObserver
from freefall.ripcord.hedge import HedgedProvider
from freefall.ripcord.pool import RequestPool
from freefall.ripcord.stt import SherpaStreamingSTT

board = Blackboard()
board.set_task("open bilibili and play a video")
board.publish_frame(FrameMark(seq=1, t=0.0, width=2560, height=1440))
listener = Listener(coalesce_s=0.25)
decision = listener.text_submit("search bilbil", now=0.0)   # start
# listener.voice_partial(...) / voice_final(...) implement start / restart / queue / flush
# WorldObserver(provider, board).observe(frame, seq=1) writes board.observation
# pool.slot(priority) and HedgedProvider([...]) manage concurrent model calls
```

The current v0.1 wires the **OpenCode Go provider** and **hedged provider wrapper** into `freefall run`; the blackboard,
Listener and Observer are provided as tested library primitives and are the base for wiring the concurrent loops into
the brain server in the next milestone.

## Local streaming STT (sherpa-onnx)

```python
from freefall.ripcord.stt import SherpaStreamingSTT

stt = SherpaStreamingSTT.from_model_dir(r"C:\models\sherpa-streaming-zipformer-bilingual")
events = stt.accept_samples(pcm_float32_chunk)   # partial events while speech continues
final = stt.finish()                             # flush trailing partial as final
```

- Install: `pip install sherpa-onnx` (optional dependency, not pinned by default)
- Model folder must contain `tokens*.txt`, `encoder*.onnx`, `decoder*.onnx`, `joiner*.onnx`
  (e.g. sherpa-onnx streaming Zipformer bilingual zh-en)
- Each `TranscriptEvent` has `kind` (`partial` / `final`), `text`, `revision`, `t`

## Verification

```bash
.venv/Scripts/python.exe -m pytest tests/test_opencode_go_provider.py tests/test_ripcord_*.py -q
```

Real Go endpoint smoke (not a formal benchmark): `deepseek-v4.1-flash-fast`, 20-token text prompt — single stream
first token ~1.49 s; the same turn hedged with a second stream returned first token at ~0.93 s.

## Roadmap

- Wire `Blackboard` + `Listener` + `WorldObserver` into the freefall brain server loop (v0.2)
- Optional hedged concurrency defaults and Go allowance budget display
- End-to-end microphone → sherpa-onnx → Listener → planner on Windows
- Validate the Freefall Windows preview client on this machine

## Lineage

Forked from `walidboulanouar/freefall` at commit `9c4912d` (v0.3.0, 2026-12-23).
All upstream code, docs, protocol and tests remain under the MIT license with their original attributions.
