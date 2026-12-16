"""Tests for Windows speed optimizations: cached UIA, hybrid perception, instant ZH commands, and persistent runner."""
from __future__ import annotations

import asyncio
import threading
import time

import pytest

from freefall import instant
from freefall.act.executor import Executor
from freefall.act.windows import WindowsBackend, resolve_open_target
from freefall.brain import Brain, BrainConfig
from freefall.capture.backends import MSSBackend
from freefall.capture.capturer import Capturer
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.decide.local import LocalDecider
from freefall.providers.base import StreamTiming
from freefall.safety import KillSwitch, SafetyGate
from freefall.types import DisplayGeometry, Frame
from freefall.win_uia import (
    RawUIANode,
    WindowInfo,
    build_element_table,
    format_window_context,
    match_window,
    should_skip_image,
)


def _make_display() -> DisplayGeometry:
    return DisplayGeometry(1, 0, 0, 2560, 1600, 1.0)


def _make_nodes(count: int = 8) -> list[RawUIANode]:
    nodes = []
    for i in range(count):
        nodes.append(
            RawUIANode(
                control_type=50000 if i % 2 == 0 else 50004,
                name=f"Btn{i}" if i % 2 == 0 else f"Edit{i}",
                automation_id=f"id_{i}",
                help_text="",
                value="hello" if i % 2 == 1 else "",
                enabled=True,
                is_password=False,
                is_offscreen=False,
                rect=(100 + i * 120, 100, 100, 40),
            )
        )
    # Add a password field and an offscreen button that must be excluded.
    nodes.append(RawUIANode(50004, "Password", "pwd", "", "topsecret", True, True, False, (100, 300, 200, 32)))
    nodes.append(RawUIANode(50000, "Hidden", "hid", "", "", True, False, True, (100, 360, 100, 32)))
    return nodes


def test_build_element_table_filters_passwords_and_scales_coordinates():
    disp = _make_display()
    table = build_element_table(
        _make_nodes(6),
        table_id="win-1",
        frame_seq=3,
        frame_w=960,
        frame_h=600,
        display=disp,
        hwnd=12345,
    )
    assert len(table) == 6
    text = "\n".join(table.lines())
    assert "Password" not in text and "topsecret" not in text and "Hidden" not in text
    assert table.elements[1]["_hwnd"] == 12345
    # Verify physical rect (100, 100, 100, 40) on 2560x1600 maps cleanly to 960x600.
    assert table.elements[1]["x"] == round(100 * 960 / 2560)
    assert table.elements[1]["y"] == round(100 * 600 / 1600)


def test_match_window_and_format_context():
    wins = [
        WindowInfo(101, 10, "Code.exe", "freefall - Visual Studio Code", (0, 0, 1200, 800), foreground=True),
        WindowInfo(102, 20, "WeChat.exe", "微信", (200, 100, 900, 680), minimized=True),
        WindowInfo(103, 30, "msedge.exe", "Google - Microsoft Edge", (50, 50, 1100, 700)),
    ]
    assert match_window("WeChat", wins).hwnd == 102
    assert match_window("微信", wins).hwnd == 102
    assert match_window("VSCode", wins).hwnd == 101
    assert match_window("Edge", wins).hwnd == 103
    assert match_window("NonExistentApp", wins) is None

    lines = format_window_context(wins, wins[0])
    assert any("Foreground window:" in ln and "Visual Studio Code" in ln for ln in lines)
    assert any("Open windows:" in ln and "微信" in ln and "[minimized]" in ln for ln in lines)


def test_should_skip_image_policies():
    disp = _make_display()
    rich_table = build_element_table(_make_nodes(8), table_id="t1", frame_seq=1, frame_w=960, frame_h=600, display=disp)
    sparse_table = build_element_table(_make_nodes(2), table_id="t2", frame_seq=1, frame_w=960, frame_h=600, display=disp)
    wins = [WindowInfo(102, 20, "WeChat.exe", "微信", (200, 100, 900, 680))]

    # Vision mode never skips.
    assert not should_skip_image(
        perception="vision", task="点发送", table=rich_table, windows=wins,
        turn=1, consecutive_text_turns=0, had_error_or_reject=False, has_extra_images=False,
    )
    # Hybrid skips when UIA is rich.
    assert should_skip_image(
        perception="hybrid", task="给张三发消息", table=rich_table, windows=wins,
        turn=2, consecutive_text_turns=0, had_error_or_reject=False, has_extra_images=False,
    )
    # Hybrid skips Turn 1 when task begins with opening an app and window list is present.
    assert should_skip_image(
        perception="hybrid", task="打开微信给张三发消息", table=sparse_table, windows=wins,
        turn=1, consecutive_text_turns=0, had_error_or_reject=False, has_extra_images=False,
    )
    # Hybrid forces vision on errors, visual queries, inspect crops, or streak limit.
    assert not should_skip_image(
        perception="hybrid", task="给张三发消息", table=rich_table, windows=wins,
        turn=2, consecutive_text_turns=0, had_error_or_reject=True, has_extra_images=False,
    )
    assert not should_skip_image(
        perception="hybrid", task="看看这个按钮是什么颜色", table=rich_table, windows=wins,
        turn=2, consecutive_text_turns=0, had_error_or_reject=False, has_extra_images=False,
    )
    assert not should_skip_image(
        perception="hybrid", task="给张三发消息", table=rich_table, windows=wins,
        turn=3, consecutive_text_turns=2, had_error_or_reject=False, has_extra_images=False,
    )


def test_chinese_instant_commands_and_multistep_guard():
    assert instant.match("打开计算器") == instant.Intent("open", text="计算器")
    assert instant.match("帮我打开微信") == instant.Intent("open", text="微信")
    assert instant.match("打开下载文件夹") == instant.Intent("open", text="下载文件夹")
    assert instant.match("向下滚动") == instant.Intent("scroll", dy=360)
    assert instant.match("向上滚动2次") == instant.Intent("scroll", dy=-240)
    assert instant.match("放大") is not None
    assert instant.match("下一个标签页") == instant.Intent("press", keys=("control", "tab"))

    # Multi-step instructions MUST NOT be swallowed as instant commands.
    assert instant.match("打开微信给oiiaioiiiiai发一条hello world") is None
    assert instant.match("打开记事本并输入 hello from Freefall") is None
    assert instant.match("打开浏览器然后搜索天气") is None


def test_resolve_open_target_wechat_aliases(tmp_path):
    start_menu = tmp_path / "Programs"
    start_menu.mkdir()
    wechat_lnk = start_menu / "微信.lnk"
    wechat_lnk.write_bytes(b"lnk")
    assert resolve_open_target("WeChat", home=tmp_path, start_menu_roots=[start_menu]) == str(wechat_lnk)
    assert resolve_open_target("weixin", home=tmp_path, start_menu_roots=[start_menu]) == str(wechat_lnk)


def test_executor_element_delegation():
    called = []

    class ElBackend:
        def post(self, ev):
            pass

        def execute_element(self, cmd, frame):
            called.append((cmd.verb, cmd.args["el"], cmd.args.get("text")))

    disp = _make_display()
    table = build_element_table(_make_nodes(4), table_id="t1", frame_seq=1, frame_w=960, frame_h=600, display=disp)
    ex = Executor(ElBackend(), SessionClock(), live=True)
    cmd_p = parse_line("press #1", elements=table)
    cmd_t = parse_line('type #2 "hello"', elements=table)
    res1 = asyncio.run(ex.execute(cmd_p, Frame(b"jpg", 960, 600, 0.0, display=disp)))
    res2 = asyncio.run(ex.execute(cmd_t, Frame(b"jpg", 960, 600, 0.0, display=disp)))
    assert res1.error is None and res2.error is None
    assert called == [("el_press", 1, None), ("el_type", 2, "hello")]


def test_brain_hybrid_text_only_and_startup_grace_and_instant():
    disp = _make_display()
    rich_table = build_element_table(_make_nodes(8), table_id="t1", frame_seq=1, frame_w=960, frame_h=600, display=disp)
    wins = [WindowInfo(101, 10, "Notepad.exe", "记事本", (0, 0, 900, 600), foreground=True)]

    class StubPerception:
        def __init__(self):
            self.last_foreground = wins[0]

        def read_turn_state(self, frame):
            return rich_table, format_window_context(wins, wins[0]), wins, 12.5

        def frontmost_name(self):
            return "记事本"

    seen_images: list[int] = []

    class CaptureProvider:
        name = "stub:fast"
        coordinate_space = "pixels"

        def __init__(self):
            self.timing = StreamTiming()

        async def stream(self, messages, *, images=(), tools=(), max_tokens=600):
            seen_images.append(len(images))
            yield 'done "typed"\n'

    class StubBackend:
        opened: list[str] = []

        def post(self, ev):
            pass

        def open_target(self, name: str):
            self.opened.append(name)

    ring = FrameRing()
    ring.push(Frame(b"jpg", 960, 600, 0.0, display=disp))
    clock = SessionClock()
    backend = StubBackend()
    brain = Brain(
        provider=CaptureProvider(),
        decider=LocalDecider(),
        ring=ring,
        executor=Executor(backend, clock, live=False),
        gate=SafetyGate(LocalDecider(), live=False),
        clock=clock,
        win_perception=StubPerception(),
        config=BrainConfig(dry_run=True, verify_done=False, perception="hybrid", startup_mouse_grace_s=0.5),
    )

    # Verify startup mouse_move grace ignores early jitter while key_down interrupts immediately.
    brain._run_start_mono = time.monotonic()
    brain.interrupt("user mouse_move")
    assert not brain.interrupted.is_set()
    brain.interrupt("user key_down")
    assert brain.interrupted.is_set()
    brain.interrupted.clear()

    # Hybrid turn with rich UIA sends 0 images!
    res = asyncio.run(brain.run("在记事本里点击按钮"))
    assert res.status == "done"
    assert seen_images == [0]

    # Instant fast-path executes single-action command with 0 LLM calls.
    seen_images.clear()
    brain2 = Brain(
        provider=CaptureProvider(),
        decider=LocalDecider(),
        ring=ring,
        executor=Executor(backend, clock, live=True),
        gate=SafetyGate(LocalDecider(), live=True, confirmations=False),
        clock=clock,
        config=BrainConfig(dry_run=False, verify_done=False, allow_instant=True),
    )
    res2 = asyncio.run(brain2.run("打开计算器"))
    assert res2.status == "done" and res2.turns == 0 and seen_images == []
    assert backend.opened == ["计算器"]


def test_capturer_kick_wakes_immediately():
    from PIL import Image

    class FastDummyBackend:
        name = "dummy"

        def __init__(self):
            self.calls = 0

        def grab(self, display, max_edge):
            self.calls += 1
            return Image.new("RGB", (64, 40), (self.calls * 40 % 255, 0, 0))

    backend = FastDummyBackend()
    ring = FrameRing()
    cap = Capturer(backend, _make_display(), SessionClock(), ring, fps=0.5)  # 2s period
    cap.start()
    try:
        time.sleep(0.08)
        before = backend.calls
        t0 = time.monotonic()
        cap.kick()
        while backend.calls <= before and time.monotonic() - t0 < 0.5:
            time.sleep(0.01)
        assert backend.calls > before
        assert time.monotonic() - t0 < 0.4
    finally:
        cap.stop()


def test_win_ui_speed_settings_and_persistent_runner(tmp_path):
    from freefall.win_runner import PersistentWinRunner
    from freefall.win_ui import build_run_command, load_ui_settings, save_ui_settings

    cfg_path = tmp_path / "win_ui.json"
    saved = {
        "provider": "fake:demo",
        "decider": "local",
        "max_turns": 4,
        "mode": "dry-run",
        "perception": "uia",
        "max_edge": 960,
    }
    save_ui_settings(saved, path=cfg_path)
    loaded = load_ui_settings(path=cfg_path)
    assert loaded["perception"] == "uia" and loaded["max_edge"] == 960
    cmd = build_run_command("python.exe", "demo", loaded)
    assert "--perception" in cmd and cmd[cmd.index("--perception") + 1] == "uia"
    assert "--max-edge" in cmd and cmd[cmd.index("--max-edge") + 1] == "960"

    runner = PersistentWinRunner()
    lines: list[str] = []
    done_rc: list[int] = []
    done_ev = threading.Event()
    run_cfg = dict(loaded)
    run_cfg["data_dir"] = str(tmp_path / "data")
    run_cfg["runs_dir"] = str(tmp_path / "runs")
    try:
        ok = runner.start_task(
            "demo",
            run_cfg,
            on_line=lines.append,
            on_confirm=lambda _p: runner.resolve_confirm(True),
            on_done=lambda rc: (done_rc.append(rc), done_ev.set()),
        )
        assert ok
        assert done_ev.wait(timeout=10.0)
        assert done_rc == [0]
        joined = "".join(lines)
        assert "perception=uia (960px)" in joined
        assert "result:" in joined
    finally:
        runner.close()


def test_continuous_mic_recorder_never_auto_stops_and_emits_multiple_utterances():
    import struct
    from freefall.win_voice import MicRecorder, match_voice_stop_command

    # Explicit voice stop command classification
    for phrase in ("停止语音", "关闭语音", "停止转录", "关闭麦克风", "别听了", "stop listening", "turn off mic"):
        assert match_voice_stop_command(phrase) == "stop_voice", phrase
    for phrase in ("停止任务", "停止执行", "停一下", "取消任务", "stop task"):
        assert match_voice_stop_command(phrase) == "stop_task", phrase
    for phrase in ("停止", "停", "stop"):
        assert match_voice_stop_command(phrase) == "stop_ambiguous", phrase
    for phrase in ("打开微信给张三发消息", "帮我搜索一下天气", "向下滚动"):
        assert match_voice_stop_command(phrase) is None, phrase

    # Continuous state machine emits multiple utterances while staying running=True
    rec = MicRecorder(auto_stop_silence_s=0.9, speech_threshold=0.08)
    rec._running = True
    rec._continuous = True
    rec._started_at = 0.0

    chunk_samples = 640  # 40ms at 16kHz
    silence = b"\x00\x00" * chunk_samples
    speech = struct.pack(f"<{chunk_samples}h", *([12000] * chunk_samples))

    emitted: list[bytes] = []
    t = 0.0

    def feed(frame: bytes, count: int) -> None:
        nonlocal t
        for _ in range(count):
            t += 0.04
            _lv, _partial, utt, auto = rec._process_chunk(frame, t, auto_stop=False, continuous=True)
            assert auto is None
            assert rec._running is True  # NEVER auto-stops in continuous mode!
            if utt is not None:
                emitted.append(utt)

    # First utterance: lead-in silence + 400ms speech + 1.0s silence -> emits #1
    feed(silence, 5)
    feed(speech, 10)
    feed(silence, 26)
    assert len(emitted) == 1
    assert rec._running is True

    # Long idle silence (10s) must NOT stop the mic
    feed(silence, 250)
    assert rec._running is True

    # Second utterance: 400ms speech + 1.0s silence -> emits #2, still running!
    feed(speech, 10)
    feed(silence, 26)
    assert len(emitted) == 2
    assert rec._running is True

