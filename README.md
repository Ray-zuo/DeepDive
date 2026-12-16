<p align="center">
  <img src="assets/deepdive-logo.png" alt="DeepDive Software — Dot-Matrix Orca Banner" width="100%" />
</p>

<h1 align="center">DeepDive</h1>

<p align="center">
  <b>Native Windows AI Desktop Agent · Always-On Voice · Cached UIA Perception · Floating Pet · Fast Windows MCP</b>
</p>

<p align="center">
  <b>English</b> · <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <a href="https://www.apidetect.top/deepdive/"><img src="https://img.shields.io/badge/Download-apidetect.top/deepdive-FF5C28?style=for-the-badge" alt="Official Download"></a>
  <a href="https://github.com/Ray-zuo/DeepDive/releases"><img src="https://img.shields.io/badge/Windows_x64-DeepDive.exe-111216?style=for-the-badge&logo=windows" alt="Windows Release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-10B981?style=for-the-badge" alt="MIT License"></a>
</p>

> **Attribution & Open-Source Notice**
>
> DeepDive is built upon [**Freefall**](https://github.com/walidboulanouar/freefall) (created by **Walid Boulanouar** and the Freefall contributors, licensed under the MIT License). Keeping the core streaming planner loop and safety philosophy, DeepDive re-architects and extends the experience specifically for Windows 10/11 with a standalone native PySide6 desktop app, high-speed hybrid Win32/UIA perception, continuous voice listening, on-screen annotations, and a dedicated Fast Windows MCP server—released back to the community under the **MIT License**.

---

## Key Features

- **Zero-Install Standalone Windows App (`DeepDive.exe`)**
  - Clean 3-step first-run onboarding: **Pick model vendor & enter API key** → **Choose model & 7 curated accent themes** → **Review & acknowledge safety warning**.
  - **Zero hardcoded credentials**: settings live strictly in `%USERPROFILE%\.deepdive\settings.json`; no API key is ever bundled into the source code or executable.
- **GrokBot-Style Floating Desktop Pet & Smooth Morphing**
  - Minimize the floating capsule with a 60fps `InOutCubic` morph into an animated, draggable desktop pet (cursor gaze tracking, natural blinking, live voice equalizer).
  - Single-click the pet to toggle continuous voice listening; double-click to expand back into the task bar.
- **Fast Windows Hybrid Perception + 4 Speed/Accuracy Profiles**
  - Native Win32 window enumeration + cached COM `IUIAutomation` (`#N` controls) + thread-local reused `mss` capture + persistent in-process runner (no per-task cold start).
  - Incorporates key Freefall v0.2.0 accuracy upgrades at zero extra latency: `NORM1000` (0–1000 normalized grid) for `DeepSeek Flash` / `Qwen3-VL`, direct 1-step `open "https://..."` web link launching, and no-op click/Return screen-change detection.
  - **4 one-click profiles** (right-click menu or Settings): **Classic Turbo** (`960px`, aggressive skip-image, zero thinking) · **Fast Vision** · **Balanced** (`1280px` + Set-of-Mark `#N` visual badges + 1-line `# think:`) · **Deep Thinking**.
- **Continuous Always-On Voice Listening**
  - Built-in offline `faster-whisper` transcription (plus OpenAI-compatible remote STT support). Keeps listening across task executions with queued commands until you click the mic, hit your custom global hotkey, or speak an explicit stop phrase (`stop listening` / `停止语音`).
- **Temporary Floating Screen Text Boxes & Live Doodling**
  - Create, style, resize, and reposition Skydive-style floating sticky text boxes, or draw circles, arrows, highlights, and freehand annotations directly over your screen via voice, text, or MCP.
- **Safety & Usability Guardrails**
  - **Global Double-`Esc` Killswitch**: press `Esc` twice from *any* focused window to immediately abort active tasks and in-flight LLM calls.
  - **Anti-Self-Targeting**: automatically restores foreground focus to your target app on submit, and makes DeepDive's always-on-top windows instantaneously click-through (`WS_EX_TRANSPARENT`) whenever an agent click overlaps them.
  - **One-Click Demo Recording Mode**: toggle right from the context menu so screen recorders like Recordy or OBS capture DeepDive's capsule, pet, and edge aura cleanly.
- **Dedicated Fast Windows Computer-Use MCP**
  - Exposes `freefall-fast-mcp` with 9 low-latency desktop tools (`desktop_state`, `desktop_act`, `window_list`, `window_focus`, `desktop_screenshot`, `desktop_clipboard`, `desktop_set_mode`, `desktop_textbox`, `desktop_draw`) plus a one-sentence setup flow for **DeepSeek Harness (`dsh`)**.
  - See [SETUP_FOR_AGENT.md](SETUP_FOR_AGENT.md) and [docs/FAST_WINDOWS_MCP.md](docs/FAST_WINDOWS_MCP.md).

---

## Quick Start

### Option 1: Download Standalone Windows Executable (Recommended)

Download `DeepDive.exe` from the official portal **[https://www.apidetect.top/deepdive/](https://www.apidetect.top/deepdive/)** or [GitHub Releases](https://github.com/Ray-zuo/DeepDive/releases), then double-click to launch (no Python installation required).

### Option 2: Run or Build from Source

```powershell
git clone https://github.com/Ray-zuo/DeepDive.git
cd DeepDive
python -m venv .venv
.\.venv\Scripts\pip install -e ".[dev,voice]" PySide6 faster-whisper sounddevice pywin32

# Launch the desktop app
.\Start-DeepDive.bat

# Build a clean standalone DeepDive.exe (zero secrets bundled)
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build_deepdive_exe.ps1
```

### Option 3: Connect as a Fast Windows MCP Server

```json
{
  "mcpServers": {
    "deepdive": {
      "command": "freefall-fast-mcp"
    }
  }
}
```

For one-sentence **DeepSeek Harness (`dsh`)** setup, see [SETUP_FOR_AGENT.md](SETUP_FOR_AGENT.md).

---

## Supported Model Providers

- **DeepSeek** (`deepseek:deepseek-flash`, `deepseek-thinking:deepseek-flash`, etc.)
- **OpenAI** (`gpt-5.4-mini`, `gpt-4o-mini`, `gpt-4o`, etc.)
- **Anthropic (Claude)** (`claude-haiku-4-5`, `claude-sonnet-4-5`)
- **Google Gemini** (`gemini-3.1-flash-lite`, `gemini-2.5-flash`)
- **OpenRouter**, **Ollama (local/free)**, and any **OpenAI-compatible API**

---

## Credits

- **Original Project**: [Freefall](https://github.com/walidboulanouar/freefall) by **Walid Boulanouar** and Freefall contributors (MIT License).
- **DeepDive Windows Edition & Download Portal**: **Ray** (`ray.zuorg@gmail.com`).

## License

Released under the **MIT License** — see [LICENSE](LICENSE) for full details.
