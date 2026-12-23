"""Interactive CLI window for Ripcord (`ripcord chat` / `freefall chat`).

Reads one task per line on stdin, runs it on the persistent Brain (same
provider pool, blackboard, history, Observer and Reflector as `run`), prints
its result, then prompts again. Slash commands: /help, /history, /quit.
Ctrl+C during a run exits cleanly through the normal CLI cleanup path.
"""

from __future__ import annotations

import asyncio

HELP_TEXT = """Commands:
  <task text>    run one desktop task on the persistent Ripcord brain
  /history       show the last 10 archived events (needs --history)
  /help          show this help
  /quit, /exit   leave the chat window

Flags such as --dry-run/--live, --provider, --hedge, --observer, --reflector,
--history, --stt and --voice-file are the same as for `ripcord run`."""


async def _default_read_line(prompt: str) -> str:
    return await asyncio.to_thread(input, prompt)


async def chat_loop(brain, tasks, out, *, read_line=None, history=None, max_history: int = 10) -> int:
    """Prompt for tasks until EOF or /quit; returns 0."""
    read = read_line or _default_read_line
    out(
        "Ripcord chat | type a task, /help for commands, /quit to exit. "
        "Observer/Reflector stay on across tasks."
    )
    while True:
        try:
            line = await read("ripcord> ")
        except EOFError:
            out("")
            break
        except KeyboardInterrupt:
            out("")
            continue
        line = (line or "").strip()
        if not line:
            continue
        if line in ("/quit", "/exit", "/q"):
            break
        if line == "/help":
            out(HELP_TEXT)
            continue
        if line == "/history":
            if history is None:
                out("history is off (start the chat with --history)")
            else:
                out(history.recall_text(last=max_history) or "(history is empty)")
            continue
        if line.startswith("/"):
            out(f"unknown command {line!r}; try /help")
            continue
        request = tasks.add(line, activate=True)
        brain.note_task_id = request.id
        out(f"task: {line}")
        result = await brain.run(line)
        if result.status == "done":
            record = tasks.get(request.id)
            if record is not None and record.status != "done":
                tasks.done(request.id)
        if result.status == "unverified":
            out(
                f"result: unverified after {result.turns} turn(s), {result.commands} command(s); "
                f"model claimed: {result.summary}"
            )
            out(f"  why: {result.error}")
        else:
            out(
                f"result: {result.status} after {result.turns} turn(s), {result.commands} command(s)"
                + (f": {result.summary}" if result.summary else "")
                + (f" [{result.error}]" if result.error else "")
            )
    return 0
