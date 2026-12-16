# Freefall Fast Windows Computer-Use MCP (`freefall-fast-mcp`)

专为 AI Agent 设计的高速 Windows Computer-Use MCP 服务器，直接复用 Freefall 的**混合感知引擎（Win32 窗口表 + 单 RPC 缓存式 UIA + 按需 960px 抓图 + 批量动作合并 + 剪贴板极速输入）**，相比纯截图 MCP 可显著降低工具调用轮数、视觉 Token 消耗与端到端延迟。

---

## 为什么更快、更准？

| 能力 | 传统纯截图 Computer-Use MCP | `freefall-fast-mcp` |
|---|---|---|
| **默认感知** | 每次必须全屏截大图（高 Token、慢 TTFT） | `desktop_state(include_screenshot="auto")` 先读窗口表 + 缓存 UIA 控件树（`~15–35 ms`）；控件充足时自动**跳过传图**，自绘/稀疏界面自动附带 `960px` 截图 |
| **定位精度** | 模型盲猜 X/Y 像素，容易点偏重试 | 直接用 UIA 编号 `press #5` / `type #2 "hello"`，精准命中物理控件中心；需要看图时支持 `desktop_screenshot(target="foreground")` 只截前景窗口或局部 ROI 放大 |
| **切换/打开应用** | 找图标 / 按 Win 键搜索（多轮耗时） | `window_focus("微信")` 或 `open "WeChat"` `< 10 ms` 恢复并前置已有窗口（内置中英文别名） |
| **回合数压缩** | 每点一下就 `observe -> act -> observe` | `desktop_act(lines=[...], return_state="auto")` 单次批量执行多步，事件驱动快速 settle 后**在同一响应内带回最新状态** |
| **中文 / 长文本输入** | 逐字模拟敲击，慢且易受中文输入法干扰 | `desktop_clipboard(action="paste", text="...")` 直接写 Win32 Unicode 剪贴板 + `Ctrl+V`，`< 5 ms` 100% 准确 |
| **安全保护** | 往往无内置防护 | 密码框在 COM 层即被跳过；全部命令经过 Freefall `SafetyGate` 拦截危险指令；支持 `--dry-run` 与 `desktop_set_mode` 随时切换 |

---

## 提供的 9 个 MCP 工具

| 工具名 | 作用 | 典型耗时 |
|---|---|---|
| `desktop_state` | 读取前景窗口、已打开窗口列表、前景 UIA `#N` 控件表，并按 `include_screenshot`（默认 `auto`）智能决定是否附带 JPEG 截图 | `15–35 ms`（纯 UIA） / `~55 ms`（含图） |
| `desktop_act` | 批量执行 1~20 条命令（支持 `open`、`press #N`、`type #N "..."`、`focus #N`、`click`、`drag`、`scroll`、`textbox`、`draw`、`circle`/`arrow`/`highlight`/`clear`），执行后自动快速 settle 并返回最新状态 | 取决于步骤，单次往返完成多步 |
| `window_list` | 列出当前桌面所有可见顶层窗口（标题、exe、坐标、最小化/激活状态） | `< 3 ms` |
| `window_focus` | 毫秒级前置已有窗口（支持 `WeChat`/`微信`、`Chrome`、`VSCode` 等别名），未打开时可选自动启动 | `< 10 ms` |
| `desktop_screenshot` | 按需抓取前景窗口（`target="foreground"`）、全屏（`target="screen"`）或局部区域放大（`region=[x,y,w,h]`） | `~25–45 ms` |
| `desktop_clipboard` | 读取（`get`）、写入（`set`）或直接粘贴（`paste`）Windows Unicode 剪贴板 | `< 5 ms` |
| `desktop_set_mode` | 运行时切换 `live`（真实操作）与 `dry-run`（仅演练不注入输入） | `< 1 ms` |
| `desktop_textbox` | 在屏幕上创建/修改/变色/调大小/移动/关闭 Skydive 风格临时浮窗文本框 | `< 5 ms` |
| `desktop_draw` | 在透明置顶画布上画圆圈、箭头、高亮、矩形、折线涂鸦，或开启/关闭鼠标自由涂鸦模式 | `< 5 ms` |

---

## 快速接入任意 Agent

> 下面路径基于本仓库当前位置 `C:\Users\rayzu\Desktop\freefall - MCP`；如果移动了文件夹，请同步修改路径。

### 0. DeepSeek Harness (`dsh`) — 推荐 · 一句话 / 一条命令自动配置

#### 给 Agent 发一句话即可自动配好

直接把下面这句话发给 DeepSeek Harness（或任意带终端权限的 Agent）：

> **请阅读 `C:\Users\rayzu\Desktop\freefall - MCP\SETUP_FOR_AGENT.md`，按说明一键帮我配置好 Freefall 高速桌面控制 MCP 并完成自检。**

#### 或手动运行一条命令

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "C:\Users\rayzu\Desktop\freefall - MCP\scripts\setup_dsh_mcp.ps1"
```

它会自动定位 `%USERPROFILE%\.dsh`（或 `$env:DSH_HOME`），向已有 profile 的 `cordis.patch.yml` 幂等写入 `@deepseek-ai/dsh-mcp-client` 配置（自动备份 `.bak`、完整保留原有插件与 `!!js` 标签），并运行真实 MCP stdio 握手验证。重启 `dsh` / `dsh web` 后，工具将以 `mcp__freefall_desktop__desktop_state` 等名称自动生效。

### 1. Claude Code

```powershell
claude mcp add freefall-fast-desktop -- "C:\Users\rayzu\Desktop\freefall - MCP\.venv\Scripts\python.exe" -m freefall.mcp.fast_win
```

### 2. Cursor / Antigravity / Windsurf / Cline（JSON MCP 配置）

```json
{
  "mcpServers": {
    "freefall-fast-desktop": {
      "command": "C:\\Users\\rayzu\\Desktop\\freefall - MCP\\.venv\\Scripts\\python.exe",
      "args": ["-m", "freefall.mcp.fast_win"],
      "env": {
        "PYTHONPATH": "C:\\Users\\rayzu\\Desktop\\freefall - MCP\\src"
      }
    }
  }
}
```

> 如需默认演练模式启动（只观测不真点击），可在 `args` 中追加 `"--dry-run"`，后续再由 Agent 调用 `desktop_set_mode("live")` 开启。

### 3. Codex (`~/.codex/config.toml`)

```toml
[mcp_servers.freefall-fast-desktop]
command = "C:\\Users\\rayzu\\Desktop\\freefall - MCP\\.venv\\Scripts\\python.exe"
args = ["-m", "freefall.mcp.fast_win"]

[mcp_servers.freefall-fast-desktop.env]
PYTHONPATH = "C:\\Users\\rayzu\\Desktop\\freefall - MCP\\src"
```

### 4. 本地 Streamable HTTP 模式（可选）

```powershell
$env:FREEFALL_MCP_TOKEN = "replace-with-32plus-random-ascii-secret-token"
.\.venv\Scripts\python.exe -m freefall.mcp.fast_win --http 127.0.0.1:8767
```

客户端请求 `http://127.0.0.1:8767/mcp` 并附带请求头 `Authorization: Bearer <token>`。
