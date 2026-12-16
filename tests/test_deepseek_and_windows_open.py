"""Tests for the DeepSeek provider and Windows CLI open/shortcut support."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from freefall import instant
from freefall.act.executor import Executor
from freefall.act.windows import resolve_open_target
from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide import get_decider
from freefall.providers import _http, get_provider
from freefall.providers.base import Message, ProviderError
from freefall.providers.deepseek import MIN_THINKING_TOKENS
from freefall.types import Frame

FRAME = Frame(b"jpg", 4, 2, 0.0)
MSGS = [Message("system", "sys"), Message("user", "do it")]


def sse(events):
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
    return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})


@pytest.fixture
def mock_http(monkeypatch):
    seen = []

    def install(handler):
        def wrapped(request):
            seen.append(request)
            return handler(request)

        c = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
        monkeypatch.setattr(_http, "client", lambda base_url="": c)
        return seen

    return install


def collect(provider, images=(FRAME,), max_tokens=50):
    async def go():
        return [c async for c in provider.stream(MSGS, images=images, max_tokens=max_tokens)]

    return asyncio.run(go())


def test_deepseek_flash_streams_and_disables_thinking_by_default(mock_http, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-key")
    seen = mock_http(lambda r: sse([
        {"choices": [{"delta": {"content": "click 10 20\n"}}]},
        {"choices": [{"delta": {"content": 'done "ok"\n'}}], "usage": {"prompt_tokens": 11, "completion_tokens": 5}},
    ]))
    p = get_provider("deepseek:deepseek-flash", Config())
    assert "".join(collect(p)) == 'click 10 20\ndone "ok"\n'
    req = seen[0]
    assert req.url.host == "api.deepseek.com"
    assert req.url.path == "/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer ds-test-key"
    body = json.loads(req.content)
    assert body["model"] == "deepseek-flash"
    assert body["thinking"] == {"type": "disabled"}
    assert body["max_tokens"] == 50
    assert body["messages"][-1]["content"][0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert p.timing.input_tokens == 11 and p.timing.output_tokens == 5


def test_deepseek_thinking_variant_enables_thinking_and_expands_budget(mock_http, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-key")
    seen = mock_http(lambda r: sse([
        {"choices": [{"delta": {"reasoning_content": "step 1"}}]},
        {"choices": [{"delta": {"content": "wait 10\n"}}]},
    ]))
    p = get_provider("deepseek-thinking:deepseek-flash", Config())
    assert "".join(collect(p, max_tokens=200)) == "wait 10\n"
    body = json.loads(seen[0].content)
    assert body["thinking"] == {"type": "enabled"}
    assert body["reasoning_effort"] == "low"
    assert body["max_tokens"] == MIN_THINKING_TOKENS


def test_deepseek_missing_key_errors_without_network(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    p = get_provider("deepseek:deepseek-flash", Config())
    with pytest.raises(ProviderError, match="DEEPSEEK_API_KEY"):
        collect(p)


def test_deepseek_structured_decider(mock_http, monkeypatch):
    from freefall.decide import base as dq

    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-test-key")
    mock_http(lambda r: sse([
        {"choices": [{"delta": {"content": '{"answers":[{"name":"step_done","type":"predicate","probability":0.9}]}'}}]},
    ]))
    decider = get_decider("structured:deepseek:deepseek-flash", Config())
    answers = asyncio.run(decider.decide([dq.step_done()], text="Task: open notepad", images=[FRAME]))
    assert len(answers) == 1 and answers[0].probability == pytest.approx(0.9)


def test_resolve_open_target_folders_apps_and_shortcuts(tmp_path):
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    start_menu = tmp_path / "Programs"
    start_menu.mkdir()
    chrome_lnk = start_menu / "Google Chrome.lnk"
    chrome_lnk.write_bytes(b"lnk")

    assert resolve_open_target("Downloads", home=tmp_path, start_menu_roots=[start_menu]) == str(downloads)
    assert resolve_open_target("home", home=tmp_path, start_menu_roots=[start_menu]) == str(tmp_path)
    assert resolve_open_target(str(downloads), home=tmp_path, start_menu_roots=[start_menu]) == str(downloads)
    assert resolve_open_target("Settings", home=tmp_path, start_menu_roots=[start_menu]) == "ms-settings:"
    assert resolve_open_target("Chrome", home=tmp_path, start_menu_roots=[start_menu]) == str(chrome_lnk)
    assert resolve_open_target(
        "Notepad",
        home=tmp_path,
        start_menu_roots=[start_menu],
        which=lambda x: r"C:\Windows\System32\notepad.exe" if x == "notepad.exe" else None,
    ) == r"C:\Windows\System32\notepad.exe"
    assert resolve_open_target("no_such_app_xyz", home=tmp_path, start_menu_roots=[start_menu], which=lambda _: None) is None
    assert resolve_open_target("bad\nname", home=tmp_path, start_menu_roots=[start_menu]) is None


def test_executor_open_delegates_to_backend_when_supported():
    opened = []

    class WinStub:
        def post(self, ev):
            pass

        def open_target(self, name: str):
            opened.append(name)

    ex = Executor(WinStub(), SessionClock(), live=True)
    res = asyncio.run(ex.execute(parse_line('open "Downloads"'), None))
    assert res.error is None and res.injected is True and opened == ["Downloads"]

    class MacStub:
        def post(self, ev):
            pass

    ex_mac = Executor(MacStub(), SessionClock(), live=True)
    res_mac = asyncio.run(ex_mac.execute(parse_line('open "Downloads"'), None))
    assert res_mac.error == "open needs the Freefall app client"


def test_instant_zoom_uses_platform_modifier(monkeypatch):
    monkeypatch.setattr(instant, "sys", SimpleNamespace(platform="win32"))
    assert instant.match("zoom in").keys == ("control", "=")
    assert instant.match("zoom out").keys == ("control", "-")
    monkeypatch.setattr(instant, "sys", SimpleNamespace(platform="darwin"))
    assert instant.match("zoom in").keys == ("cmd", "=")
    assert instant.match("zoom out").keys == ("cmd", "-")


def test_win_ui_settings_env_and_command_builder(tmp_path):
    from freefall.win_ui import build_run_command, build_subprocess_env, load_ui_settings, save_ui_settings

    cfg_path = tmp_path / "win_ui.json"
    saved = {
        "deepseek_api_key": "sk-secret-test",
        "deepseek_base_url": "https://api.deepseek.com/v1/",
        "provider": "deepseek:deepseek-flash",
        "decider": "local",
        "max_turns": 8,
        "mode": "live",
        "always_on_top": True,
        "minimize_on_live": True,
        "no_confirm": True,
    }
    save_ui_settings(saved, path=cfg_path)
    loaded = load_ui_settings(path=cfg_path)
    assert loaded["deepseek_api_key"] == "sk-secret-test"
    assert loaded["max_turns"] == 8

    env = build_subprocess_env(loaded, base_env={})
    assert env["DEEPSEEK_API_KEY"] == "sk-secret-test"
    assert env["FREEFALL_DEEPSEEK_BASE_URL"] == "https://api.deepseek.com/v1"

    cmd = build_run_command("python.exe", "打开记事本", loaded)
    assert "--live" in cmd and "--yes-live" in cmd and "--no-confirm" in cmd
    assert "sk-secret-test" not in " ".join(cmd)
    assert cmd[cmd.index("--provider") + 1] == "deepseek:deepseek-flash"


def test_win_voice_rms_wav_and_remote_stt(monkeypatch):
    import struct
    from freefall import win_voice

    silence = b"\x00\x00" * 1600
    assert win_voice.pcm_rms_level(silence) == 0.0
    loud = struct.pack("<1600h", *([12000] * 1600))
    assert 0.5 < win_voice.pcm_rms_level(loud) <= 1.0
    wav = win_voice.pcm_to_wav(loud)
    assert wav.startswith(b"RIFF") and b"WAVE" in wav[:16]
    # Short audio (<200 ms) returns empty without hitting network or loading model
    assert win_voice.transcribe_audio(b"\x00\x00" * 100) == ""

    seen = []

    def fake_post(url, headers=None, data=None, files=None, timeout=None):
        seen.append((url, headers, data))
        return httpx.Response(200, json={"text": "打开计算器"})

    monkeypatch.setattr(win_voice.httpx, "post", fake_post)
    text = win_voice.transcribe_audio(
        loud * 4,
        engine="remote-stt",
        remote_url="https://api.groq.com/openai/v1",
        remote_key="gsk-test",
        remote_model="whisper-large-v3-turbo",
        language="zh",
    )
    assert text == "打开计算器"
    assert seen[0][0] == "https://api.groq.com/openai/v1/audio/transcriptions"
    assert seen[0][1]["authorization"] == "Bearer gsk-test"


