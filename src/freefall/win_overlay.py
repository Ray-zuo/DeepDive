"""Skydive-style temporary floating on-screen text boxes (PySide6 + local IPC bridge).

Provides:
- Pure state/geometry/color helpers (`OverlayState`, `TextBoxSpec`, `resolve_color`,
  `resolve_font_size`, `resolve_position`) — 100% unit-testable without a GUI.
- `FloatingTextBox`: translucent glassmorphic always-on-top Qt window with
  draggable header bar, live color/size/position updates, selectable/editable
  text, hover close button, and subtle border glow.
- `QtTextBoxManager`: lives on the Qt GUI thread (inside `win_ui.py` or a
  standalone `python -m freefall.win_overlay --serve` host) and accepts commands
  both in-process (zero-latency Qt signal) and via a localhost-only authenticated
  TCP JSON-lines control server (`~/.freefall/overlay_service.json`).
- `OverlayClient`: fast client used by `WindowsBackend`, `PersistentWinRunner`,
  `cli.py`, and `freefall-fast-mcp` (DeepSeek Harness) to create/update/move/
  recolor/resize/remove/list temporary screen textboxes from any process.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

OVERLAY_ENDPOINT_PATH = Path.home() / ".freefall" / "overlay_service.json"

# Named color themes: name -> (accent/border hex, text hex, glass bg rgba tuple)
COLOR_THEMES: dict[str, tuple[str, str, tuple[int, int, int, int]]] = {
    "coral":   ("#FF7246", "#FFF5F0", (32, 18, 16, 224)),
    "red":     ("#FF4D6A", "#FFF1F4", (38, 14, 20, 226)),
    "orange":  ("#FF8A3D", "#FFF6EE", (38, 22, 12, 224)),
    "amber":   ("#FFBB2E", "#FFFBEB", (36, 28, 10, 224)),
    "yellow":  ("#FACC15", "#FEFCE8", (34, 30, 10, 224)),
    "green":   ("#38C98B", "#ECFFF6", (12, 34, 24, 224)),
    "emerald": ("#10B981", "#ECFDF5", (10, 34, 26, 224)),
    "cyan":    ("#22D3EE", "#ECFEFF", (10, 32, 38, 224)),
    "blue":    ("#5E9BFF", "#EFF6FF", (14, 24, 42, 226)),
    "indigo":  ("#818CF8", "#EEF2FF", (20, 20, 44, 226)),
    "purple":  ("#A855F7", "#FAF5FF", (28, 16, 42, 226)),
    "pink":    ("#F472B6", "#FDF2F8", (38, 16, 30, 224)),
    "white":   ("#E5E7EB", "#111827", (248, 250, 252, 236)),
    "light":   ("#CBD5E1", "#0F172A", (248, 250, 252, 236)),
    "black":   ("#4B5563", "#F9FAFB", (12, 14, 18, 238)),
    "dark":    ("#5E9BFF", "#F3F4F7", (18, 20, 27, 232)),
    "gray":    ("#9CA3AF", "#F3F4F6", (28, 31, 38, 228)),
    "grey":    ("#9CA3AF", "#F3F4F6", (28, 31, 38, 228)),
}

_COLOR_ALIASES: dict[str, str] = {
    "红": "red", "红色": "red", "大红": "red", "深红": "red",
    "橙": "orange", "橙色": "orange", "橘": "orange", "橘色": "orange", "珊瑚": "coral", "珊瑚色": "coral",
    "黄": "yellow", "黄色": "yellow", "金": "amber", "金色": "amber", "琥珀": "amber",
    "绿": "green", "绿色": "green", "翠绿": "emerald", "薄荷": "emerald",
    "青": "cyan", "青色": "cyan", "天蓝": "cyan",
    "蓝": "blue", "蓝色": "blue", "深蓝": "indigo", "靛蓝": "indigo",
    "紫": "purple", "紫色": "purple",
    "粉": "pink", "粉色": "pink", "粉红": "pink", "玫红": "pink",
    "白": "white", "白色": "white", "浅色": "light",
    "黑": "black", "黑色": "black", "深色": "dark", "暗色": "dark",
    "灰": "gray", "灰色": "gray",
}

SIZE_PRESETS: dict[str, int] = {
    "xs": 14, "xsmall": 14, "极小": 14,
    "sm": 16, "small": 16, "小": 16, "小号": 16,
    "md": 22, "medium": 22, "normal": 22, "中": 22, "中号": 22, "默认": 22,
    "lg": 30, "large": 30, "big": 30, "大": 30, "大号": 30,
    "xl": 42, "xlarge": 42, "特大": 42, "超大": 42,
    "xxl": 56, "huge": 56, "巨": 56,
}

POS_ALIASES: dict[str, str] = {
    "center": "center", "middle": "center", "中间": "center", "中央": "center", "居中": "center",
    "top-left": "top-left", "topleft": "top-left", "tl": "top-left", "左上": "top-left", "左上角": "top-left",
    "top-center": "top-center", "topcenter": "top-center", "top": "top-center", "tc": "top-center", "顶部": "top-center", "上方": "top-center", "中上": "top-center",
    "top-right": "top-right", "topright": "top-right", "tr": "top-right", "右上": "top-right", "右上角": "top-right",
    "bottom-left": "bottom-left", "bottomleft": "bottom-left", "bl": "bottom-left", "左下": "bottom-left", "左下角": "bottom-left",
    "bottom-center": "bottom-center", "bottomcenter": "bottom-center", "bottom": "bottom-center", "bc": "bottom-center", "底部": "bottom-center", "下方": "bottom-center", "中下": "bottom-center",
    "bottom-right": "bottom-right", "bottomright": "bottom-right", "br": "bottom-right", "右下": "bottom-right", "右下角": "bottom-right",
    "left": "left", "左侧": "left", "左边": "left",
    "right": "right", "右侧": "right", "右边": "right",
}

_HEX_RE = re.compile(r"^#?(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def normalize_hex(value: str) -> str | None:
    s = value.strip()
    if not _HEX_RE.match(s):
        return None
    s = s.lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    return "#" + s.upper()


def resolve_color(value: str | None) -> tuple[str, str, str, tuple[int, int, int, int]]:
    """Resolve a color name (CN/EN) or hex into `(label, accent_hex, text_hex, bg_rgba)`."""
    if not value:
        accent, text, bg = COLOR_THEMES["dark"]
        return "dark", accent, text, bg
    raw = value.strip().lower()
    mapped = _COLOR_ALIASES.get(raw, raw)
    if mapped in COLOR_THEMES:
        accent, text, bg = COLOR_THEMES[mapped]
        return mapped, accent, text, bg
    hx = normalize_hex(raw)
    if hx is not None:
        r = int(hx[1:3], 16)
        g = int(hx[3:5], 16)
        b = int(hx[5:7], 16)
        # Choose dark or light tinted glass backdrop for high readability
        luma = 0.299 * r + 0.587 * g + 0.114 * b
        if luma > 185:
            bg = (18, 20, 27, 232)
            text_hex = hx
        else:
            bg = (max(12, r // 6), max(14, g // 6), max(18, b // 6), 230)
            text_hex = "#F8FAFC"
        return hx, hx, text_hex, bg
    accent, text, bg = COLOR_THEMES["dark"]
    return "dark", accent, text, bg


def resolve_bg_rgba(bg_value: str | None, default_rgba: tuple[int, int, int, int], opacity: float) -> tuple[int, int, int, int]:
    alpha = max(60, min(255, round(max(0.25, min(1.0, opacity)) * 245)))
    if not bg_value:
        return (default_rgba[0], default_rgba[1], default_rgba[2], alpha)
    raw = bg_value.strip().lower()
    mapped = _COLOR_ALIASES.get(raw, raw)
    if mapped in COLOR_THEMES:
        r, g, b, _ = COLOR_THEMES[mapped][2]
        return (r, g, b, alpha)
    hx = normalize_hex(raw)
    if hx is not None:
        return (int(hx[1:3], 16), int(hx[3:5], 16), int(hx[5:7], 16), alpha)
    return (default_rgba[0], default_rgba[1], default_rgba[2], alpha)


def resolve_font_size(size: str | int | float | None, current: int = 22) -> int:
    if size is None:
        return current
    if isinstance(size, (int, float)):
        return max(10, min(120, int(round(size))))
    s = str(size).strip().lower()
    if s in SIZE_PRESETS:
        return SIZE_PRESETS[s]
    if s.endswith("px"):
        s = s[:-2].strip()
    try:
        return max(10, min(120, int(round(float(s)))))
    except ValueError:
        return current


def estimate_box_size(text: str, font_size: int, width: int | None = None, height: int | None = None) -> tuple[int, int]:
    lines = (text or " ").split("\n")
    # CJK glyphs are roughly ~1.05x font_size wide, ASCII ~0.62x
    max_units = 0.0
    for ln in lines:
        u = sum(1.05 if ord(ch) > 127 else 0.62 for ch in ln)
        max_units = max(max_units, u)
    auto_w = max(180, min(720, round(max_units * font_size + 56)))
    w = max(140, min(1400, int(width))) if width is not None else auto_w
    inner_w = max(80, w - 44)
    wrapped_lines = 0
    for ln in lines:
        u = sum(1.05 if ord(ch) > 127 else 0.62 for ch in ln)
        wrapped_lines += max(1, int((u * font_size) // inner_w) + 1)
    line_h = round(font_size * 1.48)
    auto_h = max(68, min(760, wrapped_lines * line_h + 44))
    h = max(56, min(900, int(height))) if height is not None else auto_h
    return w, h


def resolve_position(
    *,
    pos: str | None,
    x: int | None,
    y: int | None,
    box_w: int,
    box_h: int,
    screen_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080),
    margin: int = 36,
) -> tuple[int, int]:
    """Compute top-left `(x, y)` in screen coordinates, clamped inside `screen_rect`."""
    sx, sy, sw, sh = screen_rect
    if x is not None or y is not None:
        px = sx + (sw - box_w) // 2 if x is None else int(x)
        py = sy + (sh - box_h) // 2 if y is None else int(y)
    else:
        key = POS_ALIASES.get((pos or "center").strip().lower(), "center")
        cx = sx + (sw - box_w) // 2
        cy = sy + (sh - box_h) // 2
        left_x = sx + margin
        right_x = sx + sw - box_w - margin
        top_y = sy + margin
        bottom_y = sy + sh - box_h - max(margin, 96)  # stay clear of capsule/taskbar
        mapping = {
            "center": (cx, cy),
            "top-left": (left_x, top_y),
            "top-center": (cx, top_y),
            "top-right": (right_x, top_y),
            "bottom-left": (left_x, bottom_y),
            "bottom-center": (cx, bottom_y),
            "bottom-right": (right_x, bottom_y),
            "left": (left_x, cy),
            "right": (right_x, cy),
        }
        px, py = mapping.get(key, (cx, cy))
    # Clamp so box stays comfortably visible on screen.
    px = max(sx + 8, min(sx + sw - min(box_w, sw) - 8, px))
    py = max(sy + 8, min(sy + sh - min(box_h, sh) - 8, py))
    return px, py


@dataclass
class TextBoxSpec:
    id: int
    text: str
    x: int
    y: int
    width: int
    height: int
    font_size: int = 22
    color: str = "dark"
    accent_hex: str = "#5E9BFF"
    text_hex: str = "#F3F4F7"
    bg_color: str | None = None
    bg_rgba: tuple[int, int, int, int] = (18, 20, 27, 232)
    opacity: float = 0.94
    pos_anchor: str | None = "center"
    ttl_s: float = 0.0
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["bg_rgba"] = list(self.bg_rgba)
        return d

    def summary_line(self) -> str:
        preview = self.text.replace("\n", "\\n")
        if len(preview) > 48:
            preview = preview[:45] + "..."
        return (
            f'#{self.id} "{preview}" color={self.color} font={self.font_size}px '
            f"pos=({self.x},{self.y}) size={self.width}x{self.height}"
        )


@dataclass
class DoodleItem:
    id: int
    kind: str  # circle | arrow | rect | highlight | line | path
    color: str = "coral"
    accent_hex: str = "#FF7246"
    stroke_width: int = 4
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0
    x2: int = 0
    y2: int = 0
    radius: int = 0
    points: list[list[int]] = field(default_factory=list)
    label: str = ""
    ttl_s: float = 0.0
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def summary_line(self) -> str:
        lbl = f' "{self.label}"' if self.label else ""
        if self.kind == "circle":
            return f"doodle #{self.id} circle({self.x},{self.y} r={self.radius}) color={self.color}{lbl}"
        if self.kind in ("arrow", "line"):
            return f"doodle #{self.id} {self.kind}({self.x},{self.y}->{self.x2},{self.y2}) color={self.color}{lbl}"
        if self.kind in ("rect", "highlight"):
            return f"doodle #{self.id} {self.kind}({self.x},{self.y} {self.w}x{self.h}) color={self.color}{lbl}"
        return f"doodle #{self.id} path({len(self.points)} pts) color={self.color}{lbl}"


class OverlayState:
    """Pure in-memory registry of active temporary text boxes & doodles (GUI-independent)."""

    def __init__(self, screen_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)) -> None:
        self._screen_rect = screen_rect
        self._next_id = 1
        self._boxes: dict[int, TextBoxSpec] = {}
        self._last_id: int | None = None
        self._next_doodle_id = 1
        self._doodles: list[DoodleItem] = []
        self.draw_mode: bool = False
        self.brush_color: str = "coral"
        self.brush_hex: str = "#FF7246"
        self.brush_width: int = 4

    def set_screen_rect(self, rect: tuple[int, int, int, int]) -> None:
        self._screen_rect = rect

    def list_boxes(self) -> list[TextBoxSpec]:
        return [self._boxes[k] for k in sorted(self._boxes)]

    def list_doodles(self) -> list[DoodleItem]:
        return list(self._doodles)

    def summary_lines(self) -> list[str]:
        return [b.summary_line() for b in self.list_boxes()]

    def doodle_summary_lines(self) -> list[str]:
        return [d.summary_line() for d in self._doodles]

    def add_doodle(
        self,
        kind: str,
        *,
        color: str | None = None,
        stroke_width: int | None = None,
        x: int = 0,
        y: int = 0,
        w: int = 0,
        h: int = 0,
        x2: int = 0,
        y2: int = 0,
        radius: int = 0,
        points: list[list[int]] | list[tuple[int, int]] | None = None,
        label: str = "",
        ttl_s: float = 0.0,
    ) -> DoodleItem:
        k = kind.strip().lower()
        if k not in ("circle", "arrow", "rect", "highlight", "line", "path"):
            raise ValueError(f"unsupported doodle kind {kind!r}")
        c_label, accent_hex, _text, _bg = resolve_color(color or self.brush_color)
        sw = max(1, min(32, int(stroke_width if stroke_width is not None else self.brush_width)))
        pts = [[int(p[0]), int(p[1])] for p in (points or []) if len(p) >= 2]
        did = self._next_doodle_id
        self._next_doodle_id += 1
        item = DoodleItem(
            id=did,
            kind=k,
            color=c_label,
            accent_hex=accent_hex,
            stroke_width=sw,
            x=int(x),
            y=int(y),
            w=max(0, int(w)),
            h=max(0, int(h)),
            x2=int(x2),
            y2=int(y2),
            radius=max(0, int(radius)),
            points=pts,
            label=str(label or "")[:80],
            ttl_s=max(0.0, float(ttl_s)),
        )
        self._doodles.append(item)
        return item

    def undo_doodle(self) -> int | None:
        if not self._doodles:
            return None
        return self._doodles.pop().id

    def remove_doodle(self, doodle_id: int | None = None) -> int | None:
        if doodle_id is None:
            return self.undo_doodle()
        for idx, d in enumerate(self._doodles):
            if d.id == doodle_id:
                self._doodles.pop(idx)
                return doodle_id
        raise KeyError(f"doodle #{doodle_id} not found")

    def clear_doodles(self) -> int:
        n = len(self._doodles)
        self._doodles.clear()
        return n

    def set_draw_mode(
        self,
        enabled: bool | None = None,
        *,
        color: str | None = None,
        stroke_width: int | None = None,
    ) -> dict[str, Any]:
        if enabled is not None:
            self.draw_mode = bool(enabled)
        if color is not None:
            c_label, accent_hex, _text, _bg = resolve_color(color)
            self.brush_color = c_label
            self.brush_hex = accent_hex
        if stroke_width is not None:
            self.brush_width = max(1, min(32, int(stroke_width)))
        return {
            "draw_mode": self.draw_mode,
            "brush_color": self.brush_color,
            "brush_hex": self.brush_hex,
            "brush_width": self.brush_width,
        }

    def _resolve_id(self, box_id: int | None) -> int:
        if box_id is not None:
            if box_id not in self._boxes:
                raise KeyError(f"textbox #{box_id} not found")
            return box_id
        if self._last_id is not None and self._last_id in self._boxes:
            return self._last_id
        if self._boxes:
            return max(self._boxes)
        raise KeyError("no active screen textbox exists")

    def add(
        self,
        text: str,
        *,
        pos: str | None = None,
        x: int | None = None,
        y: int | None = None,
        color: str | None = None,
        bg_color: str | None = None,
        font_size: str | int | float | None = None,
        width: int | None = None,
        height: int | None = None,
        opacity: float = 0.94,
        ttl_s: float = 0.0,
    ) -> TextBoxSpec:
        fsize = resolve_font_size(font_size, current=22)
        c_label, accent_hex, text_hex, default_bg = resolve_color(color)
        op = max(0.25, min(1.0, float(opacity)))
        bg_rgba = resolve_bg_rgba(bg_color, default_bg, op)
        # If user sets explicit white/light bg with default dark text, keep contrast readable
        if bg_color and bg_color.strip().lower() in ("white", "light", "白", "白色", "#ffffff", "#fff") and not color:
            text_hex = "#111827"
        bw, bh = estimate_box_size(text, fsize, width=width, height=height)
        px, py = resolve_position(pos=pos, x=x, y=y, box_w=bw, box_h=bh, screen_rect=self._screen_rect)
        # Slight stagger when creating multiple boxes at the same anchor
        if x is None and y is None and self._boxes:
            offset = (len(self._boxes) % 5) * 28
            px, py = resolve_position(pos=None, x=px + offset, y=py + offset, box_w=bw, box_h=bh, screen_rect=self._screen_rect)

        box_id = self._next_id
        self._next_id += 1
        spec = TextBoxSpec(
            id=box_id,
            text=text,
            x=px,
            y=py,
            width=bw,
            height=bh,
            font_size=fsize,
            color=c_label,
            accent_hex=accent_hex,
            text_hex=text_hex,
            bg_color=bg_color,
            bg_rgba=bg_rgba,
            opacity=op,
            pos_anchor=POS_ALIASES.get((pos or "center").strip().lower(), None) if (x is None and y is None) else None,
            ttl_s=max(0.0, float(ttl_s)),
        )
        self._boxes[box_id] = spec
        self._last_id = box_id
        return spec

    def update(
        self,
        box_id: int | None = None,
        *,
        text: str | None = None,
        pos: str | None = None,
        x: int | None = None,
        y: int | None = None,
        dx: int | None = None,
        dy: int | None = None,
        color: str | None = None,
        bg_color: str | None = None,
        font_size: str | int | float | None = None,
        width: int | None = None,
        height: int | None = None,
        opacity: float | None = None,
        ttl_s: float | None = None,
    ) -> TextBoxSpec:
        tid = self._resolve_id(box_id)
        cur = self._boxes[tid]

        new_text = cur.text if text is None else text
        new_fsize = resolve_font_size(font_size, current=cur.font_size) if font_size is not None else cur.font_size
        new_op = max(0.25, min(1.0, float(opacity))) if opacity is not None else cur.opacity

        if color is not None:
            c_label, accent_hex, text_hex, default_bg = resolve_color(color)
        else:
            c_label, accent_hex, text_hex = cur.color, cur.accent_hex, cur.text_hex
            default_bg = COLOR_THEMES.get(cur.color, COLOR_THEMES["dark"])[2]

        eff_bg = cur.bg_color if bg_color is None else bg_color
        bg_rgba = resolve_bg_rgba(eff_bg, default_bg, new_op)

        if width is not None or height is not None:
            bw, bh = estimate_box_size(
                new_text,
                new_fsize,
                width=width if width is not None else cur.width,
                height=height if height is not None else cur.height,
            )
        elif text is not None or font_size is not None:
            bw, bh = estimate_box_size(new_text, new_fsize)
        else:
            bw, bh = cur.width, cur.height

        if pos is not None:
            px, py = resolve_position(pos=pos, x=None, y=None, box_w=bw, box_h=bh, screen_rect=self._screen_rect)
            anchor = POS_ALIASES.get(pos.strip().lower(), None)
        elif x is not None or y is not None:
            px, py = resolve_position(
                pos=None,
                x=cur.x if x is None else x,
                y=cur.y if y is None else y,
                box_w=bw,
                box_h=bh,
                screen_rect=self._screen_rect,
            )
            anchor = None
        elif dx is not None or dy is not None:
            px, py = resolve_position(
                pos=None,
                x=cur.x + int(dx or 0),
                y=cur.y + int(dy or 0),
                box_w=bw,
                box_h=bh,
                screen_rect=self._screen_rect,
            )
            anchor = None
        else:
            px, py = resolve_position(pos=None, x=cur.x, y=cur.y, box_w=bw, box_h=bh, screen_rect=self._screen_rect)
            anchor = cur.pos_anchor

        updated = TextBoxSpec(
            id=cur.id,
            text=new_text,
            x=px,
            y=py,
            width=bw,
            height=bh,
            font_size=new_fsize,
            color=c_label,
            accent_hex=accent_hex,
            text_hex=text_hex,
            bg_color=eff_bg,
            bg_rgba=bg_rgba,
            opacity=new_op,
            pos_anchor=anchor,
            ttl_s=cur.ttl_s if ttl_s is None else max(0.0, float(ttl_s)),
            created_at=cur.created_at,
        )
        self._boxes[tid] = updated
        self._last_id = tid
        return updated

    def remove(self, box_id: int | None = None) -> int:
        tid = self._resolve_id(box_id)
        del self._boxes[tid]
        if self._last_id == tid:
            self._last_id = max(self._boxes) if self._boxes else None
        return tid

    def clear(self) -> int:
        n = len(self._boxes)
        self._boxes.clear()
        self._last_id = None
        return n

    def _scale_from_frame(self, req: dict[str, Any]) -> dict[str, Any]:
        """If `frame_size: [fw, fh]` is provided, map frame pixels cleanly into Qt screen coordinates."""
        fs = req.get("frame_size")
        if not (isinstance(fs, (list, tuple)) and len(fs) == 2 and fs[0] > 0 and fs[1] > 0):
            return req
        fw, fh = float(fs[0]), float(fs[1])
        sx, sy, sw, sh = self._screen_rect
        rx, ry = sw / fw, sh / fh
        out = dict(req)
        if out.get("x") is not None:
            out["x"] = round(sx + float(out["x"]) * rx)
        if out.get("y") is not None:
            out["y"] = round(sy + float(out["y"]) * ry)
        if out.get("x2") is not None:
            out["x2"] = round(sx + float(out["x2"]) * rx)
        if out.get("y2") is not None:
            out["y2"] = round(sy + float(out["y2"]) * ry)
        if out.get("w") is not None and out.get("op") == "draw_add":
            out["w"] = max(1, round(float(out["w"]) * rx))
        if out.get("h") is not None and out.get("op") == "draw_add":
            out["h"] = max(1, round(float(out["h"]) * ry))
        if out.get("radius") is not None:
            out["radius"] = max(1, round(float(out["radius"]) * ((rx + ry) / 2.0)))
        if out.get("r") is not None:
            out["r"] = max(1, round(float(out["r"]) * ((rx + ry) / 2.0)))
        if isinstance(out.get("points"), list):
            out["points"] = [
                [round(sx + float(p[0]) * rx), round(sy + float(p[1]) * ry)]
                for p in out["points"]
                if isinstance(p, (list, tuple)) and len(p) >= 2
            ]
        return out

    def apply_request(self, req: dict[str, Any]) -> dict[str, Any]:
        """Dispatch a JSON overlay operation against the state store."""
        req = self._scale_from_frame(req)
        op = str(req.get("op") or "").strip().lower()
        if op == "ping":
            return {"ok": True, "count": len(self._boxes), "doodle_count": len(self._doodles), "draw_mode": self.draw_mode}
        if op == "list":
            return {
                "ok": True,
                "boxes": [b.to_dict() for b in self.list_boxes()],
                "doodles": [d.to_dict() for d in self.list_doodles()],
                "draw_mode": self.draw_mode,
                "brush_color": self.brush_color,
                "brush_width": self.brush_width,
            }
        if op == "add":
            spec = self.add(
                str(req.get("text") or ""),
                pos=req.get("pos"),
                x=req.get("x"),
                y=req.get("y"),
                color=req.get("color"),
                bg_color=req.get("bg_color") or req.get("bg"),
                font_size=req.get("font_size") if req.get("font_size") is not None else req.get("size"),
                width=req.get("width") if req.get("width") is not None else req.get("w"),
                height=req.get("height") if req.get("height") is not None else req.get("h"),
                opacity=float(req.get("opacity", 0.94)),
                ttl_s=float(req.get("ttl_s", 0.0)),
            )
            return {"ok": True, "box": spec.to_dict(), "boxes": [b.to_dict() for b in self.list_boxes()]}
        if op in ("set", "update"):
            spec = self.update(
                req.get("id"),
                text=req.get("text"),
                pos=req.get("pos"),
                x=req.get("x"),
                y=req.get("y"),
                dx=req.get("dx"),
                dy=req.get("dy"),
                color=req.get("color"),
                bg_color=req.get("bg_color") or req.get("bg"),
                font_size=req.get("font_size") if req.get("font_size") is not None else req.get("size"),
                width=req.get("width") if req.get("width") is not None else req.get("w"),
                height=req.get("height") if req.get("height") is not None else req.get("h"),
                opacity=req.get("opacity"),
                ttl_s=req.get("ttl_s"),
            )
            return {"ok": True, "box": spec.to_dict(), "boxes": [b.to_dict() for b in self.list_boxes()]}
        if op == "remove":
            removed_id = self.remove(req.get("id"))
            return {"ok": True, "removed_id": removed_id, "boxes": [b.to_dict() for b in self.list_boxes()]}
        if op == "clear":
            count = self.clear()
            return {"ok": True, "cleared": count, "boxes": []}
        if op == "draw_add":
            item = self.add_doodle(
                str(req.get("kind") or "path"),
                color=req.get("color"),
                stroke_width=req.get("stroke_width") if req.get("stroke_width") is not None else req.get("width"),
                x=int(req.get("x", 0) or 0),
                y=int(req.get("y", 0) or 0),
                w=int(req.get("w", 0) or 0),
                h=int(req.get("h", 0) or 0),
                x2=int(req.get("x2", 0) or 0),
                y2=int(req.get("y2", 0) or 0),
                radius=int(req.get("radius", req.get("r", 0)) or 0),
                points=req.get("points"),
                label=str(req.get("label") or ""),
                ttl_s=float(req.get("ttl_s", 0.0)),
            )
            return {"ok": True, "doodle": item.to_dict(), "doodles": [d.to_dict() for d in self.list_doodles()]}
        if op == "draw_undo":
            rid = self.undo_doodle()
            return {"ok": True, "removed_id": rid, "doodles": [d.to_dict() for d in self.list_doodles()]}
        if op == "draw_remove":
            rid = self.remove_doodle(req.get("id"))
            return {"ok": True, "removed_id": rid, "doodles": [d.to_dict() for d in self.list_doodles()]}
        if op == "draw_clear":
            n = self.clear_doodles()
            return {"ok": True, "cleared": n, "doodles": []}
        if op == "draw_list":
            return {
                "ok": True,
                "doodles": [d.to_dict() for d in self.list_doodles()],
                "draw_mode": self.draw_mode,
                "brush_color": self.brush_color,
                "brush_width": self.brush_width,
            }
        if op == "draw_mode":
            st = self.set_draw_mode(
                req.get("enabled"),
                color=req.get("color"),
                stroke_width=req.get("stroke_width") if req.get("stroke_width") is not None else req.get("width"),
            )
            return {"ok": True, **st}
        if op == "clear_all":
            nb = self.clear()
            nd = self.clear_doodles()
            self.draw_mode = False
            return {"ok": True, "cleared_boxes": nb, "cleared_doodles": nd, "boxes": [], "doodles": []}
        return {"ok": False, "error": f"unknown overlay op {op!r}"}


# ---------------------------------------------------------------------------
# Localhost IPC client (used by MCP / CLI / WindowsBackend)
# ---------------------------------------------------------------------------


def _read_endpoint(path: Path = OVERLAY_ENDPOINT_PATH) -> tuple[int, str] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        port = int(data["port"])
        token = str(data["token"])
        if port <= 0 or not token:
            return None
        return port, token
    except Exception:
        return None


def _send_ipc(req: dict[str, Any], *, endpoint_path: Path = OVERLAY_ENDPOINT_PATH, timeout_s: float = 2.0) -> dict[str, Any] | None:
    ep = _read_endpoint(endpoint_path)
    if ep is None:
        return None
    port, token = ep
    payload = dict(req)
    payload["token"] = token
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout_s) as sock:
            sock.settimeout(timeout_s)
            sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            buf = b""
            while b"\n" not in buf:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
            if not buf:
                return None
            return json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
    except OSError:
        return None


class OverlayClient:
    """Thread-safe facade to control floating screen text boxes (in-process or IPC)."""

    def __init__(
        self,
        *,
        local_handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        endpoint_path: Path = OVERLAY_ENDPOINT_PATH,
        auto_spawn: bool = True,
    ) -> None:
        self._local_handler = local_handler
        self._endpoint_path = endpoint_path
        self._auto_spawn = auto_spawn
        self._spawn_lock = threading.Lock()

    def _spawn_host(self) -> bool:
        with self._spawn_lock:
            if _send_ipc({"op": "ping"}, endpoint_path=self._endpoint_path, timeout_s=0.35) is not None:
                return True
            exe = sys.executable
            if sys.platform == "win32" and exe.lower().endswith("python.exe"):
                pw = Path(exe).with_name("pythonw.exe")
                if pw.is_file():
                    exe = str(pw)
            env = dict(os.environ)
            src_dir = str(Path(__file__).resolve().parents[1])
            env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
            try:
                subprocess.Popen(
                    [exe, "-m", "freefall.win_overlay", "--serve", "--endpoint", str(self._endpoint_path)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                    creationflags=flags,
                )
            except Exception:
                return False
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if _send_ipc({"op": "ping"}, endpoint_path=self._endpoint_path, timeout_s=0.3) is not None:
                    return True
                time.sleep(0.08)
            return False

    def call(self, req: dict[str, Any]) -> dict[str, Any]:
        if self._local_handler is not None:
            return self._local_handler(req)
        resp = _send_ipc(req, endpoint_path=self._endpoint_path)
        if resp is not None:
            return resp
        if req.get("op") in ("list", "ping", "clear", "remove") and not self._auto_spawn:
            return {"ok": True, "boxes": []}
        if self._auto_spawn and req.get("op") not in ("list", "ping"):
            if self._spawn_host():
                resp = _send_ipc(req, endpoint_path=self._endpoint_path)
                if resp is not None:
                    return resp
        elif req.get("op") == "list":
            return {"ok": True, "boxes": []}
        return {"ok": False, "error": "overlay service unavailable"}

    def list_summary_lines(self) -> list[str]:
        resp = self.call({"op": "list"})
        if not resp.get("ok"):
            return []
        lines = []
        for b in resp.get("boxes") or []:
            preview = str(b.get("text", "")).replace("\n", "\\n")
            if len(preview) > 48:
                preview = preview[:45] + "..."
            lines.append(
                f'#{b["id"]} "{preview}" color={b["color"]} font={b["font_size"]}px '
                f'pos=({b["x"]},{b["y"]}) size={b["width"]}x{b["height"]}'
            )
        return lines

    def list_doodle_summary_lines(self) -> list[str]:
        resp = self.call({"op": "list"})
        if not resp.get("ok"):
            return []
        lines = []
        for d in resp.get("doodles") or []:
            k = d.get("kind", "path")
            c = d.get("color", "coral")
            lbl = f' "{d["label"]}"' if d.get("label") else ""
            if k == "circle":
                lines.append(f"doodle #{d['id']} circle({d['x']},{d['y']} r={d['radius']}) color={c}{lbl}")
            elif k in ("arrow", "line"):
                lines.append(f"doodle #{d['id']} {k}({d['x']},{d['y']}->{d['x2']},{d['y2']}) color={c}{lbl}")
            elif k in ("rect", "highlight"):
                lines.append(f"doodle #{d['id']} {k}({d['x']},{d['y']} {d['w']}x{d['h']}) color={c}{lbl}")
            else:
                lines.append(f"doodle #{d['id']} path({len(d.get('points') or [])} pts) color={c}{lbl}")
        return lines


# ---------------------------------------------------------------------------
# PySide6 Skydive-style Floating TextBox widget + Manager (Qt GUI thread)
# ---------------------------------------------------------------------------


def _build_qt_classes():
    from PySide6.QtCore import QObject, QPoint, QPointF, QRectF, Qt, QTimer, Signal
    from PySide6.QtGui import QColor, QCursor, QFont, QGuiApplication, QPainter, QPainterPath, QPen
    from PySide6.QtWidgets import (
        QHBoxLayout,
        QLabel,
        QPlainTextEdit,
        QPushButton,
        QVBoxLayout,
        QWidget,
    )
    import math

    class FloatingTextBox(QWidget):
        """Frameless translucent glass floating text card inspired by OpenAI Skydive."""

        closed_by_user = Signal(int)
        moved_by_user = Signal(int, int, int)
        text_edited = Signal(int, str)

        def __init__(self, spec: TextBoxSpec) -> None:
            super().__init__(None)
            self.spec = spec
            self._drag_offset: QPoint | None = None
            self._ttl_timer: QTimer | None = None
            self._updating_text = False

            self.setWindowTitle(f"Freefall Note #{spec.id}")
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

            root = QVBoxLayout(self)
            root.setContentsMargins(14, 10, 14, 12)
            root.setSpacing(4)

            # Compact top drag handle + badge + close button
            hdr = QHBoxLayout()
            hdr.setContentsMargins(2, 0, 0, 0)
            hdr.setSpacing(6)

            self.lbl_badge = QLabel(f"#{spec.id}")
            self.lbl_badge.setStyleSheet(
                'font-family: Consolas, monospace; font-size: 11px; font-weight: 700; '
                "padding: 1px 6px; border-radius: 7px;"
            )
            hdr.addWidget(self.lbl_badge)
            hdr.addStretch(1)

            self.btn_close = QPushButton("×")
            self.btn_close.setFixedSize(22, 22)
            self.btn_close.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            self.btn_close.setToolTip("关闭临时文本框")
            self.btn_close.clicked.connect(self._on_close_clicked)
            hdr.addWidget(self.btn_close)
            root.addLayout(hdr)

            # Selectable & editable text area
            self.editor = QPlainTextEdit()
            self.editor.setFrameShape(QPlainTextEdit.Shape.NoFrame)
            self.editor.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self.editor.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.editor.textChanged.connect(self._on_text_changed)
            root.addWidget(self.editor, 1)

            self.apply_spec(spec)

        def apply_spec(self, spec: TextBoxSpec) -> None:
            self.spec = spec
            self._updating_text = True
            try:
                if self.editor.toPlainText() != spec.text:
                    self.editor.setPlainText(spec.text)
            finally:
                self._updating_text = False

            font = QFont("Microsoft YaHei UI", max(8, round(spec.font_size * 0.75)))
            font.setPixelSize(spec.font_size)
            font.setWeight(QFont.Weight.Medium)
            self.editor.setFont(font)

            accent = spec.accent_hex
            text_hex = spec.text_hex
            self.lbl_badge.setText(f"#{spec.id}")
            self.lbl_badge.setStyleSheet(
                f"background: {accent}33; color: {accent}; border: 1px solid {accent}88; "
                "font-family: Consolas, monospace; font-size: 11px; font-weight: 700; "
                "padding: 1px 6px; border-radius: 7px;"
            )
            self.btn_close.setStyleSheet(
                f"QPushButton {{ background: transparent; color: {text_hex}; border: none; "
                "border-radius: 11px; font-size: 14px; font-weight: 700; }"
                f"QPushButton:hover {{ background: {accent}44; }}"
            )
            self.editor.setStyleSheet(
                f"QPlainTextEdit {{ background: transparent; color: {text_hex}; "
                f"selection-background-color: {accent}66; border: none; padding: 2px; }}"
            )

            self.resize(spec.width, spec.height)
            self.move(spec.x, spec.y)
            self.setWindowOpacity(spec.opacity)

            if self._ttl_timer is not None:
                self._ttl_timer.stop()
                self._ttl_timer = None
            if spec.ttl_s > 0:
                self._ttl_timer = QTimer(self)
                self._ttl_timer.setSingleShot(True)
                self._ttl_timer.timeout.connect(self._on_close_clicked)
                self._ttl_timer.start(int(spec.ttl_s * 1000))

            self.update()

        def _on_close_clicked(self) -> None:
            self.closed_by_user.emit(self.spec.id)

        def _on_text_changed(self) -> None:
            if not self._updating_text:
                self.text_edited.emit(self.spec.id, self.editor.toPlainText())

        def mousePressEvent(self, event) -> None:  # noqa: N802
            if event.button() == Qt.MouseButton.LeftButton:
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                event.accept()

        def mouseMoveEvent(self, event) -> None:  # noqa: N802
            if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
                pos = event.globalPosition().toPoint() - self._drag_offset
                self.move(pos)
                event.accept()

        def mouseReleaseEvent(self, event) -> None:  # noqa: N802
            if self._drag_offset is not None:
                self._drag_offset = None
                p = self.pos()
                self.moved_by_user.emit(self.spec.id, p.x(), p.y())
                event.accept()

        def paintEvent(self, _event) -> None:  # noqa: N802
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = QRectF(1.5, 1.5, self.width() - 3.0, self.height() - 3.0)
            path = QPainterPath()
            path.addRoundedRect(rect, 18.0, 18.0)

            r, g, b, a = self.spec.bg_rgba
            p.fillPath(path, QColor(r, g, b, a))

            # Crisp Skydive-style accent border
            accent = QColor(self.spec.accent_hex)
            accent.setAlpha(210)
            p.setPen(QPen(accent, 1.8))
            p.drawPath(path)

    class _DispatchBridge(QObject):
        request_received = Signal(object, object, object)  # (req, result_box, done_event)

    class DoodleToolbar(QWidget):
        """Compact floating palette shown at top-center while interactive doodle mode is active."""

        color_picked = Signal(str)
        width_picked = Signal(int)
        undo_clicked = Signal()
        clear_clicked = Signal()
        done_clicked = Signal()

        def __init__(self) -> None:
            super().__init__(None)
            self.setWindowTitle("Freefall Doodle Bar")
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setFixedHeight(44)

            lay = QHBoxLayout(self)
            lay.setContentsMargins(12, 6, 12, 6)
            lay.setSpacing(6)

            lbl = QLabel("✎ 涂鸦")
            lbl.setStyleSheet('color: #FFB093; font-family: "Microsoft YaHei UI"; font-size: 12px; font-weight: 700;')
            lay.addWidget(lbl)

            for cname, chex in (
                ("coral", "#FF7246"),
                ("red", "#FF4D6A"),
                ("amber", "#FFBB2E"),
                ("green", "#38C98B"),
                ("blue", "#5E9BFF"),
                ("purple", "#A855F7"),
                ("white", "#F8FAFC"),
            ):
                sw = QPushButton("")
                sw.setFixedSize(18, 18)
                sw.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
                sw.setToolTip(cname)
                sw.setStyleSheet(
                    f"QPushButton {{ background: {chex}; border: 2px solid rgba(255,255,255,0.45); border-radius: 9px; }}"
                    f"QPushButton:hover {{ border-color: #FFFFFF; }}"
                )
                sw.clicked.connect(lambda _c=False, c=cname: self.color_picked.emit(c))
                lay.addWidget(sw)

            for w_px, label in ((3, "细"), (6, "中"), (11, "粗")):
                bw = QPushButton(label)
                bw.setFixedHeight(24)
                bw.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
                bw.setStyleSheet(
                    "QPushButton { background: rgba(255,255,255,0.08); color: #E5E7EB; border: none; "
                    'border-radius: 10px; padding: 0 7px; font-family: "Microsoft YaHei UI"; font-size: 11px; }'
                    "QPushButton:hover { background: rgba(255,255,255,0.18); }"
                )
                bw.clicked.connect(lambda _c=False, wp=w_px: self.width_picked.emit(wp))
                lay.addWidget(bw)

            for text, sig, accent in (
                ("撤销", self.undo_clicked, False),
                ("清空", self.clear_clicked, False),
                ("完成 (Esc)", self.done_clicked, True),
            ):
                b = QPushButton(text)
                b.setFixedHeight(24)
                b.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
                if accent:
                    b.setStyleSheet(
                        "QPushButton { background: #FF7246; color: #FFFFFF; border: none; "
                        'border-radius: 10px; padding: 0 10px; font-family: "Microsoft YaHei UI"; font-size: 11px; font-weight: 700; }'
                        "QPushButton:hover { background: #FF8C66; }"
                    )
                else:
                    b.setStyleSheet(
                        "QPushButton { background: rgba(255,255,255,0.09); color: #D1D5DF; border: none; "
                        'border-radius: 10px; padding: 0 8px; font-family: "Microsoft YaHei UI"; font-size: 11px; }'
                        "QPushButton:hover { background: rgba(255,255,255,0.18); }"
                    )
                b.clicked.connect(sig.emit)
                lay.addWidget(b)

        def paintEvent(self, _event) -> None:  # noqa: N802
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)
            path = QPainterPath()
            path.addRoundedRect(rect, 21.0, 21.0)
            p.fillPath(path, QColor(18, 20, 27, 236))
            p.setPen(QPen(QColor(255, 114, 70, 175), 1.4))
            p.drawPath(path)

    class DoodleOverlayCanvas(QWidget):
        """Full-screen transparent overlay for AI & interactive freehand screen doodling.

        Click-through when displaying annotations (`interactive=False`); captures
        smooth freehand strokes when interactive doodle mode is enabled.
        """

        stroke_finished = Signal(list)
        exit_requested = Signal()

        def __init__(self) -> None:
            super().__init__(None)
            self._doodles: list[DoodleItem] = []
            self._interactive = False
            self._brush_hex = "#FF7246"
            self._brush_width = 4
            self._active_points: list[list[int]] = []
            self.setWindowTitle("Freefall Doodle Canvas")
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self._apply_flags(interactive=False)

        def _apply_flags(self, *, interactive: bool) -> None:
            was_visible = self.isVisible()
            self._interactive = interactive
            flags = (
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
            )
            if not interactive:
                flags |= Qt.WindowType.WindowTransparentForInput
            self.setWindowFlags(flags)
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not interactive)
            self.setCursor(QCursor(Qt.CursorShape.CrossCursor if interactive else Qt.CursorShape.ArrowCursor))
            if was_visible:
                self.show()
                if interactive:
                    self.raise_()
                    self.activateWindow()

        def sync(self, doodles: list[DoodleItem], *, interactive: bool, brush_hex: str, brush_width: int) -> None:
            self._doodles = list(doodles)
            self._brush_hex = brush_hex
            self._brush_width = brush_width
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                self.setGeometry(screen.geometry())
            need_visible = bool(self._doodles) or interactive
            if interactive != self._interactive:
                self._apply_flags(interactive=interactive)
            if need_visible:
                if not self.isVisible():
                    self.show()
                self.raise_()
                if interactive:
                    self.activateWindow()
                self.update()
            elif self.isVisible():
                self.hide()

        def keyPressEvent(self, event) -> None:  # noqa: N802
            if self._interactive and event.key() == Qt.Key.Key_Escape:
                self._active_points = []
                self.exit_requested.emit()
                event.accept()
                return
            super().keyPressEvent(event)

        def mousePressEvent(self, event) -> None:  # noqa: N802
            if self._interactive and event.button() == Qt.MouseButton.LeftButton:
                pt = event.position().toPoint()
                self._active_points = [[pt.x(), pt.y()]]
                self.update()
                event.accept()

        def mouseMoveEvent(self, event) -> None:  # noqa: N802
            if self._interactive and self._active_points and (event.buttons() & Qt.MouseButton.LeftButton):
                pt = event.position().toPoint()
                last = self._active_points[-1]
                if (pt.x() - last[0]) ** 2 + (pt.y() - last[1]) ** 2 >= 9:
                    self._active_points.append([pt.x(), pt.y()])
                    self.update()
                event.accept()

        def mouseReleaseEvent(self, event) -> None:  # noqa: N802
            if self._interactive and event.button() == Qt.MouseButton.LeftButton and self._active_points:
                pt = event.position().toPoint()
                if len(self._active_points) == 1:
                    self._active_points.append([pt.x() + 1, pt.y() + 1])
                pts = list(self._active_points)
                self._active_points = []
                self.stroke_finished.emit(pts)
                self.update()
                event.accept()

        def _draw_label(self, p: QPainter, text: str, x: float, y: float, accent: QColor) -> None:
            if not text:
                return
            font = QFont("Microsoft YaHei UI", 10)
            font.setBold(True)
            p.setFont(font)
            fm = p.fontMetrics()
            tw = fm.horizontalAdvance(text) + 16
            th = fm.height() + 8
            rx = max(8.0, min(self.width() - tw - 8.0, x))
            ry = max(8.0, min(self.height() - th - 8.0, y - th - 6.0))
            pill = QPainterPath()
            pill.addRoundedRect(QRectF(rx, ry, tw, th), 8.0, 8.0)
            p.fillPath(pill, QColor(18, 20, 27, 224))
            p.setPen(QPen(accent, 1.3))
            p.drawPath(pill)
            p.setPen(QColor("#F8FAFC"))
            p.drawText(QRectF(rx, ry, tw, th), Qt.AlignmentFlag.AlignCenter, text)

        def _paint_item(self, p: QPainter, d: DoodleItem) -> None:
            accent = QColor(d.accent_hex)
            glow = QColor(d.accent_hex)
            glow.setAlpha(68)
            sw = max(1, d.stroke_width)

            if d.kind == "circle" and d.radius > 0:
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(glow, sw + 6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawEllipse(QPointF(d.x, d.y), d.radius, d.radius)
                p.setPen(QPen(accent, sw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawEllipse(QPointF(d.x, d.y), d.radius, d.radius)
                self._draw_label(p, d.label, d.x - d.radius, d.y - d.radius, accent)
            elif d.kind in ("rect", "highlight") and d.w > 0 and d.h > 0:
                rect = QRectF(d.x, d.y, d.w, d.h)
                path = QPainterPath()
                path.addRoundedRect(rect, 10.0, 10.0)
                if d.kind == "highlight":
                    fill = QColor(d.accent_hex)
                    fill.setAlpha(46)
                    p.fillPath(path, fill)
                p.setPen(QPen(glow, sw + 5))
                p.drawPath(path)
                p.setPen(QPen(accent, sw))
                p.drawPath(path)
                self._draw_label(p, d.label, d.x, d.y, accent)
            elif d.kind in ("line", "arrow"):
                p1, p2 = QPointF(d.x, d.y), QPointF(d.x2, d.y2)
                p.setPen(QPen(glow, sw + 6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(p1, p2)
                p.setPen(QPen(accent, sw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(p1, p2)
                if d.kind == "arrow":
                    angle = math.atan2(d.y2 - d.y, d.x2 - d.x)
                    head_len = max(14.0, sw * 3.8)
                    spread = math.radians(27.0)
                    a1 = QPointF(d.x2 - head_len * math.cos(angle - spread), d.y2 - head_len * math.sin(angle - spread))
                    a2 = QPointF(d.x2 - head_len * math.cos(angle + spread), d.y2 - head_len * math.sin(angle + spread))
                    p.drawLine(p2, a1)
                    p.drawLine(p2, a2)
                self._draw_label(p, d.label, (d.x + d.x2) / 2.0, min(d.y, d.y2), accent)
            elif d.kind == "path" and len(d.points) >= 2:
                path = QPainterPath(QPointF(d.points[0][0], d.points[0][1]))
                for pt in d.points[1:]:
                    path.lineTo(QPointF(pt[0], pt[1]))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(glow, sw + 5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                p.drawPath(path)
                p.setPen(QPen(accent, sw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
                p.drawPath(path)
                self._draw_label(p, d.label, d.points[0][0], d.points[0][1], accent)

        def paintEvent(self, _event) -> None:  # noqa: N802
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if self._interactive:
                # Subtle border frame so user clearly knows screen is in interactive doodle mode
                p.fillRect(self.rect(), QColor(0, 0, 0, 12))
                p.setPen(QPen(QColor(255, 114, 70, 160), 3))
                p.drawRect(self.rect().adjusted(2, 2, -2, -2))
            for d in self._doodles:
                self._paint_item(p, d)
            if len(self._active_points) >= 2:
                live_item = DoodleItem(
                    id=0,
                    kind="path",
                    color="brush",
                    accent_hex=self._brush_hex,
                    stroke_width=self._brush_width,
                    points=self._active_points,
                )
                self._paint_item(p, live_item)

    class QtTextBoxManager:
        """Owns FloatingTextBox widgets + DoodleOverlayCanvas on the Qt GUI thread."""

        def __init__(self, *, endpoint_path: Path = OVERLAY_ENDPOINT_PATH, start_ipc: bool = True) -> None:
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                g = screen.availableGeometry()
                srect = (g.x(), g.y(), g.width(), g.height())
            else:
                srect = (0, 0, 1920, 1080)
            self.state = OverlayState(screen_rect=srect)
            self._widgets: dict[int, FloatingTextBox] = {}
            self._canvas = DoodleOverlayCanvas()
            self._toolbar = DoodleToolbar()
            self._canvas.stroke_finished.connect(self._on_user_stroke)
            self._canvas.exit_requested.connect(lambda: self.dispatch_gui({"op": "draw_mode", "enabled": False}))
            self._toolbar.color_picked.connect(lambda c: self.dispatch_gui({"op": "draw_mode", "color": c}))
            self._toolbar.width_picked.connect(lambda w: self.dispatch_gui({"op": "draw_mode", "stroke_width": w}))
            self._toolbar.undo_clicked.connect(lambda: self.dispatch_gui({"op": "draw_undo"}))
            self._toolbar.clear_clicked.connect(lambda: self.dispatch_gui({"op": "draw_clear"}))
            self._toolbar.done_clicked.connect(lambda: self.dispatch_gui({"op": "draw_mode", "enabled": False}))

            self._bridge = _DispatchBridge()
            self._bridge.request_received.connect(self._handle_on_gui_thread)
            self._endpoint_path = endpoint_path
            self._token = secrets.token_hex(24)
            self._sock: socket.socket | None = None
            self._ipc_stop = threading.Event()
            if start_ipc:
                self._start_ipc_server()

        def _on_user_stroke(self, points: list) -> None:
            self.state.add_doodle("path", points=points)
            self._sync_widgets()

        def _refresh_screen_rect(self) -> None:
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                g = screen.availableGeometry()
                self.state.set_screen_rect((g.x(), g.y(), g.width(), g.height()))

        def _handle_on_gui_thread(self, req: dict[str, Any], box: dict[str, Any], ev: threading.Event) -> None:
            try:
                box["resp"] = self.dispatch_gui(req)
            except Exception as exc:
                box["resp"] = {"ok": False, "error": str(exc)}
            finally:
                ev.set()

        def dispatch_gui(self, req: dict[str, Any]) -> dict[str, Any]:
            """Must run on the Qt GUI thread."""
            self._refresh_screen_rect()
            try:
                resp = self.state.apply_request(req)
            except KeyError as exc:
                return {"ok": False, "error": str(exc)}
            if resp.get("ok"):
                self._sync_widgets()
            return resp

        def dispatch_threadsafe(self, req: dict[str, Any], timeout_s: float = 3.0) -> dict[str, Any]:
            """Safe to call from ANY worker thread (runner, asyncio loop, IPC thread)."""
            ev = threading.Event()
            box: dict[str, Any] = {}
            self._bridge.request_received.emit(req, box, ev)
            if not ev.wait(timeout=timeout_s):
                return {"ok": False, "error": "overlay GUI dispatch timed out"}
            return box.get("resp") or {"ok": False, "error": "empty overlay response"}

        def _sync_widgets(self) -> None:
            active_ids = {b.id for b in self.state.list_boxes()}
            for dead_id in list(self._widgets):
                if dead_id not in active_ids:
                    w = self._widgets.pop(dead_id)
                    w.hide()
                    w.deleteLater()
            for spec in self.state.list_boxes():
                w = self._widgets.get(spec.id)
                if w is None:
                    w = FloatingTextBox(spec)
                    w.closed_by_user.connect(self._on_user_closed)
                    w.moved_by_user.connect(self._on_user_moved)
                    w.text_edited.connect(self._on_user_edited)
                    self._widgets[spec.id] = w
                    w.show()
                    w.raise_()
                else:
                    w.apply_spec(spec)
                    if not w.isVisible():
                        w.show()
                    w.raise_()
            # Sync full-screen doodle canvas & interactive toolbar
            self._canvas.sync(
                self.state.list_doodles(),
                interactive=self.state.draw_mode,
                brush_hex=self.state.brush_hex,
                brush_width=self.state.brush_width,
            )
            if self.state.draw_mode:
                self._toolbar.adjustSize()
                screen = QGuiApplication.primaryScreen()
                if screen is not None:
                    ag = screen.availableGeometry()
                    tx = ag.x() + (ag.width() - self._toolbar.width()) // 2
                    ty = ag.y() + 18
                    self._toolbar.move(tx, ty)
                if not self._toolbar.isVisible():
                    self._toolbar.show()
                self._toolbar.raise_()
            elif self._toolbar.isVisible():
                self._toolbar.hide()

        def _on_user_closed(self, box_id: int) -> None:
            try:
                self.state.remove(box_id)
            except KeyError:
                pass
            self._sync_widgets()

        def _on_user_moved(self, box_id: int, x: int, y: int) -> None:
            try:
                self.state.update(box_id, x=x, y=y)
            except KeyError:
                pass

        def _on_user_edited(self, box_id: int, text: str) -> None:
            if box_id in self.state._boxes:
                self.state._boxes[box_id].text = text

        def _start_ipc_server(self) -> None:
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.bind(("127.0.0.1", 0))
                sock.listen(8)
                sock.settimeout(0.5)
                port = int(sock.getsockname()[1])
                self._sock = sock
                self._endpoint_path.parent.mkdir(parents=True, exist_ok=True)
                self._endpoint_path.write_text(
                    json.dumps({"port": port, "token": self._token, "pid": os.getpid()}),
                    encoding="utf-8",
                )
                threading.Thread(target=self._ipc_loop, name="freefall-overlay-ipc", daemon=True).start()
            except OSError:
                self._sock = None

        def _ipc_loop(self) -> None:
            assert self._sock is not None
            while not self._ipc_stop.is_set():
                try:
                    conn, _addr = self._sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

        def _handle_conn(self, conn: socket.socket) -> None:
            try:
                conn.settimeout(2.0)
                buf = b""
                while b"\n" not in buf and len(buf) < 1 << 20:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                if not buf:
                    return
                req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
                if not isinstance(req, dict) or req.get("token") != self._token:
                    resp = {"ok": False, "error": "unauthorized"}
                else:
                    resp = self.dispatch_threadsafe(req)
                conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
            except Exception as exc:
                try:
                    conn.sendall((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode("utf-8"))
                except Exception:
                    pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

        def close(self) -> None:
            self._ipc_stop.set()
            if self._sock is not None:
                try:
                    self._sock.close()
                except Exception:
                    pass
                self._sock = None
            try:
                if self._endpoint_path.is_file():
                    data = json.loads(self._endpoint_path.read_text(encoding="utf-8"))
                    if data.get("pid") == os.getpid():
                        self._endpoint_path.unlink(missing_ok=True)
            except Exception:
                pass
            for w in list(self._widgets.values()):
                try:
                    w.close()
                except Exception:
                    pass
            self._widgets.clear()
            for extra in (self._toolbar, self._canvas):
                try:
                    extra.close()
                except Exception:
                    pass

    return FloatingTextBox, QtTextBoxManager


def create_qt_manager(*, endpoint_path: Path = OVERLAY_ENDPOINT_PATH, start_ipc: bool = True):
    _cls, mgr_cls = _build_qt_classes()
    return mgr_cls(endpoint_path=endpoint_path, start_ipc=start_ipc)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="freefall-overlay", description="Headless Qt host for Skydive floating screen text boxes")
    p.add_argument("--serve", action="store_true", help="run the background overlay host")
    p.add_argument("--endpoint", default=str(OVERLAY_ENDPOINT_PATH))
    args = p.parse_args(argv)

    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import QApplication

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setFont(QFont("Microsoft YaHei UI", 10))
    mgr = create_qt_manager(endpoint_path=Path(args.endpoint), start_ipc=True)
    try:
        return app.exec()
    finally:
        mgr.close()


if __name__ == "__main__":
    raise SystemExit(main())
