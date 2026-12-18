"""Custom-painted insert slots, Solo/Mute/Phase/Rec pads, transport buttons, and file wells."""
import os

from PySide6.QtCore import QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ui.common import _extract_dropped_wav


class InsertSlotWidget(QWidget):
    """Custom-painted DAW insert slot: LED+name bypass toggle + ⚙ editor button (zero QSS churn)."""

    toggled = Signal(bool)
    editClicked = Signal()

    EDIT_W = 28

    def __init__(
        self,
        fx_label,
        active_bg,
        led_color,
        inactive_bg,
        hover_bg,
        parent=None,
    ):
        super().__init__(parent)
        self._label = fx_label
        self._active_bg = QColor(active_bg)
        self._led_color = QColor(led_color)
        self._inactive_bg = QColor(inactive_bg)
        self._hover_bg = QColor(hover_bg)
        self._dim_led = QColor("#4c6780")
        self._dim_border = QColor("#38546e")
        self._enabled = False
        self._hover_zone = None  # None | "toggle" | "edit"

        self._font = QFont("Helvetica", 10)
        self._font.setBold(True)
        self._gear_font = QFont("Helvetica", 12)

        self.setFixedHeight(26)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(f"Click name to bypass/enable {fx_label} · Click ⚙ to edit parameters")

    def is_enabled(self):
        return self._enabled

    def set_enabled(self, enabled):
        val = bool(enabled)
        if val != self._enabled:
            self._enabled = val
            self.update()

    def _zone_at(self, x):
        return "edit" if x >= (self.width() - self.EDIT_W) else "toggle"

    def mouseMoveEvent(self, event):
        zone = self._zone_at(event.position().x())
        if zone != self._hover_zone:
            self._hover_zone = zone
            self.update()

    def leaveEvent(self, _event):
        if self._hover_zone is not None:
            self._hover_zone = None
            self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            zone = self._zone_at(event.position().x())
            if zone == "edit":
                self.editClicked.emit()
            else:
                self._enabled = not self._enabled
                self.update()
                self.toggled.emit(self._enabled)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        self.mousePressEvent(event)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        w = float(self.width())
        h = float(self.height())
        sep_x = w - self.EDIT_W

        base_bg = self._active_bg if self._enabled else self._inactive_bg
        border_col = self._led_color if self._enabled else self._dim_border

        # Base rounded body
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(base_bg)
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), 4.0, 4.0)

        # Hover highlight on toggle or edit half
        if self._hover_zone == "toggle" and not self._enabled:
            p.setBrush(self._hover_bg)
            p.drawRoundedRect(QRectF(1.0, 1.0, sep_x - 1.0, h - 2.0), 3.0, 3.0)
        elif self._hover_zone == "edit":
            p.setBrush(self._hover_bg)
            p.drawRoundedRect(QRectF(sep_x, 1.0, self.EDIT_W - 1.0, h - 2.0), 3.0, 3.0)

        # Outer border & separator
        p.setPen(QPen(border_col, 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), 4.0, 4.0)
        p.drawLine(QPointF(sep_x, 3.0), QPointF(sep_x, h - 3.0))

        # Status LED dot
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._led_color if self._enabled else self._dim_led)
        p.drawEllipse(QPointF(11.0, h * 0.5), 3.2, 3.2)

        # Effect name
        p.setFont(self._font)
        p.setPen(QColor("#ffffff") if (self._enabled or self._hover_zone == "toggle") else QColor("#bfd4e8"))
        p.drawText(
            QRectF(20.0, 0.0, sep_x - 22.0, h),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            self._label,
        )

        # Gear icon
        p.setFont(self._gear_font)
        p.setPen(QColor("#ffffff") if (self._enabled or self._hover_zone == "edit") else QColor("#9cb8d1"))
        p.drawText(QRectF(sep_x, 0.0, self.EDIT_W, h), Qt.AlignmentFlag.AlignCenter, "⚙")


class TogglePadButton(QAbstractButton):
    """Custom-painted DAW toggle switch (Solo / Mute / Phase / Rec) — pixel-locked alignment, zero QSS churn."""

    def __init__(
        self,
        text,
        accent_color,
        off_bg,
        off_hover_bg,
        off_fg,
        off_border,
        on_bg,
        on_fg,
        on_border,
        parent=None,
    ):
        super().__init__(parent)
        self.setText(text)
        self._accent = QColor(accent_color)
        self._off_bg = QColor(off_bg)
        self._off_hover_bg = QColor(off_hover_bg)
        self._off_fg = QColor(off_fg)
        self._off_border = QColor(off_border)
        self._on_bg = QColor(on_bg)
        self._on_fg = QColor(on_fg)
        self._on_border = QColor(on_border)
        self._blink_lo_bg = QColor("#59222a")
        self._blink_lo_fg = QColor("#ffb3ba")
        self._flash_mode = None
        self._hovered = False

        self._font = QFont("Helvetica", 10)
        self._font.setBold(True)

        self.setCheckable(True)
        self.setFixedHeight(27)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggled.connect(self._on_toggled)

    def sizeHint(self):
        return QSize(72, 27)

    def _on_toggled(self, checked):
        if not checked:
            self._flash_mode = None
        self.update()

    def set_flash_mode(self, mode):
        if self._flash_mode != mode:
            self._flash_mode = mode
            self.update()

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        w = float(self.width())
        h = float(self.height())
        is_on = self.isChecked()

        if is_on and self._flash_mode == "blink_lo":
            bg = self._blink_lo_bg
            fg = self._blink_lo_fg
            border = self._accent
            stripe = self._accent
        elif is_on:
            bg = self._on_bg
            fg = self._on_fg
            border = self._on_border
            stripe = self._on_border
        else:
            bg = self._off_hover_bg if self._hovered else self._off_bg
            fg = QColor("#ffffff") if self._hovered else self._off_fg
            border = self._accent if self._hovered else self._off_border
            stripe = self._accent

        r = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(r, 4.0, 4.0)

        # Left color accent stripe
        p.setBrush(stripe)
        p.drawRoundedRect(QRectF(1.0, 1.0, 4.0, h - 2.0), 2.0, 2.0)

        # Crisp border
        p.setPen(QPen(border, 1.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(r, 4.0, 4.0)

        # Centered label
        p.setFont(self._font)
        p.setPen(fg)
        p.drawText(QRectF(5.0, 0.0, w - 6.0, h), Qt.AlignmentFlag.AlignCenter, self.text())


class TransportButton(QAbstractButton):
    """Crisp anti-aliased vector studio transport pad (Stop / Play / Pause / Rec) with active glow."""

    def __init__(
        self,
        kind,
        caption,
        icon_color,
        hover_icon_color,
        lit_bg=None,
        lit_border=None,
        lit_icon_color="#ffffff",
        parent=None,
    ):
        super().__init__(parent)
        self._kind = kind
        self._caption = caption
        self._icon_color = QColor(icon_color)
        self._hover_icon_color = QColor(hover_icon_color)
        self._lit_bg = QColor(lit_bg) if lit_bg else None
        self._lit_border = QColor(lit_border) if lit_border else None
        self._lit_icon_color = QColor(lit_icon_color)
        self._mode = "off"
        self._hovered = False
        self._idle_bg = QColor("#23384c")
        self._hover_bg = QColor("#2e4b66")
        self._idle_bd = QColor("#426382")
        self._radius = 6.0

        self._cap_font = QFont("Helvetica", 8)
        self._cap_font.setBold(True)

        self.setFixedSize(50, 48)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_theme(self, theme):
        self._idle_bg = QColor(theme.get("transport_bg", "#23384c"))
        self._hover_bg = QColor(theme.get("transport_hover", "#2e4b66"))
        self._idle_bd = QColor(theme.get("transport_border", "#426382"))
        self._radius = float(theme.get("transport_radius", 6.0))
        self.update()

    def sizeHint(self):
        return QSize(50, 48)

    def set_mode(self, mode):
        if self._mode != mode:
            self._mode = mode
            self.update()

    def set_lit(self, is_lit):
        self.set_mode("solid" if is_lit else "off")

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        w = float(self.width())
        h = float(self.height())
        pressed = self.isDown()
        mode = self._mode

        if pressed:
            bg = QColor("#162636")
            bd = QColor("#638db3")
            ic = self._lit_icon_color if mode in ("solid", "blink_hi") else self._hover_icon_color
            tx = QColor("#ffffff")
        elif mode in ("solid", "blink_hi") and self._lit_bg is not None:
            bg = self._lit_bg
            bd = self._lit_border or QColor("#638db3")
            ic = self._lit_icon_color
            tx = QColor("#ffffff")
        elif mode == "blink_lo":
            bg = QColor("#3d1c22")
            bd = QColor("#9e3843")
            ic = self._icon_color
            tx = QColor("#ff9ea6")
        elif self._hovered:
            bg = self._hover_bg
            bd = QColor("#638db3")
            ic = self._hover_icon_color
            tx = QColor("#f0f6fc")
        else:
            bg = self._idle_bg
            bd = self._idle_bd
            ic = self._icon_color
            tx = QColor("#b9d2e8")

        p.setPen(QPen(bd, 1.2))
        p.setBrush(bg)
        p.drawRoundedRect(QRectF(1.0, 1.0, w - 2.0, h - 2.0), self._radius, self._radius)

        cx = w * 0.5
        cy = 17.0
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(ic)

        if self._kind == "stop":
            p.drawRoundedRect(QRectF(cx - 6.0, cy - 6.0, 12.0, 12.0), 1.5, 1.5)
        elif self._kind == "play":
            tri = QPolygonF(
                [
                    QPointF(cx - 5.5, cy - 7.0),
                    QPointF(cx - 5.5, cy + 7.0),
                    QPointF(cx + 7.0, cy),
                ]
            )
            p.drawPolygon(tri)
        elif self._kind == "pause":
            p.drawRoundedRect(QRectF(cx - 6.0, cy - 6.5, 4.2, 13.0), 1.2, 1.2)
            p.drawRoundedRect(QRectF(cx + 1.8, cy - 6.5, 4.2, 13.0), 1.2, 1.2)
        else:  # "rec"
            p.drawEllipse(QPointF(cx, cy), 6.2, 6.2)

        p.setFont(self._cap_font)
        p.setPen(tx)
        p.drawText(QRectF(0.0, h - 18.0, w, 14.0), Qt.AlignmentFlag.AlignCenter, self._caption)


class _ElidingFileButton(QAbstractButton):
    """Lightweight clickable filename button that automatically elides text cleanly without left clipping."""

    def __init__(self, text="(click or drop .wav)", parent=None):
        super().__init__(parent)
        self._full_text = text
        self._hovered = False
        self._font = QFont("Helvetica", 10)
        self._font.setBold(True)
        self.setFixedHeight(22)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def setText(self, text):
        self._full_text = str(text)
        self.update()

    def text(self):
        return self._full_text

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = QRectF(0.0, 0.0, self.width(), self.height())
        if self._hovered:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#243a4f"))
            p.drawRoundedRect(r, 3.0, 3.0)
        p.setFont(self._font)
        fm = QFontMetrics(self._font)
        avail = max(12, self.width() - 8)
        elided = fm.elidedText(self._full_text, Qt.TextElideMode.ElideRight, avail)
        p.setPen(QColor("#ffffff") if self._hovered else QColor("#dcecf9"))
        p.drawText(QRectF(4.0, 0.0, avail, self.height()), Qt.AlignmentFlag.AlignCenter, elided)


class ChannelFileWell(QFrame):
    """Clickable + drag-and-drop WAV loader box with auto-eliding filename, format badge, and ✕ clear button."""

    loadClicked = Signal()
    clearClicked = Signal()
    fileDropped = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setObjectName("fileWell")
        self._drag_hover = False
        self._well_bg = "#182836"
        self._well_border = "#38546e"
        self._well_radius = 5

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 5, 6, 5)
        layout.setSpacing(2)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(4)

        self.file_btn = _ElidingFileButton("(click or drop .wav)", self)
        self.file_btn.setToolTip("Click to browse for a .wav file, or drag & drop one here")
        self.file_btn.clicked.connect(self.loadClicked.emit)

        self.clear_btn = QPushButton("✕", self)
        self.clear_btn.setObjectName("fileClearBtn")
        self.clear_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_btn.setFixedSize(22, 22)
        self.clear_btn.setToolTip("Clear loaded audio from this channel")
        self.clear_btn.clicked.connect(self.clearClicked.emit)

        top.addWidget(self.file_btn, 1)
        top.addWidget(self.clear_btn)
        layout.addLayout(top)

        self.meta_lbl = QLabel("—", self)
        self.meta_lbl.setObjectName("fileMetaLbl")
        self.meta_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.meta_lbl)

        self._apply_style()

    def set_file_text(self, text):
        self.file_btn.setText(text)

    def set_meta_text(self, text):
        self.meta_lbl.setText(text)

    def set_theme(self, theme):
        self._well_bg = theme.get("file_well_bg", "#182836")
        self._well_border = theme.get("file_well_border", "#38546e")
        self._well_radius = int(theme.get("ctrl_radius", 5))
        self._apply_style()

    def _apply_style(self):
        border = "#63b3ed" if self._drag_hover else self._well_border
        bg = "#1e354a" if self._drag_hover else self._well_bg
        self.setStyleSheet(
            f"""
            QFrame#fileWell {{
                background-color: {bg};
                border: 1px solid {border};
                border-radius: {self._well_radius}px;
            }}
            QPushButton#fileClearBtn {{
                background-color: #261d24;
                color: #b87c85;
                border: 1px solid #4a333b;
                border-radius: 3px;
                font-size: 10px;
                font-weight: 700;
                padding: 0px;
            }}
            QPushButton#fileClearBtn:hover {{
                background-color: #7a2a36;
                color: #ffffff;
                border-color: #ff858f;
            }}
            QLabel#fileMetaLbl {{
                color: #7cc0f7;
                font-size: 10px;
                background: transparent;
                border: none;
            }}
            """
        )

    def dragEnterEvent(self, event):
        if _extract_dropped_wav(event.mimeData()):
            self._drag_hover = True
            self._apply_style()
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, _event):
        self._drag_hover = False
        self._apply_style()

    def dropEvent(self, event):
        self._drag_hover = False
        self._apply_style()
        path = _extract_dropped_wav(event.mimeData())
        if path:
            self.fileDropped.emit(path)
            event.acceptProposedAction()
        else:
            event.ignore()

