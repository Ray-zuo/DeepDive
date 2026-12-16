"""Skydive-inspired native Windows desktop UI for Freefall + DeepSeek API (PySide6).

Design language:
- Floating bottom-center translucent dark capsule (draggable, always-on-top)
  inspired by OpenAI Skydive and Freefall's macOS Theme tokens.
- Full-screen animated iridescent edge glow overlay (`ScreenGlowOverlay`) that
  breathes with voice volume while listening and flows smoothly while acting.
- Win32 WDA_EXCLUDEFROMCAPTURE keeps both the capsule and screen glow visible
  to the user while completely invisible to screen capture, eliminating the
  need to minimize the UI during execution.
- Built-in voice mode: click the glowing Mic orb or press Ctrl+Shift+Space
  anywhere -> real-time waveform -> local offline faster-whisper (or remote
  OpenAI-compatible STT) -> immediate DeepSeek execution + native SAPI TTS.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import (
    QEasingCurve,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QConicalGradient,
    QCursor,
    QFont,
    QGuiApplication,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from .config import Config
from .win_glow import GlobalDoubleEscWatcher, GlobalHotkeyFilter, ScreenGlowOverlay, exclude_from_capture
from .win_onboarding import OnboardingDialog
from .win_overlay import create_qt_manager
from .win_pet import paint_grokbot_pet
from .win_runner import PersistentWinRunner
from .win_theme import (
    HOTKEY_PRESETS,
    SPEED_PROFILE_ORDER,
    THEME_ORDER,
    VENDOR_ORDER,
    ThemeSpec,
    get_speed_profile,
    get_theme,
    get_vendor,
    parse_hotkey,
    vendor_for_provider_spec,
)
from .win_uia import (
    foreground_hwnd,
    is_own_window,
    is_usable_external_window,
    yield_focus_to_previous_window,
)
from .win_voice import (
    MicRecorder,
    WindowsSpeaker,
    find_cached_whisper_model,
    match_voice_stop_command,
    prewarm_local_whisper,
    transcribe_audio,
)

APP_NAME = "DeepDive"
UI_CONFIG_PATH = Path.home() / ".deepdive" / "settings.json"

DEFAULT_UI_SETTINGS: dict[str, object] = {
    "vendor": "deepseek",
    "api_key": "",
    "base_url": "https://api.deepseek.com/v1",
    "deepseek_api_key": "",
    "deepseek_base_url": "https://api.deepseek.com/v1",
    "provider": "deepseek:deepseek-flash",
    "decider": "local",
    "max_turns": 12,
    "mode": "live",
    "debug_dry_run": False,
    "always_on_top": True,
    "minimize_on_live": False,
    "no_confirm": False,
    # Voice, Theme & Shortcut settings
    "voice_hotkey": "Ctrl+Shift+Space",
    "theme_color": "coral",
    "onboarded": False,
    "safety_accepted": False,
    "stt_engine": "local-whisper",
    "whisper_size": "base",
    "stt_language": "auto",
    "remote_stt_url": "https://api.groq.com/openai/v1",
    "remote_stt_key": "",
    "remote_stt_model": "whisper-large-v3-turbo",
    "voice_auto_stop": True,
    "tts_enabled": True,
    "screen_glow": True,
    "hide_from_capture": True,
    "demo_record_mode": False,
    # Speed & perception settings
    "speed_profile": "balanced",
    "perception": "hybrid",
    "max_edge": 1280,
    "som_overlay": True,
    "short_think": True,
    "aggressive_skip_image": False,
}

PROVIDER_CHOICES = [
    "deepseek:deepseek-flash",
    "deepseek-thinking:deepseek-flash",
    "deepseek:deepseek-v4-pro",
    "fake:demo",
]

DECIDER_CHOICES = [
    "local",
    "structured:deepseek:deepseek-flash",
]

QUICK_TASKS = [
    ("打开计算器", "打开计算器"),
    ("打开记事本写字", "打开记事本并输入 hello from Freefall"),
    ("打开下载文件夹", "打开下载文件夹"),
    ("离线演示", "demo"),
]

_CMD_RE = re.compile(r"cmd\s+\d+\.\d+\s+(.+)$")
_SAY_RE = re.compile(r'say:\s*"(.*)"\s*$')
_RESULT_RE = re.compile(r"result:\s*(\w+).*?(?::\s*(.*))?$")


def load_ui_settings(path: Path = UI_CONFIG_PATH) -> dict[str, object]:
    """Load saved UI settings strictly from user's home dir (never from git repo)."""
    data = dict(DEFAULT_UI_SETTINGS)
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key in DEFAULT_UI_SETTINGS:
                    if key in raw:
                        data[key] = raw[key]
        except Exception:
            pass
    # Keep vendor/api_key/base_url in sync with legacy deepseek_* fields
    if not data["api_key"] and data["deepseek_api_key"]:
        data["api_key"] = data["deepseek_api_key"]
    if not data["deepseek_api_key"] and data["vendor"] == "deepseek" and data["api_key"]:
        data["deepseek_api_key"] = data["api_key"]
    if not data["deepseek_api_key"] and os.environ.get("DEEPSEEK_API_KEY"):
        data["deepseek_api_key"] = os.environ["DEEPSEEK_API_KEY"]
        if data["vendor"] == "deepseek" and not data["api_key"]:
            data["api_key"] = os.environ["DEEPSEEK_API_KEY"]
    if os.environ.get("FREEFALL_DEEPSEEK_BASE_URL") and data["deepseek_base_url"] == DEFAULT_UI_SETTINGS["deepseek_base_url"]:
        data["deepseek_base_url"] = os.environ["FREEFALL_DEEPSEEK_BASE_URL"]
        if data["vendor"] == "deepseek":
            data["base_url"] = data["deepseek_base_url"]
    if data.get("debug_dry_run"):
        data["mode"] = "dry-run"
    return data


def save_ui_settings(settings: dict[str, object], path: Path = UI_CONFIG_PATH) -> None:
    """Persist UI settings to user home directory (never inside the git repo)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {key: settings.get(key, default) for key, default in DEFAULT_UI_SETTINGS.items()}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def build_subprocess_env(settings: dict[str, object], base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Construct child process environment with selected vendor credentials injected safely."""
    env = dict(os.environ if base_env is None else base_env)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    provider = str(settings.get("provider") or "deepseek:deepseek-flash").strip()
    vendor_id = str(settings.get("vendor") or vendor_for_provider_spec(provider)).strip().lower()
    vendor = get_vendor(vendor_id)
    api_key = str(settings.get("api_key") or "").strip()
    base_url = str(settings.get("base_url") or "").strip().rstrip("/")

    key = str(settings.get("deepseek_api_key") or "").strip()
    if key:
        env["DEEPSEEK_API_KEY"] = key
    ds_url = str(settings.get("deepseek_base_url") or "").strip().rstrip("/")
    if ds_url:
        env["FREEFALL_DEEPSEEK_BASE_URL"] = ds_url
    if vendor.api_key_env and api_key:
        env[vendor.api_key_env] = api_key
    if base_url:
        env[vendor.base_url_env] = base_url
    return env


def build_run_command(python_exe: str, task: str, settings: dict[str, object]) -> list[str]:
    """Build the CLI invocation for one Freefall run."""
    provider = str(settings.get("provider") or "deepseek:deepseek-flash").strip()
    decider = str(settings.get("decider") or "local").strip()
    try:
        max_turns = max(1, min(30, int(settings.get("max_turns", 6))))
    except (TypeError, ValueError):
        max_turns = 6
    try:
        max_edge = max(640, min(1920, int(settings.get("max_edge", 960))))
    except (TypeError, ValueError):
        max_edge = 960
    perception = str(settings.get("perception") or "hybrid").strip().lower()
    if perception not in ("hybrid", "uia", "vision"):
        perception = "hybrid"
    mode = str(settings.get("mode") or "dry-run")

    cmd = [
        python_exe,
        "-u",
        "-m",
        "freefall.cli",
        "run",
        "--provider",
        provider,
        "--decider",
        decider,
        "--max-turns",
        str(max_turns),
        "--max-edge",
        str(max_edge),
        "--perception",
        perception,
        "--text",
        task,
    ]
    if mode == "live":
        cmd.extend(["--live", "--yes-live"])
        if settings.get("no_confirm"):
            cmd.append("--no-confirm")
    else:
        cmd.append("--dry-run")
    return cmd


def _make_tray_icon() -> QIcon:
    """Draw the signature Freefall canopy-coral drop icon."""
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    grad = QLinearGradient(10, 10, 54, 54)
    grad.setColorAt(0.0, QColor("#FF9C73"))
    grad.setColorAt(0.55, QColor("#FF7246"))
    grad.setColorAt(1.0, QColor("#E34A1C"))
    path = QPainterPath()
    path.moveTo(14, 14)
    path.cubicTo(42, 16, 54, 30, 50, 46)
    path.cubicTo(46, 56, 30, 56, 22, 46)
    path.cubicTo(14, 36, 12, 24, 14, 14)
    p.setPen(QPen(QColor(255, 255, 255, 220), 2.5))
    p.setBrush(grad)
    p.drawPath(path)
    p.end()
    return QIcon(pm)


# ------------------------------------------------------------------ Styling
POPOVER_QSS = """
QLabel {
    color: #F3F4F7;
    background: transparent;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
}
QLabel[muted="true"] {
    color: #9DA3B0;
}
QLabel[section="true"] {
    color: #7EAFFF;
    font-weight: 600;
    font-size: 11px;
    letter-spacing: 0.4px;
}
QLineEdit, QComboBox {
    background: #12141A;
    color: #F3F4F7;
    border: 1px solid rgba(255, 255, 255, 0.11);
    border-radius: 9px;
    padding: 6px 10px;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 12px;
    selection-background-color: #5E9BFF;
}
QLineEdit:focus, QComboBox:focus {
    border: 1px solid rgba(126, 175, 255, 0.72);
}
QComboBox::drop-down {
    border: none;
    width: 24px;
}
QComboBox QAbstractItemView {
    background: #1B1D25;
    color: #F3F4F7;
    border: 1px solid rgba(255, 255, 255, 0.14);
    selection-background-color: #2A3346;
    outline: none;
}
QCheckBox {
    color: #D1D5DF;
    spacing: 7px;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 12px;
}
QCheckBox::indicator {
    width: 15px;
    height: 15px;
    border-radius: 4px;
    border: 1px solid rgba(255, 255, 255, 0.22);
    background: #12141A;
}
QCheckBox::indicator:checked {
    background: #FF7246;
    border: 1px solid #FF9C73;
}
QPushButton {
    background: rgba(255, 255, 255, 0.07);
    color: #F3F4F7;
    border: 1px solid rgba(255, 255, 255, 0.10);
    border-radius: 9px;
    padding: 6px 12px;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 12px;
}
QPushButton:hover {
    background: rgba(255, 255, 255, 0.13);
}
QPushButton:pressed {
    background: rgba(255, 255, 255, 0.05);
}
QPushButton[primary="true"] {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #FF8F61, stop:1 #FF6233);
    color: #FFFFFF;
    border: none;
    font-weight: 600;
}
QPushButton[primary="true"]:hover {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #FF9C73, stop:1 #FF7246);
}
QPushButton[accent="true"] {
    background: rgba(94, 155, 255, 0.18);
    color: #A8C8FF;
    border: 1px solid rgba(94, 155, 255, 0.35);
}
QPushButton[accent="true"]:hover {
    background: rgba(94, 155, 255, 0.28);
}
QPushButton[danger="true"] {
    background: rgba(255, 85, 119, 0.16);
    color: #FF829B;
    border: 1px solid rgba(255, 85, 119, 0.34);
}
QPushButton[danger="true"]:hover {
    background: rgba(255, 85, 119, 0.26);
}
QPlainTextEdit {
    background: #111319;
    color: #CBD5E1;
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 10px;
    padding: 8px;
    font-family: "Cascadia Code", "Consolas", monospace;
    font-size: 11px;
}
QScrollArea {
    background: transparent;
    border: none;
}
QScrollBar:vertical {
    background: transparent;
    width: 6px;
    margin: 2px;
}
QScrollBar::handle:vertical {
    background: rgba(255, 255, 255, 0.18);
    border-radius: 3px;
    min-height: 24px;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
"""


# --------------------------------------------------------------- Custom Widgets
class VoiceOrbButton(QWidget):
    """Animated circular Voice / State Orb in the Skydive capsule."""

    clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(44, 44)
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._state = "idle"
        self._mic_live = False
        self._theme: ThemeSpec = get_theme("coral")
        self._level = 0.0
        self._smooth_level = 0.0
        self._angle = 0.0
        self._hover = False

        self._timer = QTimer(self)
        self._timer.setInterval(20)
        self._timer.timeout.connect(self._tick)

    def set_theme(self, theme: ThemeSpec) -> None:
        self._theme = theme
        self.update()

    def set_mic_live(self, live: bool) -> None:
        self._mic_live = bool(live)
        if self._mic_live and not self._timer.isActive():
            self._timer.start()
        elif not self._mic_live and self._state not in ("listening", "thinking", "working", "transcribing", "confirm"):
            self._level = 0.0
            self._smooth_level = 0.0
            self._timer.stop()
        self.update()

    def set_state(self, state: str) -> None:
        self._state = state
        if state in ("listening", "thinking", "working", "transcribing", "confirm") or self._mic_live:
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._level = 0.0
            self._smooth_level = 0.0
            self._timer.stop()
        self.update()

    def set_level(self, level: float) -> None:
        self._level = max(0.0, min(1.0, float(level)))
        if not self._timer.isActive() and (self._state == "listening" or self._mic_live):
            self._timer.start()

    def _tick(self) -> None:
        self._smooth_level += (self._level - self._smooth_level) * 0.28
        self._angle = (self._angle + 4.5) % 360.0
        self.update()

    def enterEvent(self, _event) -> None:  # noqa: N802
        self._hover = True
        self.update()

    def leaveEvent(self, _event) -> None:  # noqa: N802
        self._hover = False
        self.update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx, cy = self.width() / 2.0, self.height() / 2.0

        # Outer reactive ripple rings while listening or continuous mic is active
        ac = QColor(self._theme.accent)
        ac_l = QColor(self._theme.accent_light)
        ac_d = QColor(self._theme.accent_dark)
        if self._state == "listening" or self._mic_live:
            r1 = 16.5 + self._smooth_level * 4.8
            r2 = 13.5 + self._smooth_level * 3.0
            p.setPen(Qt.PenStyle.NoPen)
            c1 = QColor(ac)
            c1.setAlpha(int(35 + 70 * self._smooth_level))
            p.setBrush(c1)
            p.drawEllipse(QPointF(cx, cy), r1, r1)
            c2 = QColor(ac)
            c2.setAlpha(int(60 + 85 * self._smooth_level))
            p.setBrush(c2)
            p.drawEllipse(QPointF(cx, cy), r2, r2)

        # Core orb fill + border ring
        radius = 16.0
        ring_rect = QRectF(cx - radius, cy - radius, radius * 2, radius * 2)

        if self._state in ("thinking", "working", "transcribing"):
            grad = QConicalGradient(QPointF(cx, cy), self._angle)
            grad.setColorAt(0.0, ac)
            grad.setColorAt(0.35, QColor("#A855F7"))
            grad.setColorAt(0.70, ac_l)
            grad.setColorAt(1.0, ac)
            p.setBrush(QColor(24, 27, 36, 230))
            p.setPen(QPen(grad, 2.4))
            p.drawEllipse(ring_rect)
            if self._mic_live:
                # Show glowing mic inside the spinning execution ring so user knows mic is still ON
                self._draw_mic(p, cx, cy, ac_l)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor("#FF5577"))
                p.drawEllipse(QPointF(cx + 10.5, cy - 10.5), 3.6, 3.6)
            else:
                core = QRadialGradient(QPointF(cx, cy), 9.0)
                core.setColorAt(0.0, ac_l)
                core.setColorAt(0.6, ac)
                c_end = QColor(ac)
                c_end.setAlpha(0)
                core.setColorAt(1.0, c_end)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(core)
                p.drawEllipse(QPointF(cx, cy), 8.5, 8.5)
        elif self._state == "listening":
            grad = QLinearGradient(cx - radius, cy - radius, cx + radius, cy + radius)
            grad.setColorAt(0.0, ac_l)
            grad.setColorAt(1.0, ac_d)
            p.setBrush(grad)
            p.setPen(QPen(QColor(255, 255, 255, 210), 1.4))
            p.drawEllipse(ring_rect)
            self._draw_mic(p, cx, cy, QColor("#FFFFFF"))
        elif self._state == "done":
            p.setBrush(QColor(56, 201, 139, 36))
            p.setPen(QPen(QColor("#38C98B"), 1.8))
            p.drawEllipse(ring_rect)
            # Checkmark
            pen = QPen(QColor("#38C98B"), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.drawLine(QPointF(cx - 5.2, cy + 0.2), QPointF(cx - 1.5, cy + 4.0))
            p.drawLine(QPointF(cx - 1.5, cy + 4.0), QPointF(cx + 5.8, cy - 4.0))
        elif self._state == "error":
            p.setBrush(QColor(255, 85, 119, 36))
            p.setPen(QPen(QColor("#FF5577"), 1.8))
            p.drawEllipse(ring_rect)
            pen = QPen(QColor("#FF5577"), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawLine(QPointF(cx, cy - 5.2), QPointF(cx, cy + 1.2))
            p.drawPoint(QPointF(cx, cy + 5.2))
        elif self._state == "confirm":
            p.setBrush(QColor(255, 187, 46, 36))
            p.setPen(QPen(QColor("#FFBB2E"), 2.0))
            p.drawEllipse(ring_rect)
            self._draw_mic(p, cx, cy, QColor("#FFBB2E"))
        else:
            # Idle: DeepDive dark glass disc with theme halo ring
            bg_c = QColor(ac)
            bg_c.setAlpha(65 if self._hover else 34)
            p.setBrush(bg_c)
            p.setPen(QPen(ac_l if self._hover else ac, 1.6))
            p.drawEllipse(ring_rect)
            self._draw_mic(p, cx, cy, QColor("#FFFFFF") if self._hover else ac_l)

        p.end()

    @staticmethod
    def _draw_mic(p: QPainter, cx: float, cy: float, color: QColor) -> None:
        pen = QPen(color, 1.7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        # Mic capsule
        p.drawRoundedRect(QRectF(cx - 3.0, cy - 6.8, 6.0, 9.2), 3.0, 3.0)
        # Cradle arc
        arc_rect = QRectF(cx - 5.6, cy - 3.0, 11.2, 8.6)
        p.drawArc(arc_rect, 200 * 16, 140 * 16)
        # Stem & base
        p.drawLine(QPointF(cx, cy + 5.6), QPointF(cx, cy + 8.0))
        p.drawLine(QPointF(cx - 3.0, cy + 8.0), QPointF(cx + 3.0, cy + 8.0))


class VoiceWaveformWidget(QWidget):
    """Animated live audio equalizer bars shown inside the capsule while recording."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(78, 28)
        self._bars = [0.16] * 9
        self._target = 0.0
        self._phase = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(28)
        self._timer.timeout.connect(self._tick)

    def start(self) -> None:
        if not self._timer.isActive():
            self._timer.start()

    def stop(self) -> None:
        self._timer.stop()
        self._target = 0.0
        self._bars = [0.16] * 9
        self.update()

    def set_level(self, level: float) -> None:
        self._target = max(0.0, min(1.0, float(level)))

    def _tick(self) -> None:
        self._phase += 0.34
        n = len(self._bars)
        mid = (n - 1) / 2.0
        for i in range(n):
            bell = 1.0 - 0.55 * (abs(i - mid) / mid) ** 1.4
            wave = 0.55 + 0.45 * math.sin(self._phase + i * 0.85)
            goal = 0.16 + (0.84 * self._target * bell * wave)
            self._bars[i] += (goal - self._bars[i]) * 0.35
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        grad = QLinearGradient(0, 0, self.width(), 0)
        grad.setColorAt(0.0, QColor("#FF7246"))
        grad.setColorAt(0.55, QColor("#FF9C73"))
        grad.setColorAt(1.0, QColor("#5E9BFF"))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(grad)

        bar_w = 4.0
        gap = 4.8
        total_w = len(self._bars) * bar_w + (len(self._bars) - 1) * gap
        x0 = (self.width() - total_w) / 2.0
        cy = self.height() / 2.0
        max_h = self.height() - 4.0
        for i, v in enumerate(self._bars):
            bh = max(4.0, v * max_h)
            x = x0 + i * (bar_w + gap)
            p.drawRoundedRect(QRectF(x, cy - bh / 2.0, bar_w, bh), 2.0, 2.0)
        p.end()


class GlassPopover(QWidget):
    """Base frameless dark frosted glass popover anchored above the capsule."""

    def __init__(self, *, hide_from_capture: bool = True) -> None:
        super().__init__(None)
        self._hide_from_capture = hide_from_capture
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setStyleSheet(POPOVER_QSS)

    def set_capture_excluded(self, excluded: bool) -> None:
        self._hide_from_capture = excluded
        if self.isVisible():
            exclude_from_capture(int(self.winId()), excluded)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        exclude_from_capture(int(self.winId()), self._hide_from_capture)

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = QRectF(8, 8, self.width() - 16, self.height() - 16)
        # Soft drop shadow halo
        for spread, alpha in ((6, 36), (3, 52)):
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, alpha))
            p.drawRoundedRect(r.adjusted(-spread, -spread + 3, spread, spread + 5), 20.0, 20.0)
        # Matte dark glass body (Theme.Palette.surface / materialTint)
        p.setBrush(QColor(24, 26, 33, 245))
        p.setPen(QPen(QColor(255, 255, 255, 32), 1.0))
        p.drawRoundedRect(r, 18.0, 18.0)
        p.end()


# ----------------------------------------------------------- Activity Popover
class ActivityPopover(GlassPopover):
    """Shows Freefall-style step timeline, quick tasks, and collapsible raw logs."""

    quick_task_selected = Signal(str, bool)  # (task_text, is_demo)
    doctor_requested = Signal()

    def __init__(self, *, hide_from_capture: bool = True) -> None:
        super().__init__(hide_from_capture=hide_from_capture)
        self.setFixedSize(560, 440)
        self._steps: list[tuple[str, str, str]] = []  # (status, text, elapsed)

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 22)
        root.setSpacing(10)

        # Header
        hdr = QHBoxLayout()
        self.lbl_title = QLabel("活动记录与步骤流")
        self.lbl_title.setStyleSheet("font-size: 14px; font-weight: 600; color: #F3F4F7;")
        hdr.addWidget(self.lbl_title)
        hdr.addStretch(1)
        self.lbl_meta = QLabel("就绪")
        self.lbl_meta.setProperty("muted", True)
        hdr.addWidget(self.lbl_meta)
        root.addLayout(hdr)

        # Quick task chips
        chips = QHBoxLayout()
        chips.setSpacing(6)
        for label, prompt in QUICK_TASKS:
            btn = QPushButton(label)
            btn.setStyleSheet("padding: 4px 10px; font-size: 11px; border-radius: 11px;")
            btn.clicked.connect(lambda _c=False, p=prompt, demo=(label == "离线演示"): self.quick_task_selected.emit(p, demo))
            chips.addWidget(btn)
        chips.addStretch(1)
        root.addLayout(chips)

        # Divider
        div = QFrame()
        div.setFixedHeight(1)
        div.setStyleSheet("background: rgba(255,255,255,0.08);")
        root.addWidget(div)

        # Structured step timeline (like Freefall macOS PopoverView)
        self.steps_scroll = QScrollArea()
        self.steps_scroll.setWidgetResizable(True)
        self.steps_scroll.setFixedHeight(145)
        self.steps_container = QWidget()
        self.steps_container.setStyleSheet("background: transparent;")
        self.steps_layout = QVBoxLayout(self.steps_container)
        self.steps_layout.setContentsMargins(2, 2, 2, 2)
        self.steps_layout.setSpacing(6)
        self.steps_layout.addStretch(1)
        self.steps_scroll.setWidget(self.steps_container)
        root.addWidget(self.steps_scroll)

        # Raw logs header
        lh = QHBoxLayout()
        lbl_log = QLabel("详细运行日志")
        lbl_log.setProperty("section", True)
        lh.addWidget(lbl_log)
        lh.addStretch(1)
        btn_doc = QPushButton("环境诊断")
        btn_doc.setStyleSheet("padding: 3px 9px; font-size: 11px;")
        btn_doc.clicked.connect(self.doctor_requested.emit)
        lh.addWidget(btn_doc)
        btn_clr = QPushButton("清空")
        btn_clr.setStyleSheet("padding: 3px 9px; font-size: 11px;")
        btn_clr.clicked.connect(self.clear_all)
        lh.addWidget(btn_clr)
        root.addLayout(lh)

        self.txt_log = QPlainTextEdit()
        self.txt_log.setReadOnly(True)
        root.addWidget(self.txt_log, 1)

        self._render_empty_steps()

    def _render_empty_steps(self) -> None:
        self._clear_steps_widgets()
        hint = QLabel("点击底部橙色麦克风说话（或按 Ctrl+Shift+Space），也可以直接输入任务回车执行。")
        hint.setWordWrap(True)
        hint.setProperty("muted", True)
        hint.setStyleSheet("font-size: 12px; padding: 10px 4px;")
        self.steps_layout.insertWidget(0, hint)

    def _clear_steps_widgets(self) -> None:
        while self.steps_layout.count() > 1:
            item = self.steps_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def start_task(self, title: str, mode: str) -> None:
        self.lbl_title.setText(title[:34] + ("…" if len(title) > 34 else ""))
        self.lbl_meta.setText("真实操控 · Live" if mode == "live" else "演练 · Dry-run")
        self._steps.clear()
        self._clear_steps_widgets()

    def add_step(self, status: str, text: str, elapsed: str = "") -> None:
        # Mark any previous running step as done
        for idx, (st, tx, el) in enumerate(self._steps):
            if st == "running":
                self._steps[idx] = ("done", tx, el)
        self._steps.append((status, text, elapsed))
        self._rebuild_steps()

    def finish_steps(self, ok: bool, summary: str = "") -> None:
        for idx, (st, tx, el) in enumerate(self._steps):
            if st == "running":
                self._steps[idx] = ("done" if ok else "error", tx, el)
        if summary:
            self._steps.append(("done" if ok else "error", summary, ""))
        self._rebuild_steps()

    def _rebuild_steps(self) -> None:
        self._clear_steps_widgets()
        for st, text, elapsed in self._steps[-8:]:
            row = QWidget()
            row.setStyleSheet("background: transparent;")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(2, 1, 2, 1)
            rl.setSpacing(8)
            icon_map = {
                "done": ("✓", "#38C98B", "rgba(56, 201, 139, 0.16)"),
                "running": ("●", "#FF7246", "rgba(255, 114, 70, 0.18)"),
                "voice": ("♪", "#7EAFFF", "rgba(94, 155, 255, 0.18)"),
                "error": ("!", "#FF5577", "rgba(255, 85, 119, 0.18)"),
            }
            sym, fg, bg = icon_map.get(st, ("•", "#9DA3B0", "rgba(255,255,255,0.08)"))
            badge = QLabel(sym)
            badge.setFixedSize(20, 20)
            badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            badge.setStyleSheet(f"background: {bg}; color: {fg}; border-radius: 10px; font-size: 11px; font-weight: 700;")
            rl.addWidget(badge)

            lbl = QLabel(text)
            lbl.setStyleSheet("font-size: 12px; color: #F3F4F7;")
            lbl.setWordWrap(False)
            rl.addWidget(lbl, 1)

            if elapsed:
                tm = QLabel(elapsed)
                tm.setStyleSheet("font-family: Consolas, monospace; font-size: 11px; color: #7E8594;")
                rl.addWidget(tm)
            self.steps_layout.insertWidget(self.steps_layout.count() - 1, row)

    def append_log(self, text: str) -> None:
        self.txt_log.moveCursor(self.txt_log.textCursor().MoveOperation.End)
        self.txt_log.insertPlainText(text)
        self.txt_log.moveCursor(self.txt_log.textCursor().MoveOperation.End)

    def clear_all(self) -> None:
        self.txt_log.clear()
        self._steps.clear()
        self._render_empty_steps()


# ----------------------------------------------------------- Settings Popover
class SettingsPopover(GlassPopover):
    """Sleek floating settings sheet for DeepDive API, Theme, Shortcuts, Voice, and Debug Mode."""

    settings_saved = Signal(dict)
    ping_requested = Signal(dict)
    glow_preview_requested = Signal()
    theme_preview_requested = Signal(str)
    onboarding_requested = Signal()
    quit_requested = Signal()

    def __init__(self, settings: dict[str, object], *, hide_from_capture: bool = True) -> None:
        super().__init__(hide_from_capture=hide_from_capture)
        self.setFixedSize(568, 600)
        self._settings = dict(settings)
        self._theme_id = str(settings.get("theme_color") or "coral")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 20)
        outer.setSpacing(10)

        # Title
        hdr = QHBoxLayout()
        title = QLabel("DeepDive 设置")
        title.setStyleSheet("font-size: 14px; font-weight: 700;")
        hdr.addWidget(title)
        hdr.addStretch(1)
        self.lbl_ping = QLabel("")
        self.lbl_ping.setStyleSheet("font-size: 11px; color: #9DA3B0;")
        hdr.addWidget(self.lbl_ping)
        outer.addLayout(hdr)

        # Scrollable form body
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        body.setStyleSheet("background: transparent;")
        form = QVBoxLayout(body)
        form.setContentsMargins(0, 2, 4, 4)
        form.setSpacing(9)

        # --- Section 1: Vendor & Model ---
        s1 = QLabel("模型厂家与 API 配置")
        s1.setProperty("section", True)
        form.addWidget(s1)

        r_ven = QHBoxLayout()
        lbl_v = QLabel("模型厂家")
        lbl_v.setFixedWidth(78)
        lbl_v.setProperty("muted", True)
        r_ven.addWidget(lbl_v)
        self.cb_vendor = QComboBox()
        for vid in VENDOR_ORDER:
            self.cb_vendor.addItem(get_vendor(vid).label, vid)
        v_cur = str(settings.get("vendor") or vendor_for_provider_spec(str(settings.get("provider") or "")))
        self.cb_vendor.setCurrentIndex(max(0, self.cb_vendor.findData(v_cur)))
        self.cb_vendor.currentIndexChanged.connect(self._on_vendor_changed)
        r_ven.addWidget(self.cb_vendor, 1)
        form.addLayout(r_ven)

        r_key = QHBoxLayout()
        lbl_k = QLabel("API Key")
        lbl_k.setFixedWidth(78)
        lbl_k.setProperty("muted", True)
        r_key.addWidget(lbl_k)
        self.ed_key = QLineEdit(str(settings.get("api_key") or settings.get("deepseek_api_key") or ""))
        self.ed_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_key.setPlaceholderText("sk-...")
        r_key.addWidget(self.ed_key, 1)
        self.btn_eye = QPushButton("显示")
        self.btn_eye.setFixedWidth(54)
        self.btn_eye.clicked.connect(self._toggle_eye)
        r_key.addWidget(self.btn_eye)
        self.btn_ping = QPushButton("测试连接")
        self.btn_ping.setProperty("accent", True)
        self.btn_ping.clicked.connect(self._on_ping)
        r_key.addWidget(self.btn_ping)
        form.addLayout(r_key)

        r_url = QHBoxLayout()
        lbl_u = QLabel("Base URL")
        lbl_u.setFixedWidth(78)
        lbl_u.setProperty("muted", True)
        r_url.addWidget(lbl_u)
        self.ed_url = QLineEdit(str(settings.get("base_url") or settings.get("deepseek_base_url") or "https://api.deepseek.com/v1"))
        r_url.addWidget(self.ed_url, 1)
        form.addLayout(r_url)

        r_mod = QHBoxLayout()
        lbl_m = QLabel("规划模型")
        lbl_m.setFixedWidth(78)
        lbl_m.setProperty("muted", True)
        r_mod.addWidget(lbl_m)
        self.cb_provider = QComboBox()
        self.cb_provider.setEditable(True)
        self.cb_provider.addItems(list(get_vendor(v_cur).models))
        self.cb_provider.setCurrentText(str(settings.get("provider", "deepseek:deepseek-flash")))
        r_mod.addWidget(self.cb_provider, 2)

        lbl_t = QLabel("轮数")
        lbl_t.setProperty("muted", True)
        r_mod.addWidget(lbl_t)
        self.ed_turns = QLineEdit(str(settings.get("max_turns", 12)))
        self.ed_turns.setFixedWidth(44)
        self.ed_turns.setAlignment(Qt.AlignmentFlag.AlignCenter)
        r_mod.addWidget(self.ed_turns)
        form.addLayout(r_mod)

        # --- 3-Tier Speed / Accuracy Profile ---
        r_prof = QHBoxLayout()
        lbl_pf = QLabel("智能档位")
        lbl_pf.setFixedWidth(78)
        lbl_pf.setProperty("muted", True)
        r_prof.addWidget(lbl_pf)
        self.cb_profile = QComboBox()
        for pid in SPEED_PROFILE_ORDER:
            sp = get_speed_profile(pid)
            self.cb_profile.addItem(sp.label_zh, sp.id)
        pf_idx = self.cb_profile.findData(str(settings.get("speed_profile", "balanced")))
        self.cb_profile.setCurrentIndex(max(0, pf_idx))
        self.cb_profile.currentIndexChanged.connect(self._on_profile_changed)
        r_prof.addWidget(self.cb_profile, 1)
        form.addLayout(r_prof)

        r_dec = QHBoxLayout()
        lbl_d = QLabel("安全检查")
        lbl_d.setFixedWidth(78)
        lbl_d.setProperty("muted", True)
        r_dec.addWidget(lbl_d)
        self.cb_decider = QComboBox()
        self.cb_decider.setEditable(True)
        self.cb_decider.addItems(DECIDER_CHOICES)
        self.cb_decider.setCurrentText(str(settings.get("decider", "local")))
        r_dec.addWidget(self.cb_decider, 1)
        form.addLayout(r_dec)

        r_spd = QHBoxLayout()
        lbl_p = QLabel("感知加速")
        lbl_p.setFixedWidth(78)
        lbl_p.setProperty("muted", True)
        r_spd.addWidget(lbl_p)
        self.cb_perception = QComboBox()
        self.cb_perception.addItem("智能混合（窗口UIA + 按需截图 · 推荐）", "hybrid")
        self.cb_perception.addItem("极速控件优先（UIA）", "uia")
        self.cb_perception.addItem("纯视觉截图（兼容）", "vision")
        p_idx = self.cb_perception.findData(str(settings.get("perception", "hybrid")))
        self.cb_perception.setCurrentIndex(max(0, p_idx))
        r_spd.addWidget(self.cb_perception, 2)
        self.cb_edge = QComboBox()
        self.cb_edge.addItem("960px (极速)", 960)
        self.cb_edge.addItem("1280px (高清)", 1280)
        self.cb_edge.addItem("1440px (超清)", 1440)
        e_idx = self.cb_edge.findData(int(settings.get("max_edge", 1280) or 1280))
        self.cb_edge.setCurrentIndex(max(0, e_idx))
        self.cb_edge.setFixedWidth(112)
        r_spd.addWidget(self.cb_edge)
        form.addLayout(r_spd)

        # --- Theme Color Picker ---
        r_th = QHBoxLayout()
        lbl_th = QLabel("主题色")
        lbl_th.setFixedWidth(78)
        lbl_th.setProperty("muted", True)
        r_th.addWidget(lbl_th)
        self.theme_btns: dict[str, QPushButton] = {}
        for tid in THEME_ORDER:
            th = get_theme(tid)
            b = QPushButton("")
            b.setFixedSize(24, 24)
            b.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            b.setToolTip(th.name_zh)
            b.clicked.connect(lambda _c=False, t=tid: self._pick_theme(t))
            r_th.addWidget(b)
            self.theme_btns[tid] = b
        r_th.addStretch(1)
        form.addLayout(r_th)
        self._refresh_theme_swatches()

        # --- Section 2: Shortcut Settings ---
        form.addSpacing(4)
        s_hk = QLabel("快捷键设置")
        s_hk.setProperty("section", True)
        form.addWidget(s_hk)

        r_hk = QHBoxLayout()
        lbl_hk = QLabel("语音开关")
        lbl_hk.setFixedWidth(78)
        lbl_hk.setProperty("muted", True)
        r_hk.addWidget(lbl_hk)
        self.cb_hotkey = QComboBox()
        self.cb_hotkey.setEditable(True)
        self.cb_hotkey.addItems(list(HOTKEY_PRESETS))
        self.cb_hotkey.setCurrentText(str(settings.get("voice_hotkey") or "Ctrl+Shift+Space"))
        r_hk.addWidget(self.cb_hotkey, 1)
        lbl_hk_hint = QLabel("支持如 Ctrl+Shift+Space / Alt+V / F9")
        lbl_hk_hint.setStyleSheet("font-size: 11px; color: #7E8594;")
        r_hk.addWidget(lbl_hk_hint)
        form.addLayout(r_hk)

        # --- Section 3: Voice Mode ---
        form.addSpacing(4)
        s2 = QLabel("语音模式（持续监听 · 说「停止语音」或点麦关闭）")
        s2.setProperty("section", True)
        form.addWidget(s2)

        r_stt = QHBoxLayout()
        lbl_s = QLabel("识别引擎")
        lbl_s.setFixedWidth(78)
        lbl_s.setProperty("muted", True)
        r_stt.addWidget(lbl_s)
        self.cb_stt = QComboBox()
        self.cb_stt.addItem("本地离线 Whisper（免 Key · 中英双语）", "local-whisper")
        self.cb_stt.addItem("远程 OpenAI 兼容 STT（Groq / 硅基流动 / OpenAI）", "remote-stt")
        idx = self.cb_stt.findData(str(settings.get("stt_engine", "local-whisper")))
        self.cb_stt.setCurrentIndex(max(0, idx))
        self.cb_stt.currentIndexChanged.connect(self._sync_stt_visibility)
        r_stt.addWidget(self.cb_stt, 1)
        form.addLayout(r_stt)

        # Local Whisper options
        self.local_stt_box = QWidget()
        self.local_stt_box.setStyleSheet("background: transparent;")
        rl = QHBoxLayout(self.local_stt_box)
        rl.setContentsMargins(0, 0, 0, 0)
        lbl_w = QLabel("本地模型")
        lbl_w.setFixedWidth(78)
        lbl_w.setProperty("muted", True)
        rl.addWidget(lbl_w)
        self.cb_whisper = QComboBox()
        self.cb_whisper.addItems(["tiny", "base", "small"])
        self.cb_whisper.setCurrentText(str(settings.get("whisper_size", "base")))
        rl.addWidget(self.cb_whisper, 1)
        lbl_lang = QLabel("语言")
        lbl_lang.setProperty("muted", True)
        rl.addWidget(lbl_lang)
        self.cb_lang = QComboBox()
        self.cb_lang.addItems(["auto", "zh", "en"])
        self.cb_lang.setCurrentText(str(settings.get("stt_language", "auto")))
        rl.addWidget(self.cb_lang, 1)
        form.addWidget(self.local_stt_box)

        # Remote STT options
        self.remote_stt_box = QWidget()
        self.remote_stt_box.setStyleSheet("background: transparent;")
        rv = QVBoxLayout(self.remote_stt_box)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(6)
        rr1 = QHBoxLayout()
        l1 = QLabel("STT URL")
        l1.setFixedWidth(78)
        l1.setProperty("muted", True)
        rr1.addWidget(l1)
        self.ed_stt_url = QLineEdit(str(settings.get("remote_stt_url", "https://api.groq.com/openai/v1")))
        rr1.addWidget(self.ed_stt_url, 1)
        rv.addLayout(rr1)
        rr2 = QHBoxLayout()
        l2 = QLabel("STT Key")
        l2.setFixedWidth(78)
        l2.setProperty("muted", True)
        rr2.addWidget(l2)
        self.ed_stt_key = QLineEdit(str(settings.get("remote_stt_key", "")))
        self.ed_stt_key.setEchoMode(QLineEdit.EchoMode.Password)
        rr2.addWidget(self.ed_stt_key, 1)
        self.ed_stt_model = QLineEdit(str(settings.get("remote_stt_model", "whisper-large-v3-turbo")))
        self.ed_stt_model.setFixedWidth(165)
        rr2.addWidget(self.ed_stt_model)
        rv.addLayout(rr2)
        form.addWidget(self.remote_stt_box)

        r_vchk = QHBoxLayout()
        self.chk_auto_stop = QCheckBox("持续聆听（执行时保持开麦，点麦或说「停止语音」关闭）")
        self.chk_auto_stop.setChecked(bool(settings.get("voice_auto_stop", True)))
        r_vchk.addWidget(self.chk_auto_stop)
        self.chk_tts = QCheckBox("语音播报回复 (SAPI)")
        self.chk_tts.setChecked(bool(settings.get("tts_enabled", True)))
        r_vchk.addWidget(self.chk_tts)
        r_vchk.addStretch(1)
        form.addLayout(r_vchk)

        # --- Section 3: Skydive Glow & Privacy ---
        form.addSpacing(4)
        s3 = QLabel("视觉光晕与截屏隐私")
        s3.setProperty("section", True)
        form.addWidget(s3)

        r_g1 = QHBoxLayout()
        self.chk_glow = QCheckBox("运行时显示全屏动态极光光晕")
        self.chk_glow.setChecked(bool(settings.get("screen_glow", True)))
        r_g1.addWidget(self.chk_glow)
        r_g1.addStretch(1)
        btn_prev = QPushButton("预览光晕")
        btn_prev.setProperty("accent", True)
        btn_prev.setStyleSheet("padding: 3px 10px; font-size: 11px;")
        btn_prev.clicked.connect(self.glow_preview_requested.emit)
        r_g1.addWidget(btn_prev)
        form.addLayout(r_g1)

        self.chk_exclude = QCheckBox("截屏隐身（界面与光晕对模型不可见，无需最小化）")
        self.chk_exclude.setChecked(bool(settings.get("hide_from_capture", True)))
        form.addWidget(self.chk_exclude)

        self.chk_no_confirm = QCheckBox("跳过高危操作确认 (--no-confirm)")
        self.chk_no_confirm.setChecked(bool(settings.get("no_confirm", False)))
        form.addWidget(self.chk_no_confirm)

        # --- Section 4: Debug Mode ---
        form.addSpacing(4)
        s4 = QLabel("调试模式")
        s4.setProperty("section", True)
        form.addWidget(s4)

        r_dbg = QHBoxLayout()
        self.chk_debug_dry_run = QCheckBox("演练 / 调试模式（Dry-run：仅规划展示，不真实注入键鼠）")
        self.chk_debug_dry_run.setChecked(bool(settings.get("debug_dry_run", False)))
        r_dbg.addWidget(self.chk_debug_dry_run, 1)
        form.addLayout(r_dbg)

        r_ob = QHBoxLayout()
        btn_ob = QPushButton("重新打开首次配置向导")
        btn_ob.setStyleSheet("padding: 3px 10px; font-size: 11px;")
        btn_ob.clicked.connect(self.onboarding_requested.emit)
        r_ob.addWidget(btn_ob)
        r_ob.addStretch(1)
        form.addLayout(r_ob)

        form.addStretch(1)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        # Footer buttons
        foot = QHBoxLayout()
        btn_quit = QPushButton("退出程序")
        btn_quit.setProperty("danger", True)
        btn_quit.clicked.connect(self.quit_requested.emit)
        foot.addWidget(btn_quit)
        foot.addStretch(1)
        btn_close = QPushButton("收起")
        btn_close.clicked.connect(self.hide)
        foot.addWidget(btn_close)
        btn_save = QPushButton("保存配置")
        btn_save.setProperty("primary", True)
        btn_save.clicked.connect(self._on_save)
        foot.addWidget(btn_save)
        outer.addLayout(foot)

        self._sync_stt_visibility()

    def _toggle_eye(self) -> None:
        is_pw = self.ed_key.echoMode() == QLineEdit.EchoMode.Password
        self.ed_key.setEchoMode(QLineEdit.EchoMode.Normal if is_pw else QLineEdit.EchoMode.Password)
        self.btn_eye.setText("隐藏" if is_pw else "显示")

    def _on_vendor_changed(self, _idx: int) -> None:
        vid = str(self.cb_vendor.currentData() or "deepseek")
        v = get_vendor(vid)
        self.ed_url.setText(v.default_base_url)
        self.cb_provider.clear()
        self.cb_provider.addItems(list(v.models))
        self.ed_key.setPlaceholderText("本地模型可留空" if not v.needs_key else f"填写 {v.label} API Key")

    def _pick_theme(self, tid: str) -> None:
        self._theme_id = tid
        self._refresh_theme_swatches()
        self.theme_preview_requested.emit(tid)

    def _refresh_theme_swatches(self) -> None:
        for tid, btn in self.theme_btns.items():
            th = get_theme(tid)
            border = "2.5px solid #FFFFFF" if tid == self._theme_id else "1.5px solid rgba(255,255,255,0.22)"
            btn.setStyleSheet(
                f"QPushButton {{ background: {th.accent}; border: {border}; border-radius: 12px; }}"
                f"QPushButton:hover {{ border: 2.5px solid #FFFFFF; }}"
            )

    def _sync_stt_visibility(self) -> None:
        is_local = self.cb_stt.currentData() == "local-whisper"
        self.local_stt_box.setVisible(is_local)
        self.remote_stt_box.setVisible(not is_local)

    def _on_profile_changed(self) -> None:
        sp = get_speed_profile(str(self.cb_profile.currentData() or "balanced"))
        p_idx = self.cb_perception.findData(sp.perception)
        if p_idx >= 0:
            self.cb_perception.setCurrentIndex(p_idx)
        e_idx = self.cb_edge.findData(sp.max_edge)
        if e_idx >= 0:
            self.cb_edge.setCurrentIndex(e_idx)
        self.ed_turns.setText(str(sp.max_turns))
        # Sync deepseek thinking prefix with the chosen speed profile so users never
        # accidentally stay trapped in slow 10-19s/turn deepseek-thinking mode.
        cur_m = self.cb_provider.currentText().strip()
        if sp.force_thinking and cur_m.startswith("deepseek:"):
            self.cb_provider.setCurrentText("deepseek-thinking:" + cur_m.split(":", 1)[1])
        elif not sp.force_thinking and cur_m.startswith("deepseek-thinking:"):
            self.cb_provider.setCurrentText("deepseek:" + cur_m.split(":", 1)[1])

    def collect(self, mode: str) -> dict[str, object]:
        sp = get_speed_profile(str(self.cb_profile.currentData() or "balanced"))
        try:
            turns = max(1, min(30, int(self.ed_turns.text().strip() or str(sp.max_turns))))
        except ValueError:
            turns = sp.max_turns
        vid = str(self.cb_vendor.currentData() or "deepseek")
        vendor = get_vendor(vid)
        api_key = self.ed_key.text().strip()
        base_url = self.ed_url.text().strip().rstrip("/") or vendor.default_base_url
        model = self.cb_provider.currentText().strip() or vendor.models[0]
        if ":" not in model:
            model = f"{vid}:{model}"
        debug_dry = self.chk_debug_dry_run.isChecked()
        eff_mode = "dry-run" if debug_dry else "live"
        hk_raw = self.cb_hotkey.currentText().strip() or "Ctrl+Shift+Space"
        hk_parsed = parse_hotkey(hk_raw)
        hotkey = hk_parsed[2] if hk_parsed else "Ctrl+Shift+Space"
        return {
            "vendor": vid,
            "api_key": api_key,
            "base_url": base_url,
            "deepseek_api_key": api_key if vid == "deepseek" else str(self._settings.get("deepseek_api_key") or ""),
            "deepseek_base_url": base_url if vid == "deepseek" else str(self._settings.get("deepseek_base_url") or "https://api.deepseek.com/v1"),
            "provider": model,
            "decider": self.cb_decider.currentText().strip() or "local",
            "max_turns": turns,
            "mode": eff_mode,
            "debug_dry_run": debug_dry,
            "always_on_top": True,
            "minimize_on_live": not self.chk_exclude.isChecked(),
            "no_confirm": self.chk_no_confirm.isChecked(),
            "voice_hotkey": hotkey,
            "theme_color": self._theme_id,
            "onboarded": bool(self._settings.get("onboarded", True)),
            "safety_accepted": bool(self._settings.get("safety_accepted", True)),
            "stt_engine": str(self.cb_stt.currentData() or "local-whisper"),
            "whisper_size": self.cb_whisper.currentText().strip() or "base",
            "stt_language": self.cb_lang.currentText().strip() or "auto",
            "remote_stt_url": self.ed_stt_url.text().strip(),
            "remote_stt_key": self.ed_stt_key.text().strip(),
            "remote_stt_model": self.ed_stt_model.text().strip() or "whisper-large-v3-turbo",
            "voice_auto_stop": self.chk_auto_stop.isChecked(),
            "tts_enabled": self.chk_tts.isChecked(),
            "screen_glow": self.chk_glow.isChecked(),
            "hide_from_capture": self.chk_exclude.isChecked(),
            "speed_profile": sp.id,
            "som_overlay": sp.som_overlay,
            "short_think": sp.short_think,
            "aggressive_skip_image": sp.aggressive_skip_image,
            "jpeg_quality": sp.jpeg_quality,
            "perception": str(self.cb_perception.currentData() or sp.perception),
            "max_edge": int(self.cb_edge.currentData() or sp.max_edge),
        }

    def set_ping_result(self, text: str, ok: bool) -> None:
        self.btn_ping.setEnabled(True)
        color = "#38C98B" if ok else "#FF5577"
        self.lbl_ping.setText(("✓ " if ok else "✗ ") + text[:54])
        self.lbl_ping.setStyleSheet(f"font-size: 11px; color: {color};")

    def _on_save(self) -> None:
        self.settings_saved.emit(self.collect(str(self._settings.get("mode", "live"))))

    def _on_ping(self) -> None:
        self.btn_ping.setEnabled(False)
        self.lbl_ping.setText("正在测试连接...")
        self.lbl_ping.setStyleSheet("font-size: 11px; color: #7EAFFF;")
        self.ping_requested.emit(self.collect(str(self._settings.get("mode", "live"))))


# ------------------------------------------------------- Thread-safe Bridge
class WorkerSignals(QObject):
    log_line = Signal(str)
    confirm_prompt = Signal(str)
    run_done = Signal(int)
    ping_done = Signal(str, bool)
    voice_level = Signal(float)
    voice_status = Signal(int, str)
    voice_text = Signal(int, str)
    voice_error = Signal(int, str)
    auto_stop_pcm = Signal(bytes)
    global_double_esc = Signal()


# ----------------------------------------------------------- Skydive Capsule
class SkydiveCapsule(QWidget):
    """Floating DeepDive command capsule that smoothly morphs into a GrokBot pet."""

    BAR_W = 684
    BAR_H = 74
    PET_SIZE = 78

    def __init__(self, app: QApplication, initial_settings: dict[str, object] | None = None) -> None:
        super().__init__(None)
        self._app = app
        self.settings = dict(initial_settings) if initial_settings is not None else load_ui_settings()
        self.mode = "dry-run" if self.settings.get("debug_dry_run") else "live"
        self.settings["mode"] = self.mode
        self._theme: ThemeSpec = get_theme(str(self.settings.get("theme_color") or "coral"))

        self.signals = WorkerSignals()
        self.proc: subprocess.Popen[str] | None = None
        self.overlay_mgr = create_qt_manager(start_ipc=True)
        self.runner = PersistentWinRunner(overlay_handler=self.overlay_mgr.dispatch_threadsafe)
        self._state = "idle"
        self._voice_seq = 0
        self._voice_active = False
        self._voice_level = 0.0
        self._smooth_voice_level = 0.0
        self._pending_voice_tasks: list[str] = []
        self._stt_queue: queue.Queue[tuple[int, bytes, dict] | None] = queue.Queue()
        threading.Thread(target=self._stt_worker_loop, name="deepdive-stt-worker", daemon=True).start()
        self._run_started_at = 0.0
        self._border_angle = 0.0
        self._drag_offset: QPoint | None = None
        self._press_global: QPoint | None = None
        self._dragged = False
        self._confirm_pending = False
        self._active_confirm_box: QMessageBox | None = None
        self._capture_excluded_ok = False
        self._last_external_hwnd: int = 0

        # Smooth morph state: 0.0 = full task bar, 1.0 = GrokBot pet
        self._minimized = False
        self._morph = 0.0
        self._morph_start_rect = QRect()
        self._morph_end_rect = QRect()
        self._pet_hover = False
        self._pet_phase = 0.0
        self._blink_factor = 1.0
        self._blink_countdown = 110
        self._pet_look = (0.0, 0.0)

        self._morph_anim = QVariantAnimation(self)
        self._morph_anim.setDuration(300)
        self._morph_anim.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self._morph_anim.valueChanged.connect(self._on_morph_step)
        self._morph_anim.finished.connect(self._on_morph_finished)

        # Single-click vs double-click disambiguator for GrokBot pet
        self._pet_click_timer = QTimer(self)
        self._pet_click_timer.setSingleShot(True)
        self._pet_click_timer.setInterval(240)
        self._pet_click_timer.timeout.connect(self._toggle_voice)

        # Auto-select an already-cached local Whisper model if the saved one isn't cached yet
        if self.settings.get("stt_engine", "local-whisper") == "local-whisper":
            preferred = str(self.settings.get("whisper_size", "base"))
            cached = find_cached_whisper_model(preferred)
            if cached and cached != preferred:
                self.settings["whisper_size"] = cached
                try:
                    save_ui_settings(self.settings)
                except OSError:
                    pass

        self.speaker = WindowsSpeaker()
        self.recorder = MicRecorder(
            on_level=lambda lv: self.signals.voice_level.emit(lv),
            on_utterance=lambda pcm: self.signals.auto_stop_pcm.emit(pcm),
            on_auto_stop=lambda pcm: self.signals.auto_stop_pcm.emit(pcm),
        )

        # Full-screen glow overlay
        self.glow = ScreenGlowOverlay(exclude_capture=bool(self.settings.get("hide_from_capture", True)))
        self.glow.set_theme(self._theme.id)
        self.glow.set_enabled(bool(self.settings.get("screen_glow", True)))

        # Floating popovers
        self.activity_pop = ActivityPopover(hide_from_capture=bool(self.settings.get("hide_from_capture", True)))
        self.settings_pop = SettingsPopover(self.settings, hide_from_capture=bool(self.settings.get("hide_from_capture", True)))

        # Frameless translucent always-on-top capsule / pet window
        self.setWindowTitle(APP_NAME)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.resize(self.BAR_W, self.BAR_H)

        self._build_capsule_ui()
        self._apply_theme(self._theme.id)
        self._setup_tray()
        self._connect_signals()
        self._position_bottom_center()

        # Subtle border glow animation + run clock + pet breathing/blink
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(25)
        self._anim_timer.timeout.connect(self._tick_anim)

        self._pet_timer = QTimer(self)
        self._pet_timer.setInterval(30)
        self._pet_timer.timeout.connect(self._tick_pet)

        # Global voice hotkey (configurable in Settings -> 快捷键设置)
        hotkey_str = str(self.settings.get("voice_hotkey") or "Ctrl+Shift+Space")
        self._hotkey = GlobalHotkeyFilter(0xF001, self._toggle_voice, hotkey=hotkey_str)
        self._app.installNativeEventFilter(self._hotkey)
        self._hotkey.register(hotkey_str)

        # Always-on global Esc x2 watcher (works even when DeepDive is NOT focused)
        self._esc_watcher = GlobalDoubleEscWatcher(self.signals.global_double_esc.emit).start()

        # Lightweight tracker for the last active non-DeepDive window so typing in
        # DeepDive and pressing Enter always returns focus to the real target app.
        self._focus_timer = QTimer(self)
        self._focus_timer.setInterval(250)
        self._focus_timer.timeout.connect(self._track_external_focus)
        self._focus_timer.start()
        self._track_external_focus()

        # Silently pre-warm locally cached Whisper model in RAM (0 network, ~1s)
        if self.settings.get("stt_engine", "local-whisper") == "local-whisper":
            preferred = str(self.settings.get("whisper_size", "base"))
            threading.Thread(
                target=self._prewarm_whisper_bg,
                args=(preferred,),
                name="deepdive-whisper-prewarm",
                daemon=True,
            ).start()
        self.runner.prewarm()

    def _prewarm_whisper_bg(self, preferred: str) -> None:
        try:
            loaded = prewarm_local_whisper(preferred)
            if loaded:
                self.signals.log_line.emit(f"♪ 本地离线语音模型 ({loaded}) 已预热就绪。\n")
        except Exception:
            pass

    def _build_capsule_ui(self) -> None:
        root_lay = QHBoxLayout(self)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)

        self._bar_container = QWidget(self)
        self._bar_container.setStyleSheet("background: transparent;")
        self._bar_opacity = QGraphicsOpacityEffect(self._bar_container)
        self._bar_opacity.setOpacity(1.0)
        self._bar_container.setGraphicsEffect(self._bar_opacity)
        root_lay.addWidget(self._bar_container)

        outer = QHBoxLayout(self._bar_container)
        outer.setContentsMargins(16, 12, 16, 12)
        outer.setSpacing(8)

        # 1. Voice / State Orb
        self.orb = VoiceOrbButton()
        self.orb.setToolTip("点击开启 / 关闭持续语音监听")
        self.orb.clicked.connect(self._toggle_voice)
        outer.addWidget(self.orb)

        # 2. Center dynamic stack (Input / Listening / Running)
        self.center_stack = QStackedWidget()
        self.center_stack.setStyleSheet("background: transparent;")

        # Page 0: Idle prompt input (clean: no Ctrl+Shift+Space keycap clutter)
        p_idle = QWidget()
        p_idle.setStyleSheet("background: transparent;")
        li = QHBoxLayout(p_idle)
        li.setContentsMargins(2, 0, 2, 0)
        li.setSpacing(6)
        self.ed_prompt = QLineEdit()
        self.ed_prompt.setPlaceholderText("DeepDive · 说点什么，或输入任务…")
        self.ed_prompt.setStyleSheet(
            "QLineEdit { background: transparent; color: #F5F7FA; border: none; "
            'font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif; font-size: 13px; padding: 2px 4px; }'
        )
        self.ed_prompt.returnPressed.connect(self._submit_prompt)
        self.ed_prompt.textChanged.connect(self._on_prompt_text_changed)
        li.addWidget(self.ed_prompt, 1)

        self.btn_send = QPushButton("▶")
        self.btn_send.setFixedSize(30, 30)
        self.btn_send.setToolTip("执行任务 (Enter)")
        self.btn_send.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_send.clicked.connect(self._submit_prompt)
        self.btn_send.hide()
        li.addWidget(self.btn_send)
        self.center_stack.addWidget(p_idle)

        # Page 1: Listening (Voice Waveform)
        p_listen = QWidget()
        p_listen.setStyleSheet("background: transparent;")
        ll = QHBoxLayout(p_listen)
        ll.setContentsMargins(2, 0, 2, 0)
        ll.setSpacing(8)
        self.waveform = VoiceWaveformWidget()
        ll.addWidget(self.waveform)
        self.lbl_listen = QLabel("持续聆听中… 说「停止语音」或点麦结束")
        self.lbl_listen.setStyleSheet('color: #FFB093; font-family: "Microsoft YaHei UI"; font-size: 12px; font-weight: 500;')
        ll.addWidget(self.lbl_listen, 1)
        btn_vstop = QPushButton("关麦")
        btn_vstop.setFixedHeight(26)
        btn_vstop.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        btn_vstop.setStyleSheet(
            "QPushButton { background: rgba(255,255,255,0.08); color: #D1D5DF; border: none; "
            'border-radius: 13px; padding: 0 10px; font-family: "Microsoft YaHei UI"; font-size: 11px; }'
            "QPushButton:hover { background: rgba(255,255,255,0.16); }"
        )
        btn_vstop.clicked.connect(self._cancel_voice)
        ll.addWidget(btn_vstop)
        self.center_stack.addWidget(p_listen)

        # Page 2: Running / Transcribing
        p_run = QWidget()
        p_run.setStyleSheet("background: transparent;")
        lr = QHBoxLayout(p_run)
        lr.setContentsMargins(4, 0, 2, 0)
        lr.setSpacing(8)
        self.lbl_run_step = QLabel("正在思考…")
        self.lbl_run_step.setStyleSheet('color: #F3F4F7; font-family: "Microsoft YaHei UI"; font-size: 12px; font-weight: 500;')
        lr.addWidget(self.lbl_run_step, 1)
        self.lbl_elapsed = QLabel("0:00")
        self.lbl_elapsed.setStyleSheet("color: #8E95A4; font-family: Consolas, monospace; font-size: 11px;")
        lr.addWidget(self.lbl_elapsed)
        self.btn_stop = QPushButton("■ 停止")
        self.btn_stop.setFixedHeight(28)
        self.btn_stop.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_stop.setStyleSheet(
            "QPushButton { background: rgba(255, 85, 119, 0.22); color: #FF8AA2; "
            "border: 1px solid rgba(255, 85, 119, 0.42); border-radius: 14px; padding: 0 11px; "
            'font-family: "Microsoft YaHei UI"; font-size: 11px; font-weight: 600; }'
            "QPushButton:hover { background: rgba(255, 85, 119, 0.36); color: #FFFFFF; }"
        )
        self.btn_stop.clicked.connect(self._stop_run)
        lr.addWidget(self.btn_stop)
        self.center_stack.addWidget(p_run)

        outer.addWidget(self.center_stack, 1)

        # 3. Clean Live status badge (Dry-run is tucked inside Settings -> 调试模式)
        self.lbl_mode_badge = QLabel("Live")
        self.lbl_mode_badge.setFixedHeight(24)
        self.lbl_mode_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        outer.addWidget(self.lbl_mode_badge)

        # 4. Icon buttons: Doodle, Timeline, Settings, Minimize-to-Pet, Quit
        self.btn_doodle = self._icon_btn("✎", "屏幕临时涂鸦（开关画板 · Esc 退出）")
        self.btn_doodle.clicked.connect(self._toggle_doodle_mode)
        outer.addWidget(self.btn_doodle)

        self.btn_activity = self._icon_btn("≡", "活动记录与快捷任务")
        self.btn_activity.clicked.connect(self._toggle_activity)
        outer.addWidget(self.btn_activity)

        self.btn_settings = self._icon_btn("⚙", "DeepDive 设置（模型 / 主题 / 快捷键 / 调试模式）")
        self.btn_settings.clicked.connect(self._toggle_settings)
        outer.addWidget(self.btn_settings)

        self.btn_minimize = self._icon_btn("−", "最小化为桌面小宠物（单击语音 · 双击展开）")
        self.btn_minimize.clicked.connect(lambda: self._set_minimized(True))
        outer.addWidget(self.btn_minimize)

        self.btn_quit = self._icon_btn("×", "退出 DeepDive")
        self.btn_quit.setStyleSheet(
            "QPushButton { background: rgba(255,85,119,0.08); color: #B4BAC7; "
            "border: 1px solid rgba(255,255,255,0.08); border-radius: 15px; font-size: 15px; }"
            "QPushButton:hover { background: rgba(255,85,119,0.28); color: #FFFFFF; border-color: rgba(255,85,119,0.5); }"
        )
        self.btn_quit.clicked.connect(self._quit_app)
        outer.addWidget(self.btn_quit)

        self._refresh_mode_pills()

    @staticmethod
    def _icon_btn(text: str, tip: str) -> QPushButton:
        b = QPushButton(text)
        b.setFixedSize(30, 30)
        b.setToolTip(tip)
        b.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        b.setStyleSheet(
            "QPushButton { background: rgba(255,255,255,0.05); color: #B4BAC7; "
            "border: 1px solid rgba(255,255,255,0.08); border-radius: 15px; font-size: 13px; }"
            "QPushButton:hover { background: rgba(255,255,255,0.13); color: #FFFFFF; }"
        )
        return b

    def _setup_tray(self) -> None:
        self.tray = QSystemTrayIcon(_make_tray_icon(), self)
        self.tray.setToolTip(f"{APP_NAME} · AI 桌面助手")
        menu = QMenu()
        act_show = QAction("显示 / 展开任务条", self)
        act_show.triggered.connect(lambda: (self.show(), self.raise_(), self._set_minimized(False)))
        act_pet = QAction("切换桌面小宠物模式", self)
        act_pet.triggered.connect(lambda: self._set_minimized(not self._minimized))
        act_voice = QAction("开启 / 关闭持续语音", self)
        act_voice.triggered.connect(self._toggle_voice)
        act_cfg = QAction(f"{APP_NAME} 设置", self)
        act_cfg.triggered.connect(self._open_settings_from_tray)
        act_quit = QAction(f"退出 {APP_NAME}", self)
        act_quit.triggered.connect(self._quit_app)
        menu.addAction(act_show)
        menu.addAction(act_pet)
        menu.addAction(act_voice)
        menu.addAction(act_cfg)
        menu.addSeparator()
        menu.addAction(act_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _connect_signals(self) -> None:
        self.signals.log_line.connect(self._on_log_line)
        self.signals.confirm_prompt.connect(self._on_confirm_prompt)
        self.signals.run_done.connect(self._on_run_done)
        self.signals.ping_done.connect(self.settings_pop.set_ping_result)
        self.signals.voice_level.connect(self._on_voice_level)
        self.signals.voice_status.connect(self._on_voice_status)
        self.signals.voice_text.connect(self._on_voice_transcribed)
        self.signals.voice_error.connect(self._on_voice_error)
        self.signals.auto_stop_pcm.connect(self._start_transcription)
        self.signals.global_double_esc.connect(self._on_global_double_esc)

        self.activity_pop.quick_task_selected.connect(self._run_quick_task)
        self.activity_pop.doctor_requested.connect(self._run_doctor)

        self.settings_pop.settings_saved.connect(self._apply_saved_settings)
        self.settings_pop.ping_requested.connect(self._run_ping)
        self.settings_pop.glow_preview_requested.connect(self._preview_glow)
        self.settings_pop.theme_preview_requested.connect(self._apply_theme)
        self.settings_pop.onboarding_requested.connect(self._reopen_onboarding)
        self.settings_pop.quit_requested.connect(self._quit_app)

    def _apply_theme(self, theme_id: str) -> None:
        self._theme = get_theme(theme_id)
        self.orb.set_theme(self._theme)
        self.glow.set_theme(self._theme.id)
        self.btn_send.setStyleSheet(
            f"QPushButton {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 {self._theme.accent_light}, stop:1 {self._theme.accent_dark}); "
            f"color: #FFFFFF; border: none; border-radius: 15px; font-size: 11px; font-weight: 700; }}"
            f"QPushButton:hover {{ background: {self._theme.accent_light}; }}"
        )
        self.lbl_listen.setStyleSheet(
            f'color: {self._theme.accent_light}; font-family: "Microsoft YaHei UI"; font-size: 12px; font-weight: 500;'
        )
        self.update()

    # ---------------------------------------------- Smooth Bar <-> Pet Morph
    def _clamped_rect(self, center: QPoint, w: int, h: int) -> QRect:
        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else QRect(0, 0, 1920, 1080)
        x = max(avail.x() + 10, min(avail.x() + avail.width() - w - 10, center.x() - w // 2))
        y = max(avail.y() + 10, min(avail.y() + avail.height() - h - 10, center.y() - h // 2))
        return QRect(x, y, w, h)

    def _set_minimized(self, minimized: bool) -> None:
        minimized = bool(minimized)
        if minimized == self._minimized and self._morph_anim.state() != QVariantAnimation.State.Running:
            return
        self._minimized = minimized
        if minimized:
            self.activity_pop.hide()
            self.settings_pop.hide()
            if not self._pet_timer.isActive():
                self._pet_timer.start()
            self.setToolTip(f"{APP_NAME} 小宠物 · 单击开/关语音 · 双击展开任务条 · 拖动移位")
        else:
            self.setToolTip("")
            self._bar_container.show()

        cur_geo = self.geometry()
        center = cur_geo.center()
        if minimized:
            end_rect = self._clamped_rect(center, self.PET_SIZE, self.PET_SIZE)
        else:
            end_rect = self._clamped_rect(center, self.BAR_W, self.BAR_H)

        self._morph_anim.stop()
        self._morph_start_rect = cur_geo
        self._morph_end_rect = end_rect
        self._morph_anim.setStartValue(float(self._morph))
        self._morph_anim.setEndValue(1.0 if minimized else 0.0)
        self._morph_anim.start()

    def _on_morph_step(self, value) -> None:
        t = float(value)
        self._morph = t
        # Normalize local interpolation factor across start -> end geometry
        sv = float(self._morph_anim.startValue())
        ev = float(self._morph_anim.endValue())
        u = (t - sv) / (ev - sv) if abs(ev - sv) > 1e-6 else 1.0
        u = max(0.0, min(1.0, u))
        r0, r1 = self._morph_start_rect, self._morph_end_rect
        x = round(r0.x() + (r1.x() - r0.x()) * u)
        y = round(r0.y() + (r1.y() - r0.y()) * u)
        w = round(r0.width() + (r1.width() - r0.width()) * u)
        h = round(r0.height() + (r1.height() - r0.height()) * u)
        self.setGeometry(x, y, max(self.PET_SIZE, w), max(self.BAR_H, h))

        # Silky cross-fade: bar fades out over 0..0.45, pet fades in over 0.35..1.0
        bar_alpha = max(0.0, min(1.0, 1.0 - t / 0.45))
        self._bar_opacity.setOpacity(bar_alpha)
        self._bar_container.setVisible(bar_alpha > 0.02)
        self.update()

    def _on_morph_finished(self) -> None:
        if self._minimized:
            self._morph = 1.0
            self._bar_container.hide()
            self._bar_opacity.setOpacity(0.0)
            self.setGeometry(self._morph_end_rect)
        else:
            self._morph = 0.0
            self._bar_container.show()
            self._bar_opacity.setOpacity(1.0)
            self.setGeometry(self._morph_end_rect)
            self._pet_timer.stop()
        self.update()

    def _tick_pet(self) -> None:
        self._pet_phase += 0.055
        self._smooth_voice_level += (self._voice_level - self._smooth_voice_level) * 0.25

        # Natural blink animation
        self._blink_countdown -= 1
        if self._blink_countdown <= 0:
            self._blink_factor = max(0.08, self._blink_factor - 0.32)
            if self._blink_factor <= 0.09:
                self._blink_countdown = 115 + int(abs(math.sin(self._pet_phase * 7.1)) * 75)
        elif self._blink_factor < 1.0:
            self._blink_factor = min(1.0, self._blink_factor + 0.26)

        # Gentle eye gaze toward cursor
        cur = QCursor.pos()
        c = self.frameGeometry().center()
        dx = max(-1.0, min(1.0, (cur.x() - c.x()) / 260.0))
        dy = max(-1.0, min(1.0, (cur.y() - c.y()) / 260.0))
        lx, ly = self._pet_look
        self._pet_look = (lx + (dx - lx) * 0.16, ly + (dy - ly) * 0.16)
        self.update()

    def _position_bottom_center(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        x = avail.x() + (avail.width() - self.width()) // 2
        y = avail.y() + avail.height() - self.height() - 18
        self.move(x, y)

    def _anchor_popover(self, pop: QWidget) -> None:
        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else QRectF(0, 0, 1920, 1080).toRect()
        x = self.x() + (self.width() - pop.width()) // 2
        x = max(avail.x() + 8, min(x, avail.x() + avail.width() - pop.width() - 8))
        y = self.y() - pop.height() - 4
        if y < avail.y() + 8:
            y = self.y() + self.height() + 4
        pop.move(x, y)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        excluded = bool(self.settings.get("hide_from_capture", True))
        self._capture_excluded_ok = exclude_from_capture(int(self.winId()), excluded)

    # -------------------------------------------------------------- Painting
    def _set_state(self, state: str, *, auto_fade_glow_ms: int | None = None) -> None:
        self._state = state
        self.orb.set_state(state)
        self.glow.set_state(state, auto_fade_ms=auto_fade_glow_ms)
        if state in ("listening", "transcribing", "thinking", "working", "confirm"):
            if not self._anim_timer.isActive():
                self._anim_timer.start()
        else:
            self._anim_timer.stop()
        self.update()

    def _tick_anim(self) -> None:
        self._border_angle = (self._border_angle + 3.2) % 360.0
        if self._run_started_at > 0 and self._state in ("thinking", "working", "confirm"):
            sec = int(time.monotonic() - self._run_started_at)
            self.lbl_elapsed.setText(f"{sec // 60}:{sec % 60:02d}")
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Bar shell fades smoothly out as morph approaches 1.0
        bar_bg_alpha = max(0.0, min(1.0, 1.0 - max(0.0, (self._morph - 0.15) / 0.65)))
        if bar_bg_alpha > 0.01:
            p.save()
            p.setOpacity(bar_bg_alpha)
            r = QRectF(10, 8, self.width() - 20, self.height() - 16)
            rad = r.height() / 2.0
            ac = QColor(self._theme.accent)
            ac_l = QColor(self._theme.accent_light)

            if self._state in ("listening", "thinking", "working", "transcribing"):
                glow_col = QColor(ac)
                glow_col.setAlpha(54)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(glow_col)
                p.drawRoundedRect(r.adjusted(-4, -3, 4, 4), rad + 3, rad + 3)
            else:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(0, 0, 0, 75))
                p.drawRoundedRect(r.adjusted(-2, 1, 2, 5), rad + 2, rad + 2)

            body_grad = QLinearGradient(r.left(), r.top(), r.left(), r.bottom())
            body_grad.setColorAt(0.0, QColor(30, 33, 43, 242))
            body_grad.setColorAt(1.0, QColor(20, 22, 29, 246))
            p.setBrush(body_grad)

            if self._state in ("listening", "thinking", "working", "transcribing"):
                rim = QConicalGradient(r.center(), self._border_angle)
                rim.setColorAt(0.0, ac)
                rim.setColorAt(0.45, ac_l)
                rim.setColorAt(0.75, QColor("#A855F7"))
                rim.setColorAt(1.0, ac)
                p.setPen(QPen(rim, 1.6))
            elif self._state == "done":
                p.setPen(QPen(QColor(56, 201, 139, 175), 1.4))
            elif self._state == "confirm":
                p.setPen(QPen(QColor(255, 187, 46, 190), 1.5))
            elif self._state == "error":
                p.setPen(QPen(QColor(255, 85, 119, 180), 1.4))
            else:
                idle_rim = QColor(ac)
                idle_rim.setAlpha(72)
                p.setPen(QPen(idle_rim, 1.1))

            p.drawRoundedRect(r, rad, rad)
            p.restore()

        # GrokBot floating pet smoothly fades in as morph rises toward 1.0
        pet_alpha = max(0.0, min(1.0, (self._morph - 0.25) / 0.65))
        if pet_alpha > 0.01:
            paint_grokbot_pet(
                p,
                QRectF(2.0, 2.0, self.width() - 4.0, self.height() - 4.0),
                theme=self._theme,
                state=self._state,
                mic_live=self._voice_active,
                voice_level=self._smooth_voice_level,
                phase=self._pet_phase,
                blink_factor=self._blink_factor,
                look_x=self._pet_look[0],
                look_y=self._pet_look[1],
                hover=self._pet_hover,
                opacity=pet_alpha,
            )
        p.end()

    def enterEvent(self, _event) -> None:  # noqa: N802
        self._pet_hover = True
        if self._minimized:
            self.update()

    def leaveEvent(self, _event) -> None:  # noqa: N802
        self._pet_hover = False
        if self._minimized:
            self.update()

    # Draggable floating capsule / pet + right-click quick menu + Esc cancel
    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            if self._state in ("listening", "transcribing", "thinking", "working", "confirm"):
                self._stop_run()
                event.accept()
                return
        super().keyPressEvent(event)

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        menu = QMenu(self)
        if self._minimized:
            act_exp = QAction("展开任务条", self)
            act_exp.triggered.connect(lambda: self._set_minimized(False))
            menu.addAction(act_exp)
        else:
            act_min = QAction("最小化为桌面小宠物", self)
            act_min.triggered.connect(lambda: self._set_minimized(True))
            menu.addAction(act_min)
        act_voice = QAction("关闭持续语音" if self._voice_active else "开启持续语音", self)
        act_voice.triggered.connect(self._toggle_voice)
        act_doodle = QAction("屏幕临时涂鸦", self)
        act_doodle.triggered.connect(self._toggle_doodle_mode)
        demo_on = bool(self.settings.get("demo_record_mode", False))
        act_demo = QAction(("✓ " if demo_on else "   ") + "录屏演示模式（Recordy / OBS 可见）", self)
        act_demo.triggered.connect(self._toggle_demo_record_mode)
        prof_menu = menu.addMenu("切换智能档位")
        cur_prof = str(self.settings.get("speed_profile") or "balanced")
        for pid in SPEED_PROFILE_ORDER:
            sp = get_speed_profile(pid)
            act_p = QAction(("✓ " if pid == cur_prof else "   ") + sp.label_zh, self)
            act_p.triggered.connect(lambda _c=False, p_id=pid: self._quick_switch_profile(p_id))
            prof_menu.addAction(act_p)
        act_cfg = QAction(f"{APP_NAME} 设置", self)
        act_cfg.triggered.connect(self._toggle_settings)
        act_quit = QAction(f"退出 {APP_NAME}", self)
        act_quit.triggered.connect(self._quit_app)
        menu.addAction(act_voice)
        menu.addAction(act_doodle)
        menu.addAction(act_demo)
        menu.addAction(act_cfg)
        menu.addSeparator()
        menu.addAction(act_quit)
        menu.exec(event.globalPos())

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            gpos = event.globalPosition().toPoint()
            self._press_global = gpos
            self._drag_offset = gpos - self.frameGeometry().topLeft()
            self._dragged = False

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            gpos = event.globalPosition().toPoint()
            if self._press_global is not None and (gpos - self._press_global).manhattanLength() > 6:
                self._dragged = True
            if self._dragged or not self._minimized:
                self.move(gpos - self._drag_offset)
                if self.activity_pop.isVisible():
                    self._anchor_popover(self.activity_pop)
                if self.settings_pop.isVisible():
                    self._anchor_popover(self.settings_pop)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        was_dragged = self._dragged
        self._drag_offset = None
        self._press_global = None
        self._dragged = False
        if self._minimized and not was_dragged and event.button() == Qt.MouseButton.LeftButton:
            # Delay single click slightly so double-click expands cleanly without toggling voice
            self._pet_click_timer.start()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if self._minimized and event.button() == Qt.MouseButton.LeftButton:
            self._pet_click_timer.stop()
            self._set_minimized(False)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    # --------------------------------------------------------------- Controls
    def _toggle_demo_record_mode(self) -> None:
        enabled = not bool(self.settings.get("demo_record_mode", False))
        self.settings["demo_record_mode"] = enabled
        self.settings["hide_from_capture"] = not enabled
        self.settings_pop.chk_exclude.setChecked(not enabled)
        hide_cap = not enabled
        self.glow.set_capture_excluded(hide_cap)
        self.activity_pop.set_capture_excluded(hide_cap)
        self.settings_pop.set_capture_excluded(hide_cap)
        self._capture_excluded_ok = exclude_from_capture(int(self.winId()), hide_cap)
        try:
            save_ui_settings(self.settings)
        except OSError:
            pass
        msg = "🎥 已开启录屏演示模式（Recordy / OBS 可清晰录制悬浮条与光晕）" if enabled else "🛡 已关闭录屏演示模式（恢复截屏隐身）"
        self.activity_pop.append_log(msg + "\n")

    def _quick_switch_profile(self, profile_id: str) -> None:
        sp = get_speed_profile(profile_id)
        self.settings["speed_profile"] = sp.id
        self.settings["perception"] = sp.perception
        self.settings["max_edge"] = sp.max_edge
        self.settings["max_turns"] = sp.max_turns
        self.settings["som_overlay"] = sp.som_overlay
        self.settings["short_think"] = sp.short_think
        self.settings["aggressive_skip_image"] = sp.aggressive_skip_image
        self.settings["jpeg_quality"] = sp.jpeg_quality
        cur_m = str(self.settings.get("provider") or "").strip()
        if sp.force_thinking and cur_m.startswith("deepseek:"):
            new_m = "deepseek-thinking:" + cur_m.split(":", 1)[1]
            self.settings["provider"] = new_m
            self.settings_pop.cb_provider.setCurrentText(new_m)
        elif not sp.force_thinking and cur_m.startswith("deepseek-thinking:"):
            new_m = "deepseek:" + cur_m.split(":", 1)[1]
            self.settings["provider"] = new_m
            self.settings_pop.cb_provider.setCurrentText(new_m)
        idx = self.settings_pop.cb_profile.findData(sp.id)
        if idx >= 0:
            self.settings_pop.cb_profile.setCurrentIndex(idx)
        try:
            save_ui_settings(self.settings)
        except OSError:
            pass
        self.activity_pop.append_log(f"⚡ 已切换智能档位：{sp.label_zh}（模型：{self.settings.get('provider')}）\n")

    def _on_prompt_text_changed(self, text: str) -> None:
        self.btn_send.setVisible(bool(text.strip()))

    def _set_mode(self, mode: str) -> None:
        self.mode = mode
        self.settings["mode"] = mode
        self.settings["debug_dry_run"] = (mode == "dry-run")
        save_ui_settings(self.settings)
        self._refresh_mode_pills()

    def _refresh_mode_pills(self) -> None:
        if self.mode == "live":
            self.lbl_mode_badge.setText("LIVE")
            self.lbl_mode_badge.setStyleSheet(
                'background: rgba(56, 201, 139, 0.18); color: #5CE6A9; '
                'border: 1px solid rgba(56, 201, 139, 0.38); border-radius: 12px; '
                'padding: 0 10px; font-family: "Microsoft YaHei UI"; font-size: 10px; font-weight: 800;'
            )
        else:
            self.lbl_mode_badge.setText("调试")
            self.lbl_mode_badge.setStyleSheet(
                'background: rgba(255, 187, 46, 0.20); color: #FFCC5C; '
                'border: 1px solid rgba(255, 187, 46, 0.42); border-radius: 12px; '
                'padding: 0 10px; font-family: "Microsoft YaHei UI"; font-size: 10px; font-weight: 800;'
            )

    def _toggle_doodle_mode(self) -> None:
        cur = bool(self.overlay_mgr.state.draw_mode)
        self.overlay_mgr.dispatch_gui({"op": "draw_mode", "enabled": not cur})
        if not cur:
            self.activity_pop.append_log("✎ 已开启屏幕临时涂鸦模式（直接拖动绘画，顶部可换色/撤销/清空，按 Esc 退出）。\n")
        else:
            self.activity_pop.append_log("✎ 已退出屏幕涂鸦模式（涂鸦保留在屏幕上且不挡点击）。\n")

    def _toggle_activity(self) -> None:
        if self.activity_pop.isVisible():
            self.activity_pop.hide()
            return
        self.settings_pop.hide()
        self._anchor_popover(self.activity_pop)
        self.activity_pop.show()
        self.activity_pop.raise_()

    def _toggle_settings(self) -> None:
        if self.settings_pop.isVisible():
            self.settings_pop.hide()
            return
        self.activity_pop.hide()
        self._anchor_popover(self.settings_pop)
        self.settings_pop.show()
        self.settings_pop.raise_()

    def _hide_to_tray(self) -> None:
        self.activity_pop.hide()
        self.settings_pop.hide()
        self.hide()

    def _toggle_capsule_visibility(self) -> None:
        if self.isVisible():
            self._hide_to_tray()
        else:
            self.show()
            self.raise_()
            self.activateWindow()

    def _open_settings_from_tray(self) -> None:
        if not self.isVisible():
            self.show()
        self.raise_()
        if not self.settings_pop.isVisible():
            self._toggle_settings()

    def _on_tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self._toggle_capsule_visibility()

    def _preview_glow(self) -> None:
        self.glow.set_enabled(True)
        self.glow.set_state("thinking", auto_fade_ms=2600)

    def _apply_saved_settings(self, new_settings: dict) -> None:
        self.settings.update(new_settings)
        self.mode = "dry-run" if self.settings.get("debug_dry_run") else "live"
        self.settings["mode"] = self.mode
        save_ui_settings(self.settings)
        self._refresh_mode_pills()

        self._apply_theme(str(self.settings.get("theme_color") or "coral"))
        new_hk = str(self.settings.get("voice_hotkey") or "Ctrl+Shift+Space")
        hk_ok = self._hotkey.register(new_hk)

        glow_on = bool(self.settings.get("screen_glow", True))
        hide_cap = bool(self.settings.get("hide_from_capture", True))
        self.glow.set_enabled(glow_on)
        self.glow.set_capture_excluded(hide_cap)
        self._capture_excluded_ok = exclude_from_capture(int(self.winId()), hide_cap)
        self.activity_pop.set_capture_excluded(hide_cap)
        self.settings_pop.set_capture_excluded(hide_cap)
        hk_msg = f"快捷键 {self._hotkey.hotkey}" + ("" if hk_ok else "（注册失败，可能被占用）")
        self.settings_pop.set_ping_result(f"配置已保存 · {hk_msg}", hk_ok)
        self.activity_pop.append_log(f"✓ 已保存 {APP_NAME} 配置（{hk_msg}）。\n")

    def _reopen_onboarding(self) -> None:
        self.settings_pop.hide()
        dlg = OnboardingDialog(self.settings, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.result_settings:
            self._apply_saved_settings(dlg.result_settings)
            self.settings_pop.hide()
            self.settings_pop = SettingsPopover(
                self.settings, hide_from_capture=bool(self.settings.get("hide_from_capture", True))
            )
            self.settings_pop.settings_saved.connect(self._apply_saved_settings)
            self.settings_pop.ping_requested.connect(self._run_ping)
            self.settings_pop.glow_preview_requested.connect(self._preview_glow)
            self.settings_pop.theme_preview_requested.connect(self._apply_theme)
            self.settings_pop.onboarding_requested.connect(self._reopen_onboarding)
            self.settings_pop.quit_requested.connect(self._quit_app)

    # ------------------------------------------------------------------ Voice
    def _stt_worker_loop(self) -> None:
        """Serial background STT worker so continuous utterances never overlap or block execution."""
        while True:
            item = self._stt_queue.get()
            if item is None:
                return
            seq, pcm, cfg = item
            if seq != self._voice_seq or not self._voice_active:
                continue
            try:
                text = transcribe_audio(
                    pcm,
                    engine=str(cfg.get("stt_engine", "local-whisper")),
                    whisper_size=str(cfg.get("whisper_size", "base")),
                    language=str(cfg.get("stt_language", "auto")),
                    remote_url=str(cfg.get("remote_stt_url", "")),
                    remote_key=str(cfg.get("remote_stt_key", "")),
                    remote_model=str(cfg.get("remote_stt_model", "whisper-large-v3-turbo")),
                    on_status=lambda msg, s=seq: self.signals.voice_status.emit(s, msg),
                )
            except Exception as exc:
                self.signals.voice_error.emit(seq, str(exc))
                continue
            self.signals.voice_text.emit(seq, text)

    def _start_voice_session(self) -> None:
        self.speaker.stop()
        self.settings_pop.hide()
        self._voice_seq += 1
        try:
            # Always keep microphone open in continuous mode until explicitly stopped!
            self.recorder.start(auto_stop=False, continuous=True)
        except Exception as exc:
            self._on_voice_error(self._voice_seq, f"无法打开麦克风：{exc}")
            return
        self._voice_active = True
        self.orb.set_mic_live(True)
        self.activity_pop.append_log("🎤 已开启持续语音监听（执行时保持开麦，点麦或说「停止语音」关闭）。\n")
        if not self._is_busy():
            self.center_stack.setCurrentIndex(1)
            self.waveform.start()
            self.lbl_listen.setText("持续聆听中… 说「停止语音」或点麦结束")
            self._set_state("listening")
        else:
            self.lbl_run_step.setText(f"🎤 {self.lbl_run_step.text().removeprefix('🎤 ')}")

    def _stop_voice_session(self, reason: str | None = None) -> None:
        was_active = self._voice_active or self.recorder.is_recording
        self._voice_active = False
        self._voice_seq += 1
        self._pending_voice_tasks.clear()
        self.recorder.cancel()
        self.waveform.stop()
        self.orb.set_mic_live(False)
        if was_active and reason:
            self.activity_pop.append_log(f"■ {reason}\n")
        if not self._is_busy():
            self.center_stack.setCurrentIndex(0)
            self._set_state("idle")
        else:
            self.lbl_run_step.setText(self.lbl_run_step.text().removeprefix("🎤 "))

    def _toggle_voice(self) -> None:
        if not self.isVisible():
            self.show()
            self.raise_()
        if self._voice_active or self.recorder.is_recording:
            self._stop_voice_session(reason="已手动关闭语音监听。")
            return
        self._start_voice_session()

    def _cancel_voice(self) -> None:
        self._stop_voice_session(reason="已关闭语音监听。")

    def _on_voice_level(self, level: float) -> None:
        self._voice_level = max(0.0, min(1.0, float(level)))
        self.orb.set_level(level)
        if self._voice_active:
            self.waveform.set_level(level)
        self.glow.set_voice_level(level)

    def _on_voice_status(self, seq: int, status: str) -> None:
        if seq != self._voice_seq or not self._voice_active:
            return
        if not self._is_busy():
            self.lbl_listen.setText(f"{status}（持续聆听中）")

    def _start_transcription(self, pcm: bytes) -> None:
        if not self._voice_active or len(pcm) < 3200:
            return
        # Keep mic open and queue utterance for non-blocking background STT!
        if not self._is_busy():
            self.lbl_listen.setText("正在极速转写…（持续聆听中）")
        self._stt_queue.put((self._voice_seq, pcm, dict(self.settings)))

    def _on_voice_transcribed(self, seq: int, text: str) -> None:
        if seq != self._voice_seq or not self._voice_active:
            return
        clean = text.strip()
        if not clean:
            if not self._is_busy():
                self.lbl_listen.setText("持续聆听中… 说「停止语音」或点麦结束")
            return

        stop_kind = match_voice_stop_command(clean)
        if stop_kind == "stop_voice":
            self.activity_pop.append_log(f"♪ 语音识别：{clean}\n")
            self._stop_voice_session(reason="收到停止语音指令，已关闭麦克风。")
            return
        if stop_kind == "stop_task":
            self.activity_pop.append_log(f"♪ 语音识别：{clean}\n")
            self._stop_current_task_only("收到停止任务指令，已终止当前执行（麦克风保持开启）。")
            return
        if stop_kind == "stop_ambiguous":
            self.activity_pop.append_log(f"♪ 语音识别：{clean}\n")
            if self._is_busy() or self._pending_voice_tasks:
                self._stop_current_task_only("已停止当前任务（持续聆听保持开启，说「停止语音」可关麦）。")
            else:
                self._stop_voice_session(reason="收到停止指令，已关闭语音监听。")
            return

        self.ed_prompt.setText(clean)
        self.activity_pop.append_log(f"♪ 语音识别：{clean}\n")
        if self._is_busy():
            self._pending_voice_tasks.append(clean)
            self.activity_pop.append_log(f"⏳ 已排队语音指令：“{clean}”（当前任务完成后立即执行，说「停下」可打断）\n")
            self.lbl_run_step.setText(f"🎤 已排队：{clean[:34]}")
            return
        self._start_task(clean, from_voice=True)

    def _on_voice_error(self, seq: int, err: str) -> None:
        if seq != self._voice_seq:
            return
        self.activity_pop.append_log(f"✗ 语音错误：{err}\n")
        if not self.recorder.is_recording:
            # Microphone stream itself failed to open
            self._voice_active = False
            self.orb.set_mic_live(False)
            self.waveform.stop()
            if not self._is_busy():
                self.center_stack.setCurrentIndex(0)
                self._set_state("error", auto_fade_glow_ms=1600)
        elif not self._is_busy():
            # Transient STT error: keep microphone open and keep listening!
            self.lbl_listen.setText("转写异常，持续聆听中…")
        if not self.activity_pop.isVisible():
            self._toggle_activity()

    # ------------------------------------------------------------ Task Runner
    def _is_busy(self) -> bool:
        return self.proc is not None or self.runner.is_running

    def _submit_prompt(self) -> None:
        text = self.ed_prompt.text().strip()
        if text:
            self._start_task(text)

    def _run_quick_task(self, text: str, is_demo: bool) -> None:
        if is_demo:
            self.settings["provider"] = "fake:demo"
            self.settings_pop.cb_provider.setCurrentText("fake:demo")
            self._set_mode("dry-run")
        self.ed_prompt.setText(text)
        self._start_task(text)

    def _start_task(self, task: str, *, from_voice: bool = False) -> None:
        if self._is_busy():
            return
        self.settings = self.settings_pop.collect(self.mode)
        self.mode = "dry-run" if self.settings.get("debug_dry_run") else "live"
        self.settings["mode"] = self.mode
        save_ui_settings(self.settings)
        self._refresh_mode_pills()
        provider = str(self.settings["provider"])
        vendor = get_vendor(str(self.settings.get("vendor") or vendor_for_provider_spec(provider)))
        api_key = str(self.settings.get("api_key") or self.settings.get("deepseek_api_key") or "").strip()

        if not provider.startswith("fake:") and vendor.needs_key and not api_key:
            self._set_state("error", auto_fade_glow_ms=1200)
            if self._minimized:
                self._set_minimized(False)
            self._toggle_settings()
            self.settings_pop.set_ping_result(f"请先填写 {vendor.label} API Key", False)
            return
        if self.mode == "live" and provider.startswith("fake:"):
            self._set_mode("dry-run")
            self.settings["mode"] = "dry-run"

        self.speaker.stop()
        self.settings_pop.hide()
        self.activity_pop.start_task(task, self.mode)
        if from_voice:
            self.activity_pop.add_step("voice", f'听到 “{task}”')
        perception = str(self.settings.get("perception", "hybrid"))
        self.activity_pop.add_step("running", f"正在思考 ({provider} · {perception})…")
        self.activity_pop.append_log(f"\n=== 任务 [{self.mode.upper()}]: {task} ({provider}, {perception}) ===\n")

        self._run_started_at = time.monotonic()
        self.center_stack.setCurrentIndex(2)
        self.lbl_elapsed.setText("0:00")
        prefix = "🎤 " if self._voice_active else ""
        self.lbl_run_step.setText(f"{prefix}正在读取窗口并规划…")
        self._set_state("thinking")

        # Only minimize if capture exclusion is disabled (and NOT in demo record mode) or failed on older Windows
        demo_record = bool(self.settings.get("demo_record_mode", False))
        need_minimize = (not demo_record) and (not (bool(self.settings.get("hide_from_capture", True)) and self._capture_excluded_ok))
        settings_copy = dict(self.settings)

        # Release focus from DeepDive immediately so keystrokes and UIA target the user's
        # real application rather than DeepDive's own always-on-top capsule/input box.
        self.ed_prompt.clearFocus()
        self.clearFocus()
        yielded_focus = False
        cur_fg = foreground_hwnd()
        if cur_fg and is_own_window(cur_fg):
            switched = yield_focus_to_previous_window(self._last_external_hwnd)
            if switched:
                self._last_external_hwnd = switched
                yielded_focus = True
        elif cur_fg and is_usable_external_window(cur_fg):
            self._last_external_hwnd = cur_fg
        if self._last_external_hwnd:
            settings_copy["target_hwnd"] = self._last_external_hwnd

        def kick_inproc() -> None:
            started = self.runner.start_task(
                task,
                settings_copy,
                on_line=self.signals.log_line.emit,
                on_confirm=self.signals.confirm_prompt.emit,
                on_done=self.signals.run_done.emit,
            )
            if not started:
                self.signals.log_line.emit("已有任务正在运行。\n")
                self.signals.run_done.emit(1)

        if need_minimize:
            self.activity_pop.hide()
            self.hide()
            QTimer.singleShot(220, kick_inproc)
        elif yielded_focus:
            QTimer.singleShot(80, kick_inproc)
        else:
            kick_inproc()

    def _run_doctor(self) -> None:
        if self._is_busy():
            return
        self.settings = self.settings_pop.collect(self.mode)
        cmd = [sys.executable, "-u", "-m", "freefall.cli", "doctor"]
        self.activity_pop.append_log("\n=== 环境诊断 (Doctor) ===\n")
        self._run_started_at = time.monotonic()
        self.center_stack.setCurrentIndex(2)
        self.lbl_run_step.setText("正在诊断本机环境…")
        self._set_state("thinking")
        self._launch_subprocess(cmd, minimize=False)

    def _run_ping(self, cfg: dict) -> None:
        self.settings.update(cfg)
        save_ui_settings(self.settings)
        spec = str(cfg.get("provider", "deepseek:deepseek-flash"))
        if spec.startswith("fake:"):
            self.signals.ping_done.emit("离线演示模型无需联网", True)
            return
        vendor = get_vendor(str(cfg.get("vendor") or vendor_for_provider_spec(spec)))
        api_key = str(cfg.get("api_key") or cfg.get("deepseek_api_key") or "").strip()
        base_url = str(cfg.get("base_url") or cfg.get("deepseek_base_url") or vendor.default_base_url).strip().rstrip("/")
        if vendor.needs_key and not api_key:
            self.signals.ping_done.emit(f"请先填写 {vendor.label} API Key", False)
            return

        def worker() -> None:
            from .cli import _ping

            saved: dict[str, str | None] = {}
            try:
                if vendor.api_key_env and api_key:
                    saved[vendor.api_key_env] = os.environ.get(vendor.api_key_env)
                    os.environ[vendor.api_key_env] = api_key
                if base_url:
                    saved[vendor.base_url_env] = os.environ.get(vendor.base_url_env)
                    os.environ[vendor.base_url_env] = base_url
                res = asyncio.run(_ping(spec, Config()))
                self.signals.ping_done.emit(res, res.startswith("ok"))
            except Exception as exc:
                self.signals.ping_done.emit(f"{type(exc).__name__}: {exc}", False)
            finally:
                for k, prev in saved.items():
                    if prev is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = prev

        threading.Thread(target=worker, daemon=True).start()

    def _launch_subprocess(self, cmd: list[str], *, minimize: bool) -> None:
        def spawn() -> None:
            env = build_subprocess_env(self.settings)
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                self.proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                    creationflags=flags,
                )
            except Exception as exc:
                self.signals.log_line.emit(f"启动失败：{exc}\n")
                self.signals.run_done.emit(1)
                return

            proc = self.proc

            def reader() -> None:
                assert proc.stdout is not None
                try:
                    buf = ""
                    while True:
                        ch = proc.stdout.read(1)
                        if not ch:
                            if buf:
                                self.signals.log_line.emit(buf)
                            break
                        buf += ch
                        if ch == "\n":
                            self.signals.log_line.emit(buf)
                            buf = ""
                        elif buf.endswith("Run it? [y/N] "):
                            self.signals.confirm_prompt.emit(buf)
                            buf = ""
                finally:
                    rc = proc.wait()
                    self.signals.run_done.emit(rc)

            threading.Thread(target=reader, daemon=True).start()

        if minimize:
            self.activity_pop.hide()
            self.hide()
            QTimer.singleShot(320, spawn)
        else:
            spawn()

    def _track_external_focus(self) -> None:
        fg = foreground_hwnd()
        if fg and is_usable_external_window(fg):
            self._last_external_hwnd = fg

    def _on_global_double_esc(self) -> None:
        """Triggered globally from any window when the user presses Esc twice."""
        if self._active_confirm_box is not None:
            try:
                self._active_confirm_box.reject()
            except Exception:
                pass
        if self._is_busy():
            self._stop_current_task_only("⛔ 检测到全局双击 Esc，已立即中断当前任务。")
            self.lbl_run_step.setText("已通过双击 Esc 停止")
            return
        if self._voice_active or self.recorder.is_recording:
            self._stop_voice_session(reason="⛔ 检测到全局双击 Esc，已停止语音监听。")
            return
        if self._state in ("listening", "transcribing", "thinking", "working", "confirm"):
            self._stop_run()

    def _stop_current_task_only(self, log_msg: str = "■ 用户已停止任务。") -> None:
        """Stop only the active task while preserving continuous voice listening."""
        self._pending_voice_tasks.clear()
        self.speaker.stop()
        if self.runner.is_running:
            self.activity_pop.append_log(log_msg + "\n")
            self.runner.stop()
            return
        if self.proc is not None:
            self.activity_pop.append_log(log_msg + "\n")
            try:
                self.proc.terminate()
            except Exception:
                pass
            return

    def _stop_run(self) -> None:
        if self._is_busy():
            self._stop_current_task_only("■ 用户已停止当前任务（若已开麦将继续聆听）。")
            return
        if self._voice_active or self.recorder.is_recording:
            self._stop_voice_session(reason="已停止语音监听。")
            return
        self.center_stack.setCurrentIndex(0)
        self._set_state("idle")

    def _on_log_line(self, line: str) -> None:
        self.activity_pop.append_log(line)
        elapsed = f"{time.monotonic() - self._run_started_at:.1f}s" if self._run_started_at else ""
        prefix = "🎤 " if self._voice_active else ""
        if m := _CMD_RE.search(line):
            cmd_text = m.group(1).strip()
            self.lbl_run_step.setText(f"{prefix}{cmd_text[:44]}")
            self.activity_pop.add_step("running", cmd_text, elapsed)
            if not cmd_text.startswith("done "):
                self._set_state("working")
        elif m := _SAY_RE.search(line):
            spoken = m.group(1).strip()
            if spoken and self.settings.get("tts_enabled", True):
                self.speaker.speak(spoken)
        elif m := _RESULT_RE.search(line):
            status, summary = m.group(1), (m.group(2) or "").strip()
            if summary:
                self.lbl_run_step.setText(f"{prefix}{summary[:44]}")
            self.activity_pop.finish_steps(status in ("done", "asked"), summary)

    def _on_confirm_prompt(self, prompt: str) -> None:
        in_proc = self.runner.is_running
        if (not in_proc and (self.proc is None or self.proc.stdin is None)) or self._confirm_pending:
            return
        self._confirm_pending = True
        self._set_state("confirm")
        try:
            box = QMessageBox(self)
            box.setWindowTitle(f"{APP_NAME} 安全确认")
            box.setIcon(QMessageBox.Icon.Question)
            box.setText(f"模型请求执行以下高风险操作：\n\n{prompt.strip()}\n\n是否允许执行？")
            box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            box.setDefaultButton(QMessageBox.StandardButton.No)
            self._active_confirm_box = box
            ans = box.exec()
            self._active_confirm_box = None
            allow = ans == int(QMessageBox.StandardButton.Yes)
            if in_proc:
                self.runner.resolve_confirm(allow)
            elif self.proc is not None and self.proc.stdin is not None:
                self.proc.stdin.write("y\n" if allow else "n\n")
                self.proc.stdin.flush()
            self.activity_pop.append_log(f"→ 安全确认：{'允许' if allow else '已拒绝'}\n")
            self._set_state("working")
        except Exception:
            if in_proc:
                self.runner.resolve_confirm(False)
        finally:
            self._active_confirm_box = None
            self._confirm_pending = False

    def _on_run_done(self, rc: int) -> None:
        self.proc = None
        self._run_started_at = 0.0
        if not self.isVisible():
            self.show()
            self.raise_()
        self.ed_prompt.clear()

        # If more voice instructions were spoken while this task ran, run the next one immediately.
        if self._voice_active and self._pending_voice_tasks:
            next_task = self._pending_voice_tasks.pop(0)
            self._start_task(next_task, from_voice=True)
            return

        # Keep continuous listening open and visible until user clicks the mic or says a stop command!
        if self._voice_active:
            self.center_stack.setCurrentIndex(1)
            self.waveform.start()
            self.lbl_listen.setText("持续聆听中… 说「停止语音」或点麦结束")
            self._set_state("listening")
            return

        self.center_stack.setCurrentIndex(0)
        if rc == 0:
            self._set_state("done", auto_fade_glow_ms=1400)
            QTimer.singleShot(1800, lambda: self._set_state("idle") if self._state == "done" else None)
        else:
            self._set_state("error", auto_fade_glow_ms=1600)
            QTimer.singleShot(2000, lambda: self._set_state("idle") if self._state == "error" else None)

    def _quit_app(self) -> None:
        self._voice_active = False
        self._voice_seq += 1
        self._pending_voice_tasks.clear()
        self._stt_queue.put(None)
        self._hotkey.unregister()
        self._esc_watcher.stop()
        self._focus_timer.stop()
        self.recorder.cancel()
        self.speaker.stop()
        self.runner.close()
        self.overlay_mgr.close()
        if self.proc is not None:
            try:
                self.proc.terminate()
            except Exception:
                pass
        self.glow.set_enabled(False)
        self.glow.close()
        self.activity_pop.close()
        self.settings_pop.close()
        self.tray.hide()
        self.close()
        self._app.quit()
        # Force exit after a short grace period even if a background download thread is blocked in C/HTTP
        QTimer.singleShot(250, lambda: os._exit(0))


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)
    app.setFont(QFont("Microsoft YaHei UI", 10))

    settings = load_ui_settings()
    if not settings.get("onboarded") or not settings.get("safety_accepted"):
        dlg = OnboardingDialog(settings)
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.result_settings:
            return 0
        settings = dlg.result_settings
        save_ui_settings(settings)

    capsule = SkydiveCapsule(app, initial_settings=settings)
    capsule.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
