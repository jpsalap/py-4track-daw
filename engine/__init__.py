"""Headless Mini-DAW audio engine package (zero Qt dependencies)."""
from engine.buffers import MixBufferPool
from engine.channel import ChannelSnapshot, ChannelState, db_to_linear
from engine.devices import (
    SUPPORTED_BUFFER_SIZES,
    list_audio_devices,
    open_input_stream,
    open_output_stream,
    open_overdub_output_stream,
)
from engine.exporter import render_offline_bounce
from engine.mixer import MixGainSmoother, mix_stereo_chunk
from engine.recorder import (
    RECOVERY_ARCHIVE_DIR,
    RECOVERY_PREFIX,
    StreamingWavRecorder,
    default_recovered_save_path,
    find_recoverable_recordings,
    is_reserved_recovery_filename,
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
from engine.transport import (
    OverdubMonitor,
    PrefetchChannelReaders,
    TailTracker,
    build_channel_readers,
    close_channel_handles,
    compute_input_meters,
    is_input_overflow_error,
    open_channel_handles,
    read_channel_chunks,
)

__all__ = [
    "ChannelSnapshot",
    "ChannelState",
    "MixBufferPool",
    "MixGainSmoother",
    "OverdubMonitor",
    "PrefetchChannelReaders",
    "RECOVERY_ARCHIVE_DIR",
    "RECOVERY_PREFIX",
    "SUPPORTED_BUFFER_SIZES",
    "StreamingWavReader",
    "StreamingWavRecorder",
    "TailTracker",
    "_audible_tail_indices",
    "_estimate_delay_tail_frames",
    "_estimate_effect_tail_frames",
    "build_channel_readers",
    "close_channel_handles",
    "compute_input_meters",
    "db_to_linear",
    "decode_pcm_to_mono_float",
    "default_recovered_save_path",
    "extract_waveform_peaks",
    "find_recoverable_recordings",
    "is_input_overflow_error",
    "is_reserved_recovery_filename",
    "list_audio_devices",
    "mix_stereo_chunk",
    "open_channel_handles",
    "open_input_stream",
    "open_output_stream",
    "open_overdub_output_stream",
    "pack_recorded_mono",
    "read_channel_chunks",
    "recover_recording_to_path",
    "render_offline_bounce",
    "resample_linear",
]
