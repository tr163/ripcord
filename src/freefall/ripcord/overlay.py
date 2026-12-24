"""Always-on-top Ripcord overlay: ice-blue screen-edge glow while the agent is
operating, plus a click-through floating progress HUD (task, Supervisor plan,
last result, queue). Pure stdlib (tkinter + urllib) so no extra dependencies.

Run automatically by `ripcord gui` / `ripcord api --open-ui`; or standalone:
    python -m freefall.ripcord.overlay --url http://127.0.0.1:8791
"""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import sys
import threading
import time
import tkinter as tk
import urllib.request
from tkinter import font as tkfont

KEY_COLOR = "#010203"  # transparent color key on Windows
ICE = "#8cecff"
ICE_BRIGHT = "#d9fbff"
ICE_DIM = "#2a7f99"
ACCENT = "#ff5a1f"
OK = "#4fe3b0"
WARN = "#ffb347"
DANGER = "#ff5b73"
INK = "#ece7dc"
MUTED = "#8696a2"
PANEL_BG = "#0a1218"

# (edge band width, colour, stipple) outer -> inner
GLOW_BANDS = [
    (44, "#0a3747", "gray12"),
    (32, "#0f5066", "gray25"),
    (23, "#1983a6", "gray25"),
    (15, "#3ec7ea", "gray50"),
    (9, "#8cecff", "gray50"),
    (4, "#c8f8ff", "gray75"),
    (2, "#f2feff", ""),
]


class Poller:
    """Background HTTP poller for /api/status and /api/board."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.lock = threading.Lock()
        self.status: dict = {}
        self.board: dict = {}
        self.connected = False
        self.last_ok = time.time()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="ripcord-overlay-poll", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def snapshot(self) -> tuple[dict, dict, bool, float]:
        with self.lock:
            return dict(self.status), dict(self.board), self.connected, self.last_ok

    def _get(self, path: str) -> dict:
        with urllib.request.urlopen(self.base_url + path, timeout=1.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data if isinstance(data, dict) else {}

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                status = self._get("/api/status")
                board = self._get("/api/board")
                with self.lock:
                    self.status = status
                    self.board = board
                    self.connected = True
                    self.last_ok = time.time()
            except Exception:  # noqa: BLE001 - server may be starting/stopping
                with self.lock:
                    self.connected = False
            self._stop.wait(0.35)


def _truncate(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _click_through(root: tk.Tk) -> None:
    if sys.platform != "win32":
        return
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
        gwl_exstyle = -20
        ex_style = user32.GetWindowLongW(hwnd, gwl_exstyle)
        # layered + transparent (mouse passes through) + toolwindow (no taskbar/alt-tab) + noactivate
        ex_style |= 0x80000 | 0x20 | 0x80 | 0x08000000
        user32.SetWindowLongW(hwnd, gwl_exstyle, ex_style)
        hwnd_topmost = -1
        flags = 0x0002 | 0x0001 | 0x0010 | 0x0020  # NOMOVE|NOSIZE|NOACTIVATE|FRAMECHANGED
        user32.SetWindowPos(hwnd, hwnd_topmost, 0, 0, 0, 0, flags)
    except Exception:  # noqa: BLE001
        pass


def _single_instance(port: int):
    """Return a mutex handle or None when another overlay for this port exists."""
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        name = f"Local\\RipcordOverlay_{port}"
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle:
            return True
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return None
        return handle
    except Exception:  # noqa: BLE001
        return True


class Overlay:
    def __init__(self, base_url: str, poller: Poller) -> None:
        self.poller = poller
        self.port = 8791
        try:
            self.port = int(base_url.rstrip("/").rsplit(":", 1)[1].split("/")[0])
        except Exception:  # noqa: BLE001
            pass
        self.root = tk.Tk()
        self.root.title("Ripcord Overlay")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-transparentcolor", KEY_COLOR)
        except tk.TclError:
            pass
        self.w = self.root.winfo_screenwidth()
        self.h = self.root.winfo_screenheight()
        self.root.geometry(f"{self.w}x{self.h}+0+0")
        self.root.configure(bg=KEY_COLOR)
        self.canvas = tk.Canvas(
            self.root, width=self.w, height=self.h, bg=KEY_COLOR, highlightthickness=0, bd=0
        )
        self.canvas.pack(fill="both", expand=True)
        self.fonts = {
            "brand": tkfont.Font(family="Bahnschrift", size=10, weight="bold"),
            "state": tkfont.Font(family="Cascadia Mono", size=10, weight="bold"),
            "task": tkfont.Font(family="Microsoft YaHei UI", size=12, weight="bold"),
            "body": tkfont.Font(family="Microsoft YaHei UI", size=10),
            "mono": tkfont.Font(family="Cascadia Mono", size=9),
        }
        self.glow_level = 0.0
        self.pulse = 0.0
        self.started = time.time()
        self._was_connected = True

    def apply_click_through(self) -> None:
        self.root.update_idletasks()
        self.root.update()
        _click_through(self.root)

    def draw_glow(self, level: float) -> None:
        self.canvas.delete("glow")
        if level <= 0.01:
            return
        w, h = self.w, self.h
        pulse = 0.82 + 0.18 * math.sin(self.pulse)
        for base_w, color, stipple in GLOW_BANDS:
            bw = max(1, int(round(base_w * level * pulse)))
            kwargs = {"fill": color, "outline": "", "tags": "glow"}
            if stipple:
                kwargs["stipple"] = stipple
            self.canvas.create_rectangle(0, 0, w, bw, **kwargs)
            self.canvas.create_rectangle(0, h - bw, w, h, **kwargs)
            self.canvas.create_rectangle(0, 0, bw, h, **kwargs)
            self.canvas.create_rectangle(w - bw, 0, w, h, **kwargs)
        self.canvas.tag_lower("glow")

    def draw_panel(self, status: dict, board: dict, connected: bool) -> None:
        self.canvas.delete("panel")
        pw = min(540, self.w - 80)
        ph = 118
        x0 = self.w - pw - 34
        y0 = 34
        x1, y1 = x0 + pw, y0 + ph
        cut = 14
        busy = bool(status.get("busy"))
        last = status.get("last_result") or None
        if not connected:
            border, state_text, state_color = "#7a2d38", "OFFLINE", DANGER
        elif busy:
            border, state_text, state_color = ICE, "EXECUTING", WARN
        elif last:
            st = str(last.get("status", ""))
            if st == "done":
                border, state_text, state_color = OK, "DONE", OK
            elif st in ("error", "stopped"):
                border, state_text, state_color = DANGER, st.upper(), DANGER
            else:
                border, state_text, state_color = WARN, st.replace("_", " ").upper(), WARN
        else:
            border, state_text, state_color = ICE_DIM, "READY", MUTED
        points = [
            x0 + cut, y0, x1 - cut, y0, x1, y0 + cut, x1, y1 - cut,
            x1 - cut, y1, x0 + cut, y1, x0, y1 - cut, x0, y0 + cut,
        ]
        self.canvas.create_polygon(
            points, fill=PANEL_BG, outline=border, width=1.4, tags="panel"
        )
        # left accent bar
        self.canvas.create_rectangle(x0 + 1, y0 + cut, x0 + 4, y1 - cut, fill=border, outline="", tags="panel")
        # header row
        dot_color = state_color if not busy else (WARN if int(self.pulse * 4) % 2 == 0 else "#5b4a1f")
        self.canvas.create_oval(x0 + 18, y0 + 14, x0 + 26, y0 + 22, fill=dot_color, outline="", tags="panel")
        self.canvas.create_text(
            x0 + 34, y0 + 18, anchor="w", text="RIPCORD  //  FLIGHT DECK", fill=ICE,
            font=self.fonts["brand"], tags="panel",
        )
        self.canvas.create_text(
            x1 - 16, y0 + 18, anchor="e", text=state_text, fill=state_color,
            font=self.fonts["state"], tags="panel",
        )
        # main line
        plan = board.get("plan") if isinstance(board, dict) else None
        if busy:
            task = str(board.get("task") or status.get("active_task_id") or "thinking…")
            main_text = _truncate("> " + task, 46)
            main_color = INK
        elif last and connected:
            st = str(last.get("status", ""))
            detail = last.get("summary") or last.get("error") or ""
            prefix = {"done": "✓ ", "error": "✗ ", "stopped": "■ ", "cancelled": "■ "}.get(st, "• ")
            main_text = _truncate(prefix + (detail or st), 46)
            main_color = OK if st == "done" else (DANGER if st in ("error", "stopped") else WARN)
        elif not connected:
            main_text = "Control API unreachable — waiting for Ripcord…"
            main_color = MUTED
        else:
            main_text = "Ready — waiting for a task"
            main_color = MUTED
        self.canvas.create_text(
            x0 + 18, y0 + 43, anchor="w", text=main_text, fill=main_color,
            font=self.fonts["task"], tags="panel",
        )
        # plan / stats line
        bar_x0, bar_x1, bar_y = x0 + 18, x1 - 18, y0 + 84
        if plan and plan.get("steps"):
            steps = plan.get("steps") or []
            done = sum(1 for s in steps if s.get("status") == "done")
            cur = None
            for s in steps:
                if s.get("status") == "active":
                    cur = s
                    break
            cur_title = (cur or {}).get("title") or plan.get("note") or ""
            plan_text = f"PLAN {done}/{len(steps)}" + (f"  ▸ {cur_title}" if cur_title else "")
            self.canvas.create_text(
                x0 + 18, y0 + 66, anchor="w", text=_truncate(plan_text, 54), fill=ICE_BRIGHT,
                font=self.fonts["mono"], tags="panel",
            )
            self.canvas.create_rectangle(bar_x0, bar_y, bar_x1, bar_y + 4, fill="#16242c", outline="", tags="panel")
            frac = max(0.0, min(1.0, done / max(1, len(steps))))
            if frac > 0:
                self.canvas.create_rectangle(
                    bar_x0, bar_y, bar_x0 + (bar_x1 - bar_x0) * frac, bar_y + 4,
                    fill=OK, outline="", tags="panel",
                )
        elif busy:
            self.canvas.create_text(
                x0 + 18, y0 + 66, anchor="w", text="planning steps…", fill=ICE_BRIGHT,
                font=self.fonts["mono"], tags="panel",
            )
            self.canvas.create_rectangle(bar_x0, bar_y, bar_x1, bar_y + 4, fill="#16242c", outline="", tags="panel")
        elif last and connected:
            meta = f"{last.get('turns', '—')} turn(s) · {last.get('commands', '—')} cmd"
            self.canvas.create_text(
                x0 + 18, y0 + 66, anchor="w", text=meta, fill=MUTED,
                font=self.fonts["mono"], tags="panel",
            )
        # footer
        model = str(status.get("model") or status.get("provider") or "")
        q = int(status.get("queue_len") or 0)
        footer_left = _truncate(model, 34) + (f"  ·  queue {q}" if q else "")
        self.canvas.create_text(
            x0 + 18, y0 + 102, anchor="w", text=footer_left, fill=MUTED,
            font=self.fonts["mono"], tags="panel",
        )
        footer_right = "Esc ×2 to stop" if busy else ("click-through overlay" if connected else "")
        self.canvas.create_text(
            x1 - 16, y0 + 102, anchor="e", text=footer_right, fill=MUTED,
            font=self.fonts["mono"], tags="panel",
        )

    def tick(self) -> None:
        status, board, connected, last_ok = self.poller.snapshot()
        now = time.time()
        busy = bool(status.get("busy")) and connected
        # ease glow toward busy=1 or idle=0
        target = 1.0 if busy else 0.0
        if busy:
            self.glow_level += (target - self.glow_level) * 0.25
        else:
            self.glow_level += (target - self.glow_level) * 0.12
        if self.glow_level < 0.02:
            self.glow_level = 0.0
        self.pulse += 0.07
        self.draw_glow(self.glow_level)
        self.draw_panel(status, board, connected)
        # exit if the server has been gone for a while (e.g. ripcord stopped)
        if now - last_ok > 8.0 and not connected:
            self.root.destroy()
            return
        self.root.after(80, self.tick)

    def run(self) -> None:
        self.apply_click_through()
        self.root.after(80, self.tick)
        self.root.mainloop()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Ripcord always-on-top progress overlay + ice-blue screen glow")
    parser.add_argument("--url", default="http://127.0.0.1:8791", help="Ripcord control API base URL")
    args = parser.parse_args(argv)
    port = 8791
    try:
        port = int(args.url.rstrip("/").rsplit(":", 1)[1].split("/")[0])
    except Exception:  # noqa: BLE001
        pass
    guard = _single_instance(port)
    if guard is None:
        return 0
    poller = Poller(args.url)
    poller.start()
    overlay = Overlay(args.url, poller)
    try:
        overlay.run()
    finally:
        poller.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
