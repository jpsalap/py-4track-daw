"""Thread-safe mixer channel state and atomic snapshots."""
import threading
from collections import namedtuple

from Chorus import ChorusProcessor
from Compressor import CompressorProcessor
from Delay import DelayProcessor
from Tremolo import TremoloProcessor

MIN_FADER_DB = -60.0
DEFAULT_TRACK_COLORS = ("#4da3ff", "#48d18a", "#f5c542", "#a375ff")


def db_to_linear(db):
    """Convert a DAW fader value in dB to linear amplitude gain (-60 dB = -inf / silence)."""
    val = float(db)
    if val <= MIN_FADER_DB:
        return 0.0
    return 10.0 ** (val / 20.0)


ChannelSnapshot = namedtuple(
    "ChannelSnapshot",
    [
        "index",
        "filepath",
        "volume",
        "pan",
        "mute",
        "solo",
        "polarity_invert",
        "rec_armed",
        "delay_enabled",
        "tremolo_enabled",
        "chorus_enabled",
        "compressor_enabled",
        "delay",
        "tremolo",
        "chorus",
        "compressor",
    ],
)


class ChannelState:
    """Thread-safe state container for a single mixer channel."""

    _VALID_EFFECTS = ("delay", "tremolo", "chorus", "compressor")

    def __init__(self, index):
        self.index = index
        self._lock = threading.Lock()
        self._name = f"Channel {index}"
        self._color = DEFAULT_TRACK_COLORS[(max(1, int(index)) - 1) % len(DEFAULT_TRACK_COLORS)]
        self._filepath = None
        self._volume = 1.0  # 0.0 dB unity gain
        self._pan = 0.5
        self._mute = False
        self._solo = False
        self._polarity_invert = False
        self._rec_armed = False
        self._delay_enabled = False
        self._tremolo_enabled = False
        self._chorus_enabled = False
        self._compressor_enabled = False

        # Independent DSP processors per channel
        self.delay = DelayProcessor()
        self.tremolo = TremoloProcessor()
        self.chorus = ChorusProcessor()
        self.compressor = CompressorProcessor()

    def set_name(self, name):
        clean = str(name or "").strip()
        if not clean:
            clean = f"Channel {self.index}"
        with self._lock:
            self._name = clean

    def get_name(self):
        with self._lock:
            return self._name

    def set_color(self, color_hex):
        val = str(color_hex or "").strip()
        if len(val) == 7 and val.startswith("#"):
            try:
                int(val[1:], 16)
            except ValueError:
                return
            with self._lock:
                self._color = val.lower()

    def get_color(self):
        with self._lock:
            return self._color

    def set_filepath(self, path):
        with self._lock:
            self._filepath = path

    def get_filepath(self):
        with self._lock:
            return self._filepath

    def set_volume(self, value):
        with self._lock:
            self._volume = max(0.0, min(4.0, float(value)))

    def set_volume_db(self, db):
        self.set_volume(db_to_linear(db))

    def set_pan(self, value):
        with self._lock:
            self._pan = max(0.0, min(1.0, float(value)))

    def set_mute(self, enabled):
        with self._lock:
            self._mute = bool(enabled)

    def set_solo(self, enabled):
        with self._lock:
            self._solo = bool(enabled)

    def set_polarity_invert(self, enabled):
        with self._lock:
            self._polarity_invert = bool(enabled)

    def set_rec_armed(self, enabled):
        with self._lock:
            self._rec_armed = bool(enabled)

    def set_effect_enabled(self, effect_name, enabled):
        if effect_name not in self._VALID_EFFECTS:
            raise ValueError(f"Unknown effect: {effect_name!r}")
        with self._lock:
            setattr(self, f"_{effect_name}_enabled", bool(enabled))

    def get_processor(self, effect_name):
        if effect_name not in self._VALID_EFFECTS:
            raise ValueError(f"Unknown effect: {effect_name!r}")
        return getattr(self, effect_name)

    def reset_effects(self):
        self.delay.reset()
        self.tremolo.reset()
        self.chorus.reset()
        self.compressor.reset()

    def clone_processors_for_offline(self):
        return (
            self.compressor.clone_for_offline(),
            self.chorus.clone_for_offline(),
            self.tremolo.clone_for_offline(),
            self.delay.clone_for_offline(),
        )

    def snapshot(self):
        with self._lock:
            return ChannelSnapshot(
                index=self.index,
                filepath=self._filepath,
                volume=self._volume,
                pan=self._pan,
                mute=self._mute,
                solo=self._solo,
                polarity_invert=self._polarity_invert,
                rec_armed=self._rec_armed,
                delay_enabled=self._delay_enabled,
                tremolo_enabled=self._tremolo_enabled,
                chorus_enabled=self._chorus_enabled,
                compressor_enabled=self._compressor_enabled,
                delay=self.delay,
                tremolo=self.tremolo,
                chorus=self.chorus,
                compressor=self.compressor,
            )
