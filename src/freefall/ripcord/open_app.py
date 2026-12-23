"""Local `open "name"` implementation for the Ripcord runtime.

The upstream CLI marks `open` as needing the Freefall app client. Ripcord's
local runtime implements it safely: existing files/folders and URLs open via
the OS shell; app names are resolved against Start Menu shortcuts (and PATH on
Windows) so `open "立创EDA"` launches the installed shortcut directly instead
of relying on Win-key search and vision.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

_URL_SCHEMES = ("http://", "https://", "mailto:", "ms-settings:", "steam://", "file://")
_SKIP_WORDS = ("uninstall", "卸载", "remove", "帮助", "help", "readme", "website", "官网", "文档", "documentation")


def _start_menu_roots() -> list[Path]:
    if sys.platform != "win32":
        return []
    roots = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
        Path(os.environ.get("ProgramData", "")) / "Microsoft/Windows/Start Menu/Programs",
    ]
    return [r for r in roots if str(r) and r.is_dir()]


def _skippable(stem: str) -> bool:
    low = stem.lower()
    return any(word in low for word in _SKIP_WORDS)


def find_start_menu_shortcut(name: str) -> Path | None:
    """Find the best Start Menu shortcut for `name` (exact > prefix > contains)."""
    needle = name.strip().lower()
    if not needle:
        return None
    exact: list[Path] = []
    prefix: list[Path] = []
    contains: list[Path] = []
    for root in _start_menu_roots():
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in (".lnk", ".url", ".appref-ms"):
                continue
            stem = path.stem.strip()
            if _skippable(stem):
                continue
            low = stem.lower()
            if low == needle:
                exact.append(path)
            elif low.startswith(needle):
                prefix.append(path)
            elif needle in low:
                contains.append(path)
    for group in (exact, prefix, contains):
        if group:
            # Prefer .lnk and the shortest (closest) name.
            group.sort(key=lambda p: (p.suffix.lower() != ".lnk", len(p.stem), len(str(p))))
            return group[0]
    return None


def open_target(text: str) -> tuple[bool, str, str]:
    """Open a file/folder/URL/app name locally. Returns (ok, kind, detail)."""
    target = (text or "").strip()
    if not target:
        return False, "", "open needs an app, folder or link"
    low = target.lower()
    if low.startswith(_URL_SCHEMES):
        try:
            if sys.platform == "win32":
                os.startfile(target)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", target])
            else:
                subprocess.Popen(["xdg-open", target])
            return True, "url", target
        except OSError as exc:
            return False, "url", f"could not open link: {exc}"

    path = Path(os.path.expandvars(target)).expanduser()
    if path.exists():
        try:
            if sys.platform == "win32":
                os.startfile(str(path))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(path)])
            else:
                subprocess.Popen(["xdg-open", str(path)])
            kind = "folder" if path.is_dir() else "app"
            return True, kind, str(path)
        except OSError as exc:
            return False, "path", f"could not open {target!r}: {exc}"

    if sys.platform == "win32":
        shortcut = find_start_menu_shortcut(target)
        if shortcut is not None:
            try:
                os.startfile(str(shortcut))  # type: ignore[attr-defined]
                return True, "app", str(shortcut)
            except OSError as exc:
                return False, "app", f"could not launch {shortcut.name}: {exc}"
        exe = shutil.which(target) or shutil.which(target + ".exe")
        if exe:
            try:
                subprocess.Popen([exe], close_fds=True)
                return True, "app", exe
            except OSError as exc:
                return False, "app", f"could not launch {exe}: {exc}"
        return False, "app", (
            f"no Start Menu shortcut or executable named {target!r}; check the spelling or open it another way"
        )

    if sys.platform == "darwin":
        try:
            proc = subprocess.run(["open", "-a", target], capture_output=True, text=True, timeout=10)
            if proc.returncode == 0:
                return True, "app", target
            return False, "app", (proc.stderr or "app not found").strip()[:200]
        except (OSError, subprocess.SubprocessError) as exc:
            return False, "app", str(exc)
    exe = shutil.which(target)
    if exe:
        try:
            subprocess.Popen([exe], close_fds=True)
            return True, "app", exe
        except OSError as exc:
            return False, "app", str(exc)
    return False, "app", f"no executable named {target!r} on PATH"
