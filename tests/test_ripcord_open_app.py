import asyncio
import os
import sys

import pytest

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.clock import SessionClock
from freefall.commands import Command
from freefall.ripcord import open_app


def _make_start_menu(tmp_path):
    root = tmp_path / "Start Menu" / "Programs"
    (root / "立创EDA(专业版)").mkdir(parents=True)
    (root / "立创EDA(专业版)" / "立创EDA(专业版).lnk").write_bytes(b"lnk")
    (root / "立创EDA(专业版)" / "卸载 立创EDA(专业版).lnk").write_bytes(b"lnk")
    (root / "立创EDA(专业版)" / "立创EDA(专业版) 官网.url").write_text("https://example.test", encoding="utf-8")
    (root / "Notepad.lnk").write_bytes(b"lnk")
    return root


def test_find_start_menu_shortcut_matches_prefix_and_skips_uninstall(tmp_path, monkeypatch):
    root = _make_start_menu(tmp_path)
    monkeypatch.setattr(open_app, "_start_menu_roots", lambda: [root])
    picked = open_app.find_start_menu_shortcut("立创EDA")
    assert picked is not None and picked.name == "立创EDA(专业版).lnk"
    assert open_app.find_start_menu_shortcut("notepad").name == "Notepad.lnk"
    assert open_app.find_start_menu_shortcut("nonexistent-app") is None


def test_resolve_windows_executable_aliases():
    if sys.platform != "win32":
        pytest.skip("Windows-only resolution")
    edge = open_app.resolve_windows_executable("msedge")
    assert edge and os.path.isfile(edge) and edge.lower().endswith("msedge.exe")
    assert open_app.resolve_windows_executable("Microsoft Edge") == edge
    assert open_app.resolve_windows_executable("definitely-missing-xyz") is None


def test_open_target_path_url_and_app_shortcut(tmp_path, monkeypatch):
    root = _make_start_menu(tmp_path)
    monkeypatch.setattr(open_app, "_start_menu_roots", lambda: [root])
    opened = []
    monkeypatch.setattr(open_app.os, "startfile", lambda target: opened.append(target), raising=False)

    ok, kind, _ = open_app.open_target("https://example.test/x")
    assert ok and kind == "url"
    folder = tmp_path / "folder"
    folder.mkdir()
    ok2, kind2, detail = open_app.open_target(str(folder))
    assert ok2 and kind2 == "folder" and detail == str(folder)
    ok3, kind3, detail3 = open_app.open_target("立创EDA")
    assert ok3 and kind3 == "app" and detail3.endswith("立创EDA(专业版).lnk")
    assert len(opened) == 3
    ok4, _, err = open_app.open_target("definitely-missing-xyz")
    assert not ok4 and "no Start Menu shortcut" in err


def test_executor_local_open_dry_run_and_live_dedupe(monkeypatch):
    clock = SessionClock()
    cmd = Command("open", {"text": "立创EDA"}, 'open "立创EDA"', 0)

    dry = Executor(DryRunBackend(), clock, live=False, local_open=True)
    res_dry = asyncio.run(dry.execute(cmd, None))
    assert res_dry.error is None and res_dry.opened_app == "立创EDA" and res_dry.opened_kind == "app"

    calls = []

    def fake_open(target):
        calls.append(target)
        return True, "app", "shortcut.lnk"

    monkeypatch.setattr("freefall.ripcord.open_app.open_target", fake_open)
    live = Executor(DryRunBackend(), clock, live=True, local_open=True, open_cooldown_s=8.0)
    res1 = asyncio.run(live.execute(cmd, None))
    res2 = asyncio.run(live.execute(cmd, None))  # duplicate within cooldown: skipped, no error
    assert res1.error is None and res2.error is None
    assert res1.opened_app == "立创EDA" and res2.opened_app == "立创EDA"
    assert calls == ["立创EDA"]  # launched once, not twice
    assert res1.injected is True and res2.injected is True


def test_executor_click_dedupe_suppresses_repeated_same_point_clicks():
    from freefall.commands import parse_line
    from freefall.types import DisplayGeometry, Frame

    class Clock:
        t = 0.0

        def now(self):
            return self.t

    clock = Clock()
    executor = Executor(
        DryRunBackend(), clock, live=False, dedupe_clicks=True, max_same_clicks=2, click_window_s=15.0
    )
    cmd = parse_line("click 710 400 left", width=1280, height=720)
    assert isinstance(cmd, Command)
    frame = Frame(b"", 1280, 720, 0.0, display=DisplayGeometry(1, 0, 0, 1280, 720, 1.0))
    r1 = asyncio.run(executor.execute(cmd, frame))
    r2 = asyncio.run(executor.execute(cmd, frame))
    r3 = asyncio.run(executor.execute(cmd, frame))  # third identical click within 15 s -> no-op
    assert r1.events and r2.events and r3.events == []
    assert r3.posted_t is not None and r3.error is None
    clock.t = 16.0
    r4 = asyncio.run(executor.execute(cmd, frame))  # window elapsed -> allowed again
    assert r4.events


def test_executor_default_local_open_off_keeps_upstream_behaviour():
    clock = SessionClock()
    cmd = Command("open", {"text": "立创EDA"}, 'open "立创EDA"', 0)
    live = Executor(DryRunBackend(), clock, live=True)
    res = asyncio.run(live.execute(cmd, None))
    assert res.error == "open needs the Freefall app client"
