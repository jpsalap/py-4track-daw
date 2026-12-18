"""VU LED meters, dBFS tick scales, and tabular peak/clip readouts."""
import math
import time

from PySide6.QtCore import QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from ui.common import _mono_font, format_peak_db


class ChannelMeter(QWidget):
    """Fast segmented vertical LED dBFS level meter with peak-hold indicator (30 FPS)."""

    def __init__(self, parent=None, width=16, height=154, segments=22, target_pitch=6.5):
        super().__init__(parent)
        self._target_pitch = float(target_pitch) if target_pitch else None
        self._segments = int(segments)
        self._min_w = int(width)
        self._min_h = int(height)
        self.setMinimumSize(self._min_w, max(90, self._min_h - 30))
        self.setFixedWidth(self._min_w)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)

        self._lit_colors = []
        self._dim_colors = []
        self._clip_idx = 0
        self._rebuild_palette(self._segments)

        self._bg_col = QColor("#0e1924")
        self._border_pen = QPen(QColor("#36536e"), 1)
        self._peak_clip_col = QColor("#ff7a85")
        self._peak_norm_col = QColor("#eef7ff")
        self._meter_style = "gradient"

        # Preallocated gradient-mode paint primitives (rebuilt only on resize)
        self._grad_bezel_bg = QColor("#091119")
        self._grad_spec_brush = QColor(255, 255, 255, 42)
        self._grad_meniscus_pen = QPen(QColor(255, 255, 255, 150), 1.0)
        self._grad_tick_pen = QPen(QColor(6, 12, 18, 165), 1.0)
        self._grad_clip_glow_brush = QColor(255, 92, 108, 95)
        self._dim_grad_brush = None
        self._lit_grad_brush = None
        self._grad_cache_size = (0, 0)

        self._seg_rects = []
        self._displayed_level = 0.0
        self._peak_hold = 0.0
        self._hold_ticks = 0
        self._lit_count = 0
        self._peak_seg = -1
        self._last_drawn_level = -1.0
        self._last_drawn_peak = -1.0

    def _rebuild_palette(self, count):
        self._segments = max(8, int(count))
        self._lit_colors = []
        self._dim_colors = []
        self._clip_idx = int(self._segments * 0.88)
        for idx in range(self._segments):
            frac = (idx + 1) / float(self._segments)
            if frac >= 0.88:
                self._lit_colors.append(QColor("#f24957"))
                self._dim_colors.append(QColor("#361920"))
            elif frac >= 0.70:
                self._lit_colors.append(QColor("#f5c542"))
                self._dim_colors.append(QColor("#332d18"))
            else:
                self._lit_colors.append(QColor("#2ecc71"))
                self._dim_colors.append(QColor("#163026"))

    def sizeHint(self):
        return QSize(self._min_w, self._min_h)

    def _rebuild_rects(self):
        w = self.width()
        h = self.height()
        bezel_y = 4
        pad_x = 3
        pad_y = bezel_y + 2
        usable_h = max(10.0, float(h - 2 * pad_y))
        if self._target_pitch is not None:
            desired = max(8, int(round(usable_h / self._target_pitch)))
            if desired != self._segments:
                self._rebuild_palette(desired)
                self._lit_count = min(self._segments, int(round(self._displayed_level * self._segments)))
                self._peak_seg = (
                    min(self._segments - 1, int(round(self._peak_hold * self._segments)) - 1)
                    if self._peak_hold > 0.02
                    else -1
                )
        step = usable_h / float(self._segments)
        gap = 1.5
        seg_w = max(2, w - 2 * pad_x)
        rects = []
        for idx in range(self._segments):
            y_bot = h - pad_y - idx * step
            y_top = y_bot - step + gap
            rects.append(QRect(pad_x, int(round(y_top)), seg_w, max(1, int(round(y_bot - y_top)))))
        self._seg_rects = rects

    def _rebuild_gradient_cache(self):
        w = self.width()
        h = self.height()
        self._grad_cache_size = (w, h)
        bezel_y = 4.0
        pad_y = bezel_y + 2.0
        bar_h = max(8.0, float(h) - 2.0 * pad_y)
        bar_top = pad_y
        bar_bot = pad_y + bar_h

        dim_grad = QLinearGradient(QPointF(0.0, bar_bot), QPointF(0.0, bar_top))
        dim_grad.setColorAt(0.00, QColor(20, 62, 46, 90))
        dim_grad.setColorAt(0.68, QColor(26, 74, 52, 95))
        dim_grad.setColorAt(0.82, QColor(74, 62, 24, 100))
        dim_grad.setColorAt(0.94, QColor(82, 30, 36, 115))
        dim_grad.setColorAt(1.00, QColor(96, 26, 34, 125))
        self._dim_grad_brush = QBrush(dim_grad)

        lit_grad = QLinearGradient(QPointF(0.0, bar_bot), QPointF(0.0, bar_top))
        lit_grad.setColorAt(0.00, QColor("#159957"))
        lit_grad.setColorAt(0.52, QColor("#2ecc71"))
        lit_grad.setColorAt(0.70, QColor("#9be15d"))
        lit_grad.setColorAt(0.80, QColor("#f5c542"))
        lit_grad.setColorAt(0.90, QColor("#f97316"))
        lit_grad.setColorAt(0.97, QColor("#f24957"))
        lit_grad.setColorAt(1.00, QColor("#ff5c6c"))
        self._lit_grad_brush = QBrush(lit_grad)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._rebuild_rects()
        self._rebuild_gradient_cache()

    @staticmethod
    def linear_to_norm(linear_peak):
        """Convert linear amplitude peak to normalized [0.0, 1.0] on a -60..0 dBFS scale."""
        if not math.isfinite(linear_peak) or linear_peak <= 1e-4:
            return 0.0
        db = 20.0 * math.log10(linear_peak)
        if db <= -60.0:
            return 0.0
        if db >= 0.0:
            return 1.0
        return (db + 60.0) / 60.0

    def update_level(self, linear_level):
        """Update LED segments with smooth ~300 ms VU ballistics and peak hold (30 FPS)."""
        target = self.linear_to_norm(linear_level)

        if target >= self._displayed_level:
            self._displayed_level += 0.24 * (target - self._displayed_level)
        else:
            self._displayed_level += 0.18 * (target - self._displayed_level)

        if self._displayed_level < 0.008 and target == 0.0:
            self._displayed_level = 0.0

        # Peak-hold indicator (~0.8 s hold at 30 FPS)
        if target >= self._peak_hold:
            self._peak_hold = target
            self._hold_ticks = 24
        elif self._hold_ticks > 0:
            self._hold_ticks -= 1
        else:
            self._peak_hold *= 0.92
            if self._peak_hold < 0.01:
                self._peak_hold = 0.0

        new_lit = min(self._segments, int(round(self._displayed_level * self._segments)))
        new_peak = (
            min(self._segments - 1, int(round(self._peak_hold * self._segments)) - 1)
            if self._peak_hold > 0.02
            else -1
        )

        if self._meter_style == "gradient":
            if (
                abs(self._displayed_level - self._last_drawn_level) > 0.003
                or abs(self._peak_hold - self._last_drawn_peak) > 0.003
                or (self._displayed_level == 0.0 and self._last_drawn_level > 0.0)
                or (self._peak_hold == 0.0 and self._last_drawn_peak > 0.0)
            ):
                self._lit_count = new_lit
                self._peak_seg = new_peak
                self.update()
        elif new_lit != self._lit_count or new_peak != self._peak_seg:
            self._lit_count = new_lit
            self._peak_seg = new_peak
            self.update()

    def set_theme(self, theme):
        self._bg_col = QColor(theme.get("meter_bg", "#0e1924"))
        self._border_pen = QPen(QColor(theme.get("meter_border", "#36536e")), 1)
        self._meter_style = theme.get("meter_style", "gradient")
        self._last_drawn_level = -1.0
        self._last_drawn_peak = -1.0
        self.update()

    def reset(self):
        self._displayed_level = 0.0
        self._peak_hold = 0.0
        self._hold_ticks = 0
        self._lit_count = 0
        self._peak_seg = -1
        self._last_drawn_level = -1.0
        self._last_drawn_peak = -1.0
        self.update()

    def paintEvent(self, _event):
        if self._meter_style == "gradient":
            self._paint_gradient()
            return
        if not self._seg_rects:
            self._rebuild_rects()
        p = QPainter(self)
        w = self.width()
        h = self.height()
        bezel_y = 4
        p.fillRect(0, bezel_y, w, h - 2 * bezel_y, self._bg_col)
        p.setPen(self._border_pen)
        p.drawRect(0, bezel_y, w - 1, h - 2 * bezel_y - 1)

        lit_count = self._lit_count
        peak_seg = self._peak_seg
        clip_idx = self._clip_idx
        lit_colors = self._lit_colors
        dim_colors = self._dim_colors

        for idx, rect in enumerate(self._seg_rects):
            if idx < lit_count:
                p.fillRect(rect, lit_colors[idx])
            elif idx == peak_seg:
                p.fillRect(rect, self._peak_clip_col if idx >= clip_idx else self._peak_norm_col)
            else:
                p.fillRect(rect, dim_colors[idx])

    def _paint_gradient(self):
        iw = self.width()
        ih = self.height()
        if self._dim_grad_brush is None or self._grad_cache_size != (iw, ih):
            self._rebuild_gradient_cache()

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(iw)
        h = float(ih)
        self._last_drawn_level = self._displayed_level
        self._last_drawn_peak = self._peak_hold

        # Recessed dark studio meter bezel (4px top/bottom inset aligns 0/-60 dBFS ticks dead-center)
        bezel_y = 4.0
        bezel_h = max(12.0, h - 2.0 * bezel_y)
        p.fillRect(QRectF(0.0, bezel_y, w, bezel_h), self._grad_bezel_bg)
        p.setPen(self._border_pen)
        p.drawRect(QRectF(0.5, bezel_y + 0.5, w - 1.0, bezel_h - 1.0))

        pad_x = 2.5
        pad_y = bezel_y + 2.0
        bar_w = max(2.0, w - 2.0 * pad_x)
        bar_h = max(8.0, h - 2.0 * pad_y)
        bar_top = pad_y
        bar_bot = pad_y + bar_h
        bar_rect = QRectF(pad_x, bar_top, bar_w, bar_h)

        # Subtle unlit background gradient showing full calibration zones
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._dim_grad_brush)
        p.drawRoundedRect(bar_rect, 1.5, 1.5)

        # Smooth continuous illuminated level bar
        lvl = max(0.0, min(1.0, self._displayed_level))
        if lvl > 0.002:
            lit_h = max(1.5, bar_h * lvl)
            lit_y = bar_bot - lit_h
            lit_rect = QRectF(pad_x, lit_y, bar_w, lit_h)

            p.setBrush(self._lit_grad_brush)
            p.drawRoundedRect(lit_rect, 1.2, 1.2)

            # Subtle specular glass edge highlight along left side of active bar
            p.setBrush(self._grad_spec_brush)
            p.drawRect(QRectF(pad_x + 0.5, lit_y, max(1.0, bar_w * 0.28), lit_h))

            # Crisp luminous top meniscus line
            p.setPen(self._grad_meniscus_pen)
            p.drawLine(QPointF(pad_x + 0.5, lit_y + 0.5), QPointF(pad_x + bar_w - 0.5, lit_y + 0.5))

        # Subtle dB calibration hairline ticks (-6, -12, -24, -36, -48 dBFS)
        p.setPen(self._grad_tick_pen)
        for norm_tick in (0.90, 0.80, 0.60, 0.40, 0.20):
            ty = bar_bot - bar_h * norm_tick
            p.drawLine(QPointF(pad_x, ty), QPointF(pad_x + bar_w, ty))

        # Floating peak-hold indicator bar with subtle clip glow
        pk = max(0.0, min(1.0, self._peak_hold))
        if pk > 0.015:
            pk_y = max(bar_top + 1.0, min(bar_bot - 1.5, bar_bot - bar_h * pk))
            is_clip = pk >= 0.88
            if is_clip:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(self._grad_clip_glow_brush)
                p.drawRect(QRectF(pad_x, pk_y - 2.0, bar_w, 4.5))
                pk_col = self._peak_clip_col
            else:
                pk_col = self._peak_norm_col
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(pk_col)
            p.drawRect(QRectF(pad_x, pk_y - 0.8, bar_w, 1.8))


class MeterScaleTicks(QWidget):
    """Independent responsive painted dBFS ruler (0 to -60 dBFS) aligned to ChannelMeter."""

    CHANNEL_TICKS = (
        (0.0, "0"),
        (-6.0, "-6"),
        (-12.0, "-12"),
        (-18.0, "-18"),
        (-24.0, "-24"),
        (-36.0, "-36"),
        (-48.0, "-48"),
        (-60.0, "-60"),
    )
    MASTER_TICKS = (
        (0.0, "0"),
        (-3.0, "-3"),
        (-6.0, "-6"),
        (-9.0, "-9"),
        (-12.0, "-12"),
        (-18.0, "-18"),
        (-24.0, "-24"),
        (-30.0, "-30"),
        (-36.0, "-36"),
        (-42.0, "-42"),
        (-48.0, "-48"),
        (-54.0, "-54"),
        (-60.0, "-60"),
    )

    def __init__(self, ticks=None, minor_step_db=3.0, parent=None):
        super().__init__(parent)
        self._ticks = list(ticks) if ticks is not None else list(self.CHANNEL_TICKS)
        self._minor_step = float(minor_step_db)
        self._font_reg = QFont("Helvetica", 7)
        self._font_bold = QFont("Helvetica", 7)
        self._font_bold.setBold(True)
        self.setFixedWidth(25)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)

    def set_theme(self, _theme):
        self.update()

    def _db_to_y(self, db_val):
        pad_y = 6.0  # Matches ChannelMeter bezel_y (4.0) + inner pad (2.0)
        usable_h = max(8.0, float(self.height()) - 2.0 * pad_y)
        return pad_y + ((0.0 - float(db_val)) / 60.0) * usable_h

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())

        major_ys = [self._db_to_y(db) for db, _ in self._ticks]
        span_6db = abs(self._db_to_y(-6.0) - self._db_to_y(0.0))
        use_fine = span_6db >= 20.0

        # Minor hash marks along right edge facing the meter
        p.setPen(QPen(QColor("#4f6e8c"), 0.9))
        last_minor_y = -1e9
        db = 0.0
        while db >= -60.0 - 1e-6:
            my = self._db_to_y(db)
            near_major = any(abs(my - maj_y) < 3.6 for maj_y in major_ys)
            if not near_major and (my - last_minor_y) >= 4.8:
                p.drawLine(QPointF(w - 3.0, my), QPointF(w, my))
                last_minor_y = my
            step = (self._minor_step * 0.5) if (use_fine and db > -24.0) else self._minor_step
            db -= step

        # Major ticks + non-overlapping right-aligned dBFS labels
        min_gap = 10.5
        drawn_ys = []
        priority = [t for t in self._ticks if t[0] in (0.0, -6.0, -12.0, -24.0, -60.0)]
        others = [t for t in self._ticks if t[0] not in (0.0, -6.0, -12.0, -24.0, -60.0)]
        label_allowed = set()
        for tick_db, _ in priority + others:
            y = self._db_to_y(tick_db)
            if all(abs(y - py) >= min_gap for py in drawn_ys):
                drawn_ys.append(y)
                label_allowed.add(tick_db)

        for tick_db, tick_txt in self._ticks:
            y = self._db_to_y(tick_db)
            show_lbl = tick_db in label_allowed
            is_clip = tick_db >= -0.05
            is_hot = -6.05 <= tick_db <= -5.95
            if is_clip:
                col = QColor("#ff7a85")
            elif is_hot:
                col = QColor("#f5c542")
            elif show_lbl:
                col = QColor("#9cb8d1")
            else:
                col = QColor("#5d7d9c")

            p.setPen(QPen(col, 1.2 if (is_clip or is_hot) else 1.0))
            tick_w = 4.5 if show_lbl else 3.0
            p.drawLine(QPointF(w - tick_w, y), QPointF(w, y))
            if show_lbl:
                p.setFont(self._font_bold if (is_clip or is_hot) else self._font_reg)
                p.drawText(
                    QRectF(0.0, y - 6.0, w - 6.0, 12.0),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    tick_txt,
                )


class PeakReadout(QWidget):
    """Custom-painted tabular-monospace dBFS peak indicator (2.5s auto-clear & clip alert, zero QSS churn)."""

    HOLD_SECONDS = 2.5

    _STATE_COLORS = {
        "idle": (QColor("#12202d"), QColor("#6886a3"), QColor("#2c465e")),
        "normal": (QColor("#12202d"), QColor("#9be7c4"), QColor("#345470")),
        "hot": (QColor("#12202d"), QColor("#ffd166"), QColor("#8a6f28")),
        "clip": (QColor("#b82530"), QColor("#ffffff"), QColor("#ff858f")),
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self._held_peak = 0.0
        self._hold_until = 0.0
        self._last_text = "-∞ dB"
        self._last_state = "idle"
        self._font = _mono_font(9, bold=True)
        self._well_bg = QColor("#12202d")
        self._radius = 4.0

        self.setFixedHeight(22)
        self.setMinimumWidth(56)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("True sample peak (dBFS) · Click to clear clip/peak hold")

    def set_theme(self, theme):
        self._well_bg = QColor(theme.get("badge_bg", "#12202d"))
        self._radius = float(theme.get("btn_radius", 4))
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clear()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        self.mousePressEvent(event)

    def update_peak(self, linear_peak, now=None):
        """Feed latest true sample peak; holds highest peak for 2.5s then auto-clears."""
        if now is None:
            now = time.monotonic()

        pk = float(linear_peak)
        if pk >= self._held_peak and pk > 1e-4:
            self._held_peak = pk
            self._hold_until = now + self.HOLD_SECONDS
        elif now >= self._hold_until:
            if pk > 1e-4:
                self._held_peak = pk
                self._hold_until = now + self.HOLD_SECONDS
            else:
                self._held_peak = 0.0

        self._render()

    def clear(self):
        self._held_peak = 0.0
        self._hold_until = 0.0
        self._render()

    def _render(self):
        pk = self._held_peak
        txt = format_peak_db(pk)
        if pk <= 1e-4 or txt == "-∞ dB":
            state = "idle"
        elif pk >= 0.999:
            state = "clip"
        else:
            db = 20.0 * math.log10(pk)
            state = "hot" if db >= -3.0 else "normal"

        if txt != self._last_text or state != self._last_state:
            self._last_text = txt
            self._last_state = state
            self.update()

    def paintEvent(self, _event):
        bg, fg, bd = self._STATE_COLORS[self._last_state]
        if self._last_state != "clip":
            bg = self._well_bg
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        p.setPen(QPen(bd, 1.0))
        p.setBrush(bg)
        p.drawRoundedRect(r, self._radius, self._radius)
        p.setFont(self._font)
        p.setPen(fg)
        p.drawText(r, Qt.AlignmentFlag.AlignCenter, self._last_text)

