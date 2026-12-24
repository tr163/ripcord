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
| **PooledProvider** — every planner/observer/hedge stream holds a RequestPool slot (`max_inflight` now enforced) | `src/freefall/ripcord/pool.py`, `factory.py` |
| **Go usage/allowance** parsing on every response + `freefall ripcord-usage` command | `src/freefall/providers/base.py`, `opencode_go.py`, `src/freefall/ripcord/usage.py` |
| **PostActionReflector** — low-thinking strict-JSON verifier/planner on the blackboard (MiniSkydive-inspired dual mode) | `src/freefall/ripcord/reflector.py` |
| **SenseVoice local STT** (`sensevoice:<dir>` / auto-detected by `sherpa:<dir>`) via sherpa-onnx OfflineRecognizer | `src/freefall/ripcord/stt.py`, `src/freefall/audio/stt.py` |
| **Persistent history + frame archive** (`history.jsonl`, `frames/*.jpg`), recall queries, `ripcord-history` CLI | `src/freefall/ripcord/history.py`, `board.py`, `cli.py` |
| **Server sessions** (`freefall serve --observer --history`): pooled/hedged provider, per-session board/history, background Observer | `src/freefall/server/session.py`, `cli.py` |
| **Automatic Reflector** (`--reflector` on `run`/`serve`, config `ripcord_reflector`) after each action batch | `src/freefall/brain/loop.py`, `ripcord/factory.py`, `cli.py`, `server/session.py` |
| **Supervisor control agent** (`--supervisor`): plan decomposition, blackboard step labels (done/active/pending/blocked), per-turn guidance; `board.plan` + GUI PLAN panel | `src/freefall/ripcord/supervisor.py`, `board.py`, `brain/loop.py`, `runtime.py`, `web/*` |
| **Local `open "AppName"`** for the runtime: Start Menu shortcut / PATH exe / file / folder / URL resolution + duplicate-launch cooldown | `src/freefall/ripcord/open_app.py`, `act/executor.py`, `ripcord/runtime.py` |
| **Always-on-top overlay** (`ripcord.overlay`): ice-blue screen-edge glow while executing + click-through progress HUD (task, plan, queue, last result) | `src/freefall/ripcord/overlay.py`, `api.py`, `cli.py` |
| **Local control API + Flight Deck GUI** (`ripcord api` / `ripcord gui`): `RipcordRuntime`, HTTP + SSE endpoints, single-page frontend in Edge app window | `src/freefall/ripcord/runtime.py`, `api.py`, `web/index.html`, `web/app.css`, `web/app.js`, `cli.py` |
| **sherpa-onnx streaming STT adapter** (partial/final events) + `--stt sherpa:<dir>` / `sherpa:local` batch backend | `src/freefall/ripcord/stt.py`, `src/freefall/audio/stt.py` |
| Config/CLI wiring: `hedge`, `max_inflight`, `--hedge`, `--observer` | `src/freefall/config.py`, `src/freefall/cli.py`, `src/freefall/ripcord/factory.py` |
| Brain ↔ blackboard integration (frame marks, action log, context injection) | `src/freefall/brain/loop.py` |
| Live smoke script (real DeepSeek via OpenCode Go) | `scripts/ripcord_live_smoke.py` |

## OpenCode Go (DeepSeek V4.1 Flash 1214)

```bash
export OPENCODE_API_KEY="oc_sk_..."        # personal API key from a workspace with a Go subscription
freefall run --provider opencode-go:deepseek-v4.1-flash-fast --dry-run --text "open notepad and type hi"
```

- Base URL: `https://opencode.ai/inference/go/openai/v1` (override with `FREEFALL_OPENCODE_GO_BASE_URL` or config `[base_urls]`)
- Model input: text + images; Ripcord keeps Freefall's per-line command grammar and 0-1000 coordinate grid for DeepSeek
- Default: light thinking (`reasoning_effort: "low"`); set `reasoning_effort = "none"` in config to disable thinking
  for the fastest first command line, or `"high"` / `"max"` for harder tasks
- Sends `User-Agent: ripcord/0.1` and a stable `x-opencode-session` header (override with `RIPCORD_SESSION_ID`)
- Go subscription usage limits apply; `hedge` multiplies token use per turn
- Each OpenCode Go response carries `usage.opencode` (`billing_source`, `allowance`, token breakdown); Ripcord records
  `allowance` and `billing_source` on the provider's `StreamTiming`
- Check the live limits with `freefall ripcord-usage` (calls `https://opencode.ai/inference/go/v1/usage`):
  `rolling` (5-hour), `weekly`, `monthly` with status / percent / reset time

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
lock means a second plan can never start executing after the first one won. By default the winner is decided only when a
complete line is a **valid Freefall command** (`parse_line` returns a `Command`); commentary/prose lines are not enough
to win.

`make_provider(cfg)` builds one shared `RequestPool(max_inflight=cfg.max_inflight)` and wraps every provider in a
`PooledProvider`: the primary planner/observer runs at `PRIORITY_USER` (0), hedge extras at `PRIORITY_HEDGE` (2), and
the background Observer at `PRIORITY_OBSERVER` (1). A stream holds its slot for its whole lifetime and releases it on
completion, error or early `aclose()` (e.g. a cancelled hedge loser).

## Concurrent Observer and the shared board in `freefall run`

Add `--observer` to run the read-only `WorldObserver` as a background task on the same screen ring. The planner reads the
latest observation/action log/task via `BoardSnapshot` (injected as a `[ripcord board]` block in its user context on every
turn), while the Observer writes `WorldBoard` and never executes anything:

```bash
freefall run --observer --provider opencode-go:deepseek-v4.1-flash-fast --dry-run --text "..."
```

Implementation: `Brain(board=...)` publishes each turn's frame mark, records every queued command in `ActionLog`, and
appends `render_context()` to the context (private hints stay out of the telemetry copy). `observe_frames()` drives the
Observer loop; the CLI cancels it in `finally`.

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

The `--observer` flag and hedged provider are wired into `freefall run`; the Listener state machine and sherpa-onnx STT
adapter are tested library primitives ready to be wired into the voice pipeline.

## Local streaming STT (sherpa-onnx)

```python
from freefall.ripcord.stt import SherpaStreamingSTT

stt = SherpaStreamingSTT.from_model_dir(r"C:\models\sherpa-streaming-zipformer-bilingual")
events = stt.accept_samples(pcm_float32_chunk)   # partial events while speech continues
final = stt.finish()                             # flush trailing partial as final
```

- Install: `pip install sherpa-onnx==2.0.4` (optional extras: `pip install -e ".[sherpa]"`)
- Model folder must contain `tokens*.txt`, `encoder*.onnx`, `decoder*.onnx`, `joiner*.onnx`
  (e.g. sherpa-onnx streaming Zipformer bilingual zh-en)
- SenseVoice-Small int8 (~239 MB): download `model.int8.onnx` + `tokens.txt` from
  `csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17` into one folder and pass it as
  `--stt sensevoice:<folder>` (or `RIPCORD_SENSEVOICE_DIR`) — `sherpa:<folder>` auto-detects it
- Each `TranscriptEvent` has `kind` (`partial` / `final`), `text`, `revision`, `t`

### Using it in the Freefall voice pipeline

`sherpa` is also a registered STT backend, so `freefall run --voice --stt ...` can use the local model with no key
(audio never leaves the machine; Live mode is refused while it is active):

```bash
# explicit model folder (Windows path works after the first colon)
freefall run --voice --stt "sherpa:C:\models\sherpa-streaming-zipformer-bilingual" --provider opencode-go:deepseek-v4.1-flash-fast
# or point RIPCORD_SHERPA_DIR at the folder and use the short spec
set RIPCORD_SHERPA_DIR=C:\models\sherpa-streaming-zipformer-bilingual
freefall run --voice --stt sherpa:local --provider opencode-go:deepseek-v4.1-flash-fast
```

`SherpaBatchSTT` adapts the recognizer to Freefall's batch `STT.transcribe()` protocol by running a fresh
recognizer stream over the utterance on each partial/final call; `voice_stays_local(Config(stt="sherpa:local"))`
is true. The streaming `SherpaStreamingSTT` above remains available for custom loops that want in-place partials.

## Borrowed from MiniSkydive (open-source full-duplex agent, Apache-2.0)

[MiniSkydive](https://github.com/MiG-NJU/MiniSkydive) (MiG-NJU, Apache-2.0, arXiv:2612.35593) explores a
full-duplex desktop agent with the same DeepSeek-V4.1-Flash backbone. Ripcord borrows these **ideas** (independent
implementation, no source copied):

1. **Dual mode on one model**: a fast no-CoT actor streams command lines that execute immediately; a separate
   **low-thinking JSON Reflector** checks the goal against the latest screen and returns strict
   `task_completed / should_continue / next_action_plan`. Implemented as `PostActionReflector`:

   ```python
   from freefall.ripcord.reflector import PostActionReflector

   reflector = PostActionReflector(low_thinking_provider, board)
   decision = await reflector.evaluate(goal="click Save changes", step=1, frame=frame)
   # decision.task_completed / should_continue / next_action_plan / note; also written to board.reflection
   ```

Configure the reflector provider with `reasoning_effort = "low"` (OpenCode Go passes it through). Invalid JSON
falls back conservatively to `task_completed=False, should_continue=True` and records the parse error in `note`.
`render_context()` now includes a `[reflector]` block for the actor's next turn.

**Automatic post-action reflection** (`--reflector`, config `ripcord_reflector = true`; also on `serve`):
`make_reflector(cfg, board, base_provider=...)` builds the low-thinking provider (copying the main provider's
`x-opencode-session` for shared prefix cache) and `Brain` runs it after every batch that emitted commands, when the
planner did not already say `done`:

- `task_completed=true, should_continue=false` → the run ends immediately with `status="done"` and the reflector's
  note as summary (no extra planner turn)
- `should_continue=true` with `next_action_plan` → the plan is appended to the planner's feedback for the next turn
- invalid JSON / provider error → logged (`reflection` / `reflector_error`), the normal loop continues
- the verdict is written to `board.reflection` and logged in telemetry

2. **Byte-identical system prompt + session id across fast and slow calls** to maximize prefix caching: the Go
   provider already sends a stable `x-opencode-session`, so using the same provider session for actor and reflector
   shares the cached prefix (Go cached reads are much cheaper than uncached input).

3. **Local SenseVoice-Small int8 STT**: `sherpa-onnx` `OfflineRecognizer.from_sense_voice` with the model folder
   (`model.int8.onnx` + `tokens.txt`, e.g. `csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17`).
   `--stt sensevoice:<dir>` / `RIPCORD_SENSEVOICE_DIR`, or `sherpa:<dir>` auto-detects it by file contents;
   partial/final calls transcribe the growing utterance buffer off the event loop. Audio stays local.

Still on the roadmap from MiniSkydive: persistent timestamped `history.txt` / frame archive with `recall_history`
style range queries, and proactive re-triggering on screen changes.

## Persistent history and recall (MiniSkydive-inspired)

`--history` turns on Ripcord's append-only archive: every task, archived frame, observation, intent, action and
reflection is written to `history.jsonl`, and each planner turn's screenshot JPEG is saved under `frames/`:

```bash
freefall run --history --provider opencode-go:deepseek-v4.1-flash-fast --dry-run --text "..."
# prints: history: <data_dir>/ripcord/session-YYYYMMDD-HHMMSS
freefall ripcord-history <that-dir>                 # all events
freefall ripcord-history <that-dir> --kind action --last 5
freefall ripcord-history <that-dir> --kind frame --last 1
freefall ripcord-history <that-dir> --text "dialog open"
```

Library API (`HistoryStore`, `Blackboard(history=...)`):

```python
from freefall.ripcord.history import HistoryStore

store = HistoryStore("runs/session-1")
store.recall(kinds=["action"], last=5)              # list[HistoryEvent]
store.recall(since_ts=..., until_ts=..., text=...)  # wall-clock range / substring
store.recall_text(kinds=["observation", "action"])  # "[23:41:08] action: click 10 10 -> ok (queued)"
```

`Brain(board=...)` now calls `board.archive_frame(frame)`, so `--observer`/`--history` runs keep a JPEG of every
planner turn. `HistoryEvent` stores `ts` (wall-clock epoch, for humans/range recall), `t` (session monotonic), `kind`
and `data`. All writes are local; nothing extra is sent to a model.

**Model-facing `recall_history`**: when the Reflector has a history (via `board.history` or its `history=` argument),
its prompt advertises a recall directive. If the model sets `next_action_plan` to exactly
`recall_history last N`, `recall_history <kind>` or `recall_history <text>`, the Reflector queries the archive,
**attaches up to `max_recall_frames=2` recalled historical screenshots as images before the current frame**, and
re-asks with the recalled events appended (bounded by `max_recall_rounds=2`, default):

```python
reflector = PostActionReflector(low_provider, board)   # board.history = HistoryStore(...)
decision = await reflector.evaluate(goal=..., step=..., frame=frame)
# model: {"task_completed": false, "should_continue": true, "next_action_plan": "recall_history action"}
# -> second call sees "[RECALLED HISTORY for 'recall_history action'] ... click 10 10 -> ok (queued)"
#    plus the saved history frame as an image, with the live frame last
```

## Interactive CLI window (`ripcord chat`)

`ripcord` is now installed as an alias for the same CLI as `freefall` (`pyproject.toml` `[project.scripts]`), and
`chat` is a long-lived terminal window that keeps the provider pool, blackboard, history, Observer and Reflector alive
across tasks:

```powershell
cd D:\Users\LEGLON-TR\Desktop\ripcord
.\.venv\Scripts\ripcord.exe chat --provider opencode-go:deepseek-v4.1-flash-fast `
  --observer --reflector --history --dry-run
```

```
Ripcord chat | type a task, /help for commands, /quit to exit. Observer/Reflector stay on across tasks.
ripcord> open notepad and type hello
[streaming planner commands, gate lines, result line]
ripcord> /history        # last 10 archived events (with --history)
ripcord> /help           # commands and flags
ripcord> /quit
```

- Every plain line is submitted as one task on the persistent `Brain` (`brain.run(line)`); task DB records and history
  continue across lines, and `/history` recalls the shared archive
- Flags are the same as `ripcord run`: `--provider`, `--hedge`, `--observer`, `--reflector`, `--history`, `--stt`,
  `--max-turns`, `--dry-run/--live`, etc.; `--text`/`--voice` are single-shot `run` features (chat is text-only for now)
- `Chat` reads stdin (piped input works too), so it also runs in Windows Terminal / PowerShell like a normal REPL;
  `/quit`, `/exit`, `/q` or EOF leaves; Ctrl+C during a run exits through the normal cleanup path
- Implementation: `src/freefall/ripcord/chat.py` (`chat_loop`, injectable `read_line` for tests) +
  `freefall.cli.normalize_argv(["chat", ...]) -> ["run", ..., "--chat"]`; tests in `tests/test_ripcord_chat.py`

## Flight Deck desktop GUI (`ripcord gui`)

```powershell
.\.venv\Scripts\ripcord.exe gui --provider opencode-go:deepseek-v4.1-flash-fast `
  --observer --reflector --history --dry-run
```

`ripcord gui` is `ripcord api --open-ui`: it starts the local control API, then opens
`http://127.0.0.1:8791/` in a standalone **Edge app window** (`msedge --app=... --window-size=1440,920`, falls back to
the default browser). Everything is served locally from `src/freefall/ripcord/web/` — no CDN, no extra Python
dependencies.

**Real computer control** (injects real mouse/keyboard):

```powershell
.\.venv\Scripts\ripcord.exe gui --provider opencode-go:deepseek-v4.1-flash-fast `
  --history --live --no-confirm
```

- `--live` turns on the Windows input backend (dry-run is the default)
- `--no-confirm`: the API/GUI has no terminal confirmation prompt, so risky lines (e.g. `press return` with
  unknown focus) would otherwise be silently DENIED; pass `--no-confirm` to let live GUI runs act without asking.
  Esc twice still triggers the kill switch; `ABORT RUN` cancels the current task
- API/GUI live sessions do **not** pause on every user keyboard/mouse event (typing in the composer and pressing
  Enter starts the task immediately); CLI `ripcord run --live` keeps the user-takeover pause, and `--live` is
  refused for scripted `fake:` providers and (on Windows) with `--no-tap`

**Design** — "Flight Deck" instrument-panel aesthetic: graphite/navy grid background + grain, safety-orange accents,
condensed display type (Bahnschrift) + Cascadia mono telemetry, clipped panel corners, HUD indices (01/02/03),
staggered load reveal, pulsing status dots, live-line animations, reduced-motion support.

**Layout**
- Header: RIP CORD mark, mode pill (`DRY RUN` / `LIVE INPUT`), state pill (`READY` / `EXECUTING` / `OFFLINE`),
  model/provider chip, live uptime
- **01 MISSION STREAM**: transcript of task cards, colour-coded planner lines (`cmd`, `gate`, observer, reflector,
  errors), result cards (`DONE` / `ERROR` / `MAX TURNS` …), multi-line composer (Enter launch, Shift+Enter newline,
  Esc clear), `CLEAR`, live SSE link indicator, `ABORT RUN` (POST `/api/stop`)
- **02 TELEMETRY**: active task, current frame mark (`1280×720 #seq`), board version, Observer summary + change chips,
  recent actions (last 6, FAIL highlighted), Reflector verdict (complete/continue/blocked + next plan)
- **03 ARCHIVE**: history events (ALL / ACT / REF filters) with timestamps and compact summaries, refreshed after
  results
- Toast errors for busy/bad requests/unreachable API; offline state disables controls

**Frontend files** (`src/freefall/ripcord/web/`, packaged via `[tool.setuptools.package-data] "freefall.ripcord" = ["web/*"]`):
- `index.html` — semantic layout + accessible log region (`role="log"`, `aria-live`)
- `app.css` — theme tokens, panels, animations, responsive breakpoints (1080px / 620px)
- `app.js` — connects to `/api/events` (EventSource with reconnect), polls `/api/status`, drives
  `/api/task`, `/api/stop`, `/api/board`, `/api/history`; all dynamic text uses `textContent`

## Local control API (`ripcord api`, backend for the desktop GUI)

```powershell
.\.venv\Scripts\ripcord.exe api --provider opencode-go:deepseek-v4.1-flash-fast `
  --observer --reflector --history --dry-run --port 8791
# Ripcord control API: http://127.0.0.1:8791/
```

`RipcordRuntime` keeps one persistent setup (provider pool, capture ring, blackboard/history, Observer, Reflector,
safety gate, executor) and runs one task at a time; events go to an in-process `EventBus`.

| Endpoint | Method | Purpose |
|---|---|---|
| `/` | GET | landing page (future GUI will live here) |
| `/api/status` | GET | started/busy/live/provider/model/hedge/observer/reflector/history/active_task/queue/uptime/log tail |
| `/api/board` | GET | blackboard snapshot: task, frame mark, observation, intent, recent actions, reflection |
| `/api/history` | GET | `?kind=action,observation&last=20&text=...&limit=N` → archived events |
| `/api/task` | POST | `{"text":"open notepad"}` → `202 {"id","text","state":"working"}`; while busy → `202 {"state":"queued","position":N}` (FIFO, identical queued text deduplicated); `400` on bad body |
| `/api/stop` | POST | cancel the running task, release held input, clear the queue; `{"clear_queue": false}` cancels only the current task and lets the next queued task start |
| `/api/events` | GET | SSE stream: initial `status` frame, then `log` / `task` / `result` / `observer` / `status` events; `: ping` heartbeat |

```bash
curl -s http://127.0.0.1:8791/api/status
curl -s -X POST http://127.0.0.1:8791/api/task -H 'Content-Type: application/json' -d '{"text":"hello api"}'
curl -s http://127.0.0.1:8791/api/board
curl -s http://127.0.0.1:8791/api/history?kind=action\&last=5
curl -N http://127.0.0.1:8791/api/events
```

Implementation: `runtime.py` (`EventBus`, `RuntimePrinter`, `RipcordRuntime.start/submit_task/stop/close/status/
board_dict/history_events`), `api.py` (`create_app`, `event_stream`, `serve`), CLI `api` subcommand; `--no-capture` is a
test harness switch (inject frames via `runtime.ring`).

Runtime limits and robustness: `ripcord api`/`gui` default to **24 turns** per segment in live mode (12 in dry-run)
and **300 s** per segment (overridable with `--max-turns N` / `--max-seconds S`). Freefall's `run` defaults stay 10/6
turns and 120 s. A long task that ends a segment on `max_turns`, `timeout` or `stuck` (Freefall's anti-loop guard skipping a
third identical action batch) is **auto-continued** (default `--max-continuations 2` → up to 3 segments).
For `max_turns`/`timeout` a feedback note tells the planner to continue from the current screen without repeating
finished steps; for `stuck` the runtime resets the repeat-detector memory and adds an explicit instruction to re-read
the screenshot, pick a visibly different target/input method, and never repeat the skipped action. The final result
reports the accumulated turns/commands and a `continuing` event/log marks each resume. Set `--max-continuations 0` to
disable. An empty planner reply (`the planner returned no text`, e.g. a reasoning-only / transport hiccup) is retried
once before the run ends.

Speed notes: API/GUI runtime injects an efficiency hint into the planner context (batch independent commands, avoid
unnecessary `inspect`, keep waits short, change approach after a failed step). `--reflector` (low-thinking JSON
verification after each batch) improves guidance but adds ~1.5–3 s per batch, so leave it off when latency matters.
Thinking strength defaults to `low`; pass `--reasoning-effort none` on `run`/`api`/`gui` (or set
`reasoning_effort = "none"` in config) to turn thinking off for the fastest first command line. The non-fast
`opencode-go:deepseek-v4.1-flash` (1214) is the stronger planner; `deepseek-v4.1-flash-fast` is the latency variant.

### Long tasks and concurrency safety

- **Single executor, FIFO task queue**: only one task drives mouse/keyboard at a time (two agents steering one desktop
  is the classic conflict). `POST /api/task` while busy queues the task (deduplicated by exact text) and the runtime
  activates the next queued task when the current one finishes, errors or is cancelled; `queued` / `queue_clear` /
  `task` / `result` events describe the transitions. `stop(clear_queue=True)` clears the queue; `stop(clear_queue=False)`
  cancels only the current task and moves on. Cancellation also handles a task cancelled before its coroutine ran its
  first step (state is reset by `stop` itself, no stuck `busy=True`).
- **Provider isolation for concurrent agents**: the background Observer no longer reuses the planner's provider object
  (concurrent streams on one instance raced on its `timing`/`last_usage` fields). `make_observer_provider()` creates a
  dedicated provider instance, copies the OpenCode Go `x-opencode-session` id for prefix-cache hits, and wraps it in
  `PooledProvider(PRIORITY_OBSERVER)` on the shared `RequestPool`. The Reflector likewise uses its own provider instance
  (`make_reflector`), and every hedge leg is a separate instance; only the tool/model-level session header is shared.
- **Bounded event queues**: `EventBus` drops the oldest event for a slow subscriber instead of blocking producers, so a
  stalled GUI/SSE client can never stall the planner or Observer.
- **Per-task Brain state reset**: the runtime reuses one `Brain` across tasks, and Freefall's `_done_summary` (plus
  `said`, repeat-detector memory, confirmed list, timings, interrupt flags) used to survive into the next task. A new
  task that did not emit `done` itself therefore ended immediately with the *previous* task's DONE summary (e.g. the
  bilibili summary shown after "打开 VS Code"). `Brain.run(task, continue_task=False)` now calls
  `_reset_task_state()` for every fresh task; runtime auto-continuation passes `continue_task=True` so its feedback and
  state survive across segments (`tests/test_ripcord_brain_retry.py::test_brain_reuse_does_not_leak_previous_done_summary_into_next_task`).
- **Esc-x2 kill switch is re-armed per task**: the runtime reuses one `KillSwitch` (the input monitor holds its
  reference), and a trigger used to stay set forever — after the user pressed Esc twice once, every later task ended
  immediately with `STOPPED — Esc pressed twice` at 0 turns. `KillSwitch.reset()` now clears the stopped flag, reason
  and last-Esc timestamp in `_start_task`, so Esc×2 stops only the current run and the next task starts normally
  (`tests/test_ripcord_api.py::test_runtime_rearms_killswitch_for_next_task`).
- **Board/Agent serialization**: all board writes happen on the event loop without awaits inside mutators; Observer,
  Planner and Reflector only communicate via immutable `BoardSnapshot`s, and the existing `RequestPool` bounds
  in-flight model calls (`max_inflight`, priorities USER > OBSERVER > HEDGE).
- **Local `open "AppName"` (no Win-search loops)**: `Executor(local_open=True)` (used by the runtime) resolves an app
  name against common executable aliases (`msedge`/`edge`/`browser`/`chrome`/`firefox`/`notepad`/`计算器`...),
  PATH, Windows App Paths registry and standard install locations (Edge/Chrome/Firefox), then Start Menu shortcuts
  (`.lnk/.url`, uninstall/help/readme shortcuts skipped, exact > prefix > contains); existing paths and URLs open via
  the OS shell. Dry-run simulates it. A per-target cooldown (30 s in the runtime) makes a repeated `open "立创EDA"`
  while the app is loading a no-op instead of spawning duplicate windows. The runtime planner hint additionally says
  to prefer `open "AppName"` over Win-key search and not to repeat succeeded commands. On this machine `立创EDA`
  resolves to `嘉立创EDA(专业版).lnk` and `msedge` to `msedge.exe` (`tests/test_ripcord_open_app.py`).

## `freefall serve` integration

Every serve session now builds its planner through `make_provider(cfg, get_provider_func=get_provider)`, so `hedge`
and `max_inflight` apply to app/MCP-driven sessions too, and `Brain` receives the session's shared blackboard.

```bash
freefall serve --observer --history --host 127.0.0.1 --port 8765
```

- `--observer` (or config `ripcord_observer = true`): lazily starts one background `observe_frames` task per session
  on the first `Session.brain()` call, using the first provider's RequestPool at `PRIORITY_OBSERVER`; cancelled in
  `Session.close()`
- `--history` (or config `ripcord_history = true`): creates `HistoryStore` at
  `<data_dir>/ripcord/server-<session-id>/` for that session; `Brain` archives every planner-turn frame and logs
  actions/observations into the board history
- Both flags are also accepted on `freefall run` and mapped to the same config fields (`ripcord_observer`,
  `ripcord_history`)

## Overlay: ice-blue screen glow + floating progress HUD

`ripcord gui` (and `ripcord api --open-ui`, or `--overlay`) automatically starts a separate always-on-top,
click-through Tk overlay (`python -m freefall.ripcord.overlay --url http://127.0.0.1:8791`):

- **Screen-edge glow**: while `/api/status` reports `busy=true`, layered stippled rectangles around all four edges
  pulse in an ice-lake blue gradient (`#0a3747 → #3ec7ea → #8cecff → #f2feff`), easing in/out when work starts/stops.
- **Floating HUD** (top-right, 540×118, chamfered dark panel with ice-blue border): `RIPCORD // FLIGHT DECK`, state pill
  (`EXECUTING` / `DONE` / `ERROR` / `STOPPED` / `READY` / `OFFLINE`), active task or final result summary, Supervisor
  plan progress (`PLAN 2/5 ▸ current step` + progress bar), model/queue count and `Esc ×2 to stop`.
- **Click-through & no focus steal**: Windows `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`
  via ctypes; it never covers the taskbar/alt-tab and never blocks mouse clicks on other windows.
- **Data**: polls `/api/status` (now includes `last_result`) and `/api/board` every 350 ms in a background thread; exits
  itself ~8 s after the control API disappears; single-instance mutex per port prevents duplicate overlays.
- Disable with `ripcord gui --no-overlay`; `/api/status` exposes `last_result` for anyone building another client.

## Supervisor control agent (`--supervisor`)

A dedicated Orchestrator/control agent that watches the shared blackboard and resolves control conflicts by owning the
plan instead of letting the fast actor wander:

```powershell
ripcord.exe gui --provider opencode-go:deepseek-v4.1-flash --reasoning-effort none --supervisor `
  --history --live --no-confirm --max-turns 24 --max-seconds 300 --max-continuations 2
```

How it works (`src/freefall/ripcord/supervisor.py`, separate provider instance sharing the Go session header;
thinking effort is `ripcord_supervisor_effort`, default `low` even when the planner runs with `none`, so its progress
labels and recovery guidance stay sharper; set it to `none` if speed matters more):

1. **Plan (`Supervisor.plan(goal)`)**: at task start the Supervisor decomposes the goal into 2–8 short ordered,
   verifiable GUI steps (strict JSON) and publishes `Plan(steps=[Step(id,title,status,note)], current, revision)` to
   `board.plan`. Invalid replies fall back to a single-step plan; a continuation with the same goal reuses the plan.
   The planner hint also teaches ad/popup recovery: click a video card's title text/thumbnail (not banner/carousel
   images or top ads), and when an ad/popup/wrong page/new tab appears press `esc`/`ctrl+w` or `alt+left` first, then
   re-read the screenshot instead of repeating the click.
2. **Label (`Supervisor.review(...)`)**: after every planner turn (including batches with no commands) the Brain calls
   the Supervisor with the current plan, the actions of that batch, the board snapshot, Observer observation and latest
   frame. It tags each step **done / active / pending / blocked** (strict JSON; invalid replies leave the plan
   unchanged), keeps exactly one active step, and records notes (e.g. why a step is blocked).
3. **Guide**: the Supervisor returns one short imperative instruction for the next actor turn (or confirms completion).
   The Brain appends it as `Supervisor (control agent) guidance: ...` feedback and logs `supervisor` events. The plan is
   rendered into every planner prompt as:
   ```
   [plan] goal=... current=2 steps=4
     [x] 1. open 立创EDA
     [>] 2. 新建工程
     [ ] 3. 放置降压电路
   ```
   so the actor sees which steps are already done and which one is active.
4. **Board & GUI**: `Blackboard.publish_plan` logs a `plan` history event; `GET /api/board` includes `plan`; the
   Flight Deck TELEMETRY panel shows a **SUPERVISOR PLAN** block (✓ done, ▸ active, ! blocked) and the footer shows
   `SUP ON/OFF`. Supervisor runs sequentially with the actor (never concurrent actions), uses its own provider
   instance, and failures are logged (`supervisor_error`) without ending the task.

Modes: `--supervisor` (or config `ripcord_supervisor = true`) on `run`, `api`/`gui`, and `serve`. Tests:
`tests/test_ripcord_supervisor.py` (plan/review JSON parsing, board plan render, plan reuse, invalid-reply safety,
Brain plan→guidance→next-turn context integration).

## Verification

```bash
.venv/Scripts/python.exe -m pytest tests/test_opencode_go_provider.py tests/test_ripcord_*.py -q
```

Live smoke against the real OpenCode Go endpoint (synthetic account-settings screen, 1280x720 JPEG):

```bash
export OPENCODE_API_KEY="oc_sk_..."
.venv/Scripts/python.exe scripts/ripcord_live_smoke.py
```

Recorded runs (2026-12-24):
- Observer: described the screen and produced 6 elements in ~2.2 s; Go usage recorded as 723 input / 209 output
  tokens, `billing_source=go`, `allowance=0.0014031`
- Hedged planner (`deepseek-v4.1-flash-fast` raced with `deepseek-v4.1-flash` through the shared RequestPool):
  fast winner, first valid command line at ~1.1 s: `click 902 896` (0-1000 grid on the "Save changes" button) +
  `done "Clicked the 'Save changes' button."`; pool `inflight` returned to 0 after the turn
- Low-thinking Reflector (`reasoning_effort=low`, same fast model): ~1.5 s, valid strict JSON verdict with
  `task_completed / should_continue / next_action_plan / note`, written to `board.reflection`
- Listener start/restart/queue transitions passed
- `freefall run --provider fake:demo --dry-run --no-tap --max-turns 1` ran end-to-end on Windows (mss capture +
  Freefall brain) and finished `done` in 1 turn / 5 commands
- `freefall run --history ...` wrote `history.jsonl` + `frames/frame-000001.jpg`; `freefall ripcord-history <dir>
  --kind frame/action` recalled them
- Interactive CLI verified: `printf 'hello\n/help\n/history\n/quit\n' | .venv/Scripts/ripcord.exe chat --provider
  fake:demo --dry-run --no-tap --quiet --history` ran the task (`result: done after 1 turn(s), 5 command(s)`), printed
  help, recalled the archived events from `/history`, and exited cleanly; 4 `test_ripcord_chat.py` tests pass
- Control API verified live on Windows: `ripcord.exe api --provider fake:demo --dry-run --history --port 8792` →
  `/api/status` started/not busy, `POST /api/task {"text":"hello api"}` → 202, `/api/board` showed the task + 5
  actions + 1280-wide frame, `/api/history?kind=action&last=1` returned the final `done` line, `/api/stop` returned
  `busy=false`; `tests/test_ripcord_api.py` (HTTP endpoints, 202/409/400, SSE status/events/heartbeat/unsubscribe,
  persistent two-task runtime with history, `/` + `/assets/app.css` + `/assets/app.js` served) passes
- Flight Deck GUI verified in a real Edge app window on Windows (`ripcord.exe gui --provider fake:demo --dry-run
  --history --port 8793`): window titled "Ripcord · Flight Deck", screenshot confirmed the layout, then a task posted
  while the window was open streamed into the transcript (TASK card → `cmd` lines → DONE card), TELEMETRY showed task,
  frame `1280×720 #144`, board `v14` and 6 recent actions, and ARCHIVE refreshed with the new ACTION/TASK/FRAME rows
- Live GUI verified with the real model (`ripcord.exe gui --provider opencode-go:deepseek-v4.1-flash-fast --history
  --live --no-confirm --port 8791`): submitted "打开记事本并输入 hello from Ripcord" via `POST /api/task`; first
  injected commands (`press win`, `type "notepad"`, `press return`) appeared in `/api/board` and executed on the
  desktop within ~2 s, Notepad windows were opened and text was typed. The model then looped on Win-search/trying to
  focus Notepad, so the 10-turn run was still busy at ~40 s and was stopped with `POST /api/stop` (`busy=false`).
  Takeaway: command injection latency is ~1–2 s; task completion quality depends on the model's screen reading
- Diagnosed from `runs/*.jsonl` why live tasks "stopped halfway": `run_done status="max_turns"` after 10 planner turns
  (DRIVE_MAX_TURNS), and one `provider_error: the planner returned no text` (empty reply ended the run). Fixed for
  API/GUI by raising runtime limits to 24 turns / 300 s (`--max-turns`, `--max-seconds`) and retrying an empty planner
  reply once (`tests/test_ripcord_brain_retry.py`)
- Queue/concurrency tests (`tests/test_ripcord_api.py`, `tests/test_ripcord_concurrency.py`): a second `POST /api/task`
  while busy is queued (duplicate deduplicated), both tasks run in order and both results/frames/actions are recorded;
  `/api/stop` cancels a task even before its coroutine starts, clears the queue, emits a `cancelled` result and never
  leaves `busy=True`; `/api/stop {"clear_queue": false}` is accepted; `make_observer_provider` creates a separate
  instance, shares the Go session header and uses the shared pool at OBSERVER priority (31 API/server/concurrency tests)
- Supervisor tests (`tests/test_ripcord_supervisor.py`): plan JSON (strings/dicts/fences), review JSON statuses and
  notes, plan rendered in `render_context` (`[x]/[>]/[ ]`), plan reuse for the same goal, invalid review leaves the plan
  untouched, invalid plan falls back to one step, and a two-turn Brain run receives the synthesized plan on turn 2 plus
  `Supervisor (control agent) guidance: Now type hello in the editor.` and ends with both steps tagged done
- Overlay verified live on Windows: `ripcord gui` printed `Overlay: started`; full-screen screenshot showed the
  ice-blue pulsing border glow and top-right HUD (`EXECUTING`, task text, `PLAN 1/4 ▸ 新建工程` with progress bar,
  model + `queue 1`, `Esc ×2 to stop`) against a temporary busy fake API, and the idle overlay panel against the real
  8791 server; overlay exits on its own when the API stops
- Flight Deck frontend: submitting while a task is running now queues the next task (shows `[queued] #id position N`),
  the hint line shows the queue count, and `ABORT RUN` clears current + queue
- Long-task auto-continuation tests (`tests/test_ripcord_api.py`): a task whose first segment ends `max_turns=1` is
  automatically resumed (event `continuing segment 2/3`, feedback note added, planner sees the current screen), the
  second segment finishes `done`, and the single final result reports accumulated `turns=2`, `commands=2`; a `stuck`
  segment similarly continues, resets `_prev_actions/_repeat_streak/_prev_done`, injects the “previous attempt was
  stopped … choose a different approach” feedback and combines turns/commands from both segments
- `freefall ripcord-usage` returned live rolling/weekly/monthly limits from Go
- Server tests (`test_server`, session tests, `test_serve_args`, new `test_ripcord_server`: 84 tests) pass; the new
  tests verify a local serve Session runs a two-turn task through the pooled provider with `[ripcord board]` context,
  archives 2 frames into its history, and starts/stops the background Observer task on `Session.close()`
- Automatic Reflector tests (`test_ripcord_brain_reflector.py`): verified completion ends the run in one planner turn;
  a `should_continue` plan reaches the next planner prompt; planner-emitted `done` skips the reflector; reflector
  failures do not end the run; `make_reflector` passes `reasoning_effort="low"` and shares the Go session id
- Real SenseVoice-Small int8 (`sherpa-onnx==2.0.4`, 239 MB model downloaded): 3.7 s Chinese TTS WAV
  ("帮我打开记事本，输入你好") transcribed in 135 ms (+ punctuation) and the first half gave a 71 ms partial
  ("帮我打开记事本"); `freefall run --voice-file ... --stt sensevoice:local --stt-language zh --decider local
  --provider fake:demo --dry-run` transcribed it through `VoicePipeline` and the run log's task/context was the
  correct Chinese request. A physical-microphone test is still pending.

Figures are single-run smoke measurements, not a benchmark.

## Roadmap

- Supervisor: auto-retry/blocked-step alternative strategy when a step stays blocked, and optional step-level history recall
- Overlay extras: optional mini controls (pause/stop), click-through toggle, per-monitor outline
- GUI extras: settings dialog (provider/model/flags), frame thumbnail preview from archived JPEGs, voice button
- Chat window voice input / live microphone hotkeys (current chat is text-only, one task per line)
- Microphone hardware test with SenseVoice (voice-file + real model already validated end-to-end)
- Validate the Freefall Windows preview client on this machine (capture dry-run already passes; live injection and
  UIA element tables still to verify)
- Optional reflector recursion / budget caps when many batches run in a row

## Lineage

Forked from `walidboulanouar/freefall` at commit `9c4912d` (v0.3.0, 2026-12-23).
All upstream code, docs, protocol and tests remain under the MIT license with their original attributions.
