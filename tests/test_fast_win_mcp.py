"""Unit and FastMCP integration tests for the dedicated Fast Windows Computer-Use MCP."""
from __future__ import annotations

import asyncio
import json

from PIL import Image
from mcp.types import ImageContent, TextContent

from freefall.cli import build_parser
from freefall.mcp.fast_win import FastDesktopEngine, build_fast_mcp
from freefall.types import DisplayGeometry
from freefall.win_uia import RawUIANode, WindowInfo, build_element_table, format_window_context


def _display() -> DisplayGeometry:
    return DisplayGeometry(1, 0.0, 0.0, 2560.0, 1600.0, 1.0, is_main=True)


def _nodes(n: int) -> list[RawUIANode]:
    return [
        RawUIANode(
            control_type=50000 if i % 2 == 0 else 50004,
            name=f"Ctrl{i}",
            automation_id=f"aid_{i}",
            help_text="",
            value="",
            enabled=True,
            is_password=False,
            is_offscreen=False,
            rect=(120 + i * 100, 120, 90, 36),
        )
        for i in range(n)
    ]


class _FakePerception:
    def __init__(self, n_controls: int = 8):
        self.n_controls = n_controls
        self.windows = [
            WindowInfo(201, 10, "WeChat.exe", "微信", (200, 100, 1000, 700), foreground=True),
            WindowInfo(202, 20, "Code.exe", "freefall - Visual Studio Code", (0, 0, 1600, 900)),
        ]
        self.last_foreground = self.windows[0]

    def snapshot_windows(self):
        return self.last_foreground, self.windows

    def read_turn_state(self, frame):
        t = build_element_table(
            _nodes(self.n_controls),
            table_id="win-test",
            frame_seq=frame.seq,
            frame_w=frame.width,
            frame_h=frame.height,
            display=frame.display,
            hwnd=self.last_foreground.hwnd,
        )
        return (t if len(t) else None), format_window_context(self.windows, self.last_foreground), self.windows, 9.5

    def close(self):
        pass


class _FakeCapture:
    name = "fake-capture"

    def __init__(self):
        self.grabs: list[tuple[DisplayGeometry, int]] = []

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        self.grabs.append((display, max_edge))
        w = max(1, min(int(display.width_pt), max_edge))
        h = max(1, round(w * display.height_pt / max(1.0, display.width_pt)))
        return Image.new("RGB", (w, h), (30, 60, 90))

    def close(self):
        pass


class _FakeInput:
    def __init__(self):
        self.events = []
        self.el_calls = []
        self.opened = []

    def post(self, ev):
        self.events.append(ev)

    def open_target(self, name: str):
        self.opened.append(name)

    def execute_element(self, cmd, frame):
        self.el_calls.append((cmd.verb, cmd.args["el"], cmd.args.get("text")))


def _make_engine(n_controls: int = 8, *, live: bool = True):
    perc = _FakePerception(n_controls)
    cap = _FakeCapture()
    inp = _FakeInput()
    clip = {"text": "initial"}
    eng = FastDesktopEngine(
        live=live,
        default_max_edge=960,
        perception=perc,
        capture_backend=cap,
        input_backend=inp,
        display_picker=lambda _idx: _display(),
        cursor_fn=lambda: (1280.0, 800.0),
        clipboard_reader=lambda: clip["text"],
        clipboard_writer=lambda s: clip.__setitem__("text", s),
    )
    return eng, perc, cap, inp, clip


def test_desktop_state_hybrid_auto_skips_image_when_uia_rich():
    eng, _perc, cap, _inp, _clip = _make_engine(n_controls=8)
    try:
        payload, jpeg = eng.observe_state(include_screenshot="auto")
        assert jpeg is None
        assert payload["screenshot_attached"] is False
        assert payload["vision_hint"] == "uia_rich"
        assert payload["uia_actionable_count"] == 8
        assert len(payload["elements"]) == 8
        assert cap.grabs == []  # zero screenshot captures when UIA is rich!
        assert payload["cursor"] == [480, 300]

        # Explicit "always" captures a fast JPEG.
        payload2, jpeg2 = eng.observe_state(include_screenshot="always")
        assert jpeg2 is not None and len(jpeg2) > 100
        assert payload2["screenshot_attached"] is True
        assert len(cap.grabs) == 1
    finally:
        eng.close()


def test_desktop_state_auto_attaches_screenshot_when_uia_sparse():
    eng, _perc, cap, _inp, _clip = _make_engine(n_controls=2)
    try:
        payload, jpeg = eng.observe_state(include_screenshot="auto")
        assert jpeg is not None
        assert payload["screenshot_attached"] is True
        assert payload["vision_hint"] == "uia_sparse_screenshot_recommended"
        assert len(cap.grabs) == 1

        # Explicit "never" skips image even when UIA is sparse.
        payload2, jpeg2 = eng.observe_state(include_screenshot="never")
        assert jpeg2 is None and payload2["screenshot_attached"] is False
        assert len(cap.grabs) == 1
    finally:
        eng.close()


def test_desktop_act_batch_elements_and_safety_gate():
    eng, _perc, _cap, inp, _clip = _make_engine(n_controls=8, live=True)
    try:
        eng.observe_state(include_screenshot="never")
        out, jpeg = asyncio.run(
            eng.execute_batch(
                ['open "微信"', "press #1", 'type #2 "hello world"', "press return"],
                settle_ms=0,
                return_state="auto",
            )
        )
        assert out["ok"] is True
        assert len(out["results"]) == 4
        assert all(r["status"] == "ok" for r in out["results"])
        assert inp.opened == ["微信"]
        assert inp.el_calls == [("el_press", 1, None), ("el_type", 2, "hello world")]
        assert "state" in out and jpeg is None  # rich UIA keeps return_state fast & text-only

        # SafetyGate must deny dangerous shell obfuscation and attach recovery screenshot.
        out_deny, jpeg_deny = asyncio.run(
            eng.execute_batch(['type "sudo rm -rf /"', "press return"], settle_ms=0, return_state="auto")
        )
        assert out_deny["ok"] is False
        assert out_deny["results"][0]["status"] == "denied"
        assert len(out_deny["results"]) == 1  # stopped before second command
        assert jpeg_deny is not None  # error triggers visual fallback
    finally:
        eng.close()


def test_desktop_screenshot_foreground_crop_and_roi():
    eng, _perc, cap, _inp, _clip = _make_engine(n_controls=8)
    try:
        meta_fg, jpeg_fg = eng.take_screenshot(target="foreground", max_edge=960)
        assert jpeg_fg and meta_fg["target"] == "foreground"
        assert meta_fg["origin_px"] == [200, 100]
        assert meta_fg["source_px"] == [1000, 700]

        meta_roi, jpeg_roi = eng.take_screenshot(region=[100, 100, 200, 150], max_edge=960)
        assert jpeg_roi and meta_roi["target"] == "region"
        assert meta_roi["region_frame"] == [100, 100, 200, 150]
        assert len(cap.grabs) == 2
    finally:
        eng.close()


def test_desktop_clipboard_and_mode_switch():
    eng, _perc, _cap, inp, clip = _make_engine(n_controls=8, live=True)
    try:
        res_get = asyncio.run(eng.clipboard_op(action="get"))
        assert res_get["ok"] and res_get["text"] == "initial"

        res_paste = asyncio.run(eng.clipboard_op(action="paste", text="你好，世界"))
        assert res_paste["ok"] and clip["text"] == "你好，世界"
        assert any(ev.kind == "key_down" and ev.key == "v" for ev in inp.events)

        assert eng.set_mode("dry-run") == {"mode": "dry-run"}
        res_dry = asyncio.run(eng.clipboard_op(action="set", text="ignored"))
        assert res_dry["dry_run"] is True and clip["text"] == "你好，世界"
    finally:
        eng.close()


def test_fastmcp_server_registers_all_tools_and_executes_end_to_end():
    eng, _perc, _cap, _inp, _clip = _make_engine(n_controls=8, live=True)
    server = build_fast_mcp(eng)

    async def _run():
        tools = await server.list_tools()
        names = {t.name for t in tools}
        assert {
            "desktop_state",
            "desktop_act",
            "window_list",
            "window_focus",
            "desktop_screenshot",
            "desktop_clipboard",
            "desktop_set_mode",
            "desktop_textbox",
            "desktop_draw",
        } <= names

        res_state = await server.call_tool("desktop_state", {"include_screenshot": "auto"})
        items = res_state[0] if isinstance(res_state, tuple) else res_state
        assert len(items) == 1 and isinstance(items[0], TextContent)
        data = json.loads(items[0].text)
        assert data["vision_hint"] == "uia_rich"

        res_shot = await server.call_tool("desktop_screenshot", {"target": "foreground"})
        shot_items = res_shot[0] if isinstance(res_shot, tuple) else res_shot
        assert len(shot_items) == 2
        assert isinstance(shot_items[0], TextContent) and isinstance(shot_items[1], ImageContent)

    try:
        asyncio.run(_run())
    finally:
        eng.close()


def test_cli_fast_mcp_subcommand_parses():
    args = build_parser().parse_args(["fast-mcp", "--dry-run", "--max-edge", "800"])
    assert args.cmd == "fast-mcp" and args.dry_run is True and args.max_edge == 800
