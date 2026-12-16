<p align="center">
  <img src="assets/deepdive-logo.png" alt="DeepDive Software — Dot-Matrix Orca Banner" width="100%" />
</p>

<h1 align="center">DeepDive</h1>

<p align="center">
  <b>Windows 原生桌面 AI 接管引擎 · 持续语音 · 缓存 UIA 感知 · 桌宠形态 · 极速 Windows MCP</b>
</p>

<p align="center">
  <a href="README.md">English</a> · <b>简体中文</b>
</p>

<p align="center">
  <a href="https://www.apidetect.top/deepdive/"><img src="https://img.shields.io/badge/官网下载-apidetect.top/deepdive-FF5C28?style=for-the-badge" alt="Official Download"></a>
  <a href="https://github.com/Ray-zuo/DeepDive/releases"><img src="https://img.shields.io/badge/Windows_x64-DeepDive.exe-111216?style=for-the-badge&logo=windows" alt="Windows Release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-10B981?style=for-the-badge" alt="MIT License"></a>
</p>

> **致谢与开源声明 / Attribution**
>
> 本项目基于 [**Freefall**](https://github.com/walidboulanouar/freefall)（原作者：**Walid Boulanouar** 及 Freefall 社区贡献者，采用 MIT 协议开源）深度二次开发与 Windows 原生化重构。我们在保留核心规划循环与安全护栏的基础上，面向 Windows 10/11 打造了完整的独立桌面客户端、极速感知管线、持续语音交互、屏幕标注与独立 MCP 工具链，并继续以 **MIT License** 开源回馈社区。

---

## 核心特性

- **开箱即用 Windows 单文件客户端 (`DeepDive.exe`)**
  - 首次启动 3 步引导：**选择模型厂家并填入 API Key** → **选择模型与 7 套主题色** → **阅读并确认安全警告**。
  - 零硬编码密钥：所有配置仅保存在本地 `%USERPROFILE%\.deepdive\settings.json`，源码与安装包绝不内置任何 API Key。
- **GrokBot 风格悬浮桌宠 & 丝滑形变**
  - 点击任务条右侧最小化，以 60fps 缓动动画丝滑收拢为可拖拽的桌面小宠物（眼神跟随光标、眨眼、实时声波条）。
  - 单击桌宠直接开麦/关麦，双击丝滑展开回完整任务条。
- **极速 Windows 混合感知 + 4 档智能策略**
  - 原生 Win32 窗口列表 + 缓存 COM `IUIAutomation`（`#N` 控件树）+ `mss` 复用抓屏 + 进程内常驻执行器（零子进程冷启动）。
  - 移植 Freefall v0.2.0 精华：`DeepSeek Flash` / `Qwen3-VL` 默认启用 `NORM1000`（0–1000 归一化网格，+0 ms 延迟显著提升点击命中率）、支持 `open "https://..."` 1 步直开网页、无效点击/回车自动检测防误判 `done`。
  - 内置 **4 档一键切换**（右键菜单 / 设置）：**经典极速** / **极速带图** / **均衡精准（1280px + `#N` 视觉标注框 + 1 行短思考）** / **深度思考**。
- **持续不断麦语音监听**
  - 内置本地离线 `faster-whisper` 语音转写（也支持兼容远程 STT），任务执行期间持续监听、多句语音排队执行；仅在点击麦克风、按自定义全局热键或说出明确停止词（如“停止语音 / 关闭麦克风”）时关闭。
- **临时悬浮文本框 & 屏幕实时涂鸦**
  - 支持通过语音/文字指令在屏幕任意位置创建、修改颜色/字号/位置的临时便签文本框，以及画圈、箭头、高亮框、自由涂鸦与交互画笔模式。
- **安全与防误操护栏**
  - **全局双击 `Esc` 急停**：无论当前焦点在哪个软件窗口，连按两次物理 `Esc` 毫秒级中止任务与模型请求。
  - **防自身误操作**：提交任务瞬间自动将系统焦点交还给用户目标窗口；置顶悬浮条对本进程点击自动瞬时穿透（`WS_EX_TRANSPARENT`），杜绝点到自己身上。
  - **一键「录屏演示模式」**：右键菜单一键开启，方便使用 Recordy / OBS 清晰录制悬浮条、桌宠与流光光晕。
- **独立极速 Windows Computer-Use MCP（适配 DeepSeek Harness 等 Agent）**
  - 内置 `freefall-fast-mcp`（9 个工具：`desktop_state`、`desktop_act`、`window_list`、`window_focus`、`desktop_screenshot`、`desktop_clipboard`、`desktop_set_mode`、`desktop_textbox`、`desktop_draw`）。
  - 详见 [SETUP_FOR_AGENT.md](SETUP_FOR_AGENT.md) 与 [docs/FAST_WINDOWS_MCP.md](docs/FAST_WINDOWS_MCP.md)。

---

## 快速开始

### 方式一：直接下载 Windows 独立版（推荐）

前往官网 **[https://www.apidetect.top/deepdive/](https://www.apidetect.top/deepdive/)** 或 [GitHub Releases](https://github.com/Ray-zuo/DeepDive/releases) 下载 `DeepDive.exe`，双击即可运行（无需安装 Python）。

### 方式二：从源码运行 / 自行打包

```powershell
git clone https://github.com/Ray-zuo/DeepDive.git
cd DeepDive
python -m venv .venv
.\.venv\Scripts\pip install -e ".[dev,voice]" PySide6 faster-whisper sounddevice pywin32

# 启动桌面端
.\Start-DeepDive.bat

# 如需自行打包独立 DeepDive.exe（纯 .venv 隔离，零密钥残留）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build_deepdive_exe.ps1
```

### 方式三：作为极速 Windows MCP 接入其他 Agent

```json
{
  "mcpServers": {
    "deepdive": {
      "command": "freefall-fast-mcp"
    }
  }
}
```

如需给 **DeepSeek Harness (`dsh`)** 一句话自动配置，请参阅 [SETUP_FOR_AGENT.md](SETUP_FOR_AGENT.md)。

---

## 支持的模型厂家

- **DeepSeek（深度求索）**（`deepseek:deepseek-flash`、`deepseek-thinking:deepseek-flash` 等）
- **OpenAI**（`gpt-5.4-mini`、`gpt-4o-mini`、`gpt-4o` 等）
- **Anthropic (Claude)**（`claude-haiku-4-5`、`claude-sonnet-4-5`）
- **Google Gemini**（`gemini-3.1-flash-lite`、`gemini-2.5-flash`）
- **OpenRouter** / **Ollama（本地免费）** / **任意 OpenAI 兼容接口**

---

## 致谢 / Credits

- Original Project: **[Freefall](https://github.com/walidboulanouar/freefall)** by **Walid Boulanouar** and Freefall contributors (MIT License).
- DeepDive Windows Edition & Download Portal: **Ray** (`ray.zuorg@gmail.com`).

## License

This project is licensed under the **MIT License** — see [LICENSE](LICENSE) for details.
