import json

from freefall.ripcord.board import (
    ActionRecord,
    Blackboard,
    FrameMark,
    Observation,
    Reflection,
)
from freefall.ripcord.history import HistoryStore
from freefall.types import Frame


def test_history_store_roundtrip_recall_and_frames(tmp_path):
    ticks = iter([100.0, 101.0, 102.0, 103.0, 104.0])
    store = HistoryStore(tmp_path, clock=lambda: next(ticks))
    store.record("task", task="open bilibili")
    store.record("action", t=1.5, line="click 10 10", ok=True)
    store.record("observation", t=2.5, app="Edge", summary="Bilibili home page")
    frame = Frame(b"jpeg-bytes", 100, 50, 3.5, seq=7)
    saved = store.save_frame(frame)

    assert saved.endswith("frame-000001.jpg")
    assert (tmp_path / "frames" / "frame-000001.jpg").read_bytes() == b"jpeg-bytes"
    lines = (tmp_path / "history.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4 and json.loads(lines[-1])["kind"] == "frame"
    assert len(store.events) == 4

    # reload from disk
    again = HistoryStore(tmp_path)
    assert [e.kind for e in again.events] == ["task", "action", "observation", "frame"]
    assert [e.data["line"] for e in again.recall(kinds=["action"])] == ["click 10 10"]
    assert again.recall(text="home")[0].kind == "observation"
    assert [e.ts for e in again.recall(since_ts=102.0, until_ts=103.0)] == [102.0, 103.0]
    assert [e.kind for e in again.recall(last=2)] == ["observation", "frame"]
    assert [e.kind for e in again.recall(kinds=["action", "frame"], limit=1)] == ["action"]

    text = again.recall_text(kinds=["task", "action", "frame"])
    assert "task: open bilibili" in text
    assert "action: click 10 10 -> ok" in text
    assert "frame: seq=7 100x50 saved=" in text

    # frame images travel with recall queries (matched frame, or nearest before the matched event)
    events, frames = again.recall_with_frames(kinds=["frame"], max_frames=1)
    assert [e.kind for e in events] == ["frame"] and len(frames) == 1
    assert frames[0].jpeg == b"jpeg-bytes" and frames[0].width == 100 and frames[0].seq == 7
    assert frames[0].meta["history"] is True and frames[0].meta["path"].endswith("frame-000001.jpg")
    events2, frames2 = again.recall_with_frames(kinds=["action"], max_frames=2)
    assert [e.kind for e in events2] == ["action"] and len(frames2) == 1
    assert frames2[0].jpeg == b"jpeg-bytes"
    assert again.recall_with_frames(max_frames=0)[1] == []


def test_blackboard_with_history_logs_every_update(tmp_path):
    store = HistoryStore(tmp_path, clock=lambda: 50.0)
    board = Blackboard(history=store)
    board.set_task("click save")
    board.archive_frame(Frame(b"img", 64, 32, 1.0, seq=1))
    board.publish_observation(Observation(t=2.0, frame_seq=1, app="Editor", summary="dialog open"))
    board.submit_intent("click save", source="voice", final=True, t=3.0)
    board.record_action(ActionRecord(t=4.0, line="click 5 5", ok=True, detail="queued"))
    board.publish_reflection(
        Reflection(t=5.0, goal="click save", step=1, task_completed=True, should_continue=False, note="done")
    )
    snap = board.snapshot()
    assert snap.reflection is not None and snap.frame is not None and snap.frame.seq == 1
    kinds = [e.kind for e in store.events]
    assert kinds == ["task", "frame", "observation", "intent", "action", "reflection"]
    assert store.events[1].data["path"].endswith("frame-000001.jpg")
    assert (tmp_path / "frames" / "frame-000001.jpg").read_bytes() == b"img"
    assert "dialog open" in store.recall_text(kinds=["observation"])
    assert "click 5 5 -> ok (queued)" in store.recall_text(kinds=["action"])
    assert "done step=1" in store.recall_text(kinds=["reflection"])
    # publish_frame (mark-only) is logged separately from an archived frame
    board.publish_frame(FrameMark(seq=2, t=6.0, width=64, height=32))
    assert store.events[-1].kind == "frame_mark"
