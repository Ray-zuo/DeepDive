"""Fast in-process Windows window awareness and cached UI Automation (ctypes).

Provides two low-latency perception primitives on Windows with zero extra
dependencies:
1. Win32 window enumeration & direct window activation (< 5 ms), so the planner
   knows what windows are open and `open "<App>"` activates existing windows
   immediately instead of spawning duplicates or guessing names.
2. Cached foreground-window UI Automation (`IUIAutomation` with
   `CreateCacheRequest` + `TreeScope_Subtree`) on a dedicated MTA COM thread
   with a strict wall-clock timeout and slow-window backoff. Produces Freefall's
   native `ElementTable` (`#N` elements) so the model can act accurately via
   `press #N` / `type #N "..."` / `focus #N` and skip heavy screenshots when
   the UIA tree already gives complete control coverage.
"""
from __future__ import annotations

import concurrent.futures
import ctypes
import os
import re
import sys
import threading
import time
import uuid
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Callable

from .elements import ElementTable
from .types import DisplayGeometry, Frame

# ---------------------------------------------------------------------------
# UIA constants (matching Windows SDK UIAutomationClient.h & clients/windows)
# ---------------------------------------------------------------------------

CLSID_CUIAutomation = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
IID_IUIAutomation = "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}"

COINIT_MULTITHREADED = 0x0
CLSCTX_INPROC_SERVER = 0x1

TREE_SCOPE_ELEMENT = 0x1
TREE_SCOPE_CHILDREN = 0x2
TREE_SCOPE_SUBTREE = 0x7

UIA_PROCESS_ID_PROP = 30002
UIA_CONTROL_TYPE_PROP = 30003
UIA_NAME_PROP = 30005
UIA_IS_ENABLED_PROP = 30010
UIA_AUTOMATION_ID_PROP = 30011
UIA_HELP_TEXT_PROP = 30013
UIA_IS_PASSWORD_PROP = 30019
UIA_IS_OFFSCREEN_PROP = 30022
UIA_BOUNDING_RECTANGLE_PROP = 30001
UIA_VALUE_VALUE_PROP = 30045
UIA_VALUE_PATTERN_ID = 10002

CONTROL_TYPE_ROLE: dict[int, str] = {
    50000: "button",      # UIA_ButtonControlTypeId
    50002: "checkbox",    # UIA_CheckBoxControlTypeId
    50003: "combobox",    # UIA_ComboBoxControlTypeId
    50004: "field",       # UIA_EditControlTypeId
    50005: "link",        # UIA_HyperlinkControlTypeId
    50006: "image",       # UIA_ImageControlTypeId
    50007: "row",         # UIA_ListItemControlTypeId
    50011: "menuitem",    # UIA_MenuItemControlTypeId
    50013: "radio",       # UIA_RadioButtonControlTypeId
    50015: "slider",      # UIA_SliderControlTypeId
    50016: "slider",      # UIA_SpinnerControlTypeId
    50019: "tab",         # UIA_TabItemControlTypeId
    50020: "text",        # UIA_TextControlTypeId
    50024: "row",         # UIA_TreeItemControlTypeId
    50029: "cell",        # UIA_DataItemControlTypeId
    50030: "field",       # UIA_DocumentControlTypeId
    50031: "button",      # UIA_SplitButtonControlTypeId
    50032: "window",      # UIA_WindowControlTypeId
}

ACTIONABLE_ROLES = frozenset({
    "button", "checkbox", "combobox", "field", "link", "menuitem",
    "radio", "row", "cell", "slider", "tab",
})
VALUE_ROLES = frozenset({"field", "combobox", "slider"})

MAX_UIA_ELEMENTS = 45
MAX_UIA_NODES = 1200
MAX_UIA_DEPTH = 18
MAX_TEXT_LEN = 120
SLOW_WINDOW_BACKOFF_S = 8.0

# Minimal visual-query regex used by classic turbo mode (aggressively skips images).
_TURBO_VISUAL_TASK_RE = re.compile(
    r"(截图|截屏|屏幕|画面|颜色|图标|图片|照片|视频|看看|看一下|长什么样|是什么样|"
    r"screenshot|screen|color|colour|icon|image|picture|photo|video|look\s+at|visual|diagram|chart|graph)",
    re.I,
)

# Tasks that explicitly ask about visual appearance, drawing, games, or web visual browsing
# should always send a screenshot so the model never operates blind.
_VISUAL_TASK_RE = re.compile(
    r"(截图|截屏|屏幕|画面|颜色|图标|图片|照片|视频|看看|看一下|长什么样|是什么样|"
    r"画一|画个|画朵|涂鸦|小游戏|玩一下|玩十秒|网页|网站|页面|"
    r"screenshot|screen|color|colour|icon|image|picture|photo|video|look\s+at|visual|diagram|chart|graph|"
    r"draw\b|paint\b|sketch\b|game\b|play\b)",
    re.I,
)

# Browsers, canvases, games, and rich WebView apps often expose 30-60 UIA toolbar/tab
# elements while leaving the actual web content / canvas completely invisible to UIA.
# In "hybrid" mode, never skip screenshots on these foreground apps.
_VISUAL_FIRST_EXES = frozenset({
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "vivaldi.exe",
    "arc.exe",
    "mspaint.exe",
    "photoshop.exe",
    "figma.exe",
    "blender.exe",
    "gimp-2.10.exe",
    "krita.exe",
    "wechat.exe",
    "weixin.exe",
    "qq.exe",
    "discord.exe",
    "steam.exe",
    "steamwebhelper.exe",
})

# Common Chinese/English Windows app aliases for window matching and `open`.
WINDOWS_APP_ALIASES: dict[str, tuple[str, ...]] = {
    "wechat": ("微信", "wechat", "weixin"),
    "weixin": ("微信", "wechat", "weixin"),
    "微信": ("微信", "wechat", "weixin"),
    "qq": ("qq", "腾讯qq"),
    "tim": ("tim", "qq"),
    "feishu": ("飞书", "feishu", "lark"),
    "lark": ("飞书", "feishu", "lark"),
    "飞书": ("飞书", "feishu", "lark"),
    "dingtalk": ("钉钉", "dingtalk"),
    "钉钉": ("钉钉", "dingtalk"),
    "wecom": ("企业微信", "wxwork", "wecom"),
    "企业微信": ("企业微信", "wxwork", "wecom"),
    "chrome": ("google chrome", "chrome"),
    "google chrome": ("google chrome", "chrome"),
    "谷歌浏览器": ("google chrome", "chrome"),
    "edge": ("microsoft edge", "msedge", "edge"),
    "microsoft edge": ("microsoft edge", "msedge", "edge"),
    "浏览器": ("microsoft edge", "google chrome", "msedge", "chrome"),
    "browser": ("microsoft edge", "google chrome", "msedge", "chrome"),
    "firefox": ("mozilla firefox", "firefox"),
    "火狐": ("mozilla firefox", "firefox"),
    "vscode": ("visual studio code", "code"),
    "vs code": ("visual studio code", "code"),
    "visual studio code": ("visual studio code", "code"),
    "cursor": ("cursor",),
    "terminal": ("windows terminal", "windowsterminal", "wt"),
    "windows terminal": ("windows terminal", "windowsterminal", "wt"),
    "终端": ("windows terminal", "windowsterminal", "wt"),
    "notepad": ("记事本", "notepad"),
    "记事本": ("记事本", "notepad"),
    "calculator": ("计算器", "calculator", "calculatorapp", "calc"),
    "calc": ("计算器", "calculator", "calculatorapp", "calc"),
    "计算器": ("计算器", "calculator", "calculatorapp", "calc"),
    "paint": ("画图", "paint", "mspaint"),
    "画图": ("画图", "paint", "mspaint"),
    "explorer": ("文件资源管理器", "file explorer", "explorer"),
    "资源管理器": ("文件资源管理器", "file explorer", "explorer"),
    "文件资源管理器": ("文件资源管理器", "file explorer", "explorer"),
    "settings": ("设置", "settings", "systemsettings"),
    "设置": ("设置", "settings", "systemsettings"),
    "系统设置": ("设置", "settings", "systemsettings"),
    "wps": ("wps", "wps office", "et", "wpp"),
    "word": ("word", "winword", "microsoft word"),
    "excel": ("excel", "microsoft excel"),
    "powerpoint": ("powerpoint", "powerpnt", "ppt"),
    "ppt": ("powerpoint", "powerpnt", "ppt"),
    "netease": ("网易云音乐", "cloudmusic"),
    "网易云音乐": ("网易云音乐", "cloudmusic"),
    "网易云": ("网易云音乐", "cloudmusic"),
    "spotify": ("spotify",),
    "bilibili": ("哔哩哔哩", "bilibili"),
    "哔哩哔哩": ("哔哩哔哩", "bilibili"),
    "b站": ("哔哩哔哩", "bilibili"),
    "telegram": ("telegram",),
    "discord": ("discord",),
    "steam": ("steam",),
    "obs": ("obs studio", "obs64", "obs"),
}

_SKIP_WINDOW_EXES = frozenset({
    "textinputhost.exe",
    "applicationframehost.exe",
    "shellexperiencehost.exe",
    "searchhost.exe",
    "startmenuexperiencehost.exe",
    "lockapp.exe",
})


def role_for_control_type(control_type: int) -> str:
    return CONTROL_TYPE_ROLE.get(control_type, "group")


def expand_app_queries(query: str, extra_aliases: dict[str, tuple[str, ...]] | None = None) -> tuple[str, ...]:
    low = query.strip().lower()
    if not low:
        return ()
    out: list[str] = []
    for table in (extra_aliases or {}, WINDOWS_APP_ALIASES):
        if low in table:
            for item in table[low]:
                v = item.lower()
                if v not in out:
                    out.append(v)
    if low not in out:
        out.append(low)
    return tuple(out)


def _clean_text(text: str | None, limit: int = MAX_TEXT_LEN) -> str | None:
    if not text:
        return None
    s = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    return s[:limit] or None


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    pid: int
    exe: str
    title: str
    rect: tuple[int, int, int, int]  # (x, y, w, h) physical screen pixels
    minimized: bool = False
    foreground: bool = False

    @property
    def exe_stem(self) -> str:
        return self.exe[:-4].lower() if self.exe.lower().endswith(".exe") else self.exe.lower()

    def label(self) -> str:
        name = self.title or self.exe or f"hwnd:{self.hwnd}"
        if self.exe and self.exe_stem not in name.lower():
            return f"{name} ({self.exe})"
        return name


@dataclass(frozen=True)
class RawUIANode:
    """Platform-neutral node produced by COM walk; pure conversion is testable anywhere."""

    control_type: int
    name: str
    automation_id: str
    help_text: str
    value: str
    enabled: bool
    is_password: bool
    is_offscreen: bool
    rect: tuple[int, int, int, int]  # physical screen pixels (x, y, w, h)


def map_rect_to_frame(
    rect: tuple[int, int, int, int],
    display: DisplayGeometry | None,
    frame_w: int,
    frame_h: int,
) -> tuple[int, int, int, int] | None:
    """Map physical screen rect (x, y, w, h) to frame pixels; None if centre is outside."""
    x, y, w, h = rect
    if w <= 0 or h <= 0 or frame_w <= 0 or frame_h <= 0:
        return None
    if display is not None and display.width_pt > 0 and display.height_pt > 0:
        ox, oy = float(display.x), float(display.y)
        dw, dh = float(display.width_pt), float(display.height_pt)
    else:
        ox, oy, dw, dh = 0.0, 0.0, float(frame_w), float(frame_h)
    sx = frame_w / dw
    sy = frame_h / dh
    fx = round((x - ox) * sx)
    fy = round((y - oy) * sy)
    fw = max(1, round(w * sx))
    fh = max(1, round(h * sy))
    cx = fx + fw // 2
    cy = fy + fh // 2
    if not (0 <= cx < frame_w and 0 <= cy < frame_h):
        return None
    return fx, fy, fw, fh


def build_element_table(
    nodes: list[RawUIANode],
    *,
    table_id: str,
    frame_seq: int,
    frame_w: int,
    frame_h: int,
    display: DisplayGeometry | None,
    hwnd: int = 0,
    max_elements: int = MAX_UIA_ELEMENTS,
) -> ElementTable:
    """Convert raw UIA nodes into a prioritized, privacy-safe `ElementTable`."""
    actionable: list[dict[str, Any]] = []
    informative: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str | None, int, int]] = set()

    for node in nodes:
        if node.is_password or node.is_offscreen:
            continue
        role = role_for_control_type(node.control_type)
        if role in ("window", "group"):
            continue
        mapped = map_rect_to_frame(node.rect, display, frame_w, frame_h)
        if mapped is None:
            continue
        fx, fy, fw, fh = mapped
        # Ignore giant container overlays that cover almost the entire display.
        if fw >= frame_w * 0.95 and fh >= frame_h * 0.95 and role not in ("field",):
            continue
        name = _clean_text(node.name)
        aid = _clean_text(node.automation_id, 64)
        help_t = _clean_text(node.help_text, 80)
        val = _clean_text(node.value, 80) if role in VALUE_ROLES else None

        is_act = role in ACTIONABLE_ROLES
        if not is_act and not (name or val):
            continue
        if is_act and not (name or aid or help_t or val) and role not in ("field", "checkbox", "radio", "slider"):
            continue

        # Deduplicate overlapping elements with identical role/label at nearly identical centres.
        dedup = (role, name or aid, (fx + fw // 2) // 6, (fy + fh // 2) // 6)
        if dedup in seen_keys:
            continue
        seen_keys.add(dedup)

        el: dict[str, Any] = {
            "role": role,
            "x": fx,
            "y": fy,
            "w": fw,
            "h": fh,
            "_screen_rect": node.rect,
            "_hwnd": hwnd,
        }
        if name:
            el["title"] = name
        if help_t and help_t != name:
            el["label"] = help_t
        if aid and aid != name:
            el["id"] = aid
        if val and val != name:
            el["value"] = val
        if not node.enabled:
            el["enabled"] = False

        if is_act:
            actionable.append(el)
        else:
            informative.append(el)

    # Enabled actionable elements first, then disabled actionable, then labeled static text.
    actionable.sort(key=lambda e: (e.get("enabled") is False,))
    ordered = actionable + informative
    truncated = len(ordered) > max_elements
    selected = ordered[:max_elements]
    elements = {idx + 1: el for idx, el in enumerate(selected)}
    return ElementTable(
        table=table_id,
        frame_seq=frame_seq,
        width=frame_w,
        height=frame_h,
        elements=elements,
        truncated=truncated,
    )


def table_actionable_count(table: ElementTable | None) -> int:
    if table is None:
        return 0
    return sum(
        1
        for el in table.elements.values()
        if el.get("role") in ACTIONABLE_ROLES and el.get("enabled", True) is not False
    )


def should_skip_image(
    *,
    perception: str,
    task: str,
    table: ElementTable | None,
    windows: list[WindowInfo],
    turn: int,
    consecutive_text_turns: int,
    had_error_or_reject: bool,
    has_extra_images: bool,
    aggressive_skip_image: bool = False,
) -> bool:
    """Decide whether this turn can safely run on fast text-only UIA + window state.

    Modes:
    - "vision": never skip the screenshot (classic behavior, still gets window/UIA hints).
    - "hybrid": skip screenshot when UIA coverage is strong or Turn 1 only needs to
      switch/open a listed window, with periodic visual ground-truth refreshes and
      instant fallback on errors or visual queries. When `aggressive_skip_image=True`
      (classic turbo mode), also skips screenshots on browser windows whenever UIA
      has >= 6 actionable elements.
    - "uia": aggressive UIA-first; skips screenshot whenever >= 4 actionable elements
      exist and there were no errors/inspect requests.
    """
    mode = (perception or "vision").lower()
    if mode == "vision":
        return False
    if has_extra_images or had_error_or_reject:
        return False
    vis_re = _TURBO_VISUAL_TASK_RE if aggressive_skip_image else _VISUAL_TASK_RE
    if vis_re.search(task):
        return False

    max_streak = 2 if mode == "hybrid" else 4
    if consecutive_text_turns >= max_streak:
        return False

    act_count = table_actionable_count(table)
    if mode == "uia":
        return act_count >= 4

    # Hybrid mode:
    # 1. Turn 1 app-launch/switch fast path: if the user asks to open/switch to an app
    #    and we already have the open-windows list, let the planner emit `open "..."`
    #    in ~0.6s without uploading a full screenshot of the previous desktop.
    if turn == 1 and windows and re.match(r"^\s*(?:帮我|请|麻烦|你)?\s*(?:打开|启动|切到|切换到|open\s+|launch\s+)", task, re.I):
        return True
    # 2. In standard hybrid mode, never skip screenshots when the active foreground app
    #    is a browser, canvas, or rich WebView app whose main content is invisible to UIA.
    if not aggressive_skip_image:
        fg = next((w for w in windows if w.foreground), None)
        if fg is not None and fg.exe.lower() in _VISUAL_FIRST_EXES:
            return False
    # 3. Strong UIA coverage on the foreground window (>= 6 actionable controls).
    if act_count >= 6:
        return True
    return False


def annotate_frame_with_elements(
    frame: Frame,
    table: ElementTable | None,
    *,
    max_tags: int = 45,
    jpeg_quality: int = 78,
) -> Frame:
    """Draw lightweight Set-of-Mark `#N` badges onto a copy of `frame` (~15 ms).

    Gives vision models direct visual grounding for every `#N` accessibility element
    without mutating the original Frame or screen display.
    """
    if table is None or len(table) == 0 or not frame.jpeg:
        return frame
    try:
        import io
        from PIL import Image, ImageDraw, ImageFont

        img = Image.open(io.BytesIO(frame.jpeg)).convert("RGB")
        draw = ImageDraw.Draw(img, "RGBA")
        w, h = img.size
        font = ImageFont.load_default()

        placed_tags: list[tuple[int, int, int, int]] = []
        drawn = 0
        for eid, el in table.elements.items():
            if drawn >= max_tags:
                break
            role = str(el.get("role") or "")
            if role not in ACTIONABLE_ROLES:
                continue
            if el.get("enabled") is False:
                continue
            ex, ey = int(el.get("x", 0)), int(el.get("y", 0))
            ew, eh = int(el.get("w", 0)), int(el.get("h", 0))
            if ew <= 4 or eh <= 4:
                continue
            x1 = max(0, min(w - 1, ex))
            y1 = max(0, min(h - 1, ey))
            x2 = max(x1 + 1, min(w - 1, ex + ew))
            y2 = max(y1 + 1, min(h - 1, ey + eh))

            tag = f"#{eid}"
            tb = draw.textbbox((0, 0), tag, font=font)
            tw = max(14, (tb[2] - tb[0]) + 6)
            th = max(12, (tb[3] - tb[1]) + 4)
            tx = max(0, min(w - tw - 1, x1))
            ty = max(0, y1 - th) if y1 >= th else min(h - th - 1, y1)
            trect = (tx, ty, tx + tw, ty + th)
            if any(
                not (trect[2] <= px1 or trect[0] >= px2 or trect[3] <= py1 or trect[1] >= py2)
                for (px1, py1, px2, py2) in placed_tags
            ):
                continue
            placed_tags.append(trect)
            # Crisp coral-orange outline + dark pill tag with white #N text
            draw.rectangle((x1, y1, x2, y2), outline=(255, 107, 74, 185), width=1)
            draw.rectangle(trect, fill=(22, 24, 34, 215), outline=(255, 107, 74, 235), width=1)
            draw.text((tx + 3, ty + 1), tag, fill=(255, 255, 255, 255), font=font)
            drawn += 1

        if drawn == 0:
            return frame
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=max(60, min(92, int(jpeg_quality))))
        meta = dict(frame.meta)
        meta["som_tags"] = drawn
        return Frame(
            seq=frame.seq,
            t=frame.t,
            jpeg=buf.getvalue(),
            width=frame.width,
            height=frame.height,
            display=frame.display,
            changed=frame.changed,
            diff=frame.diff,
            meta=meta,
        )
    except Exception:
        return frame


def match_window(
    query: str,
    windows: list[WindowInfo],
    extra_aliases: dict[str, tuple[str, ...]] | None = None,
) -> WindowInfo | None:
    """Find the best matching open window for an app name or title query."""
    queries = expand_app_queries(query, extra_aliases=extra_aliases)
    if not queries:
        return None

    # Pass 1: exact exe stem or exact title match.
    for q in queries:
        for w in windows:
            if w.exe_stem == q or w.title.strip().lower() == q:
                return w
    # Pass 2: title starts with query or exe stem contains query.
    for q in queries:
        for w in windows:
            tl = w.title.strip().lower()
            if tl.startswith(q) or (len(q) >= 2 and q in w.exe_stem):
                return w
    # Pass 3: substring match in title.
    for q in queries:
        if len(q) < 2:
            continue
        for w in windows:
            if q in w.title.lower():
                return w
    return None


def format_window_context(
    windows: list[WindowInfo],
    foreground: WindowInfo | None,
    *,
    limit: int = 10,
) -> list[str]:
    """Compact window context lines for the planner prompt."""
    lines: list[str] = []
    if foreground is not None:
        x, y, w, h = foreground.rect
        lines.append(f"Foreground window: {foreground.label()} [{x},{y} {w}x{h}]")
    if windows:
        parts = []
        for win in windows[:limit]:
            tag = " [active]" if win.foreground else (" [minimized]" if win.minimized else "")
            parts.append(f"{win.label()}{tag}")
        lines.append("Open windows: " + "; ".join(parts))
    return lines


# ---------------------------------------------------------------------------
# Win32 live window queries & activation (Windows only)
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    _oleaut32 = ctypes.WinDLL("oleaut32", use_last_error=True)
    try:
        _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    except OSError:
        _dwmapi = None

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    _user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsWindow.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = wintypes.LONG
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.BringWindowToTop.argtypes = [wintypes.HWND]
    _user32.BringWindowToTop.restype = wintypes.BOOL
    _user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    _user32.AttachThreadInput.restype = wintypes.BOOL
    _user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
    _user32.AllowSetForegroundWindow.restype = wintypes.BOOL

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GetCurrentThreadId.argtypes = []
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    _oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
    _oleaut32.SysFreeString.restype = None

    if _dwmapi is not None:
        _dwmapi.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD
        ]
        _dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

    GWL_EXSTYLE = -20
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_NOACTIVATE = 0x08000000
    DWMWA_CLOAKED = 14
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    SW_RESTORE = 9
    SW_SHOW = 5
    ASFW_ANY = 0xFFFFFFFF


def _pid_exe_name(pid: int) -> str:
    if sys.platform != "win32" or pid <= 0:
        return ""
    h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        size = wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(size.value)
        if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
    finally:
        _kernel32.CloseHandle(h)
    return ""


def _is_cloaked(hwnd: int) -> bool:
    if sys.platform != "win32" or _dwmapi is None:
        return False
    cloaked = wintypes.DWORD(0)
    hr = _dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    return hr == 0 and cloaked.value != 0


def _window_info(hwnd: int, fg_hwnd: int = 0, pid_cache: dict[int, str] | None = None) -> WindowInfo | None:
    if sys.platform != "win32" or not hwnd:
        return None
    length = _user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return None
    buf = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buf, length + 1)
    title = _clean_text(buf.value, 90)
    if not title:
        return None
    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    pid_i = int(pid.value)
    if pid_cache is not None and pid_i in pid_cache:
        exe = pid_cache[pid_i]
    else:
        exe = _pid_exe_name(pid_i)
        if pid_cache is not None:
            pid_cache[pid_i] = exe
    rect = wintypes.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(rect))
    minimized = bool(_user32.IsIconic(hwnd))
    return WindowInfo(
        hwnd=int(hwnd),
        pid=pid_i,
        exe=exe,
        title=title,
        rect=(rect.left, rect.top, max(0, rect.right - rect.left), max(0, rect.bottom - rect.top)),
        minimized=minimized,
        foreground=(int(hwnd) == int(fg_hwnd)),
    )


def foreground_hwnd() -> int:
    if sys.platform != "win32":
        return 0
    return int(_user32.GetForegroundWindow() or 0)


def window_pid(hwnd: int) -> int:
    if sys.platform != "win32" or not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
    return int(pid.value)


def is_own_window(hwnd: int, own_pid: int | None = None) -> bool:
    if sys.platform != "win32" or not hwnd:
        return False
    target_pid = os.getpid() if own_pid is None else int(own_pid)
    return window_pid(hwnd) == target_pid


def is_usable_external_window(hwnd: int, exclude_pids: set[int] | None = None) -> bool:
    """Return True if `hwnd` is a visible, non-cloaked, non-minimized external app window."""
    if sys.platform != "win32" or not hwnd:
        return False
    if not _user32.IsWindow(int(hwnd)) or not _user32.IsWindowVisible(int(hwnd)):
        return False
    if _user32.IsIconic(int(hwnd)) or _is_cloaked(int(hwnd)):
        return False
    excl = set(exclude_pids or ())
    excl.add(os.getpid())
    pid = window_pid(hwnd)
    if pid <= 0 or pid in excl:
        return False
    exstyle = _user32.GetWindowLongW(int(hwnd), GWL_EXSTYLE)
    if exstyle & WS_EX_TOOLWINDOW:
        return False
    exe = _pid_exe_name(pid).lower()
    if exe in _SKIP_WINDOW_EXES:
        return False
    rect = wintypes.RECT()
    if _user32.GetWindowRect(int(hwnd), ctypes.byref(rect)):
        if (rect.right - rect.left) < 40 or (rect.bottom - rect.top) < 30:
            return False
    return True


def yield_focus_to_previous_window(
    preferred_hwnd: int = 0,
    *,
    exclude_pids: set[int] | None = None,
) -> int:
    """Release focus from DeepDive and activate `preferred_hwnd` (or topmost external window)."""
    if sys.platform != "win32":
        return 0
    excl = set(exclude_pids or ())
    excl.add(os.getpid())
    if preferred_hwnd and is_usable_external_window(preferred_hwnd, exclude_pids=excl):
        if activate_window(int(preferred_hwnd)):
            return int(preferred_hwnd)
    windows = list_visible_windows(exclude_pids=excl, limit=16)
    target = next((w for w in windows if not w.minimized), None)
    if target is None and windows:
        target = windows[0]
    if target is not None and activate_window(target.hwnd):
        return int(target.hwnd)
    return 0


def own_windows_covering_point(x: float, y: float, own_pid: int | None = None) -> list[int]:
    """Return visible non-click-through top-level HWNDs of our own process covering `(x, y)`."""
    if sys.platform != "win32":
        return []
    target_pid = os.getpid() if own_pid is None else int(own_pid)
    px, py = int(round(x)), int(round(y))
    hits: list[int] = []

    def cb(hwnd, _lparam):
        if not _user32.IsWindowVisible(hwnd) or _user32.IsIconic(hwnd):
            return True
        if window_pid(hwnd) != target_pid:
            return True
        exstyle = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if exstyle & WS_EX_TRANSPARENT:
            return True
        rect = wintypes.RECT()
        if _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            if rect.left <= px < rect.right and rect.top <= py < rect.bottom:
                hits.append(int(hwnd))
        return True

    _user32.EnumWindows(WNDENUMPROC(cb), 0)
    return hits


def foreground_window_info(exclude_pids: set[int] | None = None) -> WindowInfo | None:
    if sys.platform != "win32":
        return None
    fg = foreground_hwnd()
    if not fg:
        return None
    info = _window_info(fg, fg_hwnd=fg)
    if info is None:
        return None
    if exclude_pids and info.pid in exclude_pids:
        return None
    return info


def list_visible_windows(
    *,
    exclude_pids: set[int] | None = None,
    limit: int = 16,
) -> list[WindowInfo]:
    """Enumerate visible top-level desktop windows in Z-order (< 3 ms)."""
    if sys.platform != "win32":
        return []
    excl = set(exclude_pids or ())
    excl.add(os.getpid())
    fg = foreground_hwnd()
    pid_cache: dict[int, str] = {}
    out: list[WindowInfo] = []

    def cb(hwnd, _lparam):
        if len(out) >= limit:
            return False
        if not _user32.IsWindowVisible(hwnd):
            return True
        exstyle = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if exstyle & WS_EX_TOOLWINDOW:
            return True
        if _is_cloaked(hwnd):
            return True
        info = _window_info(hwnd, fg_hwnd=fg, pid_cache=pid_cache)
        if info is None or info.pid in excl:
            return True
        if info.exe.lower() in _SKIP_WINDOW_EXES:
            return True
        if not info.minimized and (info.rect[2] < 40 or info.rect[3] < 30):
            return True
        out.append(info)
        return True

    _user32.EnumWindows(WNDENUMPROC(cb), 0)
    return out


def activate_window(hwnd: int) -> bool:
    """Restore (if minimized) and reliably bring `hwnd` to the foreground."""
    if sys.platform != "win32" or not hwnd:
        return False
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, SW_RESTORE)
    else:
        _user32.ShowWindow(hwnd, SW_SHOW)
    _user32.AllowSetForegroundWindow(ASFW_ANY)
    if _user32.SetForegroundWindow(hwnd):
        return True
    # Focus-stealing workaround: briefly attach to the current foreground thread.
    fg = foreground_hwnd()
    cur_tid = _kernel32.GetCurrentThreadId()
    fg_tid = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
    target_tid = _user32.GetWindowThreadProcessId(hwnd, None)
    attached_fg = False
    attached_target = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(_user32.AttachThreadInput(fg_tid, cur_tid, True))
        if target_tid and target_tid != cur_tid and target_tid != fg_tid:
            attached_target = bool(_user32.AttachThreadInput(target_tid, cur_tid, True))
        _user32.BringWindowToTop(hwnd)
        ok = bool(_user32.SetForegroundWindow(hwnd))
        return ok or foreground_hwnd() == hwnd
    finally:
        if attached_target:
            _user32.AttachThreadInput(target_tid, cur_tid, False)
        if attached_fg:
            _user32.AttachThreadInput(fg_tid, cur_tid, False)


def activate_app_window(
    query: str,
    *,
    exclude_pids: set[int] | None = None,
    extra_aliases: dict[str, tuple[str, ...]] | None = None,
) -> WindowInfo | None:
    """If an open window matches `query`, bring it to front and return it."""
    windows = list_visible_windows(exclude_pids=exclude_pids, limit=40)
    win = match_window(query, windows, extra_aliases=extra_aliases)
    if win is None:
        return None
    if activate_window(win.hwnd):
        return win
    return None


# ---------------------------------------------------------------------------
# Fast cached UI Automation reader via direct COM vtables (Windows only)
# ---------------------------------------------------------------------------


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, text: str) -> "_GUID":
        return cls.from_buffer_copy(uuid.UUID(text).bytes_le)


def _vtbl_fn(ptr: int, index: int, restype, *argtypes):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn_addr = vtbl[index]
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(fn_addr)


def _com_release(ptr: int | None) -> None:
    if ptr:
        try:
            _vtbl_fn(ptr, 2, wintypes.ULONG)(ptr)
        except Exception:
            pass


def _read_bstr(ptr: int, vtable_idx: int) -> str:
    bstr = ctypes.c_void_p()
    hr = _vtbl_fn(ptr, vtable_idx, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(ptr, ctypes.byref(bstr))
    if hr != 0 or not bstr.value:
        return ""
    try:
        return ctypes.wstring_at(bstr.value)
    finally:
        _oleaut32.SysFreeString(bstr)


class _UIAWorker:
    """Single-threaded MTA COM worker that runs cached UIA subtree reads."""

    def __init__(self) -> None:
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="freefall-uia")
        self._uia_ptr: int = 0
        self._cache_req_ptr: int = 0
        self._init_error: str | None = None
        self._initialized = False

    def _ensure_init(self) -> bool:
        if self._initialized:
            return self._uia_ptr != 0 and self._cache_req_ptr != 0
        self._initialized = True
        if sys.platform != "win32":
            self._init_error = "Windows only"
            return False
        try:
            _ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
            clsid = _GUID.from_str(CLSID_CUIAutomation)
            iid = _GUID.from_str(IID_IUIAutomation)
            uia = ctypes.c_void_p()
            hr = _ole32.CoCreateInstance(
                ctypes.byref(clsid), None, CLSCTX_INPROC_SERVER, ctypes.byref(iid), ctypes.byref(uia)
            )
            if hr != 0 or not uia.value:
                self._init_error = f"CoCreateInstance failed ({hr:#x})"
                return False
            self._uia_ptr = int(uia.value)

            # CreateCacheRequest (IUIAutomation vtable 20)
            req = ctypes.c_void_p()
            hr = _vtbl_fn(self._uia_ptr, 20, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
                self._uia_ptr, ctypes.byref(req)
            )
            if hr != 0 or not req.value:
                self._init_error = f"CreateCacheRequest failed ({hr:#x})"
                return False
            req_ptr = int(req.value)

            # AddProperty (IUIAutomationCacheRequest vtable 3)
            add_prop = _vtbl_fn(req_ptr, 3, ctypes.c_long, ctypes.c_int)
            for prop_id in (
                UIA_CONTROL_TYPE_PROP,
                UIA_NAME_PROP,
                UIA_AUTOMATION_ID_PROP,
                UIA_HELP_TEXT_PROP,
                UIA_IS_ENABLED_PROP,
                UIA_IS_PASSWORD_PROP,
                UIA_IS_OFFSCREEN_PROP,
                UIA_BOUNDING_RECTANGLE_PROP,
            ):
                add_prop(req_ptr, prop_id)

            # AddPattern ValuePattern (vtable 4) & Value property so fields report text without extra IPC
            _vtbl_fn(req_ptr, 4, ctypes.c_long, ctypes.c_int)(req_ptr, UIA_VALUE_PATTERN_ID)
            add_prop(req_ptr, UIA_VALUE_VALUE_PROP)

            # put_TreeScope = TreeScope_Subtree (vtable 7)
            _vtbl_fn(req_ptr, 7, ctypes.c_long, ctypes.c_int)(req_ptr, TREE_SCOPE_SUBTREE)

            # ControlViewCondition (IUIAutomation vtable 18) -> put_TreeFilter (vtable 9)
            cond = ctypes.c_void_p()
            hr = _vtbl_fn(self._uia_ptr, 18, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
                self._uia_ptr, ctypes.byref(cond)
            )
            if hr == 0 and cond.value:
                _vtbl_fn(req_ptr, 9, ctypes.c_long, ctypes.c_void_p)(req_ptr, cond)
                _com_release(int(cond.value))

            self._cache_req_ptr = req_ptr
            return True
        except Exception as exc:
            self._init_error = str(exc)
            return False

    def _read_nodes_sync(self, hwnd: int, max_nodes: int, max_depth: int, deadline: float) -> list[RawUIANode]:
        if not self._ensure_init():
            return []
        root = ctypes.c_void_p()
        # ElementFromHandleBuildCache (IUIAutomation vtable 10)
        hr = _vtbl_fn(
            self._uia_ptr, 10, ctypes.c_long,
            wintypes.HWND, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        )(self._uia_ptr, hwnd, self._cache_req_ptr, ctypes.byref(root))
        if hr != 0 or not root.value:
            return []

        nodes: list[RawUIANode] = []
        visited = 0

        def walk(el_ptr: int, depth: int) -> None:
            nonlocal visited
            if visited >= max_nodes or depth > max_depth or time.perf_counter() >= deadline:
                return
            visited += 1

            is_pw = wintypes.BOOL(0)
            _vtbl_fn(el_ptr, 67, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(el_ptr, ctypes.byref(is_pw))
            if is_pw.value:
                # Never read password fields or walk inside them.
                return

            is_off = wintypes.BOOL(0)
            _vtbl_fn(el_ptr, 70, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(el_ptr, ctypes.byref(is_off))

            ctrl = ctypes.c_int(0)
            _vtbl_fn(el_ptr, 53, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(el_ptr, ctypes.byref(ctrl))
            ctrl_id = int(ctrl.value)
            role = role_for_control_type(ctrl_id)

            rect = wintypes.RECT()
            _vtbl_fn(el_ptr, 75, ctypes.c_long, ctypes.POINTER(wintypes.RECT))(el_ptr, ctypes.byref(rect))
            rw = rect.right - rect.left
            rh = rect.bottom - rect.top

            if not is_off.value and rw > 0 and rh > 0 and role not in ("window", "group"):
                enabled = wintypes.BOOL(1)
                _vtbl_fn(el_ptr, 60, ctypes.c_long, ctypes.POINTER(wintypes.BOOL))(el_ptr, ctypes.byref(enabled))
                name = _read_bstr(el_ptr, 55)
                aid = _read_bstr(el_ptr, 61)
                help_t = _read_bstr(el_ptr, 63)
                value = ""
                if role in VALUE_ROLES:
                    vp = ctypes.c_void_p()
                    # GetCachedPattern (vtable 17)
                    hr_p = _vtbl_fn(el_ptr, 17, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                        el_ptr, UIA_VALUE_PATTERN_ID, ctypes.byref(vp)
                    )
                    if hr_p == 0 and vp.value:
                        try:
                            value = _read_bstr(int(vp.value), 6)  # CachedValue
                        finally:
                            _com_release(int(vp.value))
                nodes.append(
                    RawUIANode(
                        control_type=ctrl_id,
                        name=name,
                        automation_id=aid,
                        help_text=help_t,
                        value=value,
                        enabled=bool(enabled.value),
                        is_password=False,
                        is_offscreen=False,
                        rect=(rect.left, rect.top, rw, rh),
                    )
                )

            if depth >= max_depth or visited >= max_nodes or time.perf_counter() >= deadline:
                return

            arr = ctypes.c_void_p()
            # GetCachedChildren (vtable 19)
            hr_c = _vtbl_fn(el_ptr, 19, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(el_ptr, ctypes.byref(arr))
            if hr_c != 0 or not arr.value:
                return
            arr_ptr = int(arr.value)
            try:
                length = ctypes.c_int(0)
                _vtbl_fn(arr_ptr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(arr_ptr, ctypes.byref(length))
                get_el = _vtbl_fn(arr_ptr, 4, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))
                for i in range(int(length.value)):
                    if visited >= max_nodes or time.perf_counter() >= deadline:
                        break
                    child = ctypes.c_void_p()
                    if get_el(arr_ptr, i, ctypes.byref(child)) == 0 and child.value:
                        child_ptr = int(child.value)
                        try:
                            walk(child_ptr, depth + 1)
                        finally:
                            _com_release(child_ptr)
            finally:
                _com_release(arr_ptr)

        root_ptr = int(root.value)
        try:
            walk(root_ptr, 0)
        finally:
            _com_release(root_ptr)
        return nodes

    def read_hwnd(
        self,
        hwnd: int,
        *,
        max_nodes: int = MAX_UIA_NODES,
        max_depth: int = MAX_UIA_DEPTH,
        timeout_s: float = 0.22,
    ) -> tuple[list[RawUIANode], bool]:
        """Return `(nodes, timed_out)`. Never raises."""
        deadline = time.perf_counter() + timeout_s
        fut = self._executor.submit(self._read_nodes_sync, hwnd, max_nodes, max_depth, deadline)
        try:
            return fut.result(timeout=timeout_s + 0.04), False
        except concurrent.futures.TimeoutError:
            return [], True
        except Exception:
            return [], False

    def close(self) -> None:
        def _cleanup() -> None:
            _com_release(self._cache_req_ptr)
            _com_release(self._uia_ptr)
            self._cache_req_ptr = 0
            self._uia_ptr = 0

        try:
            self._executor.submit(_cleanup).result(timeout=0.5)
        except Exception:
            pass
        self._executor.shutdown(wait=False)


class WindowsPerception:
    """Stateful Windows window + cached UIA perception helper for Brain turns."""

    def __init__(self, *, exclude_pids: set[int] | None = None, uia_timeout_s: float = 0.22) -> None:
        self.exclude_pids = set(exclude_pids or ())
        self.exclude_pids.add(os.getpid())
        self.uia_timeout_s = uia_timeout_s
        self._worker = _UIAWorker() if sys.platform == "win32" else None
        self._slow_until: dict[int, float] = {}
        self._table_seq = 0
        self._lock = threading.Lock()
        self.last_table: ElementTable | None = None
        self.last_windows: list[WindowInfo] = []
        self.last_foreground: WindowInfo | None = None
        self.last_uia_ms: float = 0.0

    def snapshot_windows(self) -> tuple[WindowInfo | None, list[WindowInfo]]:
        windows = list_visible_windows(exclude_pids=self.exclude_pids, limit=14)
        fg = next((w for w in windows if w.foreground), None)
        if fg is None:
            fg = foreground_window_info(exclude_pids=self.exclude_pids)
        if fg is None and windows:
            # Foreground currently belongs to an excluded window (e.g. DeepDive itself):
            # fall back to the topmost non-minimized external window so UIA stays useful.
            fg = next((w for w in windows if not w.minimized), windows[0])
        self.last_foreground = fg
        self.last_windows = windows
        return fg, windows

    def frontmost_name(self) -> str | None:
        fg = foreground_window_info(exclude_pids=self.exclude_pids)
        if fg is None:
            return None
        return fg.title or fg.exe_stem or None

    def read_turn_state(self, frame: Frame) -> tuple[ElementTable | None, list[str], list[WindowInfo], float]:
        """Read open windows + foreground UIA element table for `frame`.

        Returns `(element_table, window_context_lines, windows, uia_ms)`.
        """
        t0 = time.perf_counter()
        fg, windows = self.snapshot_windows()
        win_lines = format_window_context(windows, fg)
        table: ElementTable | None = None

        if self._worker is not None and fg is not None and fg.hwnd and not fg.minimized:
            now = time.monotonic()
            if now >= self._slow_until.get(fg.hwnd, 0.0):
                nodes, timed_out = self._worker.read_hwnd(fg.hwnd, timeout_s=self.uia_timeout_s)
                if timed_out:
                    self._slow_until[fg.hwnd] = now + SLOW_WINDOW_BACKOFF_S
                elif nodes:
                    with self._lock:
                        self._table_seq += 1
                        tid = f"win-{self._table_seq}"
                    table = build_element_table(
                        nodes,
                        table_id=tid,
                        frame_seq=frame.seq,
                        frame_w=frame.width,
                        frame_h=frame.height,
                        display=frame.display,
                        hwnd=fg.hwnd,
                    )
                    if len(table) == 0:
                        table = None

        ms = round((time.perf_counter() - t0) * 1000, 1)
        self.last_table = table
        self.last_uia_ms = ms
        return table, win_lines, windows, ms

    def close(self) -> None:
        if self._worker is not None:
            self._worker.close()
            self._worker = None
