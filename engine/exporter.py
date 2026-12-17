"""Atomic offline multitrack WAV bounce engine."""
import ctypes
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

try:
    import dsp_accel as _dsp
except Exception:
    _dsp = None

from engine.mixer import mix_stereo_chunk
from engine.resampler import StreamingWavReader
from engine.tails import _audible_tail_indices, _estimate_effect_tail_frames
from wav_io import open_wav_read, open_wav_write


def render_offline_bounce(
    channel_states,
    out_path,
    master_gain=1.0,
    bit_depth=16,
    sample_format="pcm",
    use_dither=True,
    master_limiter=None,
    default_rate=44100,
    stop_event=None,
    on_progress=None,
):
    """Render an offline stereo mix atomically via temp file + os.replace().

    Pre-existing files at ``out_path`` are never modified or deleted if the bounce is
    cancelled or encounters an error.
    """
    wav_handles = [None] * len(channel_states)
    readers = [None] * len(channel_states)
    use_c = _dsp is not None and _dsp.AVAILABLE
    use_np = (not use_c) and (_dsp is not None and _dsp.USE_NUMPY)
    chunk_size = 65536 if (use_c or use_np) else 4096
    tail_step = 4096

    sample_format = "float" if sample_format == "float" else "pcm"
    if sample_format == "float":
        bit_depth = 32
    else:
        bit_depth = int(bit_depth)
        if bit_depth not in (16, 24, 32):
            bit_depth = 16
    sampwidth = bit_depth // 8
    use_dither = (sample_format == "pcm") and bool(use_dither) and (bit_depth < 32)
    dither_rng = ctypes.c_uint64(
        (time.time_ns() ^ 0xA0761D6478BD642F) & 0xFFFFFFFFFFFFFFFF or 1
    )

    tmp_path = None
    try:
        offline_limiter = master_limiter.clone_for_offline() if master_limiter is not None else None
        session_rate = None
        snapshots = [ch.snapshot() for ch in channel_states]
        offline_procs = [ch.clone_processors_for_offline() for ch in channel_states]
        frozen_master_gain = float(master_gain)

        out_real = os.path.realpath(out_path)
        for idx, snap in enumerate(snapshots):
            if snap.filepath:
                if os.path.realpath(snap.filepath) == out_real:
                    raise ValueError(
                        "Cannot overwrite a WAV file that is currently loaded in a channel."
                    )
                wf = open_wav_read(snap.filepath)
                wav_handles[idx] = wf
                fr = wf.getframerate()
                if fr > 0 and (session_rate is None or fr > session_rate):
                    session_rate = fr

        if session_rate is None:
            session_rate = int(default_rate)

        for idx, wf in enumerate(wav_handles):
            if wf is not None:
                readers[idx] = StreamingWavReader(wf, session_rate)

        total_frames = 0
        for wf in wav_handles:
            if wf is None:
                continue
            fr = max(1, wf.getframerate())
            scaled = int(round(wf.getnframes() * (session_rate / float(fr))))
            if scaled > total_frames:
                total_frames = scaled

        tail_indices_init = _audible_tail_indices(snapshots, frozen_master_gain)
        if tail_indices_init:
            est_cycle_frames, _est_max_tail = _estimate_effect_tail_frames(
                tail_indices_init,
                snapshots,
                session_rate,
                tail_step,
                offline_procs=offline_procs,
            )
            total_frames += est_cycle_frames
        total_frames = max(1, total_frames)

        frames_written = 0
        last_prog_time = 0.0
        last_prog_pct = -1
        tail_frames_remaining = 0
        silence_cycle_frames = 0
        consecutive_silent_frames = 0
        in_tail = False
        tail_peaks = [0.0, 0.0]
        frame_bytes = 2 * sampwidth
        out_fmt_arg = "float32" if sample_format == "float" else "pcm"

        out_dir = os.path.dirname(os.path.abspath(out_path)) or "."
        os.makedirs(out_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=".minidaw_bounce_", suffix=".tmp.wav", dir=out_dir
        )
        os.close(fd)

        cancelled = False
        fx_pool = (
            ThreadPoolExecutor(max_workers=4, thread_name_prefix="BounceFX")
            if (use_c or use_np)
            else None
        )
        try:
            with open_wav_write(
                tmp_path, 2, int(session_rate), bit_depth=bit_depth, sample_format=sample_format
            ) as bounce_wf:
                while True:
                    if stop_event is not None and stop_event.is_set():
                        cancelled = True
                        break
                    chunks = [[] for _ in range(len(channel_states))]
                    any_data = False

                    for idx, rdr in enumerate(readers):
                        if rdr is None:
                            continue
                        mono = rdr.read(chunk_size)
                        if len(mono) == 0:
                            continue
                        any_data = True
                        chunks[idx] = mono

                    if not any_data:
                        if not in_tail:
                            if not tail_indices_init:
                                break
                            silence_cycle_frames, tail_frames_remaining = _estimate_effect_tail_frames(
                                tail_indices_init,
                                snapshots,
                                session_rate,
                                tail_step,
                                offline_procs=offline_procs,
                            )
                            if tail_frames_remaining <= 0:
                                break
                            in_tail = True
                            consecutive_silent_frames = 0
                        if tail_frames_remaining <= 0:
                            break
                        tail_chunk_len = min(tail_step, tail_frames_remaining)
                        tail_frames_remaining -= tail_chunk_len
                        if use_c:
                            zero_chunk = _dsp.alloc_f64(tail_chunk_len)
                        elif use_np:
                            zero_chunk = _dsp.alloc_np_f64(tail_chunk_len)
                        else:
                            zero_chunk = [0.0] * tail_chunk_len
                        for idx in tail_indices_init:
                            chunks[idx] = zero_chunk

                    pcm_bytes = mix_stereo_chunk(
                        chunks,
                        snapshots,
                        session_rate,
                        offline_processors=offline_procs,
                        master_gain=frozen_master_gain,
                        out_master_peaks=tail_peaks if in_tail else None,
                        fx_executor=fx_pool,
                        out_bit_depth=bit_depth,
                        dither_tpdf=use_dither,
                        dither_rng=dither_rng,
                        master_limiter=offline_limiter,
                        out_format=out_fmt_arg,
                        clamp_float=False,
                    )
                    if pcm_bytes:
                        block_frames = len(pcm_bytes) // frame_bytes
                        bounce_wf.writeframes(pcm_bytes)
                        frames_written += block_frames

                        if in_tail:
                            if max(tail_peaks[0], tail_peaks[1]) < 1.2e-4:
                                consecutive_silent_frames += block_frames
                                if consecutive_silent_frames >= silence_cycle_frames:
                                    break
                            else:
                                consecutive_silent_frames = 0

                        if on_progress is not None:
                            now = time.monotonic()
                            frac = min(0.99, frames_written / float(total_frames))
                            pct = int(frac * 100)
                            if (
                                pct - last_prog_pct >= 2 or now - last_prog_time >= 0.05
                            ) and pct != last_prog_pct:
                                last_prog_pct = pct
                                last_prog_time = now
                                on_progress(frac, pct)
        finally:
            if fx_pool is not None:
                fx_pool.shutdown(wait=True)

        if cancelled:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            return {
                "cancelled": True,
                "frames_written": 0,
                "session_rate": int(session_rate),
                "bit_depth": bit_depth,
                "sample_format": sample_format,
                "use_dither": use_dither,
            }

        os.replace(tmp_path, out_path)
        tmp_path = None
        return {
            "cancelled": False,
            "frames_written": frames_written,
            "session_rate": int(session_rate),
            "bit_depth": bit_depth,
            "sample_format": sample_format,
            "use_dither": use_dither,
        }
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise
    finally:
        for wf in wav_handles:
            if wf is not None:
                try:
                    wf.close()
                except Exception:
                    pass
