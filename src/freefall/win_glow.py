"""Full-screen organic oil-ink & speckled aura overlay & Win32 helpers (PySide6).

- ScreenGlowOverlay: frameless, click-through, per-pixel alpha window spanning
  the primary display. Renders drifting painterly ink blooms modulated through
  a multi-scale numpy-synthesized oil-ink granulation, mottled blotch, and
  micro-splatter mask (`CompositionMode_DestinationIn`) — completely eliminating
  flat neon/RGB banding and white-dot artifacts.
- exclude_from_capture(hwnd): Win32 SetWindowDisplayAffinity
  (WDA_EXCLUDEFROMCAPTURE) keeps the glow and floating capsule visible to the
  user while completely invisible to screen capture (`mss`/GDI/WGC).
- GlobalHotkeyFilter: Win32 RegisterHotKey listener for Ctrl+Shift+Space.
"""
from __future__ import annotations

import ctypes
import math
import random
import sys
import threading
import time
from ctypes import wintypes
from typing import Callable

import numpy as np
from PySide6.QtCore import QAbstractNativeEventFilter, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QImage,
    QPainter,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import QWidget

from ._win32 import OUR_TAG
from .win_theme import MOD_CONTROL, MOD_NOREPEAT, MOD_SHIFT, get_theme, parse_hotkey

WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

WM_HOTKEY = 0x0312
VK_SPACE = 0x20
VK_ESCAPE = 0x1B

WH_KEYBOARD_LL = 13
WM_QUIT = 0x0012
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105

_LRESULT = ctypes.c_ssize_t
_ULONG_PTR = ctypes.c_size_t


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


_HOOKPROC = ctypes.WINFUNCTYPE(_LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class DoubleEscDetector:
    """Pure state machine for detecting two distinct physical Esc presses within `window_s`."""

    def __init__(self, window_s: float = 0.9) -> None:
        self.window_s = float(window_s)
        self._esc_held = False
        self._last_esc_t: float | None = None

    def on_key(self, vk: int, *, is_down: bool, is_injected: bool = False, now: float | None = None) -> bool:
        if is_injected:
            return False
        if vk != VK_ESCAPE:
            if is_down:
                self._last_esc_t = None
            return False
        if not is_down:
            self._esc_held = False
            return False
        # Ignore Windows key-repeat while Esc is continuously held down.
        if self._esc_held:
            return False
        self._esc_held = True
        t = time.monotonic() if now is None else float(now)
        if self._last_esc_t is not None and 0.0 <= (t - self._last_esc_t) <= self.window_s:
            self._last_esc_t = None
            return True
        self._last_esc_t = t
        return False


class GlobalDoubleEscWatcher:
    """Always-on listen-only Windows WH_KEYBOARD_LL hook that fires `on_trigger` on Esc x2.

    Works regardless of which application window currently has focus, never blocks
    or modifies key events, and ignores our own OUR_TAG-injected Escape keys.
    """

    def __init__(self, on_trigger: Callable[[], None], *, window_s: float = 0.9) -> None:
        self._on_trigger = on_trigger
        self.detector = DoubleEscDetector(window_s=window_s)
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()
        self.error: str | None = None

    def start(self) -> "GlobalDoubleEscWatcher":
        if sys.platform != "win32" or (self._thread is not None and self._thread.is_alive()):
            return self
        self._ready.clear()
        self.error = None
        self._thread = threading.Thread(target=self._run, name="deepdive-global-esc", daemon=True)
        self._thread.start()
        self._ready.wait(1.5)
        return self

    def _run(self) -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, _HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = wintypes.HANDLE
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        user32.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user32.CallNextHookEx.restype = _LRESULT
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = ctypes.c_int
        user32.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT
        ]
        user32.PeekMessageW.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)

        def kb_callback(n_code, wparam, lparam):
            if n_code >= 0:
                try:
                    wp = int(wparam)
                    if wp in (WM_KEYDOWN, WM_SYSKEYDOWN, WM_KEYUP, WM_SYSKEYUP):
                        info = _KBDLLHOOKSTRUCT.from_address(int(lparam))
                        is_down = wp in (WM_KEYDOWN, WM_SYSKEYDOWN)
                        is_injected = int(info.dwExtraInfo) == OUR_TAG
                        if self.detector.on_key(int(info.vkCode), is_down=is_down, is_injected=is_injected):
                            self._on_trigger()
                except Exception:
                    pass
            return user32.CallNextHookEx(None, n_code, wparam, lparam)

        proc = _HOOKPROC(kb_callback)
        h_hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, proc, None, 0)
        if not h_hook:
            self.error = f"SetWindowsHookExW(WH_KEYBOARD_LL) failed ({ctypes.get_last_error()})"
            self._ready.set()
            return
        self._thread_id = int(kernel32.GetCurrentThreadId())
        self._ready.set()
        try:
            while True:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
        finally:
            user32.UnhookWindowsHookEx(h_hook)
            self._thread_id = None

    def stop(self) -> None:
        tid = self._thread_id
        if sys.platform != "win32" or not tid:
            return
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.PostThreadMessageW.restype = wintypes.BOOL
            user32.PostThreadMessageW(int(tid), WM_QUIT, 0, 0)
        except Exception:
            pass
        if self._thread is not None and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.5)
        self._thread_id = None


def exclude_from_capture(hwnd: int, enable: bool = True) -> bool:
    """Hide a window from screen capture while keeping it visible on display."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
        flag = WDA_EXCLUDEFROMCAPTURE if enable else WDA_NONE
        return bool(user32.SetWindowDisplayAffinity(int(hwnd), flag))
    except Exception:
        return False


def make_click_through(hwnd: int) -> bool:
    """Ensure mouse/keyboard events pass cleanly through the overlay window."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        set_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        ex = int(get_long(int(hwnd), GWL_EXSTYLE))
        ex |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        set_long(int(hwnd), GWL_EXSTYLE, ex)
        return True
    except Exception:
        return False


class GlobalHotkeyFilter(QAbstractNativeEventFilter):
    """Receives WM_HOTKEY on Windows to trigger global voice listening (customizable combo)."""

    def __init__(self, hotkey_id: int, callback, hotkey: str = "Ctrl+Shift+Space") -> None:
        super().__init__()
        self.hotkey_id = hotkey_id
        self.callback = callback
        self.hotkey = hotkey
        self._registered = False

    def register(self, hotkey: str | None = None) -> bool:
        if hotkey is not None:
            self.hotkey = hotkey
        if sys.platform != "win32":
            return False
        if self._registered:
            self.unregister()
        parsed = parse_hotkey(self.hotkey) or parse_hotkey("Ctrl+Shift+Space")
        assert parsed is not None
        mods, vk, canonical = parsed
        self.hotkey = canonical
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            ok = bool(user32.RegisterHotKey(None, self.hotkey_id, mods, vk))
            self._registered = ok
            return ok
        except Exception:
            return False

    def unregister(self) -> None:
        if sys.platform != "win32" or not self._registered:
            return
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.UnregisterHotKey(None, self.hotkey_id)
        except Exception:
            pass
        self._registered = False

    def nativeEventFilter(self, event_type, message):  # noqa: N802
        if sys.platform != "win32":
            return False, 0
        try:
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == WM_HOTKEY and msg.wParam == self.hotkey_id:
                self.callback()
                return True, 0
        except Exception:
            pass
        return False, 0


def _perimeter_point(t: float, w: float, h: float) -> tuple[float, float, float, float]:
    """Map normalized perimeter position t in [0, 1) -> (x, y, nx, ny) with inward normal."""
    p = t % 1.0
    total = 2.0 * (w + h)
    d = p * total
    if d < w:
        return d, 0.0, 0.0, 1.0
    d -= w
    if d < h:
        return w, d, -1.0, 0.0
    d -= h
    if d < w:
        return w - d, h, 0.0, -1.0
    d -= w
    return 0.0, h - d, 1.0, 0.0


def _box_blur_2d(arr: np.ndarray, radius: int) -> np.ndarray:
    """Fast separable 2-pass box blur in pure numpy (used once at cache build)."""
    if radius <= 0:
        return arr
    out = arr
    k = 2 * radius + 1
    for _ in range(2):
        # Horizontal pass
        pad_x = np.pad(out, ((0, 0), (radius, radius)), mode="edge")
        csum = np.cumsum(np.pad(pad_x, ((0, 0), (1, 0))), axis=1)
        out = (csum[:, k:] - csum[:, :-k]) / k
        # Vertical pass
        pad_y = np.pad(out, ((radius, radius), (0, 0)), mode="edge")
        csum = np.cumsum(np.pad(pad_y, ((1, 0), (0, 0))), axis=0)
        out = (csum[k:, :] - csum[:-k, :]) / k
    return out


def _build_oil_ink_mask(bw: int, bh: int, seed: int = 202615) -> QImage:
    """Synthesize a multi-scale oil-ink blotch + stipple + organic splatter alpha mask.

    When applied via CompositionMode_DestinationIn onto the drifting color clouds,
    the luminous ink itself breaks up into rich risograph/oil-ink speckles,
    mottled pigment pockets, and tactile organic grain — zero white snow dots,
    zero flat digital gradients.
    """
    rng = np.random.default_rng(seed)

    # 1. Normalized inward distance field from all 4 edges (0 at bezel, 1 deep inside)
    ys = np.arange(bh, dtype=np.float32)[:, None]
    xs = np.arange(bw, dtype=np.float32)[None, :]
    d_edge = np.minimum(np.minimum(xs, (bw - 1) - xs), np.minimum(ys, (bh - 1) - ys))
    band = max(36.0, min(86.0, min(bw, bh) * 0.13))
    u = np.clip(d_edge / band, 0.0, 1.0)

    # 2. Multi-scale organic oil-ink mottling (low + mid frequency cloudy pigment pockets)
    coarse = _box_blur_2d(rng.random((bh, bw), dtype=np.float32), radius=11)
    medium = _box_blur_2d(rng.random((bh, bw), dtype=np.float32), radius=4)
    fine_grain = rng.random((bh, bw), dtype=np.float32)

    # Normalize coarse & medium to [0, 1]
    coarse = (coarse - coarse.min()) / max(1e-5, float(coarse.max() - coarse.min()))
    medium = (medium - medium.min()) / max(1e-5, float(medium.max() - medium.min()))

    # Organic wavy ink boundary: ink penetrates unevenly along the screen edge
    u_warped = np.clip(u + (coarse - 0.5) * 0.34 + (medium - 0.5) * 0.14, 0.0, 1.0)

    # Smooth painterly density falloff (rich near bezel, feathered inward)
    base_falloff = (1.0 - u_warped) ** 1.85

    # Oil-ink stipple & risograph tooth: fine granulation that opens into organic
    # speckles as the wash thins inward (like dry-brush / lithograph ink on cotton paper)
    stipple_thresh = np.clip(0.18 + 0.72 * (u_warped ** 1.15), 0.0, 0.96)
    granulation = np.clip((fine_grain * 0.65 + medium * 0.35 - stipple_thresh) * 2.6, 0.0, 1.0)

    # Combine dense wet-ink core near bezel + textured speckled bleed further in
    alpha = base_falloff * (0.58 + 0.42 * medium) + (1.0 - u_warped) ** 1.25 * granulation * 0.58

    # Subtle organic pigment pinholes/pores inside the wash for real print texture
    pores = np.where((fine_grain < 0.11) & (u_warped > 0.08), 0.66, 1.0).astype(np.float32)
    alpha = np.clip(alpha * pores, 0.0, 1.0)

    # Build Premultiplied ARGB32 mask image (white RGB * alpha, used only for alpha channel)
    a8 = np.clip(alpha * 255.0, 0, 255).astype(np.uint8)
    rgba = np.empty((bh, bw, 4), dtype=np.uint8)
    rgba[:, :, 0] = a8
    rgba[:, :, 1] = a8
    rgba[:, :, 2] = a8
    rgba[:, :, 3] = a8
    img = QImage(rgba.data, bw, bh, bw * 4, QImage.Format.Format_ARGB32_Premultiplied).copy()

    # 3. Paint irregular organic oil-ink droplets & micro-splatter blotches into the mask
    # Because these are painted into the alpha mask, they inherit the EXACT glowing
    # pigment hue of whichever color cloud drifts underneath them!
    py_rng = random.Random(seed + 7)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setPen(Qt.PenStyle.NoPen)

    n_blotches = int(260 * max(1.0, (bw + bh) / 1000.0))
    for _ in range(n_blotches):
        t_norm = py_rng.random()
        px, py, nx, ny = _perimeter_point(t_norm, float(bw), float(bh))
        dist_u = py_rng.random() ** 1.65
        dist = 3.0 + dist_u * (band * 1.12)
        cx = px + nx * dist + py_rng.uniform(-12.0, 12.0)
        cy = py + ny * dist + py_rng.uniform(-12.0, 12.0)
        if not (0 <= cx < bw and 0 <= cy < bh):
            continue
        fade = (1.0 - dist_u) ** 0.85
        r_main = py_rng.uniform(1.1, 3.6) * (0.65 + 0.55 * fade)

        # Paint a multi-lobe organic ink blotch (2-3 overlapping offset ellipses -> natural dab)
        p.save()
        p.translate(cx, cy)
        p.rotate(py_rng.uniform(0.0, 180.0))
        lobes = py_rng.randint(2, 3)
        for _l in range(lobes):
            ox = py_rng.uniform(-r_main * 0.45, r_main * 0.45)
            oy = py_rng.uniform(-r_main * 0.45, r_main * 0.45)
            rx = r_main * py_rng.uniform(0.65, 1.25)
            ry = r_main * py_rng.uniform(0.55, 1.15)
            grad = QRadialGradient(QPointF(ox, oy), max(rx, ry) * 1.35)
            a_core = int(min(255, py_rng.uniform(165, 245) * fade))
            a_mid = int(a_core * 0.58)
            grad.setColorAt(0.0, QColor(255, 255, 255, a_core))
            grad.setColorAt(0.62, QColor(255, 255, 255, a_mid))
            grad.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.setBrush(grad)
            p.drawEllipse(QPointF(ox, oy), rx * 1.35, ry * 1.35)
        p.restore()

        # Tiny ink micro-splatter satellites nearby
        for _s in range(py_rng.randint(1, 3)):
            ang = py_rng.uniform(0.0, math.tau)
            sd = r_main * py_rng.uniform(1.6, 3.8)
            sr = py_rng.uniform(0.55, 1.35)
            sa = int(min(255, py_rng.uniform(140, 230) * fade))
            p.setBrush(QColor(255, 255, 255, sa))
            p.drawEllipse(QPointF(cx + math.cos(ang) * sd, cy + math.sin(ang) * sd), sr, sr)

    p.end()
    return img


class ScreenGlowOverlay(QWidget):
    """Animated full-screen organic oil-ink aura with tactile speckled grain."""

    # Curated fine-art pigment palettes (deep, luminous, restrained)
    PALETTES: dict[str, list[str]] = {
        "listening": ["#FF6442", "#F49463", "#4F8EF7", "#E66A4E", "#6CA0FF"],
        "thinking": ["#3B6EF0", "#7658F6", "#F26444", "#2E9CE6", "#D9754E", "#5C6BF5"],
        "working": ["#3A7CF2", "#6C56F2", "#EB6345", "#2AA89B", "#5B95FA", "#9D6AF0"],
        "confirm": ["#E59514", "#F4B83E", "#D4701C", "#FFC852"],
        "done": ["#28B07B", "#3EC6A8", "#4F95F7", "#36C78A"],
        "error": ["#DC3454", "#F05D78", "#BF2A47", "#FF7388"],
    }

    # Drifting wet-ink clouds along perimeter: (start_t, speed, radius_fac, aspect, phase)
    CLOUD_SPECS: list[tuple[float, float, float, float, float]] = [
        (0.01, 0.0011, 0.29, 1.65, 0.2),
        (0.09, -0.0007, 0.24, 1.40, 1.3),
        (0.18, 0.0012, 0.32, 1.80, 2.4),
        (0.27, -0.0009, 0.25, 1.45, 3.6),
        (0.35, 0.0010, 0.30, 1.65, 4.8),
        (0.44, -0.0011, 0.26, 1.50, 0.7),
        (0.52, 0.0009, 0.33, 1.85, 1.9),
        (0.61, -0.0010, 0.27, 1.55, 3.1),
        (0.70, 0.0012, 0.30, 1.70, 4.3),
        (0.78, -0.0008, 0.24, 1.40, 5.5),
        (0.86, 0.0010, 0.29, 1.65, 1.0),
        (0.94, -0.0012, 0.26, 1.50, 2.7),
    ]

    # Half-resolution offscreen synthesis for smooth painterly grain & fast 50fps
    BUFFER_SCALE = 0.5

    def __init__(self, *, exclude_capture: bool = True) -> None:
        super().__init__(None)
        self._exclude_capture = exclude_capture
        self._enabled = True
        self._state = "idle"
        self._time = 0.0
        self._opacity = 0.0
        self._target_opacity = 0.0
        self._voice_level = 0.0
        self._smooth_voice = 0.0
        self._mask_cache: QImage | None = None
        self._buf_cache: QImage | None = None
        self._cache_size: tuple[int, int] = (0, 0)
        self._palettes: dict[str, list[str]] = {k: list(v) for k, v in self.PALETTES.items()}

        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._sync_geometry()

        self._timer = QTimer(self)
        self._timer.setInterval(20)  # smooth 50 fps
        self._timer.timeout.connect(self._tick)

        self._fade_timer = QTimer(self)
        self._fade_timer.setSingleShot(True)
        self._fade_timer.timeout.connect(lambda: self.set_state("idle"))

    def _sync_geometry(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            self.setGeometry(screen.geometry())

    def _ensure_buffers(self) -> tuple[QImage, QImage]:
        bw = max(64, int(self.width() * self.BUFFER_SCALE))
        bh = max(64, int(self.height() * self.BUFFER_SCALE))
        if self._mask_cache is None or self._cache_size != (bw, bh):
            self._mask_cache = _build_oil_ink_mask(bw, bh)
            self._buf_cache = QImage(bw, bh, QImage.Format.Format_ARGB32_Premultiplied)
            self._cache_size = (bw, bh)
        assert self._buf_cache is not None
        return self._buf_cache, self._mask_cache

    def _apply_win32_flags(self) -> None:
        hwnd = int(self.winId())
        make_click_through(hwnd)
        exclude_from_capture(hwnd, self._exclude_capture)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        if not enabled:
            self._target_opacity = 0.0
            self._opacity = 0.0
            self._timer.stop()
            self.hide()

    def set_capture_excluded(self, excluded: bool) -> None:
        self._exclude_capture = excluded
        if self.isVisible():
            exclude_from_capture(int(self.winId()), excluded)

    def set_theme(self, theme_id: str) -> None:
        theme = get_theme(theme_id)
        self._palettes["listening"] = list(theme.glow_listening)
        self._palettes["thinking"] = list(theme.glow_working)
        self._palettes["working"] = list(theme.glow_working)
        if self.isVisible():
            self.update()

    def set_voice_level(self, level: float) -> None:
        self._voice_level = max(0.0, min(1.0, float(level)))

    def set_state(self, state: str, *, auto_fade_ms: int | None = None) -> None:
        self._fade_timer.stop()
        if state == "idle" or not self._enabled:
            self._target_opacity = 0.0
            if not self._timer.isActive() and self._opacity > 0.01:
                self._timer.start()
            return

        self._state = state if state in self.PALETTES else "working"
        self._target_opacity = 1.0
        self._sync_geometry()
        if not self.isVisible():
            self.show()
            self._apply_win32_flags()
        if not self._timer.isActive():
            self._timer.start()
        if auto_fade_ms is not None and auto_fade_ms > 0:
            self._fade_timer.start(auto_fade_ms)

    def _tick(self) -> None:
        self._opacity += (self._target_opacity - self._opacity) * 0.11
        self._smooth_voice += (self._voice_level - self._smooth_voice) * 0.22
        step = 0.055 if self._state in ("working", "thinking") else 0.042
        self._time += step

        if self._target_opacity == 0.0 and self._opacity < 0.008:
            self._opacity = 0.0
            self._timer.stop()
            self.hide()
            return
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        if self._opacity <= 0.005:
            return
        w, h = self.width(), self.height()
        if w <= 4 or h <= 4:
            return

        buf, mask = self._ensure_buffers()
        bw, bh = float(buf.width()), float(buf.height())
        buf.fill(Qt.GlobalColor.transparent)

        palette = self._palettes.get(self._state, self._palettes["working"])
        breath = 0.5 + 0.5 * math.sin(self._time * 0.85)
        voice_boost = self._smooth_voice * 0.78 if self._state == "listening" else 0.0
        master = min(1.0, self._opacity * (0.84 + 0.16 * breath + voice_boost * 0.26))

        bp = QPainter(buf)
        bp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        bp.setPen(Qt.PenStyle.NoPen)

        # 1. Paint lush overlapping wet-ink color clouds along the perimeter
        min_dim = min(bw, bh)
        for idx, (t0, speed, r_fac, aspect, phase) in enumerate(self.CLOUD_SPECS):
            t_pos = (t0 + self._time * speed * 13.0) % 1.0
            px, py, nx, ny = _perimeter_point(t_pos, bw, bh)
            wobble = 0.5 + 0.5 * math.sin(self._time * 0.88 + phase)
            outset = min_dim * 0.035
            cx = px - nx * outset
            cy = py - ny * outset
            radius = min_dim * r_fac * (0.88 + 0.26 * wobble + 0.34 * voice_boost)

            col = QColor(palette[idx % len(palette)])
            grad = QRadialGradient(QPointF(0.0, 0.0), radius)
            peak = min(1.0, (0.68 + 0.20 * wobble + 0.20 * voice_boost) * master)
            for stop, mul in ((0.0, 1.0), (0.32, 0.78), (0.64, 0.38), (0.86, 0.12), (1.0, 0.0)):
                c = QColor(col)
                c.setAlpha(int(min(255.0, 255.0 * peak * mul)))
                grad.setColorAt(stop, c)

            bp.save()
            bp.translate(cx, cy)
            if abs(ny) > 0.5:
                bp.scale(aspect, 0.72)
            else:
                bp.scale(0.72, aspect)
            bp.setBrush(grad)
            bp.drawEllipse(QPointF(0.0, 0.0), radius, radius)
            bp.restore()

        # 2. Carve & texture the entire colored ink glow through the oil-ink speckle mask
        # Every blotch, stipple dot, and grain pore inherits the exact drifting pigment color!
        bp.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
        bp.drawImage(0, 0, mask)
        bp.end()

        # 3. Blit the textured oil-ink aura smoothly onto the full-screen overlay
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.drawImage(QRectF(0.0, 0.0, float(w), float(h)), buf)
        painter.end()
