"""Tests for DeepDive branding, themes, multi-vendor settings, hotkeys, onboarding, and GrokBot pet morphing."""
from __future__ import annotations

import os
from pathlib import Path

from freefall.win_theme import (
    THEME_ORDER,
    VENDOR_ORDER,
    get_theme,
    get_vendor,
    parse_hotkey,
    vendor_for_provider_spec,
)
from freefall.win_ui import (
    APP_NAME,
    DEFAULT_UI_SETTINGS,
    build_subprocess_env,
    load_ui_settings,
    save_ui_settings,
)


def test_themes_and_vendors_catalog():
    assert APP_NAME == "DeepDive"
    for tid in THEME_ORDER:
        th = get_theme(tid)
        assert th.accent.startswith("#") and len(th.glow_listening) >= 3 and len(th.glow_working) >= 3
    for vid in VENDOR_ORDER:
        v = get_vendor(vid)
        assert v.default_base_url.startswith("http") and len(v.models) >= 1
    assert vendor_for_provider_spec("deepseek-thinking:deepseek-flash") == "deepseek"
    assert vendor_for_provider_spec("openai:gpt-5.4-mini") == "openai"
    assert vendor_for_provider_spec("gemini:gemini-3.1-flash-lite") == "gemini"


def test_parse_hotkey_combinations():
    parsed = parse_hotkey("Ctrl+Shift+Space")
    assert parsed is not None and parsed[2] == "Ctrl+Shift+Space"

    alt_v = parse_hotkey("alt + v")
    assert alt_v is not None and alt_v[2] == "Alt+V"

    f9 = parse_hotkey("f9")
    assert f9 is not None and f9[2] == "F9"

    # Bare letter without modifier must be rejected so normal typing isn't stolen!
    assert parse_hotkey("a") is None
    assert parse_hotkey("invalid+key") is None


def test_multi_vendor_env_injection_and_zero_hardcoded_secrets(tmp_path):
    # Ensure default settings ship completely empty of any API keys
    assert DEFAULT_UI_SETTINGS["api_key"] == ""
    assert DEFAULT_UI_SETTINGS["deepseek_api_key"] == ""
    assert DEFAULT_UI_SETTINGS["remote_stt_key"] == ""
    assert DEFAULT_UI_SETTINGS["onboarded"] is False
    assert DEFAULT_UI_SETTINGS["safety_accepted"] is False
    assert DEFAULT_UI_SETTINGS["debug_dry_run"] is False

    cfg_path = tmp_path / "settings.json"
    saved = dict(DEFAULT_UI_SETTINGS)
    saved.update(
        {
            "vendor": "openai",
            "api_key": "sk-unit-test-only",
            "base_url": "https://api.openai.com/v1",
            "provider": "openai:gpt-5.4-mini",
            "theme_color": "ocean",
            "voice_hotkey": "Alt+Space",
            "debug_dry_run": True,
            "onboarded": True,
            "safety_accepted": True,
        }
    )
    save_ui_settings(saved, path=cfg_path)
    loaded = load_ui_settings(path=cfg_path)
    assert loaded["vendor"] == "openai"
    assert loaded["theme_color"] == "ocean"
    assert loaded["voice_hotkey"] == "Alt+Space"
    assert loaded["mode"] == "dry-run"  # debug_dry_run sets dry-run cleanly

    env = build_subprocess_env(loaded, base_env={})
    assert env["OPENAI_API_KEY"] == "sk-unit-test-only"
    assert env["FREEFALL_OPENAI_BASE_URL"] == "https://api.openai.com/v1"


def test_onboarding_safety_gate_and_grokbot_pet_morph_offscreen(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from freefall.win_onboarding import OnboardingDialog
    from freefall.win_ui import SkydiveCapsule

    app = QApplication.instance() or QApplication([])

    dlg = OnboardingDialog(DEFAULT_UI_SETTINGS)
    # Step 1 blocks empty key for cloud vendor
    dlg.cb_vendor.setCurrentIndex(0)  # deepseek
    dlg.ed_api_key.setText("")
    dlg._go_next()
    assert dlg.stack.currentIndex() == 0

    # Filling key advances to Step 2 (Model & Theme)
    dlg.ed_api_key.setText("sk-test-ephemeral")
    dlg._go_next()
    assert dlg.stack.currentIndex() == 1
    dlg._select_theme("emerald")
    dlg._go_next()

    # Step 3 blocks finish until safety warning is acknowledged
    assert dlg.stack.currentIndex() == 2
    assert not dlg.btn_next.isEnabled()
    dlg.chk_accept.setChecked(True)
    assert dlg.btn_next.isEnabled()
    dlg._go_next()
    assert dlg.result_settings is not None
    assert dlg.result_settings["theme_color"] == "emerald"
    assert dlg.result_settings["mode"] == "live"
    assert dlg.result_settings["onboarded"] is True and dlg.result_settings["safety_accepted"] is True

    # Main capsule: no Ctrl+Shift+Space keycap, no dry-run button on bar, smooth morph to GrokBot pet
    cap = SkydiveCapsule(app, initial_settings=dlg.result_settings)
    try:
        assert cap.windowTitle() == "DeepDive"
        assert not hasattr(cap, "lbl_keycap")
        assert not hasattr(cap, "btn_mode_dry")
        assert cap.lbl_mode_badge.text() == "LIVE"

        cap._set_minimized(True)
        cap._on_morph_step(0.5)
        cap._on_morph_step(1.0)
        cap._on_morph_finished()
        assert cap._minimized is True and cap.width() == cap.PET_SIZE
        cap._tick_pet()

        cap._set_minimized(False)
        cap._on_morph_step(0.0)
        cap._on_morph_finished()
        assert cap._minimized is False and cap.width() == cap.BAR_W
    finally:
        cap._esc_watcher.stop()
        cap._focus_timer.stop()
        cap.overlay_mgr.close()
        cap.runner.close()
        cap.glow.close()
        cap.close()


def test_double_esc_detector_requires_two_distinct_presses():
    from freefall.win_glow import VK_ESCAPE, DoubleEscDetector

    d = DoubleEscDetector(window_s=0.9)
    # First press + hold auto-repeat must NOT trigger
    assert d.on_key(VK_ESCAPE, is_down=True, now=1.0) is False
    assert d.on_key(VK_ESCAPE, is_down=True, now=1.1) is False
    assert d.on_key(VK_ESCAPE, is_down=True, now=1.2) is False
    # Release then press again within window -> triggers
    assert d.on_key(VK_ESCAPE, is_down=False, now=1.25) is False
    assert d.on_key(VK_ESCAPE, is_down=True, now=1.5) is True
    assert d.on_key(VK_ESCAPE, is_down=False, now=1.55) is False

    # Injected (OUR_TAG) Esc is ignored
    assert d.on_key(VK_ESCAPE, is_down=True, is_injected=True, now=2.0) is False
    assert d.on_key(VK_ESCAPE, is_down=False, is_injected=True, now=2.05) is False
    assert d.on_key(VK_ESCAPE, is_down=True, is_injected=True, now=2.2) is False

    # Another key between two Esc presses resets the sequence
    assert d.on_key(VK_ESCAPE, is_down=True, now=3.0) is False
    assert d.on_key(VK_ESCAPE, is_down=False, now=3.05) is False
    assert d.on_key(0x41, is_down=True, now=3.1) is False  # 'A'
    assert d.on_key(VK_ESCAPE, is_down=True, now=3.3) is False
    assert d.on_key(VK_ESCAPE, is_down=False, now=3.35) is False

    # Outside window (> 0.9s) does NOT trigger
    assert d.on_key(VK_ESCAPE, is_down=True, now=5.0) is False
    assert d.on_key(VK_ESCAPE, is_down=False, now=5.05) is False
    assert d.on_key(VK_ESCAPE, is_down=True, now=6.2) is False


def test_windows_backend_self_focus_and_click_through_guards(monkeypatch):
    from types import SimpleNamespace
    from freefall.act import windows as W
    from freefall.act.events import OSEvent

    monkeypatch.setattr(W.time, "sleep", lambda _s: None)
    yielded_calls: list[int] = []
    monkeypatch.setattr(W, "foreground_hwnd", lambda: 999)
    monkeypatch.setattr(W, "is_own_window", lambda hwnd: hwnd == 999)
    monkeypatch.setattr(W, "yield_focus_to_previous_window", lambda pref=0: (yielded_calls.append(pref) or 4242))
    monkeypatch.setattr(W, "own_windows_covering_point", lambda x, y: [777] if (x, y) == (500, 900) else [])

    styles = {777: 0x00080080}  # WS_EX_LAYERED | WS_EX_TOOLWINDOW
    style_history: list[tuple[int, int]] = []
    set_pos_calls: list[int] = []

    def fake_get_long(h, _idx):
        return styles[h]

    def fake_set_long(h, _idx, val):
        styles[h] = val
        style_history.append((h, val))

    b = W.WindowsBackend.__new__(W.WindowsBackend)
    b._protect_own_windows = True
    b._preferred_target_hwnd = 1234
    b._last_cursor = None
    b._user32 = SimpleNamespace(
        MapVirtualKeyW=lambda vk, mode: 30,
        GetWindowLongPtrW=fake_get_long,
        SetWindowLongPtrW=fake_set_long,
        SetWindowPos=lambda h, *a: set_pos_calls.append(h),
    )
    b._virtual_screen = lambda: (0, 0, 1920, 1080)
    sent: list = []
    b._dispatch = sent.append

    # 1. Typing while own window has focus must yield focus to preferred external HWND
    b.post(OSEvent("unicode", text="hi"))
    assert yielded_calls == [1234]
    assert b._preferred_target_hwnd == 4242

    # 2. Clicking a point covered by DeepDive's own window must temporarily set WS_EX_TRANSPARENT then restore
    b.post(OSEvent("mouse_down", 500, 900, button="left"))
    assert len(style_history) == 2
    assert style_history[0][1] & 0x00000020  # WS_EX_TRANSPARENT set during SendInput
    assert style_history[1][1] == 0x00080080  # exact original exstyle restored
    assert styles[777] == 0x00080080
    assert len(set_pos_calls) == 2


def test_windows_perception_falls_back_when_own_window_is_foreground(monkeypatch):
    from freefall import win_uia as U

    ext_win = U.WindowInfo(hwnd=202, pid=9999, exe="chrome.exe", title="Chrome", rect=(0, 0, 1280, 800), foreground=False)
    monkeypatch.setattr(U, "list_visible_windows", lambda exclude_pids=None, limit=14: [ext_win])
    monkeypatch.setattr(U, "foreground_window_info", lambda exclude_pids=None: None)

    p = U.WindowsPerception()
    try:
        fg, wins = p.snapshot_windows()
        assert fg is ext_win
        assert wins == [ext_win]
    finally:
        p.close()


def test_global_double_esc_stops_active_task_without_window_focus(monkeypatch, tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    import freefall.win_ui as ui

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(ui, "UI_CONFIG_PATH", tmp_path / "settings.json")
    cap = ui.SkydiveCapsule(app, {"onboarded": True, "safety_accepted": True})
    try:
        stopped_calls: list[str] = []
        monkeypatch.setattr(cap, "_is_busy", lambda: True)
        monkeypatch.setattr(cap, "_stop_current_task_only", lambda msg="": stopped_calls.append(msg))
        cap._on_global_double_esc()
        assert len(stopped_calls) == 1
        assert "双击 Esc" in stopped_calls[0]
    finally:
        cap._esc_watcher.stop()
        cap._focus_timer.stop()
        cap.overlay_mgr.close()
        cap.runner.close()
        cap.glow.close()
        cap.close()


def test_browser_does_not_skip_image_in_hybrid_and_som_annotates_jpeg():
    import io
    from PIL import Image
    from freefall.elements import ElementTable
    from freefall.types import Frame
    from freefall.win_uia import WindowInfo, annotate_frame_with_elements, should_skip_image

    els = {
        i: {"role": "button", "title": f"Btn{i}", "x": 10 + i * 35, "y": 20, "w": 30, "h": 24}
        for i in range(1, 10)
    }
    tbl = ElementTable(table="win-1", frame_seq=1, width=640, height=400, elements=els)
    edge = WindowInfo(hwnd=1, pid=100, exe="msedge.exe", title="Edge", rect=(0, 0, 640, 400), foreground=True)
    notepad = WindowInfo(hwnd=2, pid=101, exe="notepad.exe", title="Notepad", rect=(0, 0, 640, 400), foreground=True)

    # Browser foreground must keep screenshots in standard hybrid mode
    assert should_skip_image(
        perception="hybrid", task="搜索 2048", table=tbl, windows=[edge],
        turn=2, consecutive_text_turns=0, had_error_or_reject=False, has_extra_images=False,
    ) is False
    # Classic turbo mode (aggressive_skip_image=True) restores skipping screenshots even on browsers
    assert should_skip_image(
        perception="hybrid", task="搜索 2048", table=tbl, windows=[edge],
        turn=2, consecutive_text_turns=0, had_error_or_reject=False, has_extra_images=False,
        aggressive_skip_image=True,
    ) is True
    # Native app foreground with strong UIA still uses fast text-only path
    assert should_skip_image(
        perception="hybrid", task="保存文档", table=tbl, windows=[notepad],
        turn=2, consecutive_text_turns=0, had_error_or_reject=False, has_extra_images=False,
    ) is True

    # Set-of-Mark annotates a copy of the JPEG without mutating original
    buf = io.BytesIO()
    Image.new("RGB", (640, 400), (240, 240, 245)).save(buf, format="JPEG")
    orig = Frame(seq=1, t=0.0, jpeg=buf.getvalue(), width=640, height=400)
    annotated = annotate_frame_with_elements(orig, tbl)
    assert annotated is not orig
    assert annotated.meta.get("som_tags", 0) >= 5
    assert orig.meta.get("som_tags") is None


def test_line_parser_thoughts_and_mouse_jitter_filter():
    from freefall.act.interrupt import UserInputMonitor
    from freefall.commands import Command, LineParser
    from freefall.safety.killswitch import KillSwitch

    p = LineParser(width=1280, height=720)
    out = p.feed('# think: address bar visible, focus and open url\npress ctrl+l\ntype "play2048.co"\n')
    assert len(out) == 2 and all(isinstance(c, Command) for c in out)
    assert len(p.thoughts) == 1 and "address bar" in p.thoughts[0]
    assert p.prose == []

    # Mouse jitter (< 45px) must NOT trigger interrupt; deliberate move (>= 45px) and clicks DO
    events: list[str] = []
    mon = UserInputMonitor(KillSwitch(), on_user_input=events.append, mouse_move_threshold_px=45.0)
    mon.handle("mouse_move", None, False, now=1.0, pos=(500, 500))
    mon.handle("mouse_move", None, False, now=1.05, pos=(504, 503))
    mon.handle("mouse_move", None, False, now=1.10, pos=(510, 508))
    assert events == []
    mon.handle("mouse_move", None, False, now=1.15, pos=(560, 500))
    assert events == ["mouse_move"]
    mon.handle("mouse_down", None, False, now=1.20)
    assert events == ["mouse_move", "mouse_down"]


def test_speed_profiles_and_brain_anti_loop():
    import asyncio
    from freefall.act.executor import Executor
    from freefall.act.quartz import DryRunBackend
    from freefall.brain import Brain, BrainConfig
    from freefall.capture.ring import FrameRing
    from freefall.clock import SessionClock
    from freefall.providers.fake import FakeProvider
    from freefall.safety import KillSwitch, SafetyGate
    from freefall.types import Frame
    from freefall.win_theme import get_speed_profile

    assert get_speed_profile("turbo").aggressive_skip_image is True
    assert get_speed_profile("turbo").max_edge == 960
    assert get_speed_profile("turbo").som_overlay is False
    assert get_speed_profile("turbo").short_think is False
    assert get_speed_profile("fast").max_edge == 960
    assert get_speed_profile("balanced").som_overlay is True
    assert get_speed_profile("deep").force_thinking is True

    # Brain anti-loop detector injects STUCK WARNING when model repeats exact command twice
    clock = SessionClock()
    ring = FrameRing(4)
    ring.push(Frame(seq=1, t=0.0, jpeg=b"\xff\xd8\xff\xd9", width=960, height=600))
    ks = KillSwitch()
    ex = Executor(DryRunBackend(), clock, ks, live=False)
    gate = SafetyGate(None, live=False)
    # 3 turns: turn 1 & 2 repeat `click 100 100`, turn 3 finishes
    provider = FakeProvider(
        script=[
            "# think: try clicking\nclick 100 100\n",
            "click 100 100\n",
            'done "recovered"\n',
        ],
        delay_s=0.0,
    )
    seen_contexts: list[str] = []
    orig_stream = provider.stream

    async def spy_stream(messages, images=(), max_tokens=600):
        seen_contexts.append(messages[-1].content)
        async for ch in orig_stream(messages, images=images, max_tokens=max_tokens):
            yield ch

    provider.stream = spy_stream
    brain = Brain(
        provider=provider,
        decider=None,
        ring=ring,
        executor=ex,
        gate=gate,
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=4, dry_run=True, short_think=True),
    )
    res = asyncio.run(brain.run("test anti loop"))
    assert res.status == "done"
    assert len(seen_contexts) == 3
    assert "STUCK WARNING" in seen_contexts[2]


def test_v020_ports_norm1000_open_links_and_noop_detection(tmp_path):
    import asyncio
    from freefall.act.executor import Executor
    from freefall.act.quartz import DryRunBackend
    from freefall.act.windows import resolve_open_target
    from freefall.brain import Brain, BrainConfig
    from freefall.capture.ring import FrameRing
    from freefall.clock import SessionClock
    from freefall.commands import NORM1000, PIXELS, model_space
    from freefall.instant import match as instant_match
    from freefall.open_links import instant_link, link_error
    from freefall.providers.deepseek import DeepSeekProvider
    from freefall.providers.fake import FakeProvider
    from freefall.safety import KillSwitch, SafetyGate
    from freefall.types import Frame

    # 1. NORM1000 for DeepSeek Flash & Qwen3-VL
    p = DeepSeekProvider("deepseek-flash", "sk-dummy", "https://api.deepseek.com/v1")
    assert p.coordinate_space == NORM1000
    assert model_space("qwen/qwen3-vl-32b") == NORM1000
    assert model_space("deepseek/deepseek-flash") == NORM1000
    assert model_space("qwen/qwen2.5-vl-72b") == PIXELS

    # 2. Safe direct URL opening & instant links
    assert link_error("https://play2048.co/") is None
    assert link_error("mailto:user@example.com?subject=hello") is None
    assert link_error("javascript:alert(1)") is not None
    assert link_error("file:///etc/passwd") is not None
    assert resolve_open_target("https://play2048.co/") == "https://play2048.co/"
    assert resolve_open_target("javascript:alert(1)") is None
    assert resolve_open_target(str(tmp_path)) == str(tmp_path)  # Windows drive path stays a folder
    assert instant_link("play2048.co") == "https://play2048.co"
    m_en = instant_match("open play2048.co")
    m_zh = instant_match("打开 github.com")
    assert m_en is not None and m_en.kind == "open" and m_en.text == "https://play2048.co"
    assert m_zh is not None and m_zh.kind == "open" and m_zh.text == "https://github.com"

    # 3. No-op click + premature done refusal in live mode
    clock = SessionClock()
    ring = FrameRing(4)
    ring.push(Frame(seq=1, t=0.0, jpeg=b"\xff\xd8\xff\xd9", width=960, height=600, changed=True))
    assert ring.changes == 1
    ks = KillSwitch()
    ex = Executor(DryRunBackend(), clock, ks, live=True)
    gate = SafetyGate(None, live=True, confirmations=False)
    provider = FakeProvider(
        script=[
            'click 100 100\ndone "clicked"\n',
            'done "already done"\n',
        ],
        delay_s=0.0,
    )
    seen: list[str] = []
    orig_stream = provider.stream

    async def spy_stream(messages, images=(), max_tokens=600):
        seen.append(messages[-1].content)
        async for ch in orig_stream(messages, images=images, max_tokens=max_tokens):
            yield ch

    provider.stream = spy_stream
    brain = Brain(
        provider=provider,
        decider=None,
        ring=ring,
        executor=ex,
        gate=gate,
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=3, dry_run=False, verify_done=False, app_response_timeout_s=0.05),
    )
    res = asyncio.run(brain.run("click button"))
    assert res.status == "done"
    assert res.turns == 2
    assert len(seen) == 2
    assert "No visible screen change after click 100 100" in seen[1]
