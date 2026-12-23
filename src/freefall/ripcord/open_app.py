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
# Common app names / executable names the model writes -> real executable names.
_WINDOWS_EXE_ALIASES = {
    "msedge": ["msedge.exe"],
    "edge": ["msedge.exe"],
    "microsoft edge": ["msedge.exe"],
    "microsoftedge": ["msedge.exe"],
    "浏览器": ["msedge.exe"],
    "browser": ["msedge.exe"],
    "网页浏览器": ["msedge.exe"],
    "chrome": ["chrome.exe"],
    "google chrome": ["chrome.exe"],
    "chromium": ["chrome.exe"],
    "firefox": ["firefox.exe"],
    "mozilla firefox": ["firefox.exe"],
    "explorer": ["explorer.exe"],
    "文件资源管理器": ["explorer.exe"],
    "资源管理器": ["explorer.exe"],
    "notepad": ["notepad.exe"],
    "记事本": ["notepad.exe"],
    "calc": ["calc.exe"],
    "calculator": ["calc.exe"],
    "计算器": ["calc.exe"],
    "cmd": ["cmd.exe"],
    "命令提示符": ["cmd.exe"],
    "powershell": ["powershell.exe"],
    "wt": ["wt.exe"],
    "terminal": ["wt.exe"],
    "windows terminal": ["wt.exe"],
}
_INSTALL_SUBDIRS = {
    "msedge.exe": ["Microsoft/Edge/Application/msedge.exe"],
    "chrome.exe": ["Google/Chrome/Application/chrome.exe"],
    "firefox.exe": ["Mozilla Firefox/firefox.exe", "Mozilla Firefox/firefox.exe"],
}
_INSTALL_ROOTS = ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData", "ProgramW6432")


def _app_paths_registry(exe_name: str) -> str | None:
    """Look up a registered App Paths entry (HKLM/HKCU) for exe_name."""
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:
        return None
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for sub in (
            rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}",
            rf"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}",
        ):
            try:
                with winreg.OpenKey(hive, sub) as key:
                    value, _ = winreg.QueryValueEx(key, "")
            except OSError:
                continue
            path = str(value).strip().strip('"')
            if path and Path(path).is_file():
                return path
    return None


def resolve_windows_executable(target: str) -> str | None:
    """Resolve an app/executable name to a real .exe path on Windows."""
    name = target.strip().strip('"').lower()
    if not name:
        return None
    exe_names: list[str] = []
    for candidate in _WINDOWS_EXE_ALIASES.get(name, []) + [name, f"{name}.exe"]:
        if candidate and not candidate.endswith(".exe") and "." not in candidate:
            candidate = f"{candidate}.exe"
        if candidate and candidate.endswith(".exe") and candidate not in exe_names:
            exe_names.append(candidate)
    for exe_name in exe_names:
        found = shutil.which(exe_name) or shutil.which(exe_name[:-4])
        if found:
            return found
        registered = _app_paths_registry(exe_name)
        if registered:
            return registered
        for subdir in _INSTALL_SUBDIRS.get(exe_name, [exe_name]):
            for root in _INSTALL_ROOTS:
                base = os.environ.get(root)
                if not base:
                    continue
                path = Path(base) / subdir
                if path.is_file():
                    return str(path)
    # Generic scan of the usual install roots for `<exe_name>` one level deep
    # in known vendor folders is intentionally avoided (slow); add aliases above.
    return None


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
        exe = resolve_windows_executable(target)
        if exe:
            try:
                subprocess.Popen([exe], close_fds=True)
                return True, "app", exe
            except OSError as exc:
                return False, "app", f"could not launch {exe}: {exc}"
        # Friendly Start Menu name for an alias (e.g. msedge -> Microsoft Edge)
        names = [target]
        if target.strip().lower() in ("msedge", "edge", "browser", "浏览器"):
            names.append("Microsoft Edge")
        for name in names:
            shortcut = find_start_menu_shortcut(name)
            if shortcut is not None:
                try:
                    os.startfile(str(shortcut))  # type: ignore[attr-defined]
                    return True, "app", str(shortcut)
                except OSError as exc:
                    return False, "app", f"could not launch {shortcut.name}: {exc}"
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
