"""Headless Mini-DAW audio engine package (zero Qt dependencies)."""
from engine.channel import ChannelSnapshot, ChannelState, db_to_linear
from engine.exporter import render_offline_bounce
from engine.mixer import mix_stereo_chunk
from engine.recorder import (
    RECOVERY_PREFIX,
    StreamingWavRecorder,
    find_recoverable_recordings,
    pack_recorded_mono,
    recover_recording_to_path,
)
from engine.resampler import (
    StreamingWavReader,
    decode_pcm_to_mono_float,
    extract_waveform_peaks,
    resample_linear,
)
from engine.tails import (
    _audible_tail_indices,
    _estimate_delay_tail_frames,
    _estimate_effect_tail_frames,
)

__all__ = [
    "ChannelSnapshot",
    "ChannelState",
    "RECOVERY_PREFIX",
    "StreamingWavReader",
    "StreamingWavRecorder",
    "_audible_tail_indices",
    "_estimate_delay_tail_frames",
    "_estimate_effect_tail_frames",
    "db_to_linear",
    "decode_pcm_to_mono_float",
    "extract_waveform_peaks",
    "find_recoverable_recordings",
    "mix_stereo_chunk",
    "pack_recorded_mono",
    "recover_recording_to_path",
    "render_offline_bounce",
    "resample_linear",
]
