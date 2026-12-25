#!/usr/bin/env python3
"""Double-click launcher for Ripcord Flight Deck on Windows.

- If the control API is already listening on 8791, only re-opens the Edge
  Flight Deck window.
- Otherwise loads OPENCODE_API_KEY from the environment or from OpenCode's
  local credential store, then starts `ripcord gui` in the foreground
  (live + supervisor + history + auto-continuation + overlay/glow).
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API = "http://127.0.0.1:8791"
PORT = "8791"


def api_alive() -> bool:
    try:
        with urllib.request.urlopen(API + "/api/status", timeout=1.0) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def ensure_api_key() -> bool:
    if os.environ.get("OPENCODE_API_KEY"):
        return True
    db = Path.home() / ".local/share/opencode/opencode.db"
    try:
        uri = "file:" + str(db).replace("\\", "/") + "?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        row = con.execute(
            "select value from credential where integration_id='opencode-go' limit 1"
        ).fetchone()
        con.close()
        if row:
            key = json.loads(row[0]).get("key")
            if key:
                os.environ["OPENCODE_API_KEY"] = key
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def open_window() -> None:
    sys.path.insert(0, str(ROOT / "src"))
    try:
        from freefall.ripcord.api import open_app_window

        open_app_window(API + "/", 1440, 920)
        return
    except Exception:  # noqa: BLE001
        pass
    import webbrowser

    webbrowser.open(API + "/")


def main() -> int:
    if api_alive():
        print("Ripcord is already running - opening Flight Deck window...")
        open_window()
        return 0
    if not ensure_api_key():
        print("warning: OPENCODE_API_KEY not set and no OpenCode Go credential was found.")
    exe = ROOT / ".venv" / "Scripts" / "ripcord.exe"
    if not exe.is_file():
        print(f"error: {exe} not found. Run the project's uv/pip install first.")
        return 2
    env = os.environ.copy()
    # Persistent data (history/tasks) under %LOCALAPPDATA%\Ripcord
    env.setdefault("FREEFALL_DATA_DIR", str(Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Ripcord"))
    env.setdefault("RIPCORD_SESSION_ID", "ripcord-gui")
    cmd = [
        str(exe),
        "gui",
        "--provider",
        "opencode-go:deepseek-v4.1-flash",
        "--reasoning-effort",
        "none",
        "--supervisor",
        "--history",
        "--live",
        "--no-confirm",
        "--max-turns",
        "24",
        "--max-seconds",
        "300",
        "--max-continuations",
        "2",
        "--port",
        PORT,
    ]
    print("Starting Ripcord (keep this window open; close it or Ctrl+C to stop)...")
    try:
        return subprocess.call(cmd, cwd=str(ROOT), env=env)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
