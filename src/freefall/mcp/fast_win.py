"""Dedicated high-speed Windows Computer-Use MCP server (`freefall-fast-mcp`).

Built on the fast hybrid perception engine:
- Instant Win32 window table & foreground activation (< 10 ms)
- Cached foreground UI Automation (`#N` elements, password-safe, bounded timeout)
- Smart hybrid vision: skips screenshots when UIA coverage is rich (~15-35 ms,
  ~70% fewer tokens), automatically attaches a fast 960px JPEG (or foreground
  window crop) when UIA is sparse or requested
- Batch multi-step `desktop_act` with post-action fast settle + inline updated
  state in a single round-trip
- Native Win32 Unicode clipboard read/write for instant, IME-safe text entry
- Built-in Freefall SafetyGate deny rules and dry-run/live mode toggle

Transports:
- stdio (default): plug directly into Claude Code, Cursor, Codex, Antigravity
- Streamable HTTP (`--http 127.0.0.1:8767`): requires `FREEFALL_MCP_TOKEN`
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import hmac
import io
import json
import os
import sys
import threading
import time
from contextlib import asynccontextmanager
from ctypes import wintypes
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import Settings
from mcp.types import ImageContent, TextContent
from PIL import Image
from starlette.responses import Response

from ..act.backend import make_input_backend
from ..act.executor import Executor
from ..act.windows import _APP_ALIASES, resolve_open_target
from ..capture.backends import make_backend
from ..capture.displays import cursor_position, pick_display
from ..capture.gate import downscale, encode_jpeg
from ..clock import SessionClock
from ..commands import Command, Rejected, parse_line
from ..elements import ElementTable
from ..safety.gate import SafetyGate
from ..safety.killswitch import KillSwitch
from ..types import DisplayGeometry, Frame
from ..win_overlay import OverlayClient
from ..win_uia import (
    WindowsPerception,
    activate_app_window,
    activate_window,
    foreground_hwnd,
    format_window_context,
    list_visible_windows,
    match_window,
    table_actionable_count,
)

ScreenshotPolicy = Literal["auto", "always", "never"]
ReturnStatePolicy = Literal["auto", "text", "screenshot", "none"]
CaptureTarget = Literal["screen", "foreground"]
MCPMode = Literal["live", "dry-run"]

SERVER_INSTRUCTIONS = """\
Freefall Fast Windows Computer-Use MCP — ultra-fast hybrid UIA + vision desktop control.

Recommended workflow for maximum speed and accuracy:
1. Call `desktop_state()` first (default `include_screenshot="auto"`):
   - You immediately get `foreground`, `open_windows`, and numbered UIA controls `#1..#N`.
   - When UIA coverage is rich (`vision_hint="uia_rich"`), no heavy screenshot is sent (~15-35 ms).
   - When UIA is sparse (e.g. WeChat custom canvas, games, images), a fast JPEG is attached automatically.
2. Prefer `window_focus("WeChat")` or `open "WeChat"` to switch/launch apps (< 10 ms).
3. Batch confident steps in ONE `desktop_act(lines=[...])` call instead of one tool call per click:
   - Element commands (most accurate): `press #5`, `focus #2`, `type #2 "hello"`
   - Pointer/keyboard: `click X Y`, `double X Y`, `drag X1 Y1 X2 Y2`, `scroll X Y 0 360`, `press ctrl+l`, `type "text"`
   - `desktop_act` automatically settles and returns the updated state (`return_state="auto"`), cutting round-trips in half.
4. For long text or Chinese text (especially under IME), prefer `desktop_clipboard(action="paste", text="...")`
   after focusing the input box, or `type #N "..."`.
5. Need to inspect pixels or zoom in? Call `desktop_screenshot(target="foreground")` or pass `region=[x, y, w, h]`.
6. Use `desktop_textbox(...)` to show/recolor/resize/move/close floating temporary Skydive-style text boxes on screen.
7. Use `desktop_draw(...)` to draw temporary circles, arrows, highlights, rectangles, lines, freehand paths, or toggle interactive screen doodling.
"""


# ---------------------------------------------------------------------------
# Fast Win32 Unicode clipboard helpers (zero external dependencies)
# ---------------------------------------------------------------------------

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

if sys.platform == "win32":
    _u32 = ctypes.WinDLL("user32", use_last_error=True)
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _u32.OpenClipboard.argtypes = [wintypes.HWND]
    _u32.OpenClipboard.restype = wintypes.BOOL
    _u32.CloseClipboard.argtypes = []
    _u32.CloseClipboard.restype = wintypes.BOOL
    _u32.EmptyClipboard.argtypes = []
    _u32.EmptyClipboard.restype = wintypes.BOOL
    _u32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    _u32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    _u32.GetClipboardData.argtypes = [wintypes.UINT]
    _u32.GetClipboardData.restype = wintypes.HANDLE
    _u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    _u32.SetClipboardData.restype = wintypes.HANDLE

    _k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _k32.GlobalAlloc.restype = wintypes.HGLOBAL
    _k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    _k32.GlobalLock.restype = ctypes.c_void_p
    _k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    _k32.GlobalUnlock.restype = wintypes.BOOL
    _k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    _k32.GlobalFree.restype = wintypes.HGLOBAL


def _open_clipboard_retry(retries: int = 5) -> bool:
    if sys.platform != "win32":
        return False
    for _ in range(retries):
        if _u32.OpenClipboard(None):
            return True
        time.sleep(0.01)
    return False


def clipboard_get_text() -> str:
    """Read Unicode text from the Windows clipboard."""
    if sys.platform != "win32":
        raise RuntimeError("Windows clipboard requires win32")
    if not _open_clipboard_retry():
        raise OSError("could not open clipboard (busy)")
    try:
        if not _u32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ""
        handle = _u32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = _k32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            _k32.GlobalUnlock(handle)
    finally:
        _u32.CloseClipboard()


def clipboard_set_text(text: str) -> None:
    """Write Unicode text to the Windows clipboard."""
    if sys.platform != "win32":
        raise RuntimeError("Windows clipboard requires win32")
    raw = (text + "\x00").encode("utf-16-le")
    if not _open_clipboard_retry():
        raise OSError("could not open clipboard (busy)")
    hmem = None
    try:
        _u32.EmptyClipboard()
        hmem = _k32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
        if not hmem:
            raise MemoryError("GlobalAlloc failed for clipboard")
        ptr = _k32.GlobalLock(hmem)
        if not ptr:
            raise MemoryError("GlobalLock failed for clipboard")
        try:
            ctypes.memmove(ptr, raw, len(raw))
        finally:
            _k32.GlobalUnlock(hmem)
        if not _u32.SetClipboardData(CF_UNICODETEXT, hmem):
            raise OSError(f"SetClipboardData failed ({ctypes.get_last_error()})")
        hmem = None  # ownership transferred to Windows
    finally:
        if hmem:
            _k32.GlobalFree(hmem)
        _u32.CloseClipboard()


# ---------------------------------------------------------------------------
# Stateful fast desktop engine shared across MCP tool calls
# ---------------------------------------------------------------------------


class FastDesktopEngine:
    """Persistent, thread-safe fast Windows desktop perception + action engine."""

    def __init__(
        self,
        *,
        live: bool = True,
        default_max_edge: int = 960,
        default_jpeg_quality: int = 65,
        display_index: int = 0,
        perception: WindowsPerception | None = None,
        capture_backend=None,
        input_backend=None,
        display_picker=None,
        cursor_fn=None,
        clipboard_reader=None,
        clipboard_writer=None,
        overlay_client: OverlayClient | None = None,
    ) -> None:
        self.live = live
        self.default_max_edge = default_max_edge
        self.default_jpeg_quality = default_jpeg_quality
        self.display_index = display_index

        self._clock = SessionClock()
        self._killswitch = KillSwitch()
        self._perception = perception
        self._capture_backend = capture_backend
        self._input_backend = input_backend
        self._display_picker = display_picker or pick_display
        self._cursor_fn = cursor_fn or cursor_position
        self._clipboard_reader = clipboard_reader or clipboard_get_text
        self._clipboard_writer = clipboard_writer or clipboard_set_text
        self._overlay_client = overlay_client or OverlayClient()

        self._gate = SafetyGate(decider=None, live=live, confirmations=False)
        self._executor: Executor | None = None
        self._lock = threading.Lock()
        self._frame_seq = 0
        self.last_frame: Frame | None = None
        self.last_table: ElementTable | None = None
        self.last_display: DisplayGeometry | None = None

    def _ensure_perception(self) -> WindowsPerception:
        if self._perception is None:
            self._perception = WindowsPerception(uia_timeout_s=0.22)
        return self._perception

    def _ensure_capture_backend(self):
        if self._capture_backend is None:
            self._capture_backend = make_backend("mss")
        return self._capture_backend

    def _ensure_executor(self) -> Executor:
        if self._executor is None:
            backend = self._input_backend if self._input_backend is not None else make_input_backend(self.live)
            if hasattr(backend, "_overlay_client"):
                backend._overlay_client = self._overlay_client
            self._input_backend = backend
            self._executor = Executor(backend, self._clock, self._killswitch, live=self.live)
        return self._executor

    def set_mode(self, mode: MCPMode) -> dict[str, Any]:
        live = mode == "live"
        if live != self.live:
            self.live = live
            self._gate = SafetyGate(decider=None, live=live, confirmations=False)
            if self._executor is not None:
                self._executor.release_all()
            self._input_backend = None
            self._executor = None
        return {"mode": "live" if self.live else "dry-run"}

    def _get_display(self) -> DisplayGeometry:
        disp = self._display_picker(self.display_index)
        self.last_display = disp
        return disp

    def _logical_frame_size(self, display: DisplayGeometry, max_edge: int) -> tuple[int, int]:
        w, h = int(display.width_pt), int(display.height_pt)
        long_edge = max(w, h)
        if long_edge <= max_edge or long_edge <= 0:
            return max(1, w), max(1, h)
        scale = max_edge / long_edge
        return max(1, round(w * scale)), max(1, round(h * scale))

    def _grab_image(
        self,
        display: DisplayGeometry,
        *,
        max_edge: int,
        quality: int,
        target: CaptureTarget = "screen",
        region: list[int] | None = None,
        foreground_rect: tuple[int, int, int, int] | None = None,
    ) -> tuple[bytes, int, int, dict[str, Any], float]:
        """Capture full screen, foreground window, or ROI crop quickly."""
        t0 = time.perf_counter()
        backend = self._ensure_capture_backend()

        if region is not None and len(region) == 4:
            rx, ry, rw, rh = [int(v) for v in region]
            if rw <= 0 or rh <= 0:
                raise ValueError("region width and height must be positive")
            # Region is in frame coordinates of the last/current logical frame size.
            fw, fh = self._logical_frame_size(display, max_edge)
            sx = display.width_pt / max(1, fw)
            sy = display.height_pt / max(1, fh)
            sub_disp = DisplayGeometry(
                display_id=display.display_id,
                x=display.x + rx * sx,
                y=display.y + ry * sy,
                width_pt=min(display.width_pt, rw * sx),
                height_pt=min(display.height_pt, rh * sy),
                scale=display.scale,
                is_main=display.is_main,
            )
            img = backend.grab(sub_disp, max(max_edge, 1280))
            meta = {"target": "region", "region_frame": [rx, ry, rw, rh], "origin_px": [round(sub_disp.x), round(sub_disp.y)]}
        elif target == "foreground" and foreground_rect is not None and foreground_rect[2] > 20 and foreground_rect[3] > 20:
            fx, fy, fw_px, fh_px = foreground_rect
            # Clamp to the active display bounds.
            left = max(int(display.x), fx)
            top = max(int(display.y), fy)
            right = min(int(display.x + display.width_pt), fx + fw_px)
            bottom = min(int(display.y + display.height_pt), fy + fh_px)
            if right - left > 20 and bottom - top > 20:
                sub_disp = DisplayGeometry(
                    display_id=display.display_id,
                    x=float(left),
                    y=float(top),
                    width_pt=float(right - left),
                    height_pt=float(bottom - top),
                    scale=display.scale,
                    is_main=display.is_main,
                )
                img = backend.grab(sub_disp, max_edge)
                meta = {"target": "foreground", "origin_px": [left, top], "source_px": [right - left, bottom - top]}
            else:
                img = backend.grab(display, max_edge)
                meta = {"target": "screen", "origin_px": [int(display.x), int(display.y)]}
        else:
            img = backend.grab(display, max_edge)
            meta = {"target": "screen", "origin_px": [int(display.x), int(display.y)]}

        jpeg = encode_jpeg(img, quality)
        ms = round((time.perf_counter() - t0) * 1000, 1)
        return jpeg, img.width, img.height, meta, ms

    def list_windows(self, limit: int = 20) -> dict[str, Any]:
        t0 = time.perf_counter()
        perc = self._ensure_perception()
        fg, windows = perc.snapshot_windows()
        ms = round((time.perf_counter() - t0) * 1000, 1)
        return {
            "elapsed_ms": ms,
            "foreground": _win_dict(fg) if fg else None,
            "windows": [_win_dict(w) for w in windows[: max(1, min(50, limit))]],
        }

    def focus_window(self, app_or_title: str, *, launch_if_missing: bool = True) -> dict[str, Any]:
        t0 = time.perf_counter()
        query = app_or_title.strip()
        if not query:
            raise ValueError("app_or_title must not be empty")
        if not self.live:
            return {"ok": True, "dry_run": True, "action": f'focus "{query}"', "elapsed_ms": 0.0}

        win = activate_app_window(query, extra_aliases=_APP_ALIASES)
        if win is not None:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            return {"ok": True, "activated": True, "launched": False, "window": _win_dict(win), "elapsed_ms": ms}

        if not launch_if_missing:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            return {"ok": False, "activated": False, "launched": False, "error": f"window_not_found: {query!r}", "elapsed_ms": ms}

        target = resolve_open_target(query)
        if target is None:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            return {"ok": False, "activated": False, "launched": False, "error": f"app_not_found: {query!r}", "elapsed_ms": ms}
        os.startfile(target)  # noqa: S606
        ms = round((time.perf_counter() - t0) * 1000, 1)
        return {"ok": True, "activated": False, "launched": True, "target": target, "elapsed_ms": ms}

    def observe_state(
        self,
        *,
        include_screenshot: ScreenshotPolicy = "auto",
        max_edge: int | None = None,
        jpeg_quality: int | None = None,
        screenshot_target: CaptureTarget = "screen",
        element_limit: int = 120,
    ) -> tuple[dict[str, Any], bytes | None]:
        """Fast hybrid desktop observation: windows + cached UIA + optional JPEG."""
        t0 = time.perf_counter()
        edge = max(480, min(1920, int(max_edge or self.default_max_edge)))
        qual = max(35, min(95, int(jpeg_quality or self.default_jpeg_quality)))
        display = self._get_display()
        fw, fh = self._logical_frame_size(display, edge)

        with self._lock:
            self._frame_seq += 1
            seq = self._frame_seq

        stub_frame = Frame(jpeg=b"", width=fw, height=fh, t=self._clock.now(), seq=seq, display=display)
        perc = self._ensure_perception()
        table, win_lines, windows, uia_ms = perc.read_turn_state(stub_frame)
        fg = perc.last_foreground
        act_count = table_actionable_count(table)

        need_image = (
            include_screenshot == "always"
            or (include_screenshot == "auto" and act_count < 6)
        )
        jpeg_bytes: bytes | None = None
        capture_ms = 0.0
        img_meta: dict[str, Any] = {}
        img_w, img_h = fw, fh

        if need_image:
            jpeg_bytes, img_w, img_h, img_meta, capture_ms = self._grab_image(
                display,
                max_edge=edge,
                quality=qual,
                target=screenshot_target,
                foreground_rect=fg.rect if fg else None,
            )
            frame = Frame(jpeg=jpeg_bytes, width=img_w, height=img_h, t=self._clock.now(), seq=seq, display=display)
            # Re-align element table if screenshot was full-screen at a different size.
            if table is not None and screenshot_target == "screen" and (img_w, img_h) != (fw, fh):
                table, win_lines, windows, uia_ms = perc.read_turn_state(frame)
                act_count = table_actionable_count(table)
        else:
            frame = stub_frame

        self.last_frame = frame
        self.last_table = table

        cur_px: list[int] | None = None
        try:
            gx, gy = self._cursor_fn()
            cx = round((gx - display.x) * fw / max(1.0, display.width_pt))
            cy = round((gy - display.y) * fh / max(1.0, display.height_pt))
            cur_px = [cx, cy]
        except Exception:
            pass

        total_ms = round((time.perf_counter() - t0) * 1000, 1)
        payload: dict[str, Any] = {
            "mode": "live" if self.live else "dry-run",
            "frame_seq": seq,
            "coordinate_space": f"{fw}x{fh}",
            "display_px": [int(display.width_pt), int(display.height_pt)],
            "cursor": cur_px,
            "foreground": _win_dict(fg) if fg else None,
            "open_windows": [_win_dict(w) for w in windows[:12]],
            "window_summary": win_lines,
            "uia_element_count": len(table) if table else 0,
            "uia_actionable_count": act_count,
            "elements": table.lines("pixels", limit=max(1, min(150, element_limit))) if table else [],
            "elements_truncated": bool(table and table.truncated),
            "vision_hint": "uia_rich" if act_count >= 6 else "uia_sparse_screenshot_recommended",
            "screenshot_attached": jpeg_bytes is not None,
            "timings_ms": {"uia": uia_ms, "capture": capture_ms, "total": total_ms},
        }
        if jpeg_bytes is not None:
            payload["screenshot"] = {
                "width": img_w,
                "height": img_h,
                "kb": round(len(jpeg_bytes) / 1024, 1),
                **img_meta,
            }
        return payload, jpeg_bytes

    def take_screenshot(
        self,
        *,
        target: CaptureTarget = "screen",
        region: list[int] | None = None,
        max_edge: int | None = None,
        jpeg_quality: int | None = None,
    ) -> tuple[dict[str, Any], bytes]:
        edge = max(480, min(1920, int(max_edge or self.default_max_edge)))
        qual = max(40, min(95, int(jpeg_quality or self.default_jpeg_quality)))
        display = self._get_display()
        perc = self._ensure_perception()
        fg, _ = perc.snapshot_windows()
        jpeg, w, h, meta, ms = self._grab_image(
            display,
            max_edge=edge,
            quality=qual,
            target=target,
            region=region,
            foreground_rect=fg.rect if fg else None,
        )
        with self._lock:
            self._frame_seq += 1
            seq = self._frame_seq
        if target == "screen" and region is None:
            self.last_frame = Frame(jpeg=jpeg, width=w, height=h, t=self._clock.now(), seq=seq, display=display)
        return {
            "frame_seq": seq,
            "width": w,
            "height": h,
            "display_px": [int(display.width_pt), int(display.height_pt)],
            "kb": round(len(jpeg) / 1024, 1),
            "capture_ms": ms,
            **meta,
        }, jpeg

    async def execute_batch(
        self,
        lines: list[str],
        *,
        settle_ms: int = 250,
        return_state: ReturnStatePolicy = "auto",
    ) -> tuple[dict[str, Any], bytes | None]:
        """Validate, safety-check, and run a batch of Freefall commands in one call."""
        t0 = time.perf_counter()
        if not lines:
            raise ValueError("lines must contain at least one command")
        if len(lines) > 20:
            raise ValueError("at most 20 commands per batch")

        display = self._get_display()
        frame = self.last_frame
        if frame is None:
            fw, fh = self._logical_frame_size(display, self.default_max_edge)
            frame = Frame(jpeg=b"", width=fw, height=fh, t=self._clock.now(), seq=0, display=display)
        table = self.last_table
        executor = self._ensure_executor()
        fg_before = foreground_hwnd()

        results: list[dict[str, Any]] = []
        had_error = False
        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue
            parsed = parse_line(line, width=frame.width, height=frame.height, elements=table)
            if isinstance(parsed, Rejected):
                had_error = True
                results.append({"line": line, "status": "rejected", "error": parsed.reason})
                break
            verdict = await self._gate.check(parsed, frame, f"mcp batch: {line}")
            if verdict.action == "deny":
                had_error = True
                results.append({"line": line, "status": "denied", "error": verdict.reason})
                break
            res = await executor.execute(parsed, frame)
            if res.error:
                had_error = True
                results.append({"line": line, "status": "error", "error": res.error})
                break
            results.append({"line": line, "status": "ok" if self.live else "dry-run"})

        # Fast event-driven settle (never wastes full seconds when UI responds quickly).
        if self.live and settle_ms > 0 and results and not had_error:
            budget_s = min(2.0, max(0.0, settle_ms / 1000.0))
            deadline = time.monotonic() + budget_s
            while time.monotonic() < deadline:
                cur_fg = foreground_hwnd()
                if fg_before and cur_fg and cur_fg != fg_before:
                    await asyncio.sleep(0.08)
                    break
                await asyncio.sleep(min(0.03, max(0.0, deadline - time.monotonic())))

        exec_ms = round((time.perf_counter() - t0) * 1000, 1)
        out: dict[str, Any] = {
            "mode": "live" if self.live else "dry-run",
            "ok": not had_error,
            "results": results,
            "exec_ms": exec_ms,
        }
        jpeg: bytes | None = None
        if return_state != "none":
            policy: ScreenshotPolicy = (
                "always"
                if (return_state == "screenshot" or had_error)
                else ("never" if return_state == "text" else "auto")
            )
            state, jpeg = await asyncio.to_thread(self.observe_state, include_screenshot=policy)
            out["state"] = state
        return out, jpeg

    async def clipboard_op(
        self,
        *,
        action: Literal["get", "set", "paste"],
        text: str | None = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if action == "get":
            content = self._clipboard_reader()
            return {"ok": True, "action": "get", "text": content, "length": len(content), "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)}
        if text is None:
            raise ValueError(f"text is required for clipboard action {action!r}")
        if not self.live:
            return {"ok": True, "dry_run": True, "action": action, "length": len(text), "elapsed_ms": 0.0}
        self._clipboard_writer(text)
        if action == "paste":
            executor = self._ensure_executor()
            cmd = parse_line("press control+v")
            assert isinstance(cmd, Command)
            res = await executor.execute(cmd, self.last_frame)
            if res.error:
                return {"ok": False, "action": "paste", "error": res.error}
        return {"ok": True, "action": action, "length": len(text), "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)}

    def textbox_op(
        self,
        *,
        action: Literal["add", "set", "remove", "clear", "list"],
        id: int | None = None,
        text: str | None = None,
        pos: str | None = None,
        x: int | None = None,
        y: int | None = None,
        dx: int | None = None,
        dy: int | None = None,
        color: str | None = None,
        bg_color: str | None = None,
        font_size: str | int | None = None,
        width: int | None = None,
        height: int | None = None,
        opacity: float | None = None,
        ttl_s: float | None = None,
    ) -> dict[str, Any]:
        if not self.live and action != "list":
            return {"ok": True, "dry_run": True, "action": action, "id": id, "text": text}
        req: dict[str, Any] = {"op": action}
        if id is not None:
            req["id"] = id
        if text is not None:
            req["text"] = text
        if pos is not None:
            req["pos"] = pos
        if x is not None:
            req["x"] = x
        if y is not None:
            req["y"] = y
        if dx is not None:
            req["dx"] = dx
        if dy is not None:
            req["dy"] = dy
        if color is not None:
            req["color"] = color
        if bg_color is not None:
            req["bg_color"] = bg_color
        if font_size is not None:
            req["font_size"] = font_size
        if width is not None:
            req["width"] = width
        if height is not None:
            req["height"] = height
        if opacity is not None:
            req["opacity"] = opacity
        if ttl_s is not None:
            req["ttl_s"] = ttl_s
        if (x is not None or y is not None) and self.last_frame is not None:
            req["frame_size"] = [self.last_frame.width, self.last_frame.height]
        return self._overlay_client.call(req)

    def draw_op(
        self,
        *,
        action: Literal["circle", "arrow", "highlight", "rect", "line", "path", "mode", "undo", "clear", "list"],
        color: str | None = None,
        stroke_width: int | None = None,
        x: int | None = None,
        y: int | None = None,
        x2: int | None = None,
        y2: int | None = None,
        w: int | None = None,
        h: int | None = None,
        radius: int | None = None,
        points: list[list[int]] | None = None,
        label: str | None = None,
        enabled: bool | None = None,
        ttl_s: float | None = None,
    ) -> dict[str, Any]:
        if not self.live and action != "list":
            return {"ok": True, "dry_run": True, "action": action}
        if action in ("undo", "clear", "list"):
            return self._overlay_client.call({"op": f"draw_{action}"})
        if action == "mode":
            req: dict[str, Any] = {"op": "draw_mode", "enabled": enabled}
            if color is not None:
                req["color"] = color
            if stroke_width is not None:
                req["stroke_width"] = stroke_width
            return self._overlay_client.call(req)
        req = {"op": "draw_add", "kind": action}
        if color is not None:
            req["color"] = color
        if stroke_width is not None:
            req["stroke_width"] = stroke_width
        if x is not None:
            req["x"] = x
        if y is not None:
            req["y"] = y
        if x2 is not None:
            req["x2"] = x2
        if y2 is not None:
            req["y2"] = y2
        if w is not None:
            req["w"] = w
        if h is not None:
            req["h"] = h
        if radius is not None:
            req["radius"] = radius
        if points is not None:
            req["points"] = points
        if label is not None:
            req["label"] = label
        if ttl_s is not None:
            req["ttl_s"] = ttl_s
        if self.last_frame is not None and self.last_frame.width > 0 and self.last_frame.height > 0:
            req["frame_size"] = [self.last_frame.width, self.last_frame.height]
        return self._overlay_client.call(req)

    def close(self) -> None:
        if self._executor is not None:
            try:
                self._executor.release_all()
            except Exception:
                pass
        if self._perception is not None:
            try:
                self._perception.close()
            except Exception:
                pass
            self._perception = None
        if self._capture_backend is not None:
            closer = getattr(self._capture_backend, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass
            self._capture_backend = None


def _win_dict(w) -> dict[str, Any]:
    return {
        "hwnd": w.hwnd,
        "exe": w.exe,
        "title": w.title,
        "rect": list(w.rect),
        "minimized": w.minimized,
        "foreground": w.foreground,
    }


def _to_mcp_content(payload: dict[str, Any], jpeg: bytes | None) -> list[TextContent | ImageContent]:
    items: list[TextContent | ImageContent] = [
        TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))
    ]
    if jpeg is not None:
        b64 = base64.b64encode(jpeg).decode("ascii")
        items.append(ImageContent(type="image", data=b64, mimeType="image/jpeg"))
    return items


class _LocalTokenHTTP(FastMCP):
    """Streamable HTTP MCP server restricted to 127.0.0.1 with Bearer token auth."""

    def streamable_http_app(self):
        token = os.environ.get("FREEFALL_MCP_TOKEN", "")
        if len(token) < 32 or not token.isascii() or not token.isprintable() or " " in token:
            raise ValueError("Set FREEFALL_MCP_TOKEN to a random token (32+ printable ASCII characters, no spaces)")
        expected = ("Bearer " + token).encode()
        app = super().streamable_http_app()

        def authenticate(next_app):
            async def handle(scope, receive, send):
                if scope["type"] == "http":
                    values = [v for k, v in scope["headers"] if k.lower() == b"authorization"]
                    if len(values) != 1 or not hmac.compare_digest(values[0], expected):
                        return await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                await next_app(scope, receive, send)

            return handle

        app.add_middleware(authenticate)
        return app


def build_fast_mcp(
    engine: FastDesktopEngine | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8767,
    http: bool = False,
    live: bool = True,
    max_edge: int = 960,
) -> FastMCP:
    """Create the FastMCP instance exposing Freefall's fast Windows Computer-Use tools."""
    eng = engine or FastDesktopEngine(live=live, default_max_edge=max_edge)

    @asynccontextmanager
    async def lifespan(_server):
        try:
            yield {}
        finally:
            eng.close()

    Settings.model_rebuild()
    cls = _LocalTokenHTTP if http else FastMCP
    mcp = cls(
        "freefall-fast-desktop",
        instructions=SERVER_INSTRUCTIONS,
        host=host,
        port=port,
        stateless_http=http,
        lifespan=None if http else lifespan,
    )

    @mcp.tool()
    async def desktop_state(
        include_screenshot: ScreenshotPolicy = "auto",
        max_edge: int = 960,
        screenshot_target: CaptureTarget = "screen",
        element_limit: int = 120,
    ):
        """Read current Windows desktop state in ~15-35 ms: foreground window, open windows,
        and numbered UIA controls (`#1 button "Send" @880,710`).

        - `include_screenshot="auto"` (default, fastest): omits the image when foreground UIA
          already lists >= 6 actionable controls; attaches a fast JPEG automatically when UIA
          is sparse (e.g. custom canvas, WeChat chat area, games).
        - `include_screenshot="never"`: pure text (~15 ms, zero vision tokens).
        - `include_screenshot="always"`: always attaches a JPEG (`screen` or `foreground` crop).
        """
        payload, jpeg = await asyncio.to_thread(
            eng.observe_state,
            include_screenshot=include_screenshot,
            max_edge=max_edge,
            screenshot_target=screenshot_target,
            element_limit=element_limit,
        )
        return _to_mcp_content(payload, jpeg)

    @mcp.tool()
    async def desktop_act(
        lines: list[str],
        settle_ms: int = 250,
        return_state: ReturnStatePolicy = "auto",
    ):
        """Execute 1..20 desktop commands in a single fast round-trip, then settle and return
        the updated desktop state automatically (`return_state="auto"`).

        Supported command lines:
        - `open "WeChat"` (instant activate if already open, else launch)
        - `press #N` / `focus #N` / `type #N "text"` (exact UIA element from `desktop_state`)
        - `click X Y [left|right|middle] [xN]` / `double X Y` / `move X Y`
        - `drag X1 Y1 X2 Y2` / `scroll X Y DX DY`
        - `type "text"` / `press ctrl+l` / `press return` / `wait MS`
        """
        payload, jpeg = await eng.execute_batch(lines, settle_ms=settle_ms, return_state=return_state)
        return _to_mcp_content(payload, jpeg)

    @mcp.tool()
    async def window_list(limit: int = 20) -> dict[str, Any]:
        """List visible top-level Windows desktop windows in Z-order (< 3 ms)."""
        return await asyncio.to_thread(eng.list_windows, limit)

    @mcp.tool()
    async def window_focus(app_or_title: str, launch_if_missing: bool = True) -> dict[str, Any]:
        """Instantly bring an already-open app window to the foreground (< 10 ms, restoring if
        minimized), supporting Chinese/English aliases (e.g. 'WeChat'/'微信', 'Chrome', 'VSCode').
        Launches the app if not yet running when `launch_if_missing=True`."""
        return await asyncio.to_thread(eng.focus_window, app_or_title, launch_if_missing=launch_if_missing)

    @mcp.tool()
    async def desktop_screenshot(
        target: CaptureTarget = "foreground",
        region: list[int] | None = None,
        max_edge: int = 960,
        jpeg_quality: int = 70,
    ):
        """Capture a fast JPEG screenshot of the foreground window (`target="foreground"`, crispest
        and smallest), the full display (`target="screen"`), or a zoomed ROI `region=[x, y, w, h]`
        in the coordinate space reported by `desktop_state`."""
        payload, jpeg = await asyncio.to_thread(
            eng.take_screenshot,
            target=target,
            region=region,
            max_edge=max_edge,
            jpeg_quality=jpeg_quality,
        )
        return _to_mcp_content(payload, jpeg)

    @mcp.tool()
    async def desktop_clipboard(
        action: Literal["get", "set", "paste"] = "get",
        text: str | None = None,
    ) -> dict[str, Any]:
        """Read, write, or instantly paste (`Ctrl+V`) Unicode text via the Windows clipboard.
        Prefer `action="paste"` for long paragraphs, code, or Chinese text under IME."""
        return await eng.clipboard_op(action=action, text=text)

    @mcp.tool()
    async def desktop_set_mode(mode: MCPMode) -> dict[str, Any]:
        """Switch between `live` (real Windows input) and `dry-run` (simulate without injecting)."""
        return eng.set_mode(mode)

    @mcp.tool()
    async def desktop_textbox(
        action: Literal["add", "set", "remove", "clear", "list"] = "add",
        id: int | None = None,
        text: str | None = None,
        pos: str | None = None,
        x: int | None = None,
        y: int | None = None,
        dx: int | None = None,
        dy: int | None = None,
        color: str | None = None,
        bg_color: str | None = None,
        font_size: str | int | None = None,
        width: int | None = None,
        height: int | None = None,
        opacity: float | None = None,
        ttl_s: float | None = None,
    ) -> dict[str, Any]:
        """Create, update, recolor, resize, move, list, or close Skydive-style floating temporary
        text boxes on the Windows screen.

        - `pos`: `center`, `top-left`, `top-center`, `top-right`, `bottom-left`, `bottom-center`,
          `bottom-right`, `left`, `right` (or exact `x`, `y`, or relative `dx`, `dy`).
        - `color` / `bg_color`: named presets (`coral`, `red`, `orange`, `amber`, `yellow`, `green`,
          `cyan`, `blue`, `purple`, `pink`, `white`, `black`, `dark`, or Chinese names like `红色`/`蓝色`)
          or `#RRGGBB` hex.
        - `font_size`: `xs`/`sm`/`md`/`lg`/`xl`/`xxl` or pixel integer (`10..120`).
        """
        return await asyncio.to_thread(
            eng.textbox_op,
            action=action,
            id=id,
            text=text,
            pos=pos,
            x=x,
            y=y,
            dx=dx,
            dy=dy,
            color=color,
            bg_color=bg_color,
            font_size=font_size,
            width=width,
            height=height,
            opacity=opacity,
            ttl_s=ttl_s,
        )

    @mcp.tool()
    async def desktop_draw(
        action: Literal["circle", "arrow", "highlight", "rect", "line", "path", "mode", "undo", "clear", "list"] = "circle",
        color: str | None = None,
        stroke_width: int | None = None,
        x: int | None = None,
        y: int | None = None,
        x2: int | None = None,
        y2: int | None = None,
        w: int | None = None,
        h: int | None = None,
        radius: int | None = None,
        points: list[list[int]] | None = None,
        label: str | None = None,
        enabled: bool | None = None,
        ttl_s: float | None = None,
    ) -> dict[str, Any]:
        """Draw temporary transparent screen doodles/annotations or toggle interactive mouse doodling.

        - Shapes (click-through overlay, coordinates in `desktop_state` frame space):
          `circle` (`x, y, radius`), `arrow`/`line` (`x, y, x2, y2`),
          `highlight`/`rect` (`x, y, w, h`), `path` (`points=[[x1,y1],[x2,y2],...]`).
        - Interactive drawing board: `action="mode", enabled=True/False` (user draws directly on screen, Esc exits).
        - Management: `undo`, `clear`, `list`.
        """
        return await asyncio.to_thread(
            eng.draw_op,
            action=action,
            color=color,
            stroke_width=stroke_width,
            x=x,
            y=y,
            x2=x2,
            y2=y2,
            w=w,
            h=h,
            radius=radius,
            points=points,
            label=label,
            enabled=enabled,
            ttl_s=ttl_s,
        )

    return mcp


def run_fast_mcp(
    *,
    http: str | None = None,
    live: bool = True,
    max_edge: int = 960,
) -> None:
    if not http:
        build_fast_mcp(live=live, max_edge=max_edge).run()
        return
    host, port_s = http.rsplit(":", 1)
    if host != "127.0.0.1":
        raise ValueError("MCP HTTP requires 127.0.0.1")

    async def _serve_http() -> None:
        eng = FastDesktopEngine(live=live, default_max_edge=max_edge)
        try:
            await build_fast_mcp(eng, host=host, port=int(port_s), http=True).run_streamable_http_async()
        finally:
            eng.close()

    asyncio.run(_serve_http())


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="freefall-fast-mcp",
        description="High-speed hybrid UIA + vision Windows Computer-Use MCP server",
    )
    p.add_argument("--http", metavar="127.0.0.1:8767", help="serve Streamable HTTP on localhost (requires FREEFALL_MCP_TOKEN)")
    p.add_argument("--dry-run", action="store_true", help="simulate actions without injecting OS input")
    p.add_argument("--max-edge", type=int, default=960, help="default max screenshot edge in px (default: 960)")
    args = p.parse_args(argv)
    live = not args.dry_run and os.environ.get("FREEFALL_MCP_DRY_RUN") != "1"
    run_fast_mcp(http=args.http, live=live, max_edge=args.max_edge)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
