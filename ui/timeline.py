"""Retina QPixmap-cached 4-track Peak + RMS waveform arrange view with zoom and drag-and-drop."""
import math

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollBar,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ui.common import _extract_dropped_wav, _mono_font, format_ruler_time, format_timecode


class _TimelineCanvas(QWidget):
    """QPixmap-cached 4-track waveform arrange canvas: O(1) playhead blit during playback!"""

    seekRequested = Signal(float)
    positionScrubbed = Signal(float)
    zoomChanged = Signal(float)
    vzoomChanged = Signal(float)
    detailRequested = Signal(float, float, int)
    fileDroppedOnChannel = Signal(int, str)

    MAX_ZOOM = 50.0
    MIN_VZOOM = 1.0
    MAX_VZOOM = 16.0

    # (accent_stripe, clip_bg, header_bg, peak_fill, rms_fill)
    TRACK_THEMES = [
        ("#4da3ff", "#152a3f", "#1d3b59", "#3478bd", "#6eb8ff"),  # Ch 1: Sky Blue
        ("#48d18a", "#142f26", "#1b4436", "#2c8f5e", "#6ee3a5"),  # Ch 2: Emerald
        ("#f5c542", "#2f2916", "#453b1c", "#b58d26", "#ffe07d"),  # Ch 3: Amber Gold
        ("#a375ff", "#251c3a", "#352654", "#7049bf", "#bfa0ff"),  # Ch 4: Violet
    ]
    DIM_THEME = ("#586e82", "#17222d", "#1e2c3a", "#364b5e", "#4e677d")
    HEADER_W = 60
    RULER_H = 20
    CLIP_HDR_H = 13
    PAD_RIGHT = 10

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setMinimumHeight(188)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

        self._duration = 0.0
        self._position = 0.0
        self._last_drawn_px = -999.0
        self._dragging = False
        self._zoom = 1.0
        self._vzoom = 1.0
        self._scroll_frac = 0.0

        self._tracks = [None, None, None, None]
        self._track_details = [None, None, None, None]  # (bins, start_sec, end_sec) for zoomed high-res slice
        self._audible = [True, True, True, True]
        self._track_names = ["CH 1", "CH 2", "CH 3", "CH 4"]
        self._track_themes = list(self.TRACK_THEMES)

        self._rec_armed = []
        self._rec_peaks = []
        self._rec_elapsed = 0.0
        self._rec_active = False

        self._drop_hover_ch = -1

        # Offscreen Retina cache of static ruler + lanes + all 4 waveforms
        self._static_cache = None
        self._cache_dpr = 0.0
        self._cache_dirty = True

        # Theme colors for canvas background, ruler, lanes, headers, grid & clip corners
        self._tl_canvas_bg = "#0e1822"
        self._tl_ruler_bg = "#162534"
        self._tl_ruler_border = "#2e4963"
        self._tl_lane_even = "#0f1a25"
        self._tl_lane_odd = "#121f2d"
        self._tl_track_hdr_bg = "#192a3b"
        self._tl_track_hdr_border = "#263d54"
        self._tl_grid = "#172838"
        self._tl_clip_radius = 3.0

        # Debounced high-res zoomed waveform detail request
        self._detail_timer = QTimer(self)
        self._detail_timer.setSingleShot(True)
        self._detail_timer.setInterval(55)
        self._detail_timer.timeout.connect(self._emit_detail_request)

        # Preallocated paint primitives for live recording & playhead overlay
        self._rec_clip_font = QFont("Helvetica", 8)
        self._rec_clip_font.setBold(True)
        self._rec_border_pen = QPen(QColor("#f24957"), 1.2)
        self._rec_bg_col = QColor("#3a161e")
        self._rec_hdr_col = QColor("#6e1e2a")
        self._rec_txt_col = QColor("#ffd6da")
        self._rec_wave_pen = QPen(QColor("#ff8a94"), 0.8)
        self._rec_wave_col = QColor("#ff6b78")

        self._play_glow_pen = QPen(QColor(72, 209, 138, 60), 5.0)
        self._rec_glow_pen = QPen(QColor(242, 73, 87, 60), 5.0)
        self._playhead_line_pen = QPen(QColor("#eef7ff"), 1.8)
        self._playhead_cap_pen = QPen(QColor("#eef7ff"), 1.0)
        self._play_cap_col = QColor("#48d18a")
        self._rec_cap_col = QColor("#f24957")

    def _schedule_detail_refresh(self):
        if self._zoom > 1.5 and self._duration > 0.0 and any(t is not None for t in self._tracks):
            self._detail_timer.start()
        else:
            self._detail_timer.stop()
            self._track_details = [None, None, None, None]

    def _emit_detail_request(self):
        if self._zoom <= 1.5 or self._duration <= 0.0:
            return
        start_sec, end_sec, _ = self._visible_window()
        if end_sec > start_sec:
            target_bins = max(400, int(self._lane_span() * 1.25))
            self.detailRequested.emit(start_sec, end_sec, target_bins)

    @staticmethod
    def _derive_track_theme(hex_color):
        c = QColor(hex_color)
        if not c.isValid():
            return _TimelineCanvas.TRACK_THEMES[0]
        h = c.hslHue()
        s = c.hslSaturation()
        clip_bg = QColor.fromHsl(h, min(255, max(40, int(s * 0.55))), 38)
        hdr_bg = QColor.fromHsl(h, min(255, max(50, int(s * 0.65))), 56)
        peak_fill = QColor.fromHsl(h, min(255, max(80, int(s * 0.80))), 122)
        rms_fill = QColor.fromHsl(h, min(255, max(90, s)), 186)
        return (c.name(), clip_bg.name(), hdr_bg.name(), peak_fill.name(), rms_fill.name())

    def set_track_name(self, channel_idx, name):
        if 0 <= channel_idx < 4:
            clean = str(name or "").strip()
            default_full = f"Channel {channel_idx + 1}"
            display = f"CH {channel_idx + 1}" if (not clean or clean.lower() == default_full.lower()) else clean
            if self._track_names[channel_idx] != display:
                self._track_names[channel_idx] = display
                self.invalidate_cache()

    def set_track_color(self, channel_idx, hex_color):
        if 0 <= channel_idx < 4:
            new_theme = self._derive_track_theme(hex_color)
            if self._track_themes[channel_idx] != new_theme:
                self._track_themes[channel_idx] = new_theme
                self.invalidate_cache()

    def set_theme(self, theme):
        self._tl_canvas_bg = theme.get("tl_canvas_bg", "#0e1822")
        self._tl_ruler_bg = theme.get("tl_ruler_bg", "#162534")
        self._tl_ruler_border = theme.get("tl_ruler_border", "#2e4963")
        self._tl_lane_even = theme.get("tl_lane_even", "#0f1a25")
        self._tl_lane_odd = theme.get("tl_lane_odd", "#121f2d")
        self._tl_track_hdr_bg = theme.get("tl_track_hdr_bg", "#192a3b")
        self._tl_track_hdr_border = theme.get("tl_track_hdr_border", "#263d54")
        self._tl_grid = theme.get("tl_grid", "#172838")
        self._tl_clip_radius = float(theme.get("tl_clip_radius", 3.0))
        self.invalidate_cache()

    def invalidate_cache(self):
        self._cache_dirty = True
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._cache_dirty = True

    def _effective_duration(self):
        if self._rec_active:
            return max(self._duration, self._rec_elapsed, 8.0)
        return self._duration

    def _visible_window(self):
        eff = self._effective_duration()
        if eff <= 0.0:
            return 0.0, 0.0, 0.0
        vis_dur = eff / self._zoom
        max_start = max(0.0, eff - vis_dur)
        start_sec = max(0.0, min(max_start, self._scroll_frac * eff))
        return start_sec, start_sec + vis_dur, eff

    def _lane_span(self):
        return max(1.0, float(self.width() - self.HEADER_W - self.PAD_RIGHT))

    def _sec_to_x(self, sec):
        start_sec, end_sec, _ = self._visible_window()
        vis_dur = end_sec - start_sec
        if vis_dur <= 0.0:
            return float(self.HEADER_W)
        span = self._lane_span()
        return self.HEADER_W + ((sec - start_sec) / vis_dur) * span

    def _x_to_sec(self, x):
        start_sec, end_sec, eff = self._visible_window()
        vis_dur = end_sec - start_sec
        if eff <= 0.0 or vis_dur <= 0.0:
            return 0.0
        span = self._lane_span()
        frac = max(0.0, min(1.0, (x - self.HEADER_W) / span))
        return max(0.0, min(eff, start_sec + frac * vis_dur))

    def _y_to_channel(self, y):
        if y < self.RULER_H:
            return -1
        lane_h = max(1.0, (self.height() - self.RULER_H) / 4.0)
        idx = int((y - self.RULER_H) / lane_h)
        return idx if 0 <= idx < 4 else -1

    def set_zoom(self, zoom, anchor_frac=None):
        new_zoom = max(1.0, min(self.MAX_ZOOM, float(zoom)))
        if abs(new_zoom - self._zoom) < 1e-4:
            return
        old_vis = 1.0 / self._zoom
        new_vis = 1.0 / new_zoom
        if anchor_frac is None:
            eff = self._effective_duration()
            if eff > 0.0:
                play_frac = self._position / eff
                if self._scroll_frac <= play_frac <= self._scroll_frac + old_vis:
                    anchor_frac = (play_frac - self._scroll_frac) / old_vis
                else:
                    anchor_frac = 0.5
            else:
                anchor_frac = 0.0
        anchor_global = self._scroll_frac + anchor_frac * old_vis
        self._zoom = new_zoom
        self._scroll_frac = max(0.0, min(1.0 - new_vis, anchor_global - anchor_frac * new_vis))
        self.zoomChanged.emit(self._zoom)
        self.invalidate_cache()
        self._schedule_detail_refresh()

    def set_scroll_frac(self, frac):
        max_scroll = max(0.0, 1.0 - 1.0 / self._zoom)
        clamped = max(0.0, min(max_scroll, float(frac)))
        if abs(clamped - self._scroll_frac) > 1e-5:
            self._scroll_frac = clamped
            self.invalidate_cache()
            self._schedule_detail_refresh()

    def zoom(self):
        return self._zoom

    def vzoom(self):
        return self._vzoom

    def set_vertical_zoom(self, factor):
        new_vz = max(self.MIN_VZOOM, min(self.MAX_VZOOM, float(factor)))
        if abs(new_vz - self._vzoom) < 1e-4:
            return
        self._vzoom = new_vz
        self.vzoomChanged.emit(self._vzoom)
        self.invalidate_cache()

    def fit_vertical_zoom(self):
        """Scale waveform amplitude vertically so loudest loaded peak fills ~92% of lane height."""
        max_pk = 0.0
        for track in self._tracks:
            if track is None:
                continue
            for it in track[0]:
                if isinstance(it, tuple):
                    pk = max(abs(it[0]), abs(it[1]))
                else:
                    pk = abs(float(it))
                if pk > max_pk:
                    max_pk = pk
        if max_pk <= 1e-4:
            self.set_vertical_zoom(1.0)
            return
        target = max(self.MIN_VZOOM, min(self.MAX_VZOOM, 0.92 / max_pk))
        if abs(self._vzoom - target) < 0.05 and self._vzoom > 1.05:
            self.set_vertical_zoom(1.0)
        else:
            self.set_vertical_zoom(target)

    def scroll_frac(self):
        return self._scroll_frac

    def ensure_playhead_visible(self):
        if self._zoom <= 1.001:
            return
        eff = self._effective_duration()
        if eff <= 0.0:
            return
        pos_frac = self._position / eff
        vis_frac = 1.0 / self._zoom
        if pos_frac < self._scroll_frac or pos_frac > self._scroll_frac + vis_frac * 0.96:
            max_scroll = max(0.0, 1.0 - vis_frac)
            self._scroll_frac = max(0.0, min(max_scroll, pos_frac - vis_frac * 0.15))
            self._cache_dirty = True
            self.zoomChanged.emit(self._zoom)
            self._schedule_detail_refresh()

    def _update_playhead_region(self):
        """Trigger a minimal dirty-rect repaint covering only old + new playhead x positions."""
        eff_dur = self._effective_duration()
        new_px = self._sec_to_x(self._position) if eff_dur > 0.0 else float(self.HEADER_W)
        if not self._cache_dirty and abs(new_px - self._last_drawn_px) < 0.5:
            return
        if self._cache_dirty or self._last_drawn_px < -100.0:
            self.update()
            return
        h = self.height()
        x_old = int(self._last_drawn_px) - 10
        x_new = int(new_px) - 10
        self.update(QRect(x_old, 0, 20, h))
        self.update(QRect(x_new, 0, 20, h))

    # ---- Mouse / Wheel / Drag-and-Drop ----

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            x = event.position().x()
            if not self._rec_active and self._duration > 0.0 and x >= self.HEADER_W:
                self._dragging = True
                self._position = self._x_to_sec(x)
                self.positionScrubbed.emit(self._position)
                self._update_playhead_region()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._dragging and self._duration > 0.0 and not self._rec_active:
            self._position = self._x_to_sec(event.position().x())
            self.positionScrubbed.emit(self._position)
            self._update_playhead_region()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            if self._duration > 0.0 and not self._rec_active:
                self._position = self._x_to_sec(event.position().x())
                self.positionScrubbed.emit(self._position)
                self._update_playhead_region()
                self.seekRequested.emit(self._position)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def event(self, ev):
        if ev.type() == QEvent.Type.NativeGesture:
            if ev.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
                if self._effective_duration() > 0.0:
                    anchor = max(0.0, min(1.0, (ev.position().x() - self.HEADER_W) / self._lane_span()))
                    factor = max(0.5, min(2.0, 1.0 + float(ev.value())))
                    self.set_zoom(self._zoom * factor, anchor_frac=anchor)
                ev.accept()
                return True
        return super().event(ev)

    def wheelEvent(self, event):
        if self._effective_duration() <= 0.0:
            return
        dy = event.angleDelta().y()
        dx = event.angleDelta().x()
        if dy == 0 and dx == 0:
            dy = event.pixelDelta().y() * 3
            dx = event.pixelDelta().x() * 3
        mods = event.modifiers()

        if (abs(dx) > abs(dy) or (mods & Qt.KeyboardModifier.ShiftModifier)) and self._zoom > 1.0:
            delta = dx if abs(dx) > abs(dy) else dy
            step = -delta / 1200.0 / self._zoom
            self.set_scroll_frac(self._scroll_frac + step)
            self.zoomChanged.emit(self._zoom)
            event.accept()
            return

        if dy != 0:
            anchor = max(0.0, min(1.0, (event.position().x() - self.HEADER_W) / self._lane_span()))
            # Smooth proportional zoom: works naturally for both trackpads and mouse wheels
            factor = max(0.76, min(1.32, 1.003 ** dy))
            self.set_zoom(self._zoom * factor, anchor_frac=anchor)
            event.accept()

    def dragEnterEvent(self, event):
        if _extract_dropped_wav(event.mimeData()):
            ch = self._y_to_channel(event.position().y())
            self._drop_hover_ch = ch
            self.invalidate_cache()
            if 0 <= ch < 4:
                event.acceptProposedAction()
                return
        event.ignore()

    def dragMoveEvent(self, event):
        if _extract_dropped_wav(event.mimeData()):
            ch = self._y_to_channel(event.position().y())
            if ch != self._drop_hover_ch:
                self._drop_hover_ch = ch
                self.invalidate_cache()
            if 0 <= ch < 4:
                event.acceptProposedAction()
                return
        event.ignore()

    def dragLeaveEvent(self, _event):
        self._drop_hover_ch = -1
        self.invalidate_cache()

    def dropEvent(self, event):
        ch = self._y_to_channel(event.position().y())
        self._drop_hover_ch = -1
        self.invalidate_cache()
        path = _extract_dropped_wav(event.mimeData())
        if path and 0 <= ch < 4:
            self.fileDroppedOnChannel.emit(ch, path)
            event.acceptProposedAction()
        else:
            event.ignore()

    # ---- Cached Static Layer Rendering ----

    def _rebuild_static_cache(self):
        w_int = max(1, self.width())
        h_int = max(1, self.height())
        dpr = max(1.0, float(self.devicePixelRatioF()))
        pix = QPixmap(int(round(w_int * dpr)), int(round(h_int * dpr)))
        pix.setDevicePixelRatio(dpr)

        p = QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        w = float(w_int)
        h = float(h_int)
        span = self._lane_span()
        lane_h = max(24.0, (h - self.RULER_H) / 4.0)
        start_sec, end_sec, eff_dur = self._visible_window()
        vis_dur = max(1e-6, end_sec - start_sec)

        p.fillRect(QRectF(0.0, 0.0, w, h), QColor(self._tl_canvas_bg))

        # Time ruler
        p.fillRect(QRectF(0.0, 0.0, w, self.RULER_H), QColor(self._tl_ruler_bg))
        p.setPen(QPen(QColor(self._tl_ruler_border), 1.0))
        p.drawLine(QPointF(0.0, self.RULER_H - 0.5), QPointF(w, self.RULER_H - 0.5))

        hdr_font = QFont("Helvetica", 9)
        hdr_font.setBold(True)
        for ch in range(4):
            y0 = self.RULER_H + ch * lane_h
            y1 = y0 + lane_h
            mid_y = (y0 + y1) * 0.5
            is_aud = self._audible[ch]
            base_stripe = QColor(self._track_themes[ch][0])

            lane_bg = QColor(self._tl_lane_even) if ch % 2 == 0 else QColor(self._tl_lane_odd)
            if self._drop_hover_ch == ch:
                lane_bg = QColor("#1c354c")
            p.fillRect(QRectF(self.HEADER_W, y0, w - self.HEADER_W, lane_h), lane_bg)

            p.fillRect(QRectF(0.0, y0, self.HEADER_W, lane_h), QColor(self._tl_track_hdr_bg))
            p.fillRect(
                QRectF(0.0, y0 + 1.0, 4.0, lane_h - 2.0),
                base_stripe if is_aud else QColor("#4a5e70"),
            )
            p.setPen(QPen(QColor(self._tl_track_hdr_border), 1.0))
            p.drawRect(QRectF(0.5, y0 + 0.5, self.HEADER_W - 1.0, lane_h - 1.0))

            p.setFont(hdr_font)
            p.setPen(QColor("#d4e5f5") if is_aud else QColor("#6f869c"))
            hdr_fm = QFontMetrics(hdr_font)
            elided_hdr = hdr_fm.elidedText(
                self._track_names[ch], Qt.TextElideMode.ElideRight, int(self.HEADER_W - 10)
            )
            p.drawText(QRectF(6.0, y0, self.HEADER_W - 8.0, lane_h), Qt.AlignmentFlag.AlignCenter, elided_hdr)

            p.setPen(QPen(QColor(self._tl_grid), 1.0))
            p.drawLine(QPointF(self.HEADER_W, mid_y), QPointF(w - self.PAD_RIGHT, mid_y))
            p.setPen(QPen(QColor(self._tl_track_hdr_border), 1.0))
            p.drawLine(QPointF(0.0, y1 - 0.5), QPointF(w, y1 - 0.5))

            if self._drop_hover_ch == ch:
                p.setPen(QPen(QColor("#63b3ed"), 1.8, Qt.PenStyle.DashLine))
                p.drawRect(QRectF(self.HEADER_W + 2.0, y0 + 2.0, span - 4.0, lane_h - 4.0))

        # Grid lines & ruler time ticks
        if eff_dur > 0.0:
            num_ticks = max(4, min(12, int(span // 110)))
            step_sec = vis_dur / float(num_ticks)
            tick_font = _mono_font(8, bold=False)
            p.setFont(tick_font)
            for t_idx in range(num_ticks + 1):
                frac = t_idx / float(num_ticks)
                gx = self.HEADER_W + frac * span
                p.setPen(QPen(QColor(self._tl_grid), 1.0))
                p.drawLine(QPointF(gx, self.RULER_H), QPointF(gx, h))
                if t_idx < num_ticks:
                    sec_val = start_sec + frac * vis_dur
                    p.setPen(QColor("#7899b8"))
                    p.drawText(
                        QRectF(gx + 4.0, 0.0, 62.0, self.RULER_H),
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                        format_ruler_time(sec_val, step_sec),
                    )

        # Loaded clip waveforms
        p.save()
        p.setClipRect(QRectF(self.HEADER_W, self.RULER_H, span + self.PAD_RIGHT, h - self.RULER_H))

        clip_font = QFont("Helvetica", 8)
        clip_font.setBold(True)
        fm = QFontMetrics(clip_font)

        if eff_dur > 0.0:
            for ch in range(4):
                track = self._tracks[ch]
                if track is None:
                    continue
                envelope, track_dur, clip_label = track
                if not envelope or track_dur <= 0.0:
                    continue

                x_start = self._sec_to_x(0.0)
                x_end = self._sec_to_x(track_dur)
                if x_end < self.HEADER_W or x_start > w:
                    continue

                y0 = self.RULER_H + ch * lane_h
                y1 = y0 + lane_h
                cy0 = y0 + 2.0
                cy1 = y1 - 2.0
                wf_y0 = cy0 + self.CLIP_HDR_H
                wf_mid = (wf_y0 + cy1) * 0.5
                max_amp = max(2.0, (cy1 - wf_y0) * 0.5 - 1.5)

                is_aud = self._audible[ch]
                stripe_c, clip_bg_c, hdr_bg_c, peak_c, rms_c = (
                    self._track_themes[ch] if is_aud else self.DIM_THEME
                )

                clip_rect = QRectF(x_start, cy0, max(6.0, x_end - x_start), cy1 - cy0)
                p.setPen(QPen(QColor(stripe_c), 1.0))
                p.setBrush(QColor(clip_bg_c))
                p.drawRoundedRect(clip_rect, self._tl_clip_radius, self._tl_clip_radius)

                hdr_rect = QRectF(
                    clip_rect.left() + 1.0,
                    clip_rect.top() + 1.0,
                    max(0.0, clip_rect.width() - 2.0),
                    self.CLIP_HDR_H - 1.0,
                )
                p.fillRect(hdr_rect, QColor(hdr_bg_c))

                if clip_label and clip_rect.width() > 36.0:
                    vis_left = max(clip_rect.left() + 5.0, float(self.HEADER_W) + 5.0)
                    avail_w = int(clip_rect.right() - vis_left - 4.0)
                    if avail_w > 24:
                        elided = fm.elidedText(clip_label, Qt.TextElideMode.ElideRight, avail_w)
                        p.setFont(clip_font)
                        p.setPen(QColor("#e6f2fc") if is_aud else QColor("#8aa0b5"))
                        p.drawText(
                            QRectF(vis_left, cy0 + 0.5, avail_w, self.CLIP_HDR_H),
                            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                            elided,
                        )

                p.setPen(QPen(QColor("#243c54"), 1.0))
                p.drawLine(QPointF(clip_rect.left() + 1.0, wf_mid), QPointF(clip_rect.right() - 1.0, wf_mid))

                vis_t0 = max(0.0, start_sec)
                vis_t1 = min(track_dur, end_sec)
                if vis_t1 <= vis_t0:
                    continue

                vx0 = self._sec_to_x(vis_t0)
                vx1 = self._sec_to_x(vis_t1)
                vis_w = max(2.0, vx1 - vx0)

                # Use high-res zoomed detail slice if it covers the visible window, else base envelope
                src_env = envelope
                src_t0 = 0.0
                src_t1 = track_dur
                detail = self._track_details[ch]
                if detail is not None:
                    d_bins, d_s, d_e = detail
                    if d_bins and d_e > d_s:
                        tol = max(0.02, (vis_t1 - vis_t0) * 0.05)
                        if d_s <= vis_t0 + tol and d_e >= vis_t1 - tol:
                            src_env = d_bins
                            src_t0 = d_s
                            src_t1 = d_e

                n_bins = len(src_env)
                src_span = max(1e-6, src_t1 - src_t0)
                n_pts = max(2, min(int(vis_w / 1.25), max(2, n_bins)))

                b_start = max(0.0, (vis_t0 - src_t0) / src_span) * (n_bins - 1)
                b_end = min(1.0, (vis_t1 - src_t0) / src_span) * (n_bins - 1)
                bins_per_pt = (b_end - b_start) / float(max(1, n_pts - 1))

                pk_top = []
                pk_bot = []
                rms_top = []
                rms_bot = []

                for idx_p in range(n_pts):
                    frac_p = idx_p / float(max(1, n_pts - 1))
                    center_b = b_start + frac_p * (b_end - b_start)
                    if bins_per_pt > 1.2:
                        # Aggregate true min/max/RMS across all bins mapped to this pixel (zero aliasing!)
                        i0 = max(0, int(math.floor(center_b - 0.5 * bins_per_pt)))
                        i1 = min(n_bins - 1, int(math.ceil(center_b + 0.5 * bins_per_pt)))
                        lo_v = 0.0
                        hi_v = 0.0
                        rms_v = 0.0
                        for bi in range(i0, i1 + 1):
                            it = src_env[bi]
                            if isinstance(it, tuple):
                                l_b, h_b, r_b = it
                            else:
                                v = float(it)
                                l_b, h_b, r_b = -v, v, v * 0.65
                            if l_b < lo_v:
                                lo_v = l_b
                            if h_b > hi_v:
                                hi_v = h_b
                            if r_b > rms_v:
                                rms_v = r_b
                    else:
                        # Linearly interpolate between adjacent bins when zoomed past bin resolution
                        i0 = max(0, min(n_bins - 1, int(math.floor(center_b))))
                        i1 = min(n_bins - 1, i0 + 1)
                        f_b = max(0.0, min(1.0, center_b - i0))
                        it0 = src_env[i0]
                        it1 = src_env[i1]
                        if isinstance(it0, tuple):
                            l0, h0, r0 = it0
                        else:
                            v = float(it0)
                            l0, h0, r0 = -v, v, v * 0.65
                        if isinstance(it1, tuple):
                            l1, h1, r1 = it1
                        else:
                            v = float(it1)
                            l1, h1, r1 = -v, v, v * 0.65
                        lo_v = l0 + (l1 - l0) * f_b
                        hi_v = h0 + (h1 - h0) * f_b
                        rms_v = r0 + (r1 - r0) * f_b

                    vz = self._vzoom
                    px = vx0 + frac_p * vis_w
                    y_hi = wf_mid - min(1.0, max(0.0, hi_v * vz)) * max_amp
                    y_lo = wf_mid - max(-1.0, min(0.0, lo_v * vz)) * max_amp
                    if y_lo - y_hi < 1.2:
                        y_hi = wf_mid - 0.6
                        y_lo = wf_mid + 0.6
                    pk_top.append(QPointF(px, y_hi))
                    pk_bot.append(QPointF(px, y_lo))

                    r_amp = max(0.5, min(1.0, rms_v * vz) * max_amp)
                    rms_top.append(QPointF(px, wf_mid - r_amp))
                    rms_bot.append(QPointF(px, wf_mid + r_amp))

                pk_poly = QPolygonF(pk_top + list(reversed(pk_bot)))
                rms_poly = QPolygonF(rms_top + list(reversed(rms_bot)))

                p.setPen(QPen(QColor(peak_c), 0.7))
                p.setBrush(QColor(peak_c))
                p.drawPolygon(pk_poly)

                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(rms_c))
                p.drawPolygon(rms_poly)

                seam_col = QColor(clip_bg_c)
                seam_col.setAlpha(150)
                p.setPen(QPen(seam_col, 0.8))
                p.drawLine(QPointF(vx0, wf_mid), QPointF(vx1, wf_mid))

        p.restore()
        p.end()
        self._static_cache = pix
        self._cache_dpr = dpr
        self._cache_dirty = False

    def paintEvent(self, event):
        cur_dpr = max(1.0, float(self.devicePixelRatioF()))
        if self._cache_dirty or self._static_cache is None or abs(cur_dpr - self._cache_dpr) > 1e-3:
            self._rebuild_static_cache()

        p = QPainter(self)
        # Fast C++ blit of the dirty rect from our Retina QPixmap cache!
        dirty = event.rect()
        dpr = self._static_cache.devicePixelRatio()
        src = QRectF(dirty.x() * dpr, dirty.y() * dpr, dirty.width() * dpr, dirty.height() * dpr)
        p.drawPixmap(QRectF(dirty), self._static_cache, src)

        w = float(self.width())
        h = float(self.height())
        eff_dur = self._effective_duration()

        # Live recording overlay (only painted while actively recording)
        if self._rec_active and self._rec_armed and eff_dur > 0.0:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            span = self._lane_span()
            lane_h = max(24.0, (h - self.RULER_H) / 4.0)
            p.save()
            p.setClipRect(QRectF(self.HEADER_W, self.RULER_H, span + self.PAD_RIGHT, h - self.RULER_H))

            rx0 = self._sec_to_x(0.0)
            rx1 = self._sec_to_x(self._rec_elapsed)
            rec_w = max(6.0, rx1 - rx0)
            peaks = self._rec_peaks
            n_peaks = len(peaks)

            for ch in self._rec_armed:
                if not (0 <= ch < 4):
                    continue
                y0 = self.RULER_H + ch * lane_h
                y1 = y0 + lane_h
                cy0 = y0 + 2.0
                cy1 = y1 - 2.0
                wf_y0 = cy0 + self.CLIP_HDR_H
                wf_mid = (wf_y0 + cy1) * 0.5
                max_amp = max(2.0, (cy1 - wf_y0) * 0.5 - 1.5)

                p.setPen(self._rec_border_pen)
                p.setBrush(self._rec_bg_col)
                p.drawRoundedRect(QRectF(rx0, cy0, rec_w, cy1 - cy0), 3.0, 3.0)
                p.fillRect(
                    QRectF(rx0 + 1.0, cy0 + 1.0, max(0.0, rec_w - 2.0), self.CLIP_HDR_H - 1.0),
                    self._rec_hdr_col,
                )
                if rec_w > 36.0:
                    p.setFont(self._rec_clip_font)
                    p.setPen(self._rec_txt_col)
                    p.drawText(
                        QRectF(max(rx0 + 5.0, float(self.HEADER_W) + 5.0), cy0 + 0.5, 80.0, self.CLIP_HDR_H),
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                        "● REC",
                    )
                if n_peaks >= 2:
                    n_pts = max(2, min(n_peaks, int(rec_w / 1.5)))
                    inner_w = max(1.0, rec_w - 2.0)
                    top_pts = []
                    bot_pts = []
                    bins_per_pt = n_peaks / float(n_pts)
                    for idx_p in range(n_pts):
                        b0 = int(idx_p * bins_per_pt)
                        b1 = max(b0 + 1, min(n_peaks, int((idx_p + 1) * bins_per_pt)))
                        pk_val = max(peaks[b0:b1])
                        frac_p = idx_p / float(max(1, n_pts - 1))
                        amp = max(1.0, min(1.0, pk_val) * max_amp)
                        px = rx0 + 1.0 + frac_p * inner_w
                        top_pts.append(QPointF(px, wf_mid - amp))
                        bot_pts.append(QPointF(px, wf_mid + amp))
                    rec_poly = QPolygonF(top_pts + list(reversed(bot_pts)))
                    p.setPen(self._rec_wave_pen)
                    p.setBrush(self._rec_wave_col)
                    p.drawPolygon(rec_poly)
            p.restore()

        # Lightweight O(1) playhead overlay
        px = self._sec_to_x(self._position) if eff_dur > 0.0 else float(self.HEADER_W)
        self._last_drawn_px = px
        if self.HEADER_W - 1.0 <= px <= w - self.PAD_RIGHT + 2.0:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setPen(self._rec_glow_pen if self._rec_active else self._play_glow_pen)
            p.drawLine(QPointF(px, self.RULER_H), QPointF(px, h))

            p.setPen(self._playhead_line_pen)
            p.drawLine(QPointF(px, self.RULER_H - 1.0), QPointF(px, h))

            cap = QPolygonF(
                [
                    QPointF(px - 5.5, 3.0),
                    QPointF(px + 5.5, 3.0),
                    QPointF(px, self.RULER_H - 1.0),
                ]
            )
            p.setPen(self._playhead_cap_pen)
            p.setBrush(self._rec_cap_col if self._rec_active else self._play_cap_col)
            p.drawPolygon(cap)


class WaveformTimeline(QFrame):
    """4-track DAW waveform arrange view with cached QPixmap rendering, dynamic zoom, scrubbing & drag-and-drop."""

    fileDroppedOnChannel = Signal(int, str)
    detailRequested = Signal(float, float, int)

    def __init__(self, parent=None, on_seek=None):
        super().__init__(parent)
        self._on_seek = on_seek
        self._last_pos_text = "00:00"
        self._last_dur_text = "00:00"
        self._rec_view_dur = 0.0

        self.setObjectName("timelineFrame")
        self._apply_frame_theme(
            frame_bg="#182836",
            frame_bd="#3c5c78",
            hdr_bg="#1b2d3e",
            hdr_bd="#2b455e",
            radius=6,
            btn_radius=3,
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        top_bar = QFrame(self)
        top_bar.setObjectName("timelineHeader")
        top_bar.setFixedHeight(28)
        top_layout = QHBoxLayout(top_bar)
        top_layout.setContentsMargins(10, 0, 10, 0)
        top_layout.setSpacing(6)

        title_lbl = QLabel("ARRANGE  ·  WAVEFORMS  (CLICK/DRAG TO SCRUB · DROP .WAV ON ANY TRACK)", top_bar)
        title_lbl.setStyleSheet("color: #8eb0cf; font-size: 10px; font-weight: 700; background: transparent;")
        top_layout.addWidget(title_lbl)
        top_layout.addStretch(1)

        vzoom_lbl = QLabel("V-ZOOM", top_bar)
        vzoom_lbl.setStyleSheet("color: #6e8fad; font-size: 9px; font-weight: 700; background: transparent;")

        vzoom_out_btn = QPushButton("−", top_bar)
        vzoom_out_btn.setProperty("class", "zoomBtn")
        vzoom_out_btn.setFixedSize(22, 18)
        vzoom_out_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        vzoom_out_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        vzoom_out_btn.setToolTip("Decrease vertical waveform amplitude zoom")
        vzoom_out_btn.clicked.connect(lambda: self.canvas.set_vertical_zoom(self.canvas.vzoom() / 1.4))

        self.vzoom_reset_btn = QPushButton("1.0×", top_bar)
        self.vzoom_reset_btn.setObjectName("vzoomReadout")
        self.vzoom_reset_btn.setFixedSize(38, 18)
        self.vzoom_reset_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.vzoom_reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.vzoom_reset_btn.setToolTip("Restore original 1.0× waveform height")
        self.vzoom_reset_btn.clicked.connect(self.reset_vertical_zoom)

        vzoom_in_btn = QPushButton("+", top_bar)
        vzoom_in_btn.setProperty("class", "zoomBtn")
        vzoom_in_btn.setFixedSize(22, 18)
        vzoom_in_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        vzoom_in_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        vzoom_in_btn.setToolTip("Increase vertical waveform amplitude zoom")
        vzoom_in_btn.clicked.connect(lambda: self.canvas.set_vertical_zoom(self.canvas.vzoom() * 1.4))

        vzoom_fit_btn = QPushButton("Fit", top_bar)
        vzoom_fit_btn.setProperty("class", "zoomBtn")
        vzoom_fit_btn.setFixedSize(28, 18)
        vzoom_fit_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        vzoom_fit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        vzoom_fit_btn.setToolTip("Auto-fit waveform height to loudest peak (click again to restore 1.0×)")
        vzoom_fit_btn.clicked.connect(self.fit_vertical_zoom)

        vzoom_1x_btn = QPushButton("1×", top_bar)
        vzoom_1x_btn.setProperty("class", "zoomBtn")
        vzoom_1x_btn.setFixedSize(24, 18)
        vzoom_1x_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        vzoom_1x_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        vzoom_1x_btn.setToolTip("Restore original 1.0× waveform height")
        vzoom_1x_btn.clicked.connect(self.reset_vertical_zoom)

        vzoom_grp = QHBoxLayout()
        vzoom_grp.setContentsMargins(0, 0, 0, 0)
        vzoom_grp.setSpacing(2)
        vzoom_grp.addWidget(vzoom_lbl)
        vzoom_grp.addSpacing(3)
        vzoom_grp.addWidget(vzoom_out_btn)
        vzoom_grp.addWidget(self.vzoom_reset_btn)
        vzoom_grp.addWidget(vzoom_in_btn)
        vzoom_grp.addWidget(vzoom_fit_btn)
        vzoom_grp.addWidget(vzoom_1x_btn)
        top_layout.addLayout(vzoom_grp)

        sep_v = QLabel("│", top_bar)
        sep_v.setStyleSheet("color: #36536e; background: transparent;")
        top_layout.addWidget(sep_v)

        hzoom_lbl = QLabel("H-ZOOM", top_bar)
        hzoom_lbl.setStyleSheet("color: #6e8fad; font-size: 9px; font-weight: 700; background: transparent;")

        zoom_out_btn = QPushButton("−", top_bar)
        zoom_out_btn.setProperty("class", "zoomBtn")
        zoom_out_btn.setFixedSize(22, 18)
        zoom_out_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        zoom_out_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        zoom_out_btn.setToolTip("Zoom out timeline")
        zoom_out_btn.clicked.connect(lambda: self.canvas.set_zoom(self.canvas.zoom() / 1.35))

        self.zoom_reset_btn = QPushButton("1.0×", top_bar)
        self.zoom_reset_btn.setObjectName("hzoomReadout")
        self.zoom_reset_btn.setFixedSize(38, 18)
        self.zoom_reset_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.zoom_reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.zoom_reset_btn.setToolTip("Reset timeline zoom to 1.0×")
        self.zoom_reset_btn.clicked.connect(self.reset_zoom)

        zoom_in_btn = QPushButton("+", top_bar)
        zoom_in_btn.setProperty("class", "zoomBtn")
        zoom_in_btn.setFixedSize(22, 18)
        zoom_in_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        zoom_in_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        zoom_in_btn.setToolTip("Zoom in timeline (or scroll wheel over waveforms)")
        zoom_in_btn.clicked.connect(lambda: self.canvas.set_zoom(self.canvas.zoom() * 1.35))

        zoom_fit_btn = QPushButton("Fit", top_bar)
        zoom_fit_btn.setProperty("class", "zoomBtn")
        zoom_fit_btn.setFixedSize(28, 18)
        zoom_fit_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        zoom_fit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        zoom_fit_btn.setToolTip("Fit entire session in timeline (1.0×)")
        zoom_fit_btn.clicked.connect(self.reset_zoom)

        hzoom_grp = QHBoxLayout()
        hzoom_grp.setContentsMargins(0, 0, 0, 0)
        hzoom_grp.setSpacing(2)
        hzoom_grp.addWidget(hzoom_lbl)
        hzoom_grp.addSpacing(3)
        hzoom_grp.addWidget(zoom_out_btn)
        hzoom_grp.addWidget(self.zoom_reset_btn)
        hzoom_grp.addWidget(zoom_in_btn)
        hzoom_grp.addWidget(zoom_fit_btn)
        top_layout.addLayout(hzoom_grp)

        sep = QLabel("│", top_bar)
        sep.setStyleSheet("color: #36536e; background: transparent;")
        top_layout.addWidget(sep)

        self.pos_lbl = QLabel("00:00", top_bar)
        self.pos_lbl.setFont(_mono_font(10, bold=True))
        self.pos_lbl.setStyleSheet("color: #7ef2b8; background: transparent;")

        slash_lbl = QLabel("/", top_bar)
        slash_lbl.setFont(_mono_font(10, bold=True))
        slash_lbl.setStyleSheet("color: #5c7b99; background: transparent;")

        self.dur_lbl = QLabel("00:00", top_bar)
        self.dur_lbl.setFont(_mono_font(10, bold=True))
        self.dur_lbl.setStyleSheet("color: #9cb8d1; background: transparent;")

        top_layout.addWidget(self.pos_lbl)
        top_layout.addWidget(slash_lbl)
        top_layout.addWidget(self.dur_lbl)
        layout.addWidget(top_bar)

        self.canvas = _TimelineCanvas(self)
        layout.addWidget(self.canvas, 1)

        self.hscroll = QScrollBar(Qt.Orientation.Horizontal, self)
        self.hscroll.setRange(0, 0)
        self.hscroll.setVisible(False)
        self.hscroll.valueChanged.connect(self._on_scrollbar_moved)
        layout.addWidget(self.hscroll)

        self._updating_scroll = False
        self.canvas.positionScrubbed.connect(self._on_scrub_pos)
        self.canvas.seekRequested.connect(self._on_seek_emit)
        self.canvas.zoomChanged.connect(self._sync_zoom_ui)
        self.canvas.vzoomChanged.connect(self._sync_vzoom_ui)
        self.canvas.detailRequested.connect(self.detailRequested.emit)
        self.canvas.fileDroppedOnChannel.connect(self.fileDroppedOnChannel.emit)

    def _apply_frame_theme(self, frame_bg, frame_bd, hdr_bg, hdr_bd, radius, btn_radius):
        inner_r = max(1, int(radius) - 1)
        self.setStyleSheet(
            f"""
            QFrame#timelineFrame {{
                background-color: {frame_bg};
                border: 1px solid {frame_bd};
                border-radius: {radius}px;
            }}
            QFrame#timelineHeader {{
                background-color: {hdr_bg};
                border-bottom: 1px solid {hdr_bd};
                border-top-left-radius: {inner_r}px;
                border-top-right-radius: {inner_r}px;
            }}
            QPushButton.zoomBtn {{
                background-color: #23384c;
                color: #dcecf9;
                border: 1px solid {frame_bd};
                border-radius: {btn_radius}px;
                font-size: 10px;
                font-weight: 700;
                padding: 0px 4px;
            }}
            QPushButton.zoomBtn:hover {{
                background-color: #304f6b;
                color: #ffffff;
            }}
            QPushButton.zoomBtn:pressed {{
                background-color: #162636;
            }}
            QPushButton#vzoomReadout {{
                background-color: #12202d;
                color: #8cf5c0;
                border: 1px solid #33506b;
                border-radius: {btn_radius}px;
                font-size: 10px;
                font-weight: 700;
                padding: 0px 4px;
            }}
            QPushButton#vzoomReadout:hover {{
                border-color: #48d18a;
            }}
            QPushButton#hzoomReadout {{
                background-color: #12202d;
                color: #9bd2ff;
                border: 1px solid #33506b;
                border-radius: {btn_radius}px;
                font-size: 10px;
                font-weight: 700;
                padding: 0px 4px;
            }}
            QPushButton#hzoomReadout:hover {{
                border-color: #63b3ed;
            }}
            QScrollBar:horizontal {{
                background: #101b26;
                height: 10px;
                margin: 0px;
                border-bottom-left-radius: {inner_r}px;
                border-bottom-right-radius: {inner_r}px;
            }}
            QScrollBar::handle:horizontal {{
                background: #365673;
                min-width: 28px;
                border-radius: {btn_radius}px;
            }}
            QScrollBar::handle:horizontal:hover {{
                background: #4d789e;
            }}
            QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
                width: 0px;
            }}
            """
        )

    @staticmethod
    def _derive_track_theme(hex_color):
        c = QColor(hex_color)
        if not c.isValid():
            return _TimelineCanvas.TRACK_THEMES[0]
        h = c.hslHue()
        s = c.hslSaturation()
        clip_bg = QColor.fromHsl(h, min(255, max(40, int(s * 0.55))), 38)
        hdr_bg = QColor.fromHsl(h, min(255, max(50, int(s * 0.65))), 56)
        peak_fill = QColor.fromHsl(h, min(255, max(80, int(s * 0.80))), 122)
        rms_fill = QColor.fromHsl(h, min(255, max(90, s)), 186)
        return (c.name(), clip_bg.name(), hdr_bg.name(), peak_fill.name(), rms_fill.name())

    def set_track_name(self, channel_idx, name):
        if 0 <= channel_idx < 4:
            clean = str(name or "").strip()
            default_full = f"Channel {channel_idx + 1}"
            display = f"CH {channel_idx + 1}" if (not clean or clean.lower() == default_full.lower()) else clean
            if self._track_names[channel_idx] != display:
                self._track_names[channel_idx] = display
                self.invalidate_cache()

    def set_track_color(self, channel_idx, hex_color):
        if 0 <= channel_idx < 4:
            new_theme = self._derive_track_theme(hex_color)
            if self._track_themes[channel_idx] != new_theme:
                self._track_themes[channel_idx] = new_theme
                self.invalidate_cache()

    def set_theme(self, theme):
        self._apply_frame_theme(
            frame_bg=theme.get("tl_frame_bg", "#182836"),
            frame_bd=theme.get("tl_frame_border", "#3c5c78"),
            hdr_bg=theme.get("tl_hdr_bg", "#1b2d3e"),
            hdr_bd=theme.get("tl_hdr_border", "#2b455e"),
            radius=int(theme.get("card_radius", 6)),
            btn_radius=int(theme.get("btn_radius", 3)),
        )
        self.canvas.set_theme(theme)

    def _set_pos_text(self, pos_sec):
        txt = format_timecode(pos_sec)
        if txt != self._last_pos_text:
            self._last_pos_text = txt
            self.pos_lbl.setText(txt)

    def _set_dur_text(self, dur_sec):
        txt = format_timecode(dur_sec)
        if txt != self._last_dur_text:
            self._last_dur_text = txt
            self.dur_lbl.setText(txt)

    def _on_scrub_pos(self, pos_sec):
        self._set_pos_text(pos_sec)

    def _on_seek_emit(self, pos_sec):
        if self._on_seek is not None:
            self._on_seek(pos_sec)

    def _sync_zoom_ui(self, zoom_val):
        self.zoom_reset_btn.setText(f"{zoom_val:.1f}×" if zoom_val < 10.0 else f"{int(round(zoom_val))}×")
        self._updating_scroll = True
        if zoom_val <= 1.001:
            self.hscroll.setVisible(False)
            self.hscroll.setRange(0, 0)
        else:
            scale = 10000.0
            page = max(10, int(round(scale / zoom_val)))
            max_val = max(0, int(scale) - page)
            self.hscroll.setVisible(True)
            self.hscroll.setPageStep(page)
            self.hscroll.setRange(0, max_val)
            self.hscroll.setValue(int(round(self.canvas.scroll_frac() * scale)))
        self._updating_scroll = False

    def _on_scrollbar_moved(self, val):
        if self._updating_scroll:
            return
        self.canvas.set_scroll_frac(val / 10000.0)

    def reset_zoom(self):
        self.canvas.set_zoom(1.0)
        self.canvas.set_scroll_frac(0.0)
        self._sync_zoom_ui(1.0)

    def _sync_vzoom_ui(self, vzoom_val):
        self.vzoom_reset_btn.setText(f"{vzoom_val:.1f}×" if vzoom_val < 10.0 else f"{vzoom_val:.0f}×")

    def fit_vertical_zoom(self):
        self.canvas.fit_vertical_zoom()

    def reset_vertical_zoom(self):
        self.canvas.set_vertical_zoom(1.0)
        self._sync_vzoom_ui(1.0)

    # ---- Public API ----

    def set_track_waveform(self, channel_idx, peaks, duration_sec, label=""):
        if 0 <= channel_idx < 4:
            self.canvas._tracks[channel_idx] = (list(peaks), float(duration_sec), label)
            self.canvas._track_details[channel_idx] = None
            self.canvas.invalidate_cache()
            self.canvas._schedule_detail_refresh()

    def set_track_detail(self, channel_idx, detail_bins, start_sec, end_sec):
        """Apply high-resolution zoomed waveform slice for the visible window."""
        if 0 <= channel_idx < 4 and self.canvas._tracks[channel_idx] is not None:
            self.canvas._track_details[channel_idx] = (list(detail_bins), float(start_sec), float(end_sec))
            self.canvas.invalidate_cache()

    def clear_track(self, channel_idx):
        if 0 <= channel_idx < 4:
            self.canvas._tracks[channel_idx] = None
            self.canvas._track_details[channel_idx] = None
            self.canvas.invalidate_cache()

    def set_audible_flags(self, audible_flags):
        new_flags = [bool(f) for f in audible_flags[:4]]
        if new_flags != self.canvas._audible:
            self.canvas._audible = new_flags
            self.canvas.invalidate_cache()

    def set_track_name(self, channel_idx, name):
        self.canvas.set_track_name(channel_idx, name)

    def set_track_color(self, channel_idx, hex_color):
        self.canvas.set_track_color(channel_idx, hex_color)

    def set_duration(self, duration_sec):
        old_dur = self.canvas._duration
        self.canvas._duration = max(0.0, float(duration_sec))
        if self.canvas._duration <= 0.0 and self.canvas.zoom() > 1.001:
            self.reset_zoom()
        elif abs(self.canvas._duration - old_dur) > 1e-6 and self.canvas.zoom() > 1.001:
            self.canvas._track_details = [None, None, None, None]
            self.canvas._schedule_detail_refresh()
        if self.canvas._position > self.canvas._duration and not self.canvas._rec_active:
            self.canvas._position = self.canvas._duration
        self._set_dur_text(self.canvas._duration)
        self.canvas.invalidate_cache()

    def set_position(self, pos_sec):
        if self.canvas._dragging:
            return
        eff = self.canvas._effective_duration()
        self.canvas._position = max(0.0, min(eff, float(pos_sec))) if eff > 0.0 else 0.0
        self._set_pos_text(self.canvas._position)
        self.canvas.ensure_playhead_visible()
        self.canvas._update_playhead_region()

    def update_live_recording(self, active, armed_indices=(), peaks=(), elapsed_sec=0.0):
        was_active = self.canvas._rec_active
        self.canvas._rec_active = bool(active)
        if active:
            self.canvas._dragging = False
        self.canvas._rec_armed = list(armed_indices) if active else []
        self.canvas._rec_peaks = list(peaks) if active else []
        self.canvas._rec_elapsed = float(elapsed_sec) if active else 0.0

        if active:
            self.canvas._position = self.canvas._rec_elapsed
            eff_dur = self.canvas._effective_duration()
            self._set_pos_text(self.canvas._position)
            self._set_dur_text(eff_dur)
            self.canvas.ensure_playhead_visible()
            if not was_active or abs(eff_dur - self._rec_view_dur) > 0.5:
                self._rec_view_dur = eff_dur
                self.canvas.invalidate_cache()
            else:
                self.canvas.update()
        else:
            self._rec_view_dur = 0.0
            self._set_dur_text(self.canvas._duration)
            if was_active:
                self.canvas.invalidate_cache()

