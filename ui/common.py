"""Shared formatting, font, and drag-and-drop helpers for Mini-DAW Qt 6 widgets."""
import math
import os

from PySide6.QtGui import QFont

MIN_FADER_DB = -60.0
MAX_FADER_DB = 6.0


def format_timecode(seconds):
    """Format seconds as MM:SS."""
    sec_int = max(0, int(seconds))
    mins, secs = divmod(sec_int, 60)
    return f"{mins:02d}:{secs:02d}"


def format_ruler_time(seconds, step_sec):
    """Format timeline ruler label, adapting precision from whole seconds down to 10 ms when zoomed in."""
    sec = max(0.0, float(seconds))
    if step_sec < 0.1:
        mins = int(sec // 60)
        rem = sec - mins * 60
        return f"{mins:02d}:{rem:05.2f}"
    if step_sec < 1.0:
        mins = int(sec // 60)
        rem = sec - mins * 60
        return f"{mins:02d}:{rem:04.1f}"
    return format_timecode(sec)


def format_peak_db(linear_peak):
    """Format a linear sample peak as dBFS (e.g. '-11.3 dB', '+0.1 dB', '-∞ dB')."""
    val = float(linear_peak)
    if val <= 1e-4:
        return "-∞ dB"
    db = 20.0 * math.log10(val)
    if db <= -60.0:
        return "-∞ dB"
    if db >= 0.0:
        return f"+{db:.1f} dB" if db >= 0.05 else "0.0 dB"
    return f"{db:.1f} dB"


def _mono_font(size=9, bold=True):
    f = QFont("Menlo", size)
    f.setStyleHint(QFont.StyleHint.Monospace)
    f.setBold(bold)
    return f


def _extract_dropped_wav(mime_data):
    """Return the first local .wav file path from a QMimeData drop payload, or None."""
    if not mime_data.hasUrls():
        return None
    for url in mime_data.urls():
        if url.isLocalFile():
            path = url.toLocalFile()
            if path.lower().endswith(".wav") and os.path.isfile(path):
                return path
    return None

