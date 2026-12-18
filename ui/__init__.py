"""Modular PySide6 custom DAW widgets for Mini-DAW."""
from ui.common import (
    MAX_FADER_DB,
    MIN_FADER_DB,
    _extract_dropped_wav,
    _mono_font,
    format_peak_db,
    format_ruler_time,
    format_timecode,
)
from ui.controls import (
    ChannelFileWell,
    InsertSlotWidget,
    TogglePadButton,
    TransportButton,
)
from ui.faders import (
    DawFader,
    FaderBadge,
    FaderWithScale,
    PanSlider,
)
from ui.meters import (
    ChannelMeter,
    MeterScaleTicks,
    PeakReadout,
)
from ui.timeline import (
    WaveformTimeline,
    _TimelineCanvas,
)

__all__ = [
    "ChannelFileWell",
    "ChannelMeter",
    "DawFader",
    "FaderBadge",
    "FaderWithScale",
    "InsertSlotWidget",
    "MAX_FADER_DB",
    "MIN_FADER_DB",
    "MeterScaleTicks",
    "PanSlider",
    "PeakReadout",
    "TogglePadButton",
    "TransportButton",
    "WaveformTimeline",
    "_TimelineCanvas",
    "_extract_dropped_wav",
    "_mono_font",
    "format_peak_db",
    "format_ruler_time",
    "format_timecode",
]
