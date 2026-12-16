"""Live input injection on Windows via SendInput (ctypes, no new dependencies).

Every event carries OUR_TAG in dwExtraInfo so the low-level input hook can
tell agent input from real user input, like kCGEventSourceUserData on macOS.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import os
import re
import shutil
import sys
import time
from ctypes import wintypes
from pathlib import Path

from .._win32 import OUR_TAG, ensure_dpi_aware
from ..open_links import SCHEME, link_error
from ..win_uia import (
    WINDOWS_APP_ALIASES,
    activate_app_window,
    activate_window,
    foreground_hwnd,
    is_own_window,
    own_windows_covering_point,
    yield_focus_to_previous_window,
)
from .events import OSEvent

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

WHEEL_DELTA = 120

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


def _mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
    inp = INPUT()
    inp.type = INPUT_MOUSE
    inp.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, OUR_TAG)
    return inp


def _key_input(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki = KEYBDINPUT(vk, scan, flags, 0, OUR_TAG)
    return inp


def normalize_absolute(x: float, y: float, left: int, top: int, width: int, height: int) -> tuple[int, int]:
    """Virtual-screen pixel -> SendInput ABSOLUTE 0..65535 coordinates."""

    def axis(value: float, origin: int, span: int) -> int:
        if span <= 1:
            return 0
        scaled = round((value - origin) * 65535 / (span - 1))
        return max(0, min(65535, int(scaled)))

    return axis(x, left, width), axis(y, top, height)


# Canonical key names from act/keys.py -> Windows virtual-key codes.
VK_NAMES: dict[str, int] = {}
for _ch in "abcdefghijklmnopqrstuvwxyz":
    VK_NAMES[_ch] = ord(_ch.upper())
for _ch in "0123456789":
    VK_NAMES[_ch] = ord(_ch)
VK_NAMES.update(
    {
        "=": 0xBB, "+": 0xBB, "-": 0xBD, "[": 0xDB, "]": 0xDD, "'": 0xDE, ";": 0xBA,
        "\\": 0xDC, ",": 0xBC, "/": 0xBF, ".": 0xBE, "`": 0xC0,
        "return": 0x0D, "tab": 0x09, "space": 0x20, "delete": 0x08, "escape": 0x1B,
        "forwarddelete": 0x2E, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
        "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "help": 0x2F, "capslock": 0x14,
        "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75,
        "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
        "volumeup": 0xAF, "volumedown": 0xAE, "mute": 0xAD,
        # Meta/Super is called cmd in the shared grammar; option is Alt.
        "cmd": 0x5B, "shift": 0xA0, "option": 0xA4, "control": 0xA2,
        "rightcmd": 0x5C, "rightshift": 0xA1, "rightoption": 0xA5, "rightcontrol": 0xA3,
    }
)

EXTENDED_VKS = frozenset(
    {0x2D, 0x2E, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28, 0x90, 0x2C, 0x91, 0x5B, 0x5C, 0xA3, 0xA5}
)

BUTTON_DOWN = {"left": MOUSEEVENTF_LEFTDOWN, "right": MOUSEEVENTF_RIGHTDOWN, "middle": MOUSEEVENTF_MIDDLEDOWN}
BUTTON_UP = {"left": MOUSEEVENTF_LEFTUP, "right": MOUSEEVENTF_RIGHTUP, "middle": MOUSEEVENTF_MIDDLEUP}

_SAFE_APP_TOKEN = re.compile(r"^[A-Za-z0-9._-]+$")
_KNOWN_FOLDERS = {
    "downloads": "Downloads",
    "下载": "Downloads",
    "下载文件夹": "Downloads",
    "desktop": "Desktop",
    "桌面": "Desktop",
    "documents": "Documents",
    "文档": "Documents",
    "pictures": "Pictures",
    "图片": "Pictures",
    "music": "Music",
    "音乐": "Music",
    "videos": "Videos",
    "视频": "Videos",
}
_BUILTIN_APPS = {
    "settings": "ms-settings:",
    "system settings": "ms-settings:",
    "设置": "ms-settings:",
    "系统设置": "ms-settings:",
    "notepad": "notepad.exe",
    "记事本": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "计算器": "calc.exe",
    "paint": "mspaint.exe",
    "mspaint": "mspaint.exe",
    "画图": "mspaint.exe",
    "explorer": "explorer.exe",
    "file explorer": "explorer.exe",
    "files": "explorer.exe",
    "资源管理器": "explorer.exe",
    "文件资源管理器": "explorer.exe",
    "task manager": "taskmgr.exe",
    "任务管理器": "taskmgr.exe",
    "snipping tool": "snippingtool.exe",
    "截图工具": "snippingtool.exe",
}
_APP_ALIASES = {
    **WINDOWS_APP_ALIASES,
    "chrome": ("google chrome", "chrome"),
    "google chrome": ("google chrome", "chrome"),
    "谷歌浏览器": ("google chrome", "chrome"),
    "edge": ("microsoft edge", "msedge"),
    "microsoft edge": ("microsoft edge", "msedge"),
    "浏览器": ("microsoft edge", "google chrome", "msedge", "chrome"),
    "browser": ("microsoft edge", "google chrome", "msedge", "chrome"),
    "vscode": ("visual studio code", "code"),
    "vs code": ("visual studio code", "code"),
    "visual studio code": ("visual studio code", "code"),
    "terminal": ("windows terminal", "wt"),
    "windows terminal": ("windows terminal", "wt"),
    "终端": ("windows terminal", "wt"),
}


def _start_menu_roots() -> list[Path]:
    roots = []
    for env in ("APPDATA", "ProgramData"):
        base = os.environ.get(env)
        if base:
            p = Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
            if p.is_dir():
                roots.append(p)
    return roots


def _find_start_menu_shortcut(queries: tuple[str, ...], roots: list[Path] | None = None) -> Path | None:
    search_roots = _start_menu_roots() if roots is None else roots
    exact: Path | None = None
    partial: Path | None = None
    low_queries = [q.lower() for q in queries if q]
    for root in search_roots:
        if not root.is_dir():
            continue
        for lnk in root.rglob("*.lnk"):
            stem = lnk.stem.lower()
            if stem in low_queries:
                return lnk
            if exact is None and any(stem.startswith(q) for q in low_queries):
                exact = lnk
            elif partial is None and any(q in stem for q in low_queries):
                partial = lnk
    return exact or partial


def resolve_open_target(
    name: str,
    *,
    home: Path | None = None,
    start_menu_roots: list[Path] | None = None,
    which=shutil.which,
) -> str | None:
    """Resolve `open "<name>"` to a safe local folder, Start Menu shortcut, or app executable."""
    raw = name.strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        return None
    low = raw.lower()
    base_home = home or Path.home()

    if low in ("~", "home"):
        return str(base_home)
    if low in _KNOWN_FOLDERS:
        folder = base_home / _KNOWN_FOLDERS[low]
        if folder.is_dir():
            return str(folder)

    # Explicit local directory path (never execute arbitrary scripts from open).
    expanded = Path(os.path.expanduser(raw))
    if expanded.is_dir():
        return str(expanded)

    # Safe web links and mailto drafts (http / https / mailto only).
    if SCHEME.match(raw):
        return None if link_error(raw) else raw

    if low in _BUILTIN_APPS:
        target = _BUILTIN_APPS[low]
        if target.endswith(":"):
            return target
        return which(target) or target

    queries = _APP_ALIASES.get(low, (low,))
    shortcut = _find_start_menu_shortcut(queries, roots=start_menu_roots)
    if shortcut is not None:
        return str(shortcut)

    for candidate in queries:
        if _SAFE_APP_TOKEN.fullmatch(candidate):
            found = which(candidate) or which(f"{candidate}.exe")
            if found:
                return found
    return None


class WindowsBackend:
    name = "sendinput"

    def __init__(self, *, overlay_client=None, protect_own_windows: bool = True) -> None:
        ensure_dpi_aware()
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        self._user32.SendInput.restype = wintypes.UINT
        self._overlay_client = overlay_client
        self._protect_own_windows = bool(protect_own_windows)
        self._preferred_target_hwnd: int = 0
        self._last_cursor: tuple[float, float] | None = None

    @contextmanager
    def _avoid_own_windows_at(self, x: float | None, y: float | None):
        """Temporarily make our own always-on-top windows click-through if `(x, y)` hits them."""
        if (
            sys.platform != "win32"
            or not getattr(self, "_protect_own_windows", False)
            or x is None
            or y is None
        ):
            yield
            return
        hwnds = own_windows_covering_point(x, y)
        if not hwnds:
            yield
            return
        GWL_EXSTYLE = -20
        WS_EX_TRANSPARENT = 0x00000020
        WS_EX_NOACTIVATE = 0x08000000
        SWP_FLAGS = 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020  # NOSIZE|NOMOVE|NOZORDER|NOACTIVATE|FRAMECHANGED
        get_long = getattr(self._user32, "GetWindowLongPtrW", None) or getattr(self._user32, "GetWindowLongW", None)
        set_long = getattr(self._user32, "SetWindowLongPtrW", None) or getattr(self._user32, "SetWindowLongW", None)
        set_pos = getattr(self._user32, "SetWindowPos", None)
        if get_long is None or set_long is None:
            yield
            return
        if isinstance(self._user32, ctypes.WinDLL):
            get_long.argtypes = [wintypes.HWND, ctypes.c_int]
            get_long.restype = ctypes.c_ssize_t
            set_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
            set_long.restype = ctypes.c_ssize_t
            if set_pos is not None:
                set_pos.argtypes = [
                    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
                ]
                set_pos.restype = wintypes.BOOL
        saved: list[tuple[int, int]] = []
        try:
            for h in hwnds:
                try:
                    old = int(get_long(int(h), GWL_EXSTYLE))
                    set_long(int(h), GWL_EXSTYLE, old | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE)
                    if set_pos is not None:
                        set_pos(int(h), 0, 0, 0, 0, 0, SWP_FLAGS)
                    saved.append((int(h), old))
                except Exception:
                    pass
            yield
            # Give Windows a brief moment to hit-test the click against the underlying app.
            time.sleep(0.01)
        finally:
            for h, old in saved:
                try:
                    set_long(int(h), GWL_EXSTYLE, old)
                    if set_pos is not None:
                        set_pos(int(h), 0, 0, 0, 0, 0, SWP_FLAGS)
                except Exception:
                    pass

    def _ensure_external_focus(self) -> None:
        """If our own window (e.g. DeepDive capsule) holds focus, yield to the target app before typing."""
        if sys.platform != "win32" or not getattr(self, "_protect_own_windows", False):
            return
        fg = foreground_hwnd()
        if fg and is_own_window(fg):
            pref = int(getattr(self, "_preferred_target_hwnd", 0) or 0)
            new_hwnd = yield_focus_to_previous_window(pref)
            if new_hwnd:
                self._preferred_target_hwnd = new_hwnd
                time.sleep(0.035)

    def _get_overlay_client(self):
        if self._overlay_client is None:
            from ..win_overlay import OverlayClient

            self._overlay_client = OverlayClient()
        return self._overlay_client

    def execute_overlay(self, cmd, frame) -> dict:
        """Execute `textbox`, `draw`, `circle`, `arrow`, `highlight`, or `clear` on the Skydive overlay."""
        a = dict(cmd.args)
        frame_size = [frame.width, frame.height] if frame is not None and frame.width > 0 and frame.height > 0 else None
        if cmd.verb == "textbox":
            req = dict(a)
            if frame_size and ("x" in req or "y" in req):
                req["frame_size"] = frame_size
        elif cmd.verb == "draw":
            req = dict(a)
            if frame_size and req.get("op") == "draw_add":
                req["frame_size"] = frame_size
        elif cmd.verb == "circle":
            req = {"op": "draw_add", "kind": "circle", "x": a["x"], "y": a["y"], "radius": a["r"]}
            for k in ("color", "stroke_width", "label", "ttl_s"):
                if k in a:
                    req[k] = a[k]
            if frame_size:
                req["frame_size"] = frame_size
        elif cmd.verb == "arrow":
            req = {"op": "draw_add", "kind": "arrow", "x": a["x1"], "y": a["y1"], "x2": a["x2"], "y2": a["y2"]}
            for k in ("color", "stroke_width", "label", "ttl_s"):
                if k in a:
                    req[k] = a[k]
            if frame_size:
                req["frame_size"] = frame_size
        elif cmd.verb == "highlight":
            req = {"op": "draw_add", "kind": "highlight", "x": a["x"], "y": a["y"], "w": a["w"], "h": a["h"]}
            for k in ("color", "stroke_width", "label", "ttl_s"):
                if k in a:
                    req[k] = a[k]
            if frame_size:
                req["frame_size"] = frame_size
        elif cmd.verb == "clear":
            req = {"op": "draw_clear"}
        else:
            raise ValueError(f"unsupported overlay verb {cmd.verb!r}")
        resp = self._get_overlay_client().call(req)
        if not resp.get("ok"):
            raise RuntimeError(str(resp.get("error") or "overlay command failed"))
        return resp

    def _dispatch(self, inputs: list[INPUT]) -> None:
        if not inputs:
            return
        array = (INPUT * len(inputs))(*inputs)
        sent = self._user32.SendInput(len(inputs), array, ctypes.sizeof(INPUT))
        if sent != len(inputs):
            err = ctypes.get_last_error()
            raise OSError(
                err or 1,
                f"SendInput failed ({sent}/{len(inputs)} events); the target window may be elevated (UIPI)",
            )

    def _virtual_screen(self) -> tuple[int, int, int, int]:
        metrics = self._user32.GetSystemMetrics
        return (
            metrics(SM_XVIRTUALSCREEN),
            metrics(SM_YVIRTUALSCREEN),
            metrics(SM_CXVIRTUALSCREEN),
            metrics(SM_CYVIRTUALSCREEN),
        )

    def _move_inputs(self, x: float, y: float) -> list[INPUT]:
        left, top, width, height = self._virtual_screen()
        nx, ny = normalize_absolute(x, y, left, top, width, height)
        return [_mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)]

    def _vk_inputs(self, vk: int, up: bool) -> list[INPUT]:
        scan = int(self._user32.MapVirtualKeyW(vk, 0)) & 0xFF  # MAPVK_VK_TO_VSC
        flags = KEYEVENTF_KEYUP if up else 0
        if vk in EXTENDED_VKS:
            flags |= KEYEVENTF_EXTENDEDKEY
        return [_key_input(vk=vk, scan=scan, flags=flags)]

    def post(self, e: OSEvent) -> None:
        if e.kind == "sleep":
            time.sleep(e.ms / 1000.0)
            return
        if e.kind in {"mouse_move", "mouse_drag", "mouse_down", "mouse_up", "scroll"}:
            inputs: list[INPUT] = []
            # Mouse down/up and scroll act at the cursor: position it first when
            # the event carries coordinates, matching QuartzBackend's placement.
            tx, ty = e.x, e.y
            if tx is not None and ty is not None:
                self._last_cursor = (float(tx), float(ty))
                inputs += self._move_inputs(tx, ty)
            else:
                last = getattr(self, "_last_cursor", None)
                if last is not None:
                    tx, ty = last
            if e.kind == "mouse_down":
                if e.button not in BUTTON_DOWN:
                    raise ValueError(f"unknown mouse button {e.button!r}")
                inputs.append(_mouse_input(BUTTON_DOWN[e.button]))
            elif e.kind == "mouse_up":
                if e.button not in BUTTON_UP:
                    raise ValueError(f"unknown mouse button {e.button!r}")
                inputs.append(_mouse_input(BUTTON_UP[e.button]))
            elif e.kind == "scroll":
                # OSEvent scroll deltas are CGEvent line units: vertical negative
                # = down (Windows wheel negative = down), horizontal positive =
                # left (Windows HWHEEL positive = right).
                if e.dy:
                    inputs.append(_mouse_input(MOUSEEVENTF_WHEEL, data=e.dy * WHEEL_DELTA))
                if e.dx:
                    inputs.append(_mouse_input(MOUSEEVENTF_HWHEEL, data=-e.dx * WHEEL_DELTA))
            if e.kind in {"mouse_down", "mouse_up", "scroll", "mouse_drag"}:
                with self._avoid_own_windows_at(tx, ty):
                    self._dispatch(inputs)
            else:
                self._dispatch(inputs)
            return
        if e.kind in {"key_down", "key_up"}:
            vk = VK_NAMES.get(e.key or "")  # already canonicalized by the parser
            if vk is None:
                raise ValueError(f"unavailable key on Windows: {e.key!r}")
            if e.kind == "key_down":
                self._ensure_external_focus()
            self._dispatch(self._vk_inputs(vk, up=e.kind == "key_up"))
            return
        if e.kind == "unicode":
            self._ensure_external_focus()
            units = (e.text or "").encode("utf-16-le")
            inputs = []
            for i in range(0, len(units), 2):
                code_unit = units[i] | (units[i + 1] << 8)
                inputs.append(_key_input(scan=code_unit, flags=KEYEVENTF_UNICODE))
                inputs.append(_key_input(scan=code_unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
            self._dispatch(inputs)
            if inputs:
                time.sleep(0.004)
            return
        raise ValueError(f"unknown event kind {e.kind}")

    def open_target(self, name: str) -> None:
        raw = name.strip()
        low = raw.lower()
        # Safe web / mailto links: validate scheme and open straight in the default browser/mail app.
        if SCHEME.match(raw):
            err = link_error(raw)
            if err:
                raise ValueError(err)
            os.startfile(raw)  # noqa: S606  (validated http/https/mailto URL)
            return
        # Fast path: if a matching top-level app window is already open (even
        # minimized), bring it straight to foreground (< 10 ms) instead of
        # re-launching shortcuts or spawning duplicate windows.
        is_folder_query = low in ("~", "home") or low in _KNOWN_FOLDERS or Path(os.path.expanduser(raw)).is_dir()
        if not is_folder_query:
            if activate_app_window(raw, extra_aliases=_APP_ALIASES) is not None:
                return
        target = resolve_open_target(raw)
        if target is None:
            raise FileNotFoundError(f"open_not_found: could not find Windows app or folder {name!r}")
        os.startfile(target)  # noqa: S606  (resolved folder, .lnk, ms-settings:, or executable; no shell)

    def execute_element(self, cmd, frame) -> None:
        """Execute `press #N`, `focus #N`, or `type #N "text"` using verified UIA bounds."""
        el = cmd.args.get("element")
        if not isinstance(el, dict):
            raise ValueError(f"missing element metadata for {cmd.raw}")
        hwnd = el.get("_hwnd")
        if hwnd:
            activate_window(int(hwnd))
        srect = el.get("_screen_rect")
        if isinstance(srect, (list, tuple)) and len(srect) == 4 and srect[2] > 0 and srect[3] > 0:
            gx = float(srect[0] + srect[2] / 2.0)
            gy = float(srect[1] + srect[3] / 2.0)
        elif frame is not None and frame.display is not None:
            from .mapping import Mapping

            cx = el["x"] + el["w"] / 2.0
            cy = el["y"] + el["h"] / 2.0
            gx, gy = Mapping.for_frame(frame).to_global(cx, cy)
        else:
            raise ValueError(f"no coordinates available for element #{cmd.args.get('el')}")

        # Move + click the exact element centre with OUR_TAG so input hooks ignore it.
        # Ensure our own always-on-top capsule never intercepts this click.
        with self._avoid_own_windows_at(gx, gy):
            self._last_cursor = (float(gx), float(gy))
            self._dispatch(self._move_inputs(gx, gy))
            time.sleep(0.015)
            self._dispatch([_mouse_input(MOUSEEVENTF_LEFTDOWN)])
            time.sleep(0.015)
            self._dispatch([_mouse_input(MOUSEEVENTF_LEFTUP)])

        if cmd.verb == "el_type":
            time.sleep(0.03)
            text = str(cmd.args.get("text") or "")
            if text:
                parts = text.split("\n")
                for i, part in enumerate(parts):
                    if part:
                        self.post(OSEvent("unicode", text=part))
                    if i < len(parts) - 1:
                        vk = VK_NAMES["return"]
                        self._dispatch(self._vk_inputs(vk, False) + self._vk_inputs(vk, True))
                        time.sleep(0.01)
