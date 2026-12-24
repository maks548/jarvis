"""Application discovery, launching, closing and window management on Windows."""

from __future__ import annotations

import ctypes
import difflib
import os
import re
import shlex
import subprocess
import webbrowser
from ctypes import wintypes
from pathlib import Path

import psutil

user32 = ctypes.windll.user32

SW_MINIMIZE = 6
SW_RESTORE = 9
WM_CLOSE = 0x0010

PROTECTED_PROCESSES = {
    "system", "system idle process", "csrss.exe", "wininit.exe", "services.exe",
    "lsass.exe", "winlogon.exe", "dwm.exe", "explorer.exe", "fontdrvhost.exe",
}

SKIP_SHORTCUT_WORDS = ("uninstall", "documentation", "readme", "more...", "help", "remove")

ALIASES = {
    "vscode": "visual studio code",
    "vs code": "visual studio code",
    "code": "visual studio code",
    "cmd": "command prompt",
    "powershell": "windows powershell",
    "pwsh": "powershell",
    "explorer": "file explorer",
    "files": "file explorer",
    "browser": "brave",
    "yt": "youtube",
    "ms edge": "microsoft edge",
    "edge": "microsoft edge",
    "microsoft vs code": "visual studio code",
    # Polish -> English app aliases
    "notatnik": "notepad",
    "kalkulator": "calculator",
    "malowanie": "paint",
    "ustawienia": "settings",
    "menedżer zadań": "task manager",
    "menedzer zadan": "task manager",
    "eksplorator plików": "file explorer",
    "eksplorator plikow": "file explorer",
    "wiersz polecenia": "command prompt",
    "przeglądarka": "brave",
    "przegladrka": "brave",
}


def normalize(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


class WindowInfo:
    def __init__(self, hwnd: int, title: str, pid: int):
        self.hwnd = hwnd
        self.title = title
        self.pid = pid


def list_windows() -> list[WindowInfo]:
    results: list[WindowInfo] = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                results.append(WindowInfo(hwnd, buf.value, pid.value))
        return True

    user32.EnumWindows(EnumWindowsProc(callback), 0)
    return results


class AppResolver:
    def __init__(self, config: dict):
        self.config = config
        self.config_apps: dict[str, str] = {
            normalize(k): str(v) for k, v in config.get("apps", {}).items()
        }
        self.index: dict[str, str] = {}  # normalized display name -> target
        self._build_index()

    def _add(self, name: str, target: str):
        key = normalize(name)
        if key and key not in self.index:
            self.index[key] = target

    @staticmethod
    def _is_direct_target(value: str) -> bool:
        v = value.strip()
        return (
            "://" in v
            or v.startswith(("ms-settings:", "shell:", "mailto:", "steam:", "spotify:"))
            or v.lower().endswith((".exe", ".lnk", ".bat", ".cmd", ".appref-ms", ".url"))
            or os.path.sep in v
            or (len(v) >= 2 and v[1] == ":")
        )

    def _build_index(self):
        # Start Menu shortcuts
        roots = [
            Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
            Path(os.environ.get("PROGRAMDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        ]
        for root in roots:
            if not root.is_dir():
                continue
            for link in root.rglob("*.lnk"):
                name = link.stem
                low = name.lower()
                if any(word in low for word in SKIP_SHORTCUT_WORDS):
                    continue
                self._add(name, str(link))
                # Also index short form before " (" e.g. "Spotify (x64)" -> "spotify"
                short = name.split(" (")[0].strip()
                if short != name:
                    self._add(short, str(link))

        # Common Windows executables on PATH
        seen_dirs: set[str] = set()
        count = 0
        for folder in os.environ.get("PATH", "").split(";"):
            folder = folder.strip().strip('"')
            if not folder or folder.lower() in seen_dirs or not os.path.isdir(folder):
                continue
            seen_dirs.add(folder.lower())
            try:
                for entry in os.scandir(folder):
                    if count > 2500:
                        break
                    if entry.is_file() and entry.name.lower().endswith(".exe"):
                        self._add(Path(entry.name).stem, entry.path)
                        count += 1
            except OSError:
                continue

        # Common built-in Windows targets
        builtins = {
            "notepad": "notepad.exe",
            "calculator": "calc.exe",
            "file explorer": "explorer.exe",
            "task manager": "taskmgr.exe",
            "control panel": "control.exe",
            "settings": "ms-settings:",
            "paint": "mspaint.exe",
            "snipping tool": "snippingtool.exe",
            "windows terminal": "wt.exe",
            "command prompt": "cmd.exe",
            "windows powershell": "powershell.exe",
            "registry editor": "regedit.exe",
            "disk cleanup": "cleanmgr.exe",
            "system information": "msinfo32.exe",
            "microsoft store": "ms-windows-store:",
        }
        for name, target in builtins.items():
            self._add(name, target)

        # Config aliases take precedence in resolution (handled separately)

    def resolve(self, name: str) -> tuple[str, str] | None:
        """Return (display_name, target) for an app name, or None if not found."""
        raw = name.strip().strip('"').strip("'")
        if not raw:
            return None
        key = normalize(raw)

        # Direct path or URL given by user
        if self._is_direct_target(raw) and (
            os.path.exists(raw) or "://" in raw or raw.startswith(("ms-settings:", "shell:"))
        ):
            return raw, raw

        # Configured alias
        if key in self.config_apps:
            target = self.config_apps[key]
            if not self._is_direct_target(target):
                resolved = self._lookup_index(target)
                if resolved:
                    return key, resolved
            return key, target

        # Alias translation (vscode -> visual studio code, etc.)
        mapped = ALIASES.get(key)
        if mapped and mapped in self.config_apps:
            return mapped, self.config_apps[mapped]

        found = self._lookup_index(mapped or key)
        if found:
            return mapped or key, found
        return None

    def _lookup_index(self, key: str) -> str | None:
        if key in self.index:
            return self.index[key]
        # Exact containment (query is a whole word in a shortcut name)
        for name, target in self.index.items():
            if re.search(rf"(?:^| ){re.escape(key)}(?: |$)", name):
                return target
        # Prefix match
        for name, target in self.index.items():
            if name.startswith(key) and len(key) >= 3:
                return target
        matches = difflib.get_close_matches(key, self.index.keys(), n=1, cutoff=0.72)
        if matches:
            return self.index[matches[0]]
        return None

    @staticmethod
    def launch(target: str) -> None:
        if target.startswith(("http://", "https://", "www.")):
            webbrowser.open(target)
            return
        if target.lower().endswith(".exe") and " " in target and not os.path.exists(target):
            # Executable with command-line arguments, e.g. "C:\...\app.exe --flag"
            parts = shlex.split(target, posix=False)
            subprocess.Popen(parts, shell=False)
            return
        os.startfile(target)  # type: ignore[attr-defined]

    def close(self, name: str) -> list[str]:
        """Close matching windows and processes. Never closes protected system processes."""
        key = normalize(name)
        if not key:
            return []
        closed: list[str] = []
        cur_pid = os.getpid()

        # 1. Send WM_CLOSE to matching visible windows
        for win in list_windows():
            title_key = normalize(win.title)
            try:
                proc = psutil.Process(win.pid)
                proc_name = normalize(proc.name())
            except (psutil.Error, OSError):
                proc_name = ""
            if key in title_key or (proc_name and key in proc_name):
                if win.pid == cur_pid or proc_name in PROTECTED_PROCESSES:
                    continue
                user32.PostMessageW(win.hwnd, WM_CLOSE, 0, 0)
                closed.append(win.title or proc_name)

        # 2. Terminate matching processes that are still alive
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                pname = proc.info["name"] or ""
                if proc.info["pid"] == cur_pid or normalize(pname) in PROTECTED_PROCESSES:
                    continue
                stem = normalize(Path(pname).stem)
                if key == stem or (len(key) >= 4 and key in stem):
                    proc.terminate()
                    if pname not in closed:
                        closed.append(pname)
            except (psutil.Error, OSError):
                continue
        return closed

    @staticmethod
    def _find_window(name: str) -> WindowInfo | None:
        key = normalize(name)
        if not key:
            return None
        for win in list_windows():
            proc_name = ""
            if psutil.pid_exists(win.pid):
                try:
                    proc_name = normalize(Path(psutil.Process(win.pid).name()).stem)
                except (psutil.Error, OSError):
                    pass
            if key in normalize(win.title) or key in proc_name:
                return win
        return None

    @classmethod
    def focus_window(cls, name: str) -> bool:
        win = cls._find_window(name)
        if not win:
            return False
        user32.ShowWindow(win.hwnd, SW_RESTORE)
        user32.SetForegroundWindow(win.hwnd)
        return True

    @classmethod
    def minimize_window(cls, name: str) -> bool:
        win = cls._find_window(name)
        if not win:
            return False
        user32.ShowWindow(win.hwnd, SW_MINIMIZE)
        return True
