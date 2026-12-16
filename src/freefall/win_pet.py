"""GrokBot-inspired animated floating robot pet renderer for DeepDive minimized mode.

Painted cleanly with PySide6 QPainter inside the morphing DeepDive capsule so
bar <-> pet transitions are a single 60fps window with zero flicker.
"""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)

from .win_theme import ThemeSpec


def paint_grokbot_pet(
    p: QPainter,
    rect: QRectF,
    *,
    theme: ThemeSpec,
    state: str,
    mic_live: bool,
    voice_level: float,
    phase: float,
    blink_factor: float,  # 1.0 = eyes open, 0.08 = blinked shut
    look_x: float = 0.0,  # -1..1 horizontal eye gaze toward cursor
    look_y: float = 0.0,  # -1..1 vertical eye gaze toward cursor
    hover: bool = False,
    opacity: float = 1.0,
) -> None:
    """Render the cute floating GrokBot-style DeepDive companion inside `rect`."""
    if opacity <= 0.01:
        return
    p.save()
    p.setOpacity(max(0.0, min(1.0, opacity)))
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    cx = rect.center().x()
    cy = rect.center().y()
    size = min(rect.width(), rect.height())
    bob = math.sin(phase * 1.6) * (size * 0.025)
    cy += bob

    accent = QColor(theme.accent)
    accent_light = QColor(theme.accent_light)
    accent_dark = QColor(theme.accent_dark)

    # 1. Soft reactive aura halo when listening, working, or hovered
    aura_strength = 0.0
    if state == "listening" or mic_live:
        aura_strength = 0.45 + 0.55 * voice_level
    elif state in ("thinking", "working"):
        aura_strength = 0.42 + 0.18 * math.sin(phase * 3.0)
    elif hover:
        aura_strength = 0.30

    if aura_strength > 0.01:
        halo_r = size * (0.48 + 0.06 * voice_level)
        halo = QRadialGradient(QPointF(cx, cy), halo_r)
        c0 = QColor(accent)
        c0.setAlpha(int(120 * aura_strength))
        c1 = QColor(accent)
        c1.setAlpha(0)
        halo.setColorAt(0.45, c0)
        halo.setColorAt(1.0, c1)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(halo)
        p.drawEllipse(QPointF(cx, cy), halo_r, halo_r)

    # 2. Cute twin robot antennae / ear pods on top (GrokBot silhouette)
    body_w = size * 0.72
    body_h = size * 0.64
    body_rect = QRectF(cx - body_w / 2.0, cy - body_h / 2.0 + size * 0.04, body_w, body_h)

    ear_y = body_rect.top() + 2.0
    for sign in (-1.0, 1.0):
        ex = cx + sign * (body_w * 0.25)
        tip_x = ex + sign * (size * 0.04)
        tip_y = ear_y - size * 0.11
        p.setPen(QPen(QColor("#3E4658"), max(1.6, size * 0.032), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(QPointF(ex, ear_y), QPointF(tip_x, tip_y))
        # Glowing antenna tip
        tip_r = size * (0.045 + (0.012 * voice_level if mic_live else 0.0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(accent_light if (mic_live or hover) else accent)
        p.drawEllipse(QPointF(tip_x, tip_y), tip_r, tip_r)

    # Side ear cushions
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#262C3B"))
    pod_w = size * 0.075
    pod_h = body_h * 0.34
    p.drawRoundedRect(QRectF(body_rect.left() - pod_w * 0.55, body_rect.center().y() - pod_h / 2.0, pod_w, pod_h), 3.0, 3.0)
    p.drawRoundedRect(QRectF(body_rect.right() - pod_w * 0.45, body_rect.center().y() - pod_h / 2.0, pod_w, pod_h), 3.0, 3.0)

    # 3. Sleek metallic rounded-squircle robot head chassis
    head_path = QPainterPath()
    head_r = body_h * 0.38
    head_path.addRoundedRect(body_rect, head_r, head_r)

    shell_grad = QLinearGradient(body_rect.topLeft(), body_rect.bottomRight())
    shell_grad.setColorAt(0.0, QColor("#2A3040"))
    shell_grad.setColorAt(0.45, QColor("#181C26"))
    shell_grad.setColorAt(1.0, QColor("#0F1219"))
    p.fillPath(head_path, shell_grad)

    rim = QColor(accent_light if (hover or mic_live) else accent)
    rim.setAlpha(215 if (hover or mic_live) else 145)
    p.setPen(QPen(rim, 1.8))
    p.drawPath(head_path)

    # 4. Glossy dark face visor
    pad_x = body_w * 0.11
    pad_y = body_h * 0.16
    visor = QRectF(
        body_rect.left() + pad_x,
        body_rect.top() + pad_y,
        body_w - 2.0 * pad_x,
        body_h - 2.0 * pad_y,
    )
    visor_path = QPainterPath()
    visor_path.addRoundedRect(visor, visor.height() * 0.36, visor.height() * 0.36)
    p.fillPath(visor_path, QColor("#090B10"))
    p.setPen(QPen(QColor(255, 255, 255, 24), 1.0))
    p.drawPath(visor_path)

    # Subtle glass specular highlight at top of visor
    gloss = QRectF(visor.left() + 4, visor.top() + 2, visor.width() - 8, visor.height() * 0.28)
    g_grad = QLinearGradient(gloss.topLeft(), gloss.bottomLeft())
    g_grad.setColorAt(0.0, QColor(255, 255, 255, 36))
    g_grad.setColorAt(1.0, QColor(255, 255, 255, 0))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(g_grad)
    p.drawRoundedRect(gloss, 5.0, 5.0)

    # 5. Expressive face inside visor
    vcx = visor.center().x() + look_x * (visor.width() * 0.08)
    vcy = visor.center().y() + look_y * (visor.height() * 0.07)

    if state == "listening" or (mic_live and state not in ("thinking", "working")):
        # Animated 5-bar glowing voice equalizer!
        n_bars = 5
        bar_w = max(2.4, visor.width() * 0.08)
        gap = max(2.2, visor.width() * 0.06)
        total_w = n_bars * bar_w + (n_bars - 1) * gap
        start_x = visor.center().x() - total_w / 2.0
        max_h = visor.height() * 0.68
        for i in range(n_bars):
            wave = 0.5 + 0.5 * math.sin(phase * 5.2 + i * 1.15)
            h_frac = min(1.0, 0.24 + (0.25 + 0.72 * voice_level) * (0.45 + 0.55 * wave))
            if i in (1, 3):
                h_frac = min(1.0, h_frac * 1.12)
            elif i == 2:
                h_frac = min(1.0, h_frac * 1.25)
            bh = max(3.5, max_h * h_frac)
            bx = start_x + i * (bar_w + gap)
            by = visor.center().y() - bh / 2.0
            p.setBrush(accent_light if i == 2 else accent)
            p.drawRoundedRect(QRectF(bx, by, bar_w, bh), bar_w / 2.0, bar_w / 2.0)
    elif state in ("thinking", "working"):
        # Orbiting cyber-dots scanning left-right with subtle glow
        for i in range(3):
            t = phase * 3.8 + i * 0.85
            dx = math.sin(t) * (visor.width() * 0.26)
            dy = math.cos(t * 2.0) * (visor.height() * 0.09)
            r = max(2.4, visor.height() * (0.14 if i == 1 else 0.11))
            col = accent_light if i == 1 else accent
            p.setBrush(col)
            p.drawEllipse(QPointF(visor.center().x() + dx, visor.center().y() + dy), r, r)
    elif state == "done":
        # Happy smiling ^ ^ eyes
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor("#38C98B"), max(2.0, size * 0.036), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        eye_dx = visor.width() * 0.21
        ew = visor.width() * 0.15
        eh = visor.height() * 0.16
        for sign in (-1.0, 1.0):
            ex = visor.center().x() + sign * eye_dx
            path = QPainterPath(QPointF(ex - ew / 2.0, visor.center().y() + eh * 0.3))
            path.quadTo(QPointF(ex, visor.center().y() - eh), QPointF(ex + ew / 2.0, visor.center().y() + eh * 0.3))
            p.drawPath(path)
    elif state == "error":
        # Cute X X eyes
        p.setPen(QPen(QColor("#FF5577"), max(2.0, size * 0.034), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        eye_dx = visor.width() * 0.21
        r = visor.height() * 0.16
        for sign in (-1.0, 1.0):
            ex = visor.center().x() + sign * eye_dx
            ey = visor.center().y()
            p.drawLine(QPointF(ex - r, ey - r), QPointF(ex + r, ey + r))
            p.drawLine(QPointF(ex + r, ey - r), QPointF(ex - r, ey + r))
    else:
        # Expressive glowing GrokBot pill eyes with natural blink & hover sparkle
        eye_dx = visor.width() * 0.21
        eye_w = visor.width() * (0.17 if hover else 0.155)
        eye_h = max(2.0, visor.height() * (0.44 if hover else 0.38) * blink_factor)
        for sign in (-1.0, 1.0):
            ex = vcx + sign * eye_dx
            # Soft eye glow
            eg = QRadialGradient(QPointF(ex, vcy), max(eye_w, eye_h) * 1.1)
            g0 = QColor(accent_light)
            g0.setAlpha(90)
            g1 = QColor(accent)
            g1.setAlpha(0)
            eg.setColorAt(0.0, g0)
            eg.setColorAt(1.0, g1)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(eg)
            p.drawEllipse(QPointF(ex, vcy), max(eye_w, eye_h), max(eye_w, eye_h))

            # Crisp glowing eye core
            p.setBrush(accent_light if hover else accent)
            p.drawRoundedRect(
                QRectF(ex - eye_w / 2.0, vcy - eye_h / 2.0, eye_w, eye_h),
                min(eye_w, eye_h) / 2.0,
                min(eye_w, eye_h) / 2.0,
            )
            # Tiny specular catchlight
            if eye_h > 5.0:
                p.setBrush(QColor(255, 255, 255, 190))
                p.drawEllipse(QPointF(ex - eye_w * 0.18, vcy - eye_h * 0.22), 1.4, 1.4)

    # 6. Live mic dot in top-right corner of chassis when mic is open during working
    if mic_live:
        dot_x = body_rect.right() - 4.0
        dot_y = body_rect.top() + 5.0
        p.setPen(QPen(QColor("#0F1219"), 1.5))
        p.setBrush(QColor("#FF4D6A"))
        p.drawEllipse(QPointF(dot_x, dot_y), 4.2, 4.2)

    p.restore()
