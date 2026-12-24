"""Application discovery, launching, closing and window management on Windows."""

from __future__ import annotations

import ctypes
import difflib
import os
import re
import shlex
import shutil
import subprocess
import webbrowser
import winreg
from ctypes import wintypes
from pathlib import Path

import psutil

user32 = ctypes.windll.user32

SW_MINIMIZE = 6
SW_RESTORE = 9
WM_CLOSE = 0x0010

POLISH_FOLD = str.maketrans({
    "ą": "a", "ć": "c", "ę": "e", "ł": "l", "ń": "n",
    "ó": "o", "ś": "s", "ź": "z", "ż": "z",
    "Ą": "A", "Ć": "C", "Ę": "E", "Ł": "L", "Ń": "N",
    "Ó": "O", "Ś": "S", "Ź": "Z", "Ż": "Z",
})

PROTECTED_PROCESSES = {
    "system", "system idle process", "csrss.exe", "wininit.exe", "services.exe",
    "lsass.exe", "winlogon.exe", "dwm.exe", "explorer.exe", "fontdrvhost.exe",
}

SKIP_SHORTCUT_WORDS = ("uninstall", "documentation", "readme", "more...", "help", "remove")

# Common names, vendor prefixes and frequent speech-to-text mishearings.
_RAW_ALIASES = {
    # Browsers
    "google chrome": "chrome",
    "chrome browser": "chrome",
    "google chrome browser": "chrome",
    "chromium": "chrome",
    "brave browser": "brave",
    "mozilla firefox": "firefox",
    "firefox browser": "firefox",
    "ms edge": "microsoft edge",
    "edge": "microsoft edge",
    "internet explorer": "microsoft edge",
    # Editors / IDEs / terminals
    "vscode": "visual studio code",
    "vs code": "visual studio code",
    "code": "visual studio code",
    "microsoft vs code": "visual studio code",
    "cmd": "command prompt",
    "pwsh": "powershell",
    "powershell": "windows powershell",
    "explorer": "file explorer",
    "files": "file explorer",
    "file manager": "file explorer",
    "windows explorer": "file explorer",
    "wt": "windows terminal",
    "terminal": "windows terminal",
    "notebook": "notepad",
    "note pad": "notepad",
    "wordpad": "notepad",
    # Other common apps
    "browser": "brave",
    "yt": "youtube",
    "microsoft store": "ms-windows-store:",
    "camera": "shell:AppsFolder\\Microsoft.WindowsCamera_8wekyb3d8bbwe!App",
    # Polish -> English / canonical app names
    "notatnik": "notepad",
    "kalkulator": "calculator",
    "malowanie": "paint",
    "ustawienia": "settings",
    "panel sterowania": "control panel",
    "menedżer zadań": "task manager",
    "menedzer zadan": "task manager",
    "eksplorator plików": "file explorer",
    "eksplorator plikow": "file explorer",
    "wiersz polecenia": "command prompt",
    "monit": "command prompt",
    "przeglądarka": "brave",
    "przegladrka": "brave",
    "przeglądarka internetowa": "brave",
    "przegladrka internetowa": "brave",
    "zrzut ekranu": "snipping tool",
    "nożyczki": "snipping tool",
    "nozyczki": "snipping tool",
    "aparat": "camera",
    "kamera": "camera",
    "pulpit": "file explorer",
    "kosz": "file explorer",
    "menedżer plików": "file explorer",
    "menedzer plikow": "file explorer",
    "odtwarzacz muzyki": "spotify",
    "wideo": "movies & tv",
    "filmy i telewizja": "movies & tv",
    "poczta": "mail",
    "skrzynka pocztowa": "mail",
    "mapy": "maps",
}

# Noise words removed from the front of spoken app names.
PREFIX_WORDS = (
    "google", "microsoft", "mozilla", "apple", "the", "my", "a", "an",
    "app", "application", "program", "software", "desktop", "for", "na",
)

NOISE_TOKENS = {"app", "application", "program", "software", "client", "desktop", "pc", "komputer", "for", "me", "mnie", "na"}


def fold(text: str) -> str:
    return text.translate(POLISH_FOLD)


def normalize(text: str) -> str:
    text = fold(text).lower().strip()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


# Keys are folded so Polish and diacritic-free spellings resolve identically.
ALIASES = {normalize(k): v for k, v in _RAW_ALIASES.items()}


def strip_prefixes(text: str) -> str:
    """Return progressively stripped variants of a spoken app name."""
    words = normalize(text).split()
    variants = [" ".join(words)]
    while words and words[0] in PREFIX_WORDS:
        words = words[1:]
        if words:
            variants.append(" ".join(words))
    return variants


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
    """Fuzzy, multi-source app index with priority tiers (lower is better)."""

    def __init__(self, config: dict):
        self.config = config
        self.config_apps: dict[str, str] = {
            normalize(k): str(v) for k, v in config.get("apps", {}).items()
        }
        self.index: dict[str, str] = {}   # normalized display name -> target
        self.tiers: dict[str, int] = {}   # normalized display name -> priority tier
        self._app_paths: dict[str, str] = {}
        self._build_index()

    def _add(self, name: str, target: str, tier: int = 4):
        key = normalize(name)
        if not key or not target:
            return
        old = self.tiers.get(key)
        if old is None or tier < old:
            self.index[key] = target
            self.tiers[key] = tier

    @staticmethod
    def _is_direct_target(value: str) -> bool:
        v = value.strip()
        return (
            "://" in v
            or v.startswith(("ms-settings:", "shell:", "mailto:", "steam:", "spotify:", "ms-windows-store:"))
            or v.lower().endswith((".exe", ".lnk", ".bat", ".cmd", ".appref-ms", ".url"))
            or os.path.sep in v
            or (len(v) >= 2 and v[1] == ":")
        )

    def _build_index(self):
        # Tier 4: executables on PATH (broad but low priority)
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
                        stem = Path(entry.name).stem
                        if len(stem) >= 3:
                            self._add(stem, entry.path, 4)
                            count += 1
            except OSError:
                continue

        # Tier 3: installed applications from registry (App Paths + Uninstall)
        self._index_registry()

        # Tier 2: Start Menu shortcuts (.lnk, .url, .appref-ms)
        roots = [
            Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
            Path(os.environ.get("PROGRAMDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        ]
        for root in roots:
            if not root.is_dir():
                continue
            for ext in ("*.lnk", "*.url", "*.appref-ms"):
                for link in root.rglob(ext):
                    name = link.stem
                    low = name.lower()
                    if any(word in low for word in SKIP_SHORTCUT_WORDS):
                        continue
                    self._add(name, str(link), 2)
                    short = name.split(" (")[0].strip()
                    if short != name:
                        self._add(short, str(link), 2)

        # Tier 1: common built-in Windows targets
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
            "photos": "ms-photos:",
            "calendar": "outlook-cal:",
            "mail": "outlookmail:",
            "maps": "bingmaps:",
            "movies and tv": "ms-windows-store://pdp/?productid=9nblggh42ths",
        }
        for name, target in builtins.items():
            self._add(name, target, 1)

        # Tier 0: configured aliases always win
        for name, target in self.config_apps.items():
            self._add(name, target, 0)

    def _index_registry(self) -> None:
        app_paths_keys = [
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths"),
        ]
        for hive, sub in app_paths_keys:
            try:
                key = winreg.OpenKey(hive, sub)
            except OSError:
                continue
            for i in range(winreg.QueryInfoKey(key)[0]):
                try:
                    subkey = winreg.OpenKey(key, winreg.EnumKey(key, i))
                    value = winreg.QueryValueEx(subkey, "")[0]
                    exe = str(value).strip('"')
                    stem = Path(winreg.EnumKey(key, i)).stem
                    if exe and os.path.exists(exe):
                        self._app_paths[normalize(stem)] = exe
                        self._add(stem, exe, 3)
                except OSError:
                    continue

        uninstall_subs = [
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
        ]
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for sub in uninstall_subs:
                try:
                    key = winreg.OpenKey(hive, sub)
                except OSError:
                    continue
                for i in range(winreg.QueryInfoKey(key)[0]):
                    try:
                        sk = winreg.OpenKey(key, winreg.EnumKey(key, i))
                        def get(name: str) -> str:
                            try:
                                return str(winreg.QueryValueEx(sk, name)[0])
                            except OSError:
                                return ""
                        display = get("DisplayName").strip()
                        icon = get("DisplayIcon").strip().split(",")[0].strip('"')
                        if not display or not icon.lower().endswith(".exe"):
                            continue
                        low = icon.lower()
                        if "uninstall" in low or "msiexec" in low or not os.path.exists(icon):
                            continue
                        self._add(display, icon, 3)
                        short = re.split(r"\s+[-–(]| v\d", display, maxsplit=1)[0].strip()
                        if short and short != display:
                            self._add(short, icon, 3)
                    except OSError:
                        continue

    def _mapped_variants(self, key: str) -> list[str]:
        """Alias + vendor-stripped variants of a normalized query."""
        variants: list[str] = []
        mapped = ALIASES.get(key)
        if mapped:
            if self._is_direct_target(mapped):
                return [mapped]
            variants.append(normalize(mapped))
        variants.extend(strip_prefixes(key))
        variants.extend(strip_prefixes(mapped) if mapped and not self._is_direct_target(mapped) else [])
        out: list[str] = []
        for v in variants:
            if v and v not in out:
                out.append(v)
        return out

    def _score(self, key: str, candidate: str) -> float:
        if key == candidate:
            return 1.0
        if len(key) < 2 or len(candidate) < 2:
            return 0.0

        ktoks = [t for t in key.split() if t not in NOISE_TOKENS]
        ctoks = [t for t in candidate.split() if t not in NOISE_TOKENS]
        if not ktoks or not ctoks:
            return 0.0

        # Whole-word containment of the query inside the app name (or vice versa)
        if re.search(rf"(?:^| ){re.escape(key)}(?: |$)", candidate):
            score = 0.92
        elif re.search(rf"(?:^| ){re.escape(candidate)}(?: |$)", key):
            score = 0.82
        elif all(t in ctoks for t in ktoks):
            score = 0.86
        elif all(t in ktoks for t in ctoks) and len(candidate) >= 4:
            score = 0.78
        elif candidate.startswith(key) or key.startswith(candidate):
            score = 0.74 if min(len(key), len(candidate)) >= 4 else 0.55
        else:
            # Token overlap + character similarity for speech-to-text typos
            common = set(ktoks) & set(ctoks)
            token_part = len(common) / max(len(ktoks), 1)
            char_part = difflib.SequenceMatcher(None, key, candidate).ratio()
            score = max(token_part * 0.80, char_part * 0.88)
            if len(key) >= 5 and candidate.startswith(key[:4]):
                score = max(score, 0.68)

        # Prefer real user apps over random system executables on ties
        score -= 0.02 * self.tiers.get(candidate, 4)
        return score

    def _best_candidate(self, variants: list[str]) -> tuple[str, str, float] | None:
        best: tuple[str, str, float] | None = None
        for variant in variants:
            if variant in self.index:
                return variant, self.index[variant], 1.0
            for candidate, target in self.index.items():
                score = self._score(variant, candidate)
                if score >= 0.62 and (best is None or score > best[2]):
                    best = (candidate, target, score)
        return best

    def resolve(self, name: str) -> tuple[str, str] | None:
        """Return (display_name, target) for an app name, or None if not found."""
        raw = name.strip().strip('"').strip("'")
        if not raw:
            return None
        key = normalize(raw)

        # Direct path or URL given by user
        if self._is_direct_target(raw) and (
            os.path.exists(raw) or "://" in raw or raw.startswith(("ms-settings:", "shell:", "ms-windows-store:"))
        ):
            return raw, raw

        if key in self.config_apps:
            target = self.config_apps[key]
            if not self._is_direct_target(target):
                resolved = self._lookup_index(target)
                if resolved:
                    return key, resolved
            return key, target

        mapped = ALIASES.get(key)
        if mapped and mapped in self.config_apps:
            return mapped, self.config_apps[mapped]

        variants = self._mapped_variants(key)
        best = self._best_candidate(variants)
        if best:
            return best[0], best[1]
        return None

    def _lookup_index(self, key: str) -> str | None:
        if key in self.index:
            return self.index[key]
        best = self._best_candidate([key])
        return best[1] if best else None

    def suggest(self, name: str, limit: int = 3) -> list[str]:
        """Return closest app names for a helpful 'did you mean' reply."""
        variants = self._mapped_variants(normalize(name))
        scored: list[tuple[float, str]] = []
        for variant in variants:
            for candidate in self.index:
                score = self._score(variant, candidate)
                if score >= 0.40:
                    scored.append((score, candidate))
        scored.sort(key=lambda x: -x[0])
        seen: set[str] = set()
        out: list[str] = []
        for _score, cand in scored:
            if cand not in seen:
                seen.add(cand)
                out.append(cand)
                if len(out) >= limit:
                    break
        return out

    def find_executable(self, name: str) -> str | None:
        """Last-resort lookup for an arbitrary program name on PATH / App Paths."""
        raw = name.strip().strip('"').strip("'")
        if not raw or any(c in raw for c in r'\/:*?"<>|'):
            return None
        key = normalize(raw)
        if key in self._app_paths:
            return self._app_paths[key]
        for candidate in (raw, raw + ".exe"):
            found = shutil.which(candidate)
            if found:
                return found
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
        found = self.resolve(name)
        key = normalize(found[0]) if found else normalize(name)
        if not key:
            return []
        # Closing by a friendly name like "google chrome" also needs the process keyword "chrome"
        aliases = self._mapped_variants(key)
        keywords = {k for k in [key, *aliases] if k}
        if found:
            target = found[1]
            if target.lower().endswith(".exe") and not os.path.sep in target:
                keywords.add(normalize(Path(target).stem))
            elif os.path.isfile(target):
                keywords.add(normalize(Path(target).stem))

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
            if any(kw in title_key or (proc_name and kw in proc_name) for kw in keywords):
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
                if any(kw == stem or (len(kw) >= 4 and kw in stem) for kw in keywords):
                    proc.terminate()
                    if pname not in closed:
                        closed.append(pname)
            except (psutil.Error, OSError):
                continue
        return closed

    @staticmethod
    def _find_window(name: str, keywords: set[str] | None = None) -> WindowInfo | None:
        keys = keywords or {normalize(name)}
        if not any(keys):
            return None
        for win in list_windows():
            proc_name = ""
            if psutil.pid_exists(win.pid):
                try:
                    proc_name = normalize(Path(psutil.Process(win.pid).name()).stem)
                except (psutil.Error, OSError):
                    pass
            title = normalize(win.title)
            if any(kw in title or kw in proc_name for kw in keys):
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
