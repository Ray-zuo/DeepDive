"""Tests for Skydive-style temporary floating text boxes and on-screen doodling."""
from __future__ import annotations

import asyncio

from freefall.act.executor import Executor
from freefall.act.windows import WindowsBackend
from freefall.clock import SessionClock
from freefall.commands import Command, Rejected, parse_line
from freefall.mcp.fast_win import FastDesktopEngine, build_fast_mcp
from freefall.types import DisplayGeometry, Frame
from freefall.win_overlay import (
    OverlayClient,
    OverlayState,
    resolve_color,
    resolve_font_size,
)


def test_color_and_size_resolution():
    label, accent, _text, _bg = resolve_color("红色")
    assert label == "red" and accent == "#FF4D6A"
    label2, accent2, _t2, _b2 = resolve_color("#38bdf8")
    assert label2 == "#38BDF8" and accent2 == "#38BDF8"
    assert resolve_font_size("大号") == 30
    assert resolve_font_size("42px") == 42
    assert resolve_font_size(200) == 120  # clamped


def test_overlay_state_textbox_lifecycle_and_frame_scaling():
    st = OverlayState(screen_rect=(0, 0, 1920, 1080))
    box = st.add("下午3点开会", pos="top-right", color="blue", font_size="lg")
    assert box.id == 1
    assert box.color == "blue" and box.font_size == 30
    assert box.x > 1000 and box.y <= 60

    # Update color, size, and position implicitly (defaults to latest box #1)
    updated = st.update(color="红色", font_size=40, pos="bottom-left", width=420, height=160)
    assert updated.id == 1
    assert updated.color == "red" and updated.font_size == 40
    assert updated.width == 420 and updated.height == 160
    assert updated.x <= 60 and updated.y > 700

    # Relative move
    moved = st.update(1, dx=100, dy=-50)
    assert moved.x == updated.x + 100 and moved.y == updated.y - 50

    # Frame-space scaling via apply_request (960x540 -> 1920x1080 = 2x)
    resp = st.apply_request({"op": "set", "id": 1, "x": 100, "y": 50, "frame_size": [960, 540]})
    assert resp["ok"] and resp["box"]["x"] == 200 and resp["box"]["y"] == 100

    assert st.remove(1) == 1
    assert st.list_boxes() == []


def test_overlay_state_doodles_and_draw_mode():
    st = OverlayState(screen_rect=(0, 0, 1920, 1080))
    r1 = st.apply_request({"op": "draw_add", "kind": "circle", "x": 240, "y": 135, "radius": 30, "color": "red", "frame_size": [960, 540]})
    assert r1["ok"] and r1["doodle"]["x"] == 480 and r1["doodle"]["y"] == 270 and r1["doodle"]["radius"] == 60

    r2 = st.apply_request({
        "op": "draw_add",
        "kind": "path",
        "points": [[10, 20], [50, 40], [100, 30]],
        "color": "绿色",
        "stroke_width": 6,
        "frame_size": [960, 540],
    })
    assert r2["ok"] and r2["doodle"]["color"] == "green"
    assert r2["doodle"]["points"] == [[20, 40], [100, 80], [200, 60]]

    rm = st.apply_request({"op": "draw_mode", "enabled": True, "color": "purple", "stroke_width": 8})
    assert rm["ok"] and rm["draw_mode"] is True and rm["brush_color"] == "purple" and rm["brush_width"] == 8

    ru = st.apply_request({"op": "draw_undo"})
    assert ru["ok"] and ru["removed_id"] == 2 and len(st.list_doodles()) == 1

    rc = st.apply_request({"op": "draw_clear"})
    assert rc["ok"] and rc["cleared"] == 1 and st.list_doodles() == []


def test_command_parser_textbox_and_draw_grammar():
    c1 = parse_line('textbox add "下午3点开会" pos=top-right color=blue size=lg', width=960, height=600)
    assert isinstance(c1, Command) and c1.verb == "textbox"
    assert c1.args["op"] == "add" and c1.args["text"] == "下午3点开会"
    assert c1.args["pos"] == "top-right" and c1.args["color"] == "blue" and c1.args["font_size"] == "lg"

    c2 = parse_line('textbox set 1 text="改一下" color=#FF5577 font=32 w=360 h=120 pos=center', width=960, height=600)
    assert isinstance(c2, Command) and c2.args["id"] == 1 and c2.args["color"] == "#FF5577"
    assert c2.args["width"] == 360 and c2.args["height"] == 120

    c3 = parse_line("textbox clear")
    assert isinstance(c3, Command) and c3.args == {"op": "clear"}

    c4 = parse_line('circle 300 200 50 color=red width=6 label="重点"', width=960, height=600)
    assert isinstance(c4, Command) and c4.verb == "circle" and c4.args["color"] == "red" and c4.args["stroke_width"] == 6

    c5 = parse_line("draw path 100,100 180,140 260,120 color=cyan width=5", width=960, height=600)
    assert isinstance(c5, Command) and c5.verb == "draw" and c5.args["kind"] == "path" and len(c5.args["points"]) == 3

    c6 = parse_line("draw mode on color=amber width=7")
    assert isinstance(c6, Command) and c6.verb == "draw" and c6.args["op"] == "draw_mode" and c6.args["enabled"] is True

    c7 = parse_line("draw undo")
    assert isinstance(c7, Command) and c7.args == {"op": "draw_undo"}

    bad = parse_line("textbox add")
    assert isinstance(bad, Rejected)


def test_executor_and_windows_backend_overlay_integration():
    st = OverlayState(screen_rect=(0, 0, 1920, 1080))
    client = OverlayClient(local_handler=st.apply_request, auto_spawn=False)
    backend = WindowsBackend(overlay_client=client)
    ex = Executor(backend, SessionClock(), live=True)
    frame = Frame(b"jpg", 960, 540, 0.0, display=DisplayGeometry(1, 0, 0, 1920, 1080, 1.0))

    r1 = asyncio.run(ex.execute(parse_line('textbox add "备忘录" color=green pos=top-left size=lg'), frame))
    assert r1.error is None and len(st.list_boxes()) == 1
    assert st.list_boxes()[0].color == "green"

    r2 = asyncio.run(ex.execute(parse_line("textbox set color=purple pos=bottom-right font=36"), frame))
    assert r2.error is None and st.list_boxes()[0].color == "purple" and st.list_boxes()[0].font_size == 36

    r3 = asyncio.run(ex.execute(parse_line('arrow 100 100 300 200 color=red width=5 label="看这里"', width=960, height=540), frame))
    assert r3.error is None and len(st.list_doodles()) == 1
    assert st.list_doodles()[0].x2 == 600 and st.list_doodles()[0].y2 == 400

    r4 = asyncio.run(ex.execute(parse_line("clear"), frame))
    assert r4.error is None and st.list_doodles() == []


def test_fast_mcp_textbox_and_draw_tools():
    st = OverlayState(screen_rect=(0, 0, 1920, 1080))
    ov = OverlayClient(local_handler=st.apply_request, auto_spawn=False)
    eng = FastDesktopEngine(live=True, overlay_client=ov)
    server = build_fast_mcp(eng)

    async def _go():
        tools = {t.name for t in await server.list_tools()}
        assert "desktop_textbox" in tools and "desktop_draw" in tools

        res1 = await server.call_tool("desktop_textbox", {"action": "add", "text": "Hello Skydive", "color": "blue", "pos": "top-right", "font_size": "lg"})
        assert st.list_boxes()[0].text == "Hello Skydive" and st.list_boxes()[0].color == "blue"

        await server.call_tool("desktop_textbox", {"action": "set", "color": "red", "pos": "center", "font_size": 38})
        assert st.list_boxes()[0].color == "red" and st.list_boxes()[0].font_size == 38

        await server.call_tool("desktop_draw", {"action": "circle", "x": 300, "y": 200, "radius": 45, "color": "amber"})
        assert len(st.list_doodles()) == 1 and st.list_doodles()[0].color == "amber"

        await server.call_tool("desktop_draw", {"action": "mode", "enabled": True, "color": "cyan", "stroke_width": 6})
        assert st.draw_mode is True and st.brush_color == "cyan"

    try:
        asyncio.run(_go())
    finally:
        eng.close()
