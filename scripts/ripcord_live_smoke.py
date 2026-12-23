#!/usr/bin/env python3
"""Live smoke test for Ripcord: real DeepSeek V4.1 calls through OpenCode Go.

Usage:
    export OPENCODE_API_KEY="oc_sk_..."
    python scripts/ripcord_live_smoke.py

It renders a synthetic account-settings screen, asks the read-only WorldObserver
to describe it, then asks a hedged pair of planners for a command line that
clicks "Save changes", and exercises the local Listener state machine. Exits
non-zero when a live check fails. Token usage is billed to the Go subscription.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import sys
import time

from PIL import Image, ImageDraw, ImageFont

from freefall.commands import Command, LineParser, NORM1000
from freefall.config import Config
from freefall.providers import get_provider
from freefall.providers.base import Frame, Message
from freefall.ripcord.board import ActionRecord, Blackboard, FrameMark
from freefall.ripcord.factory import make_provider
from freefall.ripcord.listener import QUEUE, RESTART, START, Listener
from freefall.ripcord.observer import WorldObserver
from freefall.ripcord.pool import PRIORITY_OBSERVER, PooledProvider
from freefall.ripcord.reflector import PostActionReflector

W, H = 1280, 720


def _font(size: int):
    for name in ("arial.ttf", "segoeui.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def synthetic_screen() -> Image.Image:
    img = Image.new("RGB", (W, H), (246, 247, 249))
    d = ImageDraw.Draw(img)
    big, mid, small = _font(28), _font(20), _font(22)
    d.rectangle([0, 0, W, 72], fill=(32, 44, 68))
    d.text((36, 20), "Ripcord Demo - Account Settings", fill=(255, 255, 255), font=big)
    d.rectangle([80, 120, 1200, 360], outline=(200, 205, 215), width=2, fill=(255, 255, 255))
    d.text((110, 150), "Display name", fill=(60, 70, 90), font=mid)
    d.rectangle([110, 190, 700, 250], outline=(120, 140, 170), width=2, fill=(255, 255, 255))
    d.text((126, 206), "Ada Lovelace", fill=(20, 20, 20), font=small)
    d.text((110, 280), "Email notifications", fill=(60, 70, 90), font=mid)
    d.rectangle([110, 314, 150, 354], outline=(120, 140, 170), width=2, fill=(255, 255, 255))
    d.rectangle([860, 620, 1050, 684], fill=(230, 232, 238), outline=(180, 185, 195), width=2)
    d.text((905, 636), "Cancel", fill=(40, 45, 55), font=mid)
    d.rectangle([1080, 620, 1230, 684], fill=(46, 110, 246), outline=(30, 80, 200), width=2)
    d.text((1100, 636), "Save changes", fill=(255, 255, 255), font=mid)
    return img


def jpeg_frame(img: Image.Image, t: float = 0.0) -> Frame:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return Frame(buf.getvalue(), W, H, t)


async def run_live(args) -> int:
    if not os.environ.get("OPENCODE_API_KEY"):
        print("OPENCODE_API_KEY is not set; nothing was called", file=sys.stderr)
        return 2
    cfg = Config()
    cfg.provider = f"opencode-go:{args.model}"
    cfg.hedge = [f"opencode-go:{args.hedge_model}"]
    provider = make_provider(cfg)  # pooled primary + pooled hedge extras
    frame = jpeg_frame(synthetic_screen())
    print(f"screen: {W}x{H} synthetic UI, {len(frame.jpeg) // 1024} KB JPEG")

    # ---- 1. read-only Observer (shares the request pool at OBSERVER priority)
    observer_provider = PooledProvider(provider.providers[0].provider, provider.ripcord_pool, PRIORITY_OBSERVER)
    board = Blackboard()
    board.set_task("click Save changes")
    t0 = time.perf_counter()
    obs = await WorldObserver(observer_provider, board).observe(frame, seq=1, t=0.0)
    obs_ms = (time.perf_counter() - t0) * 1000
    obs_timing = getattr(observer_provider, "timing", None)
    print(f"\n[observer] {obs_ms:.0f} ms | app={obs.app!r} summary={obs.summary!r}")
    print(f"[observer] tokens in/out={obs_timing.input_tokens}/{obs_timing.output_tokens} "
          f"allowance={obs_timing.allowance} source={obs_timing.billing_source}")
    print(f"[observer] elements={json.dumps(list(obs.elements), ensure_ascii=False)[:600]}")
    print(f"[observer] changes={list(obs.changes)}")
    assert obs.summary, "observer returned an empty summary"
    assert board.snapshot().observation == obs, "observer did not write the blackboard"
    assert obs_timing.input_tokens and obs_timing.input_tokens > 0, "Go usage was not recorded"
    assert obs_timing.allowance is not None and obs_timing.billing_source == "go", "Go allowance missing"

    # ---- 2. hedged Planner ----------------------------------------------------
    board.publish_frame(FrameMark(seq=1, t=0.0, width=W, height=H, jpeg_size=len(frame.jpeg)))
    messages = [
        Message(
            "system",
            "You operate a Windows desktop by emitting command lines, one per line. "
            "Grammar examples: click X Y | double X Y | type \"text\" | press KEY | scroll X Y DX DY | "
            "wait MS | done \"summary\". Coordinates use a 0-1000 grid over the screenshot "
            "(0,0 top-left, 1000,1000 bottom-right). Reply with command lines only, no prose, no markdown.",
        ),
        Message(
            "user",
            "Task: click the 'Save changes' button shown on the screen. Output one command line for that click, "
            "then a done line.",
        ),
    ]
    parser = LineParser(width=W, height=H, space=NORM1000)
    t0 = time.perf_counter()
    ttft = None
    first_cmd_ms = None
    commands: list[Command] = []
    raw = ""
    async for chunk in provider.stream(messages, images=[frame], max_tokens=120):
        if ttft is None:
            ttft = time.perf_counter() - t0
        raw += str(chunk)
        for parsed in parser.feed(str(chunk)):
            if isinstance(parsed, Command):
                if first_cmd_ms is None:
                    first_cmd_ms = (time.perf_counter() - t0) * 1000
                commands.append(parsed)
    for parsed in parser.flush():
        if isinstance(parsed, Command):
            if first_cmd_ms is None:
                first_cmd_ms = (time.perf_counter() - t0) * 1000
            commands.append(parsed)
    total_ms = (time.perf_counter() - t0) * 1000
    winner = getattr(getattr(provider, "_winner", None), "name", None)
    print(f"\n[hedge] winner={winner} ttft={ttft * 1000 if ttft is not None else -1:.0f} ms "
          f"first_cmd={first_cmd_ms if first_cmd_ms is not None else -1:.0f} ms total={total_ms:.0f} ms "
          f"inflight_now={provider.ripcord_pool.inflight}")
    print(f"[hedge] raw={raw.strip()[:400]!r}")
    for cmd in commands:
        print(f"[hedge] parsed: {cmd.raw}")
    assert ttft is not None, "hedged stream produced no text"
    assert commands, "hedged planner produced no valid Freefall command"
    assert any(c.verb == "click" for c in commands), "planner did not emit a click command"
    assert all(c.verb != "click" or (0 <= c.args.get("x", -1) <= W and 0 <= c.args.get("y", -1) <= H) for c in commands)

    # ---- 3. post-action low-thinking Reflector (JSON verdict) -----------------
    board.record_action(ActionRecord(t=0.0, line=commands[0].raw, ok=True, detail="dry-run smoke"))
    reflect_cfg = Config()
    reflect_cfg.reasoning_effort = "low"
    reflect_provider = get_provider(f"opencode-go:{args.model}", reflect_cfg)
    reflector = PostActionReflector(reflect_provider, board)
    t0 = time.perf_counter()
    decision = await reflector.evaluate(
        goal="click the 'Save changes' button on the settings page",
        step=1,
        actions=list(board.snapshot().actions),
        frame=frame,
    )
    ref_ms = (time.perf_counter() - t0) * 1000
    print(f"\n[reflector] {ref_ms:.0f} ms | completed={decision.task_completed} "
          f"continue={decision.should_continue} plan={decision.next_action_plan!r} note={decision.note!r}")
    assert board.snapshot().reflection is not None, "reflector did not write the blackboard"
    assert not decision.note.startswith("invalid reflection JSON"), "reflector returned invalid JSON"
    assert isinstance(decision.task_completed, bool) and isinstance(decision.should_continue, bool)
    refl_timing = getattr(reflect_provider, "timing", None)
    print(f"[reflector] tokens in/out={refl_timing.input_tokens}/{refl_timing.output_tokens} "
          f"allowance={refl_timing.allowance}")

    # ---- 4. local Listener state machine (no model) ---------------------------
    li = Listener(coalesce_s=0.25)
    d1 = li.voice_partial("帮我打开设置", 0.0)
    assert d1 is not None and d1.kind == START
    li.begin_turn(d1.text, 0.0)
    assert li.voice_partial("帮我打开设置页面", 0.1) is None  # coalesced
    d2 = li.flush(0.26)
    assert d2 is not None and d2.kind == RESTART
    li.begin_turn(d2.text, 0.26)
    li.mark_emitted()
    d3 = li.voice_partial("然后点击保存", 0.4)
    assert d3 is not None and d3.kind == QUEUE
    print(f"\n[listener] start->{d1.text!r} restart->{d2.text!r} queue->{d3.text!r} OK")

    print("\nLIVE SMOKE OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--model", default="deepseek-v4.1-flash-fast")
    ap.add_argument("--hedge-model", default="deepseek-v4.1-flash")
    args = ap.parse_args()
    return asyncio.run(run_live(args))


if __name__ == "__main__":
    raise SystemExit(main())
