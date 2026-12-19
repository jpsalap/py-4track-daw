"""Headless Mini-DAW project data model (zero Qt dependencies)."""
from dataclasses import dataclass, field
import math
from typing import Any, Dict, List, Optional

from engine.channel import DEFAULT_TRACK_COLORS, MIN_FADER_DB, db_to_linear

PROJECT_FORMAT_VERSION = 1
PROJECT_EXTENSION = ".mdaw"

DEFAULT_TRACK_NAMES = ("Channel 1", "Channel 2", "Channel 3", "Channel 4")

TRACK_COLOR_PALETTE = (
    ("Sky Blue", "#4da3ff"),
    ("Emerald", "#48d18a"),
    ("Amber Gold", "#f5c542"),
    ("Violet", "#a375ff"),
    ("Coral Red", "#f25f5c"),
    ("Cyan", "#38d9e8"),
    ("Rose Pink", "#f472b6"),
    ("Tangerine", "#fb923c"),
)

EFFECT_ORDER = ("compressor", "chorus", "tremolo", "delay")


def linear_to_db(gain):
    """Convert linear amplitude gain back to DAW fader dB (clamped to [MIN_FADER_DB, +6.0])."""
    try:
        val = float(gain)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(val) or val <= 0.0:
        return MIN_FADER_DB
    db = 20.0 * math.log10(val)
    return max(MIN_FADER_DB, min(6.0, db))


def is_valid_hex_color(value):
    if not isinstance(value, str):
        return False
    s = value.strip()
    if len(s) != 7 or not s.startswith("#"):
        return False
    try:
        int(s[1:], 16)
        return True
    except ValueError:
        return False


def get_effect_params_dict(effect_type, processor):
    """Extract a JSON-friendly named parameter dict from a live DSP effect processor."""
    if effect_type == "compressor":
        thresh, ratio, attack, release, makeup = processor.get_params()
        return {
            "threshold_db": float(thresh),
            "ratio": float(ratio),
            "attack_ms": float(attack),
            "release_ms": float(release),
            "makeup_db": float(makeup),
        }
    if effect_type == "chorus":
        rate, depth_ms, base_delay_ms, mix = processor.get_params()
        return {
            "rate": float(rate),
            "depth_ms": float(depth_ms),
            "base_delay_ms": float(base_delay_ms),
            "mix": float(mix),
        }
    if effect_type == "tremolo":
        rate, depth = processor.get_params()
        return {
            "rate": float(rate),
            "depth": float(depth),
        }
    if effect_type == "delay":
        delay_ms, feedback, mix = processor.get_params()
        return {
            "delay_ms": float(delay_ms),
            "feedback": float(feedback),
            "mix": float(mix),
        }
    raise ValueError(f"Unknown effect type: {effect_type!r}")


def apply_effect_params_dict(effect_type, processor, params):
    """Apply a named parameter dict onto a live DSP effect processor safely."""
    if not isinstance(params, dict):
        return
    if effect_type == "compressor":
        processor.set_params(
            threshold_db=params.get("threshold_db"),
            ratio=params.get("ratio"),
            attack_ms=params.get("attack_ms"),
            release_ms=params.get("release_ms"),
            makeup_db=params.get("makeup_db"),
        )
    elif effect_type == "chorus":
        processor.set_params(
            rate=params.get("rate"),
            depth_ms=params.get("depth_ms"),
            base_delay_ms=params.get("base_delay_ms"),
            mix=params.get("mix"),
        )
    elif effect_type == "tremolo":
        processor.set_params(
            rate=params.get("rate"),
            depth=params.get("depth"),
        )
    elif effect_type == "delay":
        processor.set_params(
            delay_ms=params.get("delay_ms"),
            feedback=params.get("feedback"),
            mix=params.get("mix"),
        )


@dataclass
class EffectState:
    type: str
    enabled: bool = False
    params: Dict[str, float] = field(default_factory=dict)


@dataclass
class TrackModel:
    id: int
    name: str
    color: str
    source: Optional[str] = None
    source_abs: Optional[str] = None
    gain_db: float = 0.0
    pan: float = 0.5
    mute: bool = False
    solo: bool = False
    polarity_invert: bool = False
    rec_armed: bool = False
    effects: List[EffectState] = field(default_factory=list)


@dataclass
class MasterModel:
    gain_db: float = 0.0
    limiter_enabled: bool = False
    limiter_ceiling_db: float = -0.3
    limiter_release_ms: float = 60.0


@dataclass
class TimelineModel:
    playhead_sec: float = 0.0


@dataclass
class ExportPrefsModel:
    mix_name: str = ""
    bounce_bitdepth: int = 16
    bounce_sample_format: str = "pcm"
    bounce_dither: bool = True
    rec_bitdepth: int = 16
    rec_sample_format: str = "pcm"


@dataclass
class ProjectModel:
    format_version: int = PROJECT_FORMAT_VERSION
    name: str = "Untitled"
    sample_rate: int = 44100
    tempo: float = 120.0
    tracks: List[TrackModel] = field(default_factory=list)
    master: MasterModel = field(default_factory=MasterModel)
    timeline: TimelineModel = field(default_factory=TimelineModel)
    export: ExportPrefsModel = field(default_factory=ExportPrefsModel)

    @classmethod
    def create_default(cls, name="Untitled", num_tracks=4, sample_rate=44100, tempo=120.0):
        tracks = []
        for idx in range(num_tracks):
            t_id = idx + 1
            tracks.append(
                TrackModel(
                    id=t_id,
                    name=f"Channel {t_id}",
                    color=DEFAULT_TRACK_COLORS[idx % len(DEFAULT_TRACK_COLORS)],
                    effects=[EffectState(type=fx, enabled=False, params={}) for fx in EFFECT_ORDER],
                )
            )
        return cls(
            format_version=PROJECT_FORMAT_VERSION,
            name=str(name or "Untitled"),
            sample_rate=int(sample_rate),
            tempo=float(tempo),
            tracks=tracks,
            master=MasterModel(),
            timeline=TimelineModel(),
            export=ExportPrefsModel(),
        )


def capture_project_from_engine(
    channel_states,
    master_volume=1.0,
    master_limiter_enabled=False,
    master_limiter=None,
    playhead_sec=0.0,
    sample_rate=44100,
    tempo=120.0,
    name="Untitled",
    mix_name="",
    bounce_bitdepth=16,
    bounce_sample_format="pcm",
    bounce_dither=True,
    rec_bitdepth=16,
    rec_sample_format="pcm",
):
    """Build a ProjectModel snapshot from live engine ChannelState & master objects."""
    tracks = []
    for idx, ch in enumerate(channel_states):
        snap = ch.snapshot()
        fx_list = []
        for fx_key in EFFECT_ORDER:
            proc = ch.get_processor(fx_key)
            enabled = bool(getattr(snap, f"{fx_key}_enabled", False))
            fx_list.append(
                EffectState(
                    type=fx_key,
                    enabled=enabled,
                    params=get_effect_params_dict(fx_key, proc),
                )
            )
        src_path = snap.filepath
        tracks.append(
            TrackModel(
                id=idx + 1,
                name=ch.get_name(),
                color=ch.get_color(),
                source=src_path,
                source_abs=src_path,
                gain_db=round(linear_to_db(snap.volume), 3),
                pan=round(float(snap.pan), 4),
                mute=bool(snap.mute),
                solo=bool(snap.solo),
                polarity_invert=bool(snap.polarity_invert),
                rec_armed=bool(snap.rec_armed),
                effects=fx_list,
            )
        )

    ceiling_db = -0.3
    release_ms = 60.0
    if master_limiter is not None:
        ceiling_db, release_ms = master_limiter.get_params()

    return ProjectModel(
        format_version=PROJECT_FORMAT_VERSION,
        name=str(name or "Untitled"),
        sample_rate=int(sample_rate),
        tempo=float(tempo),
        tracks=tracks,
        master=MasterModel(
            gain_db=round(linear_to_db(master_volume), 3),
            limiter_enabled=bool(master_limiter_enabled),
            limiter_ceiling_db=float(ceiling_db),
            limiter_release_ms=float(release_ms),
        ),
        timeline=TimelineModel(playhead_sec=max(0.0, float(playhead_sec))),
        export=ExportPrefsModel(
            mix_name=str(mix_name or ""),
            bounce_bitdepth=int(bounce_bitdepth),
            bounce_sample_format="float" if bounce_sample_format == "float" else "pcm",
            bounce_dither=bool(bounce_dither),
            rec_bitdepth=int(rec_bitdepth),
            rec_sample_format="float" if rec_sample_format == "float" else "pcm",
        ),
    )


def apply_project_to_engine(project, channel_states, master_limiter=None, resolved_paths=None):
    """Apply a ProjectModel onto live ChannelState instances and MasterLimiterProcessor.

    Returns ``(master_gain_linear, master_limiter_enabled)``.
    """
    n_ch = len(channel_states)
    for idx in range(n_ch):
        ch = channel_states[idx]
        if idx < len(project.tracks):
            tr = project.tracks[idx]
        else:
            tr = TrackModel(
                id=idx + 1,
                name=f"Channel {idx + 1}",
                color=DEFAULT_TRACK_COLORS[idx % len(DEFAULT_TRACK_COLORS)],
            )

        ch.set_name(tr.name)
        ch.set_color(tr.color)
        ch.set_volume_db(tr.gain_db)
        ch.set_pan(tr.pan)
        ch.set_mute(tr.mute)
        ch.set_solo(tr.solo)
        ch.set_polarity_invert(tr.polarity_invert)
        ch.set_rec_armed(tr.rec_armed)

        if resolved_paths is not None and idx in resolved_paths:
            ch.set_filepath(resolved_paths[idx])
        else:
            ch.set_filepath(tr.source)

        # Reset all effects to defaults first, then apply saved entries
        fx_by_type = {fx.type: fx for fx in tr.effects}
        for fx_key in EFFECT_ORDER:
            proc = ch.get_processor(fx_key)
            if hasattr(proc, "reset_defaults"):
                proc.reset_defaults()
            proc.reset()
            fx_state = fx_by_type.get(fx_key)
            if fx_state is not None:
                apply_effect_params_dict(fx_key, proc, fx_state.params)
                ch.set_effect_enabled(fx_key, bool(fx_state.enabled))
            else:
                ch.set_effect_enabled(fx_key, False)

    if master_limiter is not None:
        master_limiter.set_params(
            ceiling_db=project.master.limiter_ceiling_db,
            release_ms=project.master.limiter_release_ms,
        )
        master_limiter.reset()

    return db_to_linear(project.master.gain_db), bool(project.master.limiter_enabled)
