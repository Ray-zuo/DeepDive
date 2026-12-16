# Freefall Fast Desktop MCP — Agent 一键接入说明书（DeepSeek Harness 专用）

> **给 AI Agent 的执行说明**：如果用户让你“帮我配置 / 接入 Freefall 高速桌面控制 MCP（DeepSeek Harness）”，请**直接按下面步骤执行，不要手动猜测路径或重写用户原有 YAML 配置**。

---

## 第一步：执行一键自动配置 + 自检（幂等、自动备份）

直接运行下面这条命令（会自动定位 `$DSH_HOME` / `%USERPROFILE%\.dsh`，扫描已有 profile 的 `cordis.patch.yml`，无损追加/更新 `@deepseek-ai/dsh-mcp-client` 插件块并保留所有已有配置与 `!!js` 标签，然后做真实 MCP stdio 握手自检）：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "C:\Users\rayzu\Desktop\freefall - MCP\scripts\setup_dsh_mcp.ps1"
```

等价 Python 命令（若需 JSON 输出可追加 `--json`，若只配置某个 profile 可加 `--profile web`）：

```powershell
& "C:\Users\rayzu\Desktop\freefall - MCP\.venv\Scripts\python.exe" -m freefall.mcp.dsh_setup
```

> 安全选项：
> - 若想预览变更而不写文件：加 `--dry-run`
> - 若想让 MCP 默认演练模式启动（不真注入键鼠）：加 `--dry-run-mcp`
> - 若想卸载清理：加 `--uninstall`

---

## 第二步：验证 DeepSeek Harness 配置已加载（如本机已安装 `dsh`）

```powershell
dsh --profile web --dump-config
```

在输出中确认能看到 `mcp-freefall-desktop` / `freefall_desktop` 即可。然后提示用户**重启 `dsh` / `dsh web`（或重新加载对应 profile）**以激活新接入的 MCP 工具。

---

## 挂载后的 DeepSeek Harness 工具名与高速用法

接入成功后，DeepSeek Harness 会通过 `@deepseek-ai/dsh-mcp-client` 自动暴露以下 9 个工具：

1. `mcp__freefall_desktop__desktop_state`
   - **默认最快感知入口**（`include_screenshot="auto"`）：先读前景窗口、已打开窗口列表与前景缓存 UIA `#N` 控件表（`~15–35 ms`）；控件充足时自动不传图，自绘/稀疏界面自动附带 `960px` 截图。
2. `mcp__freefall_desktop__desktop_act`
   - **单次批量执行 1~20 条命令**（支持 `open`、`press #N`、`type #N "..."`、`textbox ...`、`draw ...`、`circle`/`arrow`/`highlight`/`clear`），默认 `return_state="auto"` 在同一次返回中带回最新桌面状态。
3. `mcp__freefall_desktop__window_list`
   - `< 3 ms` 列出当前桌面所有可见窗口。
4. `mcp__freefall_desktop__window_focus`
   - `< 10 ms` 激活已有窗口（支持 `WeChat`/`微信`、`Chrome`、`VSCode` 等中英文别名），未打开时自动启动。
5. `mcp__freefall_desktop__desktop_screenshot`
   - 按需截前景窗口（`target="foreground"`）、全屏（`target="screen"`）或局部放大（`region=[x, y, w, h]`）。
6. `mcp__freefall_desktop__desktop_clipboard`
   - 原生 Win32 Unicode 剪贴板 `get` / `set` / `paste`（长文本或中文输入优先用 `action="paste"`，`< 5 ms` 不丢字）。
7. `mcp__freefall_desktop__desktop_set_mode`
   - 运行时切换 `live` / `dry-run`。
8. `mcp__freefall_desktop__desktop_textbox`
   - 在屏幕上创建、修改、变色、调字号/宽高、移动或关闭 Skydive 风格半透明临时文本框（支持中英文颜色名与 `#RRGGBB`、锚点位置如 `top-right`/`center` 或精确坐标）。
9. `mcp__freefall_desktop__desktop_draw`
   - 在屏幕透明画布上做临时涂鸦/标注（圆圈 `circle`、箭头 `arrow`、高亮框 `highlight`、矩形 `rect`、直线 `line`、手绘路径 `path`、撤销/清空，以及开启交互式鼠标涂鸦画板 `action="mode", enabled=True`）。

---

## 附：标准 DeepSeek Harness `cordis.patch.yml` 片段（供手动核对）

```yaml
# >>> freefall-fast-desktop >>>
- insert:
    - id: mcp-freefall-desktop
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: freefall_desktop
        transport: stdio
        command: 'C:\Users\rayzu\Desktop\freefall - MCP\.venv\Scripts\python.exe'
        args:
          - '-m'
          - 'freefall.mcp.fast_win'
          - '--max-edge'
          - '960'
        env:
          PYTHONPATH: 'C:\Users\rayzu\Desktop\freefall - MCP\src'
# <<< freefall-fast-desktop <<<
```
