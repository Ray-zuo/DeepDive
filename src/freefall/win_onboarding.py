"""First-run onboarding wizard for DeepDive (Vendor & API -> Model & Theme -> Safety Warning).

Never embeds or hardcodes any user API key. Credentials entered here are stored
strictly in the user's local profile directory (`~/.deepdive/settings.json`).
"""
from __future__ import annotations

import asyncio
import os
import threading
from typing import Any

from PySide6.QtCore import QObject, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .config import Config
from .win_theme import THEME_ORDER, VENDOR_ORDER, get_theme, get_vendor


class _PingBridge(QObject):
    done = Signal(str, bool)


class OnboardingDialog(QDialog):
    """Frameless glassmorphic 3-step setup wizard shown on first launch of DeepDive."""

    def __init__(self, initial_settings: dict[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._initial = dict(initial_settings)
        self._theme_id = str(initial_settings.get("theme_color") or "coral")
        self._vendor_id = str(initial_settings.get("vendor") or "deepseek")
        self._result_settings: dict[str, Any] | None = None
        self._drag_pos = None
        self._ping_bridge = _PingBridge()
        self._ping_bridge.done.connect(self._on_ping_done)

        self.setWindowTitle("欢迎使用 DeepDive")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Dialog)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(560, 470)

        self._build_ui()
        self._apply_theme_styles()
        self._sync_vendor_fields(initial=True)
        self._set_step(0)

    @property
    def result_settings(self) -> dict[str, Any] | None:
        return self._result_settings

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 20)
        outer.setSpacing(12)

        # Header + Stepper pills + Close
        hdr = QHBoxLayout()
        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        self.lbl_brand = QLabel("DeepDive")
        self.lbl_brand.setStyleSheet('font-family: "Microsoft YaHei UI"; font-size: 20px; font-weight: 800; color: #F8FAFC;')
        self.lbl_sub = QLabel("首次使用初始化 · 配置模型与安全须知")
        self.lbl_sub.setStyleSheet('font-family: "Microsoft YaHei UI"; font-size: 11px; color: #94A3B8;')
        title_box.addWidget(self.lbl_brand)
        title_box.addWidget(self.lbl_sub)
        hdr.addLayout(title_box, 1)

        self.step_pills: list[QLabel] = []
        for idx, name in enumerate(("1 厂商与 API", "2 模型与主题", "3 安全须知")):
            pill = QLabel(name)
            pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
            pill.setFixedHeight(24)
            pill.setStyleSheet("padding: 0 9px; border-radius: 12px; font-size: 11px; font-weight: 600;")
            hdr.addWidget(pill)
            self.step_pills.append(pill)

        btn_x = QPushButton("×")
        btn_x.setFixedSize(26, 26)
        btn_x.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        btn_x.setStyleSheet(
            "QPushButton { background: rgba(255,255,255,0.06); color: #CBD5E1; border: none; border-radius: 13px; font-size: 15px; }"
            "QPushButton:hover { background: rgba(255,85,119,0.28); color: #FFFFFF; }"
        )
        btn_x.clicked.connect(self.reject)
        hdr.addWidget(btn_x)
        outer.addLayout(hdr)

        sep = QFrame()
        sep.setFixedHeight(1)
        sep.setStyleSheet("background: rgba(255,255,255,0.08);")
        outer.addWidget(sep)

        self.stack = QStackedWidget()
        self.stack.setStyleSheet("background: transparent;")
        self.stack.addWidget(self._build_step1_vendor())
        self.stack.addWidget(self._build_step2_model_theme())
        self.stack.addWidget(self._build_step3_safety())
        outer.addWidget(self.stack, 1)

        # Inline status / validation banner
        self.lbl_msg = QLabel("")
        self.lbl_msg.setWordWrap(True)
        self.lbl_msg.setFixedHeight(22)
        self.lbl_msg.setStyleSheet('font-family: "Microsoft YaHei UI"; font-size: 11px; color: #FF7B93;')
        outer.addWidget(self.lbl_msg)

        # Footer navigation
        foot = QHBoxLayout()
        self.btn_back = QPushButton("← 上一步")
        self.btn_back.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_back.setFixedHeight(36)
        self.btn_back.clicked.connect(self._go_prev)
        foot.addWidget(self.btn_back)
        foot.addStretch(1)

        self.btn_next = QPushButton("下一步 →")
        self.btn_next.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_next.setFixedHeight(36)
        self.btn_next.setMinimumWidth(148)
        self.btn_next.clicked.connect(self._go_next)
        foot.addWidget(self.btn_next)
        outer.addLayout(foot)

    def _build_step1_vendor(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 10, 4, 6)
        lay.setSpacing(12)

        intro = QLabel("第一步：选择你的 AI 模型厂家并填写 API Key")
        intro.setStyleSheet('font-size: 14px; font-weight: 700; color: #F8FAFC;')
        lay.addWidget(intro)

        # Vendor combo
        lbl_v = QLabel("模型厂家")
        lbl_v.setStyleSheet("font-size: 12px; color: #94A3B8;")
        lay.addWidget(lbl_v)
        self.cb_vendor = QComboBox()
        self.cb_vendor.setFixedHeight(36)
        for vid in VENDOR_ORDER:
            v = get_vendor(vid)
            self.cb_vendor.addItem(v.label, vid)
        idx = self.cb_vendor.findData(self._vendor_id)
        self.cb_vendor.setCurrentIndex(max(0, idx))
        self.cb_vendor.currentIndexChanged.connect(lambda _i: self._sync_vendor_fields(initial=False))
        lay.addWidget(self.cb_vendor)

        # API Key row
        lbl_k = QLabel("API Key")
        lbl_k.setStyleSheet("font-size: 12px; color: #94A3B8;")
        lay.addWidget(lbl_k)
        rk = QHBoxLayout()
        rk.setSpacing(8)
        self.ed_api_key = QLineEdit()
        self.ed_api_key.setFixedHeight(36)
        self.ed_api_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_api_key.setPlaceholderText("粘贴你的 API Key（如 sk-...）")
        rk.addWidget(self.ed_api_key, 1)

        self.btn_eye = QPushButton("显示")
        self.btn_eye.setFixedSize(56, 36)
        self.btn_eye.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_eye.clicked.connect(self._toggle_eye)
        rk.addWidget(self.btn_eye)
        lay.addLayout(rk)

        # Base URL row
        lbl_u = QLabel("API Base URL（默认官方地址，使用中转站时可修改）")
        lbl_u.setStyleSheet("font-size: 12px; color: #94A3B8;")
        lay.addWidget(lbl_u)
        self.ed_base_url = QLineEdit()
        self.ed_base_url.setFixedHeight(36)
        lay.addWidget(self.ed_base_url)

        tip = QLabel("🔒 隐私说明：你的 API Key 仅保存在本机用户目录 (%USERPROFILE%\\.deepdive\\settings.json)，不会写入软件代码或上传给任何第三方。")
        tip.setWordWrap(True)
        tip.setStyleSheet(
            "background: rgba(255,255,255,0.04); border: 1px solid rgba(255,255,255,0.07); "
            "border-radius: 10px; padding: 8px 10px; font-size: 11px; color: #94A3B8;"
        )
        lay.addWidget(tip)
        lay.addStretch(1)
        return page

    def _build_step2_model_theme(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 10, 4, 6)
        lay.setSpacing(12)

        intro = QLabel("第二步：选择主力模型与 DeepDive 主题色")
        intro.setStyleSheet("font-size: 14px; font-weight: 700; color: #F8FAFC;")
        lay.addWidget(intro)

        lbl_m = QLabel("选择模型（可直接下拉选择，也可手动输入任意模型 ID）")
        lbl_m.setStyleSheet("font-size: 12px; color: #94A3B8;")
        lay.addWidget(lbl_m)

        rm = QHBoxLayout()
        rm.setSpacing(8)
        self.cb_model = QComboBox()
        self.cb_model.setEditable(True)
        self.cb_model.setFixedHeight(36)
        rm.addWidget(self.cb_model, 1)

        self.btn_test = QPushButton("测试连接")
        self.btn_test.setFixedSize(88, 36)
        self.btn_test.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_test.clicked.connect(self._run_ping)
        rm.addWidget(self.btn_test)
        lay.addLayout(rm)

        self.lbl_ping = QLabel("")
        self.lbl_ping.setStyleSheet("font-size: 11px; color: #94A3B8;")
        lay.addWidget(self.lbl_ping)

        # Theme color picker
        lbl_t = QLabel("选择你喜欢的主题色（将同步应用到胶囊、极光光晕与迷你小宠物）")
        lbl_t.setStyleSheet("font-size: 12px; color: #94A3B8;")
        lay.addWidget(lbl_t)

        swatch_row = QHBoxLayout()
        swatch_row.setSpacing(10)
        self.theme_buttons: dict[str, QPushButton] = {}
        for tid in THEME_ORDER:
            th = get_theme(tid)
            col_box = QVBoxLayout()
            col_box.setSpacing(4)
            col_box.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            btn = QPushButton("")
            btn.setFixedSize(36, 36)
            btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            btn.setToolTip(th.name_zh)
            btn.clicked.connect(lambda _c=False, t=tid: self._select_theme(t))
            name_lbl = QLabel(th.name_zh)
            name_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            name_lbl.setStyleSheet("font-size: 10px; color: #CBD5E1;")
            col_box.addWidget(btn, 0, Qt.AlignmentFlag.AlignHCenter)
            col_box.addWidget(name_lbl)
            swatch_row.addLayout(col_box)
            self.theme_buttons[tid] = btn
        lay.addLayout(swatch_row)

        lay.addStretch(1)
        return page

    def _build_step3_safety(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(4, 8, 4, 6)
        lay.setSpacing(12)

        intro = QLabel("第三步：安全须知与紧急接管说明")
        intro.setStyleSheet("font-size: 14px; font-weight: 700; color: #FFCC5C;")
        lay.addWidget(intro)

        card = QLabel(
            "<b>请在使用 DeepDive 前仔细阅读以下安全提示：</b><br><br>"
            "1. <b>实时控制权限</b>：DeepDive 默认运行在 <b>Live</b> 模式，会读取当前窗口控件或屏幕画面，并直接控制你的鼠标与键盘来执行任务。<br><br>"
            "2. <b>隐私与高危保护</b>：密码输入框会自动屏蔽不读取；涉及发送消息、删除文件、付款或危险终端命令时，安全门会自动拦截或弹窗请求你确认。<br><br>"
            "3. <b>随时急停（最重要）</b>：运行期间，<b>1 秒内连续按两次 Esc 键</b> 即可立即中止一切动作；直接移动鼠标或敲击键盘也能随时接管。<br><br>"
            "4. <b>演练调试模式</b>：如果你想先预览规划而不真实操作键鼠，可在「设置 → 调试模式」中随时开启演练（Dry-run）。"
        )
        card.setWordWrap(True)
        card.setStyleSheet(
            "background: rgba(255, 187, 46, 0.08); border: 1px solid rgba(255, 187, 46, 0.34); "
            "border-radius: 14px; padding: 14px 16px; font-size: 12px; color: #E2E8F0; line-height: 1.5;"
        )
        lay.addWidget(card)

        self.chk_accept = QCheckBox("我已知晓上述风险，记住随时可「双按 Esc」立即停止 DeepDive")
        self.chk_accept.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.chk_accept.setStyleSheet("font-size: 12px; font-weight: 600; color: #F8FAFC; spacing: 8px;")
        self.chk_accept.toggled.connect(self._update_next_button_state)
        lay.addWidget(self.chk_accept)
        lay.addStretch(1)
        return page

    def _toggle_eye(self) -> None:
        is_pw = self.ed_api_key.echoMode() == QLineEdit.EchoMode.Password
        self.ed_api_key.setEchoMode(QLineEdit.EchoMode.Normal if is_pw else QLineEdit.EchoMode.Password)
        self.btn_eye.setText("隐藏" if is_pw else "显示")

    def _sync_vendor_fields(self, *, initial: bool) -> None:
        vid = str(self.cb_vendor.currentData() or "deepseek")
        self._vendor_id = vid
        vendor = get_vendor(vid)

        if initial:
            existing_key = str(self._initial.get("api_key") or self._initial.get("deepseek_api_key") or "")
            existing_url = str(self._initial.get("base_url") or self._initial.get("deepseek_base_url") or "")
            self.ed_api_key.setText(existing_key)
            self.ed_base_url.setText(existing_url or vendor.default_base_url)
        else:
            self.ed_base_url.setText(vendor.default_base_url)

        if not vendor.needs_key:
            self.ed_api_key.setPlaceholderText("此厂家本地运行可留空（如服务器有鉴权再填写）")
        else:
            self.ed_api_key.setPlaceholderText(f"粘贴你的 {vendor.label} API Key")

        self.cb_model.clear()
        self.cb_model.addItems(list(vendor.models))
        if initial and self._initial.get("provider"):
            saved_p = str(self._initial["provider"])
            if saved_p.startswith(vid):
                self.cb_model.setCurrentText(saved_p)
        self.lbl_msg.setText("")

    def _select_theme(self, theme_id: str) -> None:
        self._theme_id = theme_id
        self._apply_theme_styles()
        self.update()

    def _apply_theme_styles(self) -> None:
        th = get_theme(self._theme_id)
        input_css = (
            f"QLineEdit, QComboBox {{ background: rgba(255,255,255,0.06); color: #F8FAFC; "
            f"border: 1px solid rgba(255,255,255,0.12); border-radius: 10px; padding: 0 10px; font-size: 12px; }}"
            f"QLineEdit:focus, QComboBox:focus {{ border-color: {th.accent}; }}"
            f"QComboBox QAbstractItemView {{ background: #141722; color: #F8FAFC; selection-background-color: {th.accent}55; }}"
        )
        self.setStyleSheet(input_css)
        sec_btn = (
            "QPushButton { background: rgba(255,255,255,0.07); color: #E2E8F0; "
            "border: 1px solid rgba(255,255,255,0.12); border-radius: 10px; padding: 0 12px; font-size: 12px; }"
            "QPushButton:hover { background: rgba(255,255,255,0.14); }"
        )
        self.btn_back.setStyleSheet(sec_btn)
        self.btn_eye.setStyleSheet(sec_btn)
        self.btn_test.setStyleSheet(
            f"QPushButton {{ background: {th.accent}28; color: {th.accent_light}; "
            f"border: 1px solid {th.accent}88; border-radius: 10px; font-size: 12px; font-weight: 600; }}"
            f"QPushButton:hover {{ background: {th.accent}44; color: #FFFFFF; }}"
        )
        for tid, btn in self.theme_buttons.items():
            t = get_theme(tid)
            sel = tid == self._theme_id
            border = "3px solid #FFFFFF" if sel else "2px solid rgba(255,255,255,0.22)"
            btn.setStyleSheet(
                f"QPushButton {{ background: {t.accent}; border: {border}; border-radius: 18px; }}"
                f"QPushButton:hover {{ border: 3px solid #FFFFFF; }}"
            )
        self._refresh_step_pills()
        self._update_next_button_state()

    def _refresh_step_pills(self) -> None:
        th = get_theme(self._theme_id)
        cur = self.stack.currentIndex()
        for idx, pill in enumerate(self.step_pills):
            if idx == cur:
                pill.setStyleSheet(
                    f"background: {th.accent}33; color: {th.accent_light}; border: 1px solid {th.accent}99; "
                    "padding: 0 9px; border-radius: 12px; font-size: 11px; font-weight: 700;"
                )
            elif idx < cur:
                pill.setStyleSheet(
                    "background: rgba(56,201,139,0.18); color: #5CE6A9; border: 1px solid rgba(56,201,139,0.4); "
                    "padding: 0 9px; border-radius: 12px; font-size: 11px; font-weight: 600;"
                )
            else:
                pill.setStyleSheet(
                    "background: rgba(255,255,255,0.04); color: #64748B; border: 1px solid rgba(255,255,255,0.06); "
                    "padding: 0 9px; border-radius: 12px; font-size: 11px;"
                )

    def _set_step(self, idx: int) -> None:
        self.stack.setCurrentIndex(idx)
        self.btn_back.setVisible(idx > 0)
        self.lbl_msg.setText("")
        self.btn_next.setText("开始使用 DeepDive" if idx == 2 else "下一步 →")
        self._refresh_step_pills()
        self._update_next_button_state()

    def _update_next_button_state(self) -> None:
        th = get_theme(self._theme_id)
        enabled = (self.stack.currentIndex() != 2) or self.chk_accept.isChecked()
        self.btn_next.setEnabled(enabled)
        if enabled:
            self.btn_next.setStyleSheet(
                f"QPushButton {{ background: {th.accent}; color: #FFFFFF; border: none; "
                f"border-radius: 10px; padding: 0 18px; font-size: 13px; font-weight: 700; }}"
                f"QPushButton:hover {{ background: {th.accent_light}; }}"
            )
        else:
            self.btn_next.setStyleSheet(
                "QPushButton { background: rgba(255,255,255,0.07); color: #64748B; border: none; "
                "border-radius: 10px; padding: 0 18px; font-size: 13px; font-weight: 700; }"
            )

    def _go_prev(self) -> None:
        idx = self.stack.currentIndex()
        if idx > 0:
            self._set_step(idx - 1)

    def _go_next(self) -> None:
        idx = self.stack.currentIndex()
        vendor = get_vendor(self._vendor_id)
        if idx == 0:
            key = self.ed_api_key.text().strip()
            url = self.ed_base_url.text().strip()
            if vendor.needs_key and not key:
                self.lbl_msg.setText(f"请先填写 {vendor.label} 的 API Key 再继续。")
                return
            if not url or not (url.startswith("http://") or url.startswith("https://")):
                self.lbl_msg.setText("请填写有效的 http:// 或 https:// API Base URL。")
                return
            self._set_step(1)
            return

        if idx == 1:
            model = self.cb_model.currentText().strip()
            if not model:
                self.lbl_msg.setText("请选择或输入一个模型名称。")
                return
            self._set_step(2)
            return

        # Step 2: Safety accepted -> assemble final settings
        if not self.chk_accept.isChecked():
            self.lbl_msg.setText("请先勾选同意安全须知后再开始使用。")
            return
        model = self.cb_model.currentText().strip()
        if ":" not in model:
            model = f"{self._vendor_id}:{model}"
        key = self.ed_api_key.text().strip()
        url = self.ed_base_url.text().strip().rstrip("/") or vendor.default_base_url
        out = dict(self._initial)
        out.update(
            {
                "vendor": self._vendor_id,
                "api_key": key,
                "base_url": url,
                "deepseek_api_key": key if self._vendor_id == "deepseek" else str(out.get("deepseek_api_key") or ""),
                "deepseek_base_url": url if self._vendor_id == "deepseek" else str(out.get("deepseek_base_url") or "https://api.deepseek.com/v1"),
                "provider": model,
                "theme_color": self._theme_id,
                "mode": "live",
                "debug_dry_run": False,
                "onboarded": True,
                "safety_accepted": True,
            }
        )
        self._result_settings = out
        self.accept()

    def _run_ping(self) -> None:
        vendor = get_vendor(self._vendor_id)
        key = self.ed_api_key.text().strip()
        url = self.ed_base_url.text().strip().rstrip("/") or vendor.default_base_url
        model = self.cb_model.currentText().strip()
        if ":" not in model:
            model = f"{self._vendor_id}:{model}"
        if vendor.needs_key and not key:
            self.lbl_ping.setText("✗ 请先返回上一步填写 API Key")
            self.lbl_ping.setStyleSheet("font-size: 11px; color: #FF5577;")
            return
        self.btn_test.setEnabled(False)
        self.lbl_ping.setText("正在测试模型连接…")
        self.lbl_ping.setStyleSheet("font-size: 11px; color: #7EAFFF;")

        def worker() -> None:
            from .cli import _ping

            saved_env: dict[str, str | None] = {}
            try:
                if vendor.api_key_env:
                    saved_env[vendor.api_key_env] = os.environ.get(vendor.api_key_env)
                    os.environ[vendor.api_key_env] = key
                saved_env[vendor.base_url_env] = os.environ.get(vendor.base_url_env)
                os.environ[vendor.base_url_env] = url
                res = asyncio.run(_ping(model, Config()))
                self._ping_bridge.done.emit(res, res.startswith("ok"))
            except Exception as exc:
                self._ping_bridge.done.emit(f"{type(exc).__name__}: {exc}", False)
            finally:
                for k, prev in saved_env.items():
                    if prev is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = prev

        threading.Thread(target=worker, daemon=True).start()

    def _on_ping_done(self, text: str, ok: bool) -> None:
        self.btn_test.setEnabled(True)
        color = "#38C98B" if ok else "#FF5577"
        self.lbl_ping.setText(("✓ " if ok else "✗ ") + text[:64])
        self.lbl_ping.setStyleSheet(f"font-size: 11px; color: {color};")

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_pos is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, _event) -> None:  # noqa: N802
        self._drag_pos = None

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        th = get_theme(self._theme_id)
        rect = QRectF(1.5, 1.5, self.width() - 3.0, self.height() - 3.0)
        path = QPainterPath()
        path.addRoundedRect(rect, 22.0, 22.0)
        p.fillPath(path, QColor(15, 17, 24, 246))
        border = QColor(th.accent)
        border.setAlpha(155)
        p.setPen(QPen(border, 1.6))
        p.drawPath(path)
