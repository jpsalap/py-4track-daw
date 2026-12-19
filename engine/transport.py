"""Shared transport session utilities: channel readers, prefetching, unified tail tracking, and input metering."""
import array
import ctypes
import math
import queue
import threading

try:
    import dsp_accel as _dsp
except Exception:
    _dsp = None

from engine.buffers import MixBufferPool
from engine.mixer import MixGainSmoother, mix_stereo_chunk
from engine.resampler import StreamingWavReader
from engine.tails import _audible_tail_indices, _estimate_effect_tail_frames
from wav_io import open_wav_read

_SQRT2 = 1.4142135623730951
_SILENCE_PEAK_THRESHOLD = 1.2e-4


class TailTracker:
    """Unified Delay + Chorus tail ring-out tracker shared by playback, overdub, and bounce."""

    def __init__(self, silence_threshold=_SILENCE_PEAK_THRESHOLD):
        self._silence_threshold = float(silence_threshold)
        self.in_tail = False
        self.frames_remaining = 0
        self.silence_cycle_frames = 0
        self.consecutive_silent_frames = 0

    def reset(self):
        self.in_tail = False
        self.frames_remaining = 0
        self.silence_cycle_frames = 0
        self.consecutive_silent_frames = 0

    def begin(
        self,
        snapshots,
        session_rate,
        step_frames,
        master_gain=1.0,
        offline_procs=None,
        tail_indices=None,
    ):
        """Enter tail mode if any audible channel has Delay or Chorus enabled. Returns bool."""
        indices = (
            list(tail_indices)
            if tail_indices is not None
            else _audible_tail_indices(snapshots, master_gain)
        )
        if not indices:
            return False
        silence_cycle, max_tail = _estimate_effect_tail_frames(
            indices,
            snapshots,
            session_rate,
            step_frames,
            offline_procs=offline_procs,
        )
        if max_tail <= 0:
            return False
        self.in_tail = True
        self.silence_cycle_frames = silence_cycle
        self.frames_remaining = max_tail
        self.consecutive_silent_frames = 0
        return True

    def next_chunk_len(self, step_frames):
        """Return next tail chunk length (0 if max tail duration reached)."""
        if not self.in_tail or self.frames_remaining <= 0:
            return 0
        n = min(int(step_frames), self.frames_remaining)
        self.frames_remaining -= n
        return n

    def should_stop_after_block(self, peak_l, peak_r, block_frames):
        """Update consecutive silence counter; return True once a full delay/chorus cycle is silent."""
        if not self.in_tail:
            return False
        if max(float(peak_l), float(peak_r)) < self._silence_threshold:
            self.consecutive_silent_frames += int(block_frames)
            return self.consecutive_silent_frames >= self.silence_cycle_frames
        self.consecutive_silent_frames = 0
        return False


def open_channel_handles(channel_states, skip_indices=None, default_rate=44100):
    """Open WAV handles for loaded channels and determine highest session sample rate.

    Closes any opened handles if an exception occurs. Returns ``(wav_handles, session_rate)``.
    """
    skip = set(skip_indices) if skip_indices else set()
    wav_handles = [None] * len(channel_states)
    session_rate = None
    try:
        for idx, ch in enumerate(channel_states):
            if idx in skip:
                continue
            path = ch.get_filepath()
            if path:
                wf = open_wav_read(path)
                wav_handles[idx] = wf
                fr = wf.getframerate()
                if fr > 0 and (session_rate is None or fr > session_rate):
                    session_rate = fr
    except Exception:
        close_channel_handles(wav_handles)
        raise

    if session_rate is None:
        session_rate = int(default_rate)
    return wav_handles, session_rate


def build_channel_readers(wav_handles, target_rate):
    """Create StreamingWavReader instances aligned to target_rate for each open handle."""
    return [
        StreamingWavReader(wf, target_rate) if wf is not None else None
        for wf in wav_handles
    ]


def close_channel_handles(wav_handles):
    """Close all non-None WAV handles safely."""
    for wf in wav_handles:
        if wf is not None:
            try:
                wf.close()
            except Exception:
                pass


def read_channel_chunks(readers, n_frames):
    """Read up to n_frames from each channel reader. Returns ``(chunks, any_data)``."""
    chunks = [[] for _ in range(len(readers))]
    any_data = False
    for idx, rdr in enumerate(readers):
        if rdr is None:
            continue
        mono = rdr.read(n_frames)
        if len(mono) == 0:
            continue
        any_data = True
        chunks[idx] = mono
    return chunks, any_data


class PrefetchChannelReaders:
    """Background read-ahead buffer decoupling disk WAV reads from the real-time audio loop.

    The prefetch producer thread exclusively owns all reads and seeks on ``readers``;
    consumer ``seek()`` calls enqueue an asynchronous seek target and return immediately
    without blocking on in-flight disk I/O.
    """

    def __init__(self, readers, chunk_frames, prefetch_blocks=8, stop_event=None):
        self._readers = list(readers)
        self._chunk_frames = max(1, int(chunk_frames))
        self._queue = queue.Queue(maxsize=max(2, int(prefetch_blocks)))
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._ext_stop_event = stop_event
        self._wake_event = threading.Event()
        self._gen = 0
        self._pending_seek = None
        self._read_eof_gen = -1
        self._error = None
        self._thread = threading.Thread(
            target=self._producer_loop, name="MixerDiskPrefetch", daemon=True
        )
        self._thread.start()

    def _is_stopped(self):
        return self._stop_event.is_set() or (
            self._ext_stop_event is not None and self._ext_stop_event.is_set()
        )

    def _drain_queue_nowait(self):
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def _producer_loop(self):
        eof_gen = -1
        while not self._is_stopped():
            with self._lock:
                gen = self._gen
                pending_seek = self._pending_seek
                if pending_seek is not None:
                    self._pending_seek = None
                    eof_gen = -1
                need_wait = (pending_seek is None) and (eof_gen == gen)

            if pending_seek is not None:
                try:
                    for rdr in self._readers:
                        if rdr is not None:
                            rdr.seek(pending_seek)
                except Exception as exc:
                    with self._lock:
                        self._error = exc
                    return
                with self._lock:
                    if self._gen != gen:
                        continue

            if need_wait:
                self._wake_event.wait(timeout=0.05)
                self._wake_event.clear()
                continue

            with self._lock:
                if self._gen != gen:
                    continue

            try:
                chunks, any_data = read_channel_chunks(self._readers, self._chunk_frames)
            except Exception as exc:
                with self._lock:
                    self._error = exc
                return

            with self._lock:
                if self._gen != gen:
                    continue
            if not any_data:
                eof_gen = gen

            item = (gen, chunks, any_data)
            while not self._is_stopped():
                with self._lock:
                    if self._gen != gen:
                        break
                try:
                    self._queue.put(item, timeout=0.05)
                    break
                except queue.Full:
                    continue

    def read(self):
        """Return next prefetched ``(chunks, any_data)`` tuple for the current seek generation."""
        while True:
            with self._lock:
                err = self._error
                target_gen = self._gen
                at_eof = self._read_eof_gen == target_gen
            if err is not None:
                raise err
            if self._is_stopped():
                return [[] for _ in range(len(self._readers))], False
            if at_eof:
                return [[] for _ in range(len(self._readers))], False
            try:
                gen, chunks, any_data = self._queue.get(timeout=0.05)
            except queue.Empty:
                with self._lock:
                    err = self._error
                if err is not None:
                    raise err
                if self._is_stopped() or not self._thread.is_alive():
                    return [[] for _ in range(len(self._readers))], False
                continue
            with self._lock:
                if gen != self._gen:
                    continue
                if not any_data:
                    self._read_eof_gen = gen
            return chunks, any_data

    def seek(self, target_sec):
        """Request an asynchronous seek across all readers and flush stale prefetched blocks."""
        with self._lock:
            self._gen += 1
            self._pending_seek = float(target_sec)
            self._read_eof_gen = -1
        self._drain_queue_nowait()
        self._wake_event.set()

    def close(self):
        """Stop the prefetch producer thread cleanly."""
        self._stop_event.set()
        self._wake_event.set()
        self._drain_queue_nowait()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)


def is_input_overflow_error(exc, pa_module=None):
    """Return True if *exc* represents a PortAudio/PyAudio input overflow condition."""
    overflow_code = (
        getattr(pa_module, "paInputOverflowed", -9981) if pa_module is not None else -9981
    )
    if getattr(exc, "errno", None) == overflow_code:
        return True
    if getattr(exc, "args", None) and exc.args[0] == overflow_code:
        return True
    msg = str(exc).lower()
    return "input overflow" in msg or "overflowed" in msg


class OverdubMonitor:
    """Dedicated background worker that mixes and plays backing tracks during recording.

    Decouples backing-track disk I/O, DSP mixing, and monitor output writes from the
    microphone capture loop so slow or failing backing tracks never block or abort
    recording. Synchronizes to capture via non-blocking frame-budget submissions.
    """

    def __init__(
        self,
        readers,
        out_stream,
        out_fmt,
        overdub_rate,
        buffer_size,
        channel_states,
        armed_indices,
        get_master_volume,
        get_master_limiter=None,
        on_monitor_lost=None,
        queue_size=8,
    ):
        self._readers = list(readers)
        self._out_stream = out_stream
        self._out_fmt = str(out_fmt)
        self._overdub_rate = int(overdub_rate)
        self._buffer_size = max(1, int(buffer_size))
        self._channel_states = list(channel_states)
        self._armed_set = set(armed_indices)
        self._get_master_volume = get_master_volume
        self._get_master_limiter = get_master_limiter
        self._on_monitor_lost = on_monitor_lost

        self._queue = queue.Queue(maxsize=max(2, int(queue_size)))
        self._state_lock = threading.Lock()
        self._levels_lock = threading.Lock()
        self._stream_lock = threading.Lock()
        self._abort_event = threading.Event()
        self._done_event = threading.Event()
        self._closing = False

        self._monitor_lost = False
        self._underruns = 0
        self._frames_written = 0

        n_ch = len(self._channel_states)
        self._chunk_levels = [0.0] * n_ch
        self._master_levels = [0.0, 0.0]
        self._chunk_true_peaks = [0.0] * n_ch
        self._master_true_peaks = [0.0, 0.0]

        self._thread = threading.Thread(
            target=self._worker_loop, name="MixerOverdubMonitor", daemon=True
        )
        self._thread.start()

    @property
    def monitor_lost(self):
        with self._state_lock:
            return self._monitor_lost

    @property
    def underruns(self):
        with self._state_lock:
            return self._underruns

    @property
    def frames_written(self):
        with self._state_lock:
            return self._frames_written

    @property
    def active(self):
        return not self._done_event.is_set()

    def get_meters(self):
        """Return copies of latest monitoring ``(chunk_levels, master_levels, chunk_peaks, master_peaks)``."""
        with self._levels_lock:
            return (
                list(self._chunk_levels),
                list(self._master_levels),
                list(self._chunk_true_peaks),
                list(self._master_true_peaks),
            )

    def _clear_meters(self):
        n_ch = len(self._channel_states)
        with self._levels_lock:
            self._chunk_levels = [0.0] * n_ch
            self._master_levels = [0.0, 0.0]
            self._chunk_true_peaks = [0.0] * n_ch
            self._master_true_peaks = [0.0, 0.0]

    def _close_output_stream(self):
        with self._stream_lock:
            stream = self._out_stream
            self._out_stream = None
        if stream is not None:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass

    def _handle_failure(self, exc, prefix):
        print(f"{prefix}, continuing recording: {exc}")
        with self._state_lock:
            already_lost = self._monitor_lost
            self._monitor_lost = True
        self._done_event.set()
        self._clear_meters()
        self._close_output_stream()
        if not already_lost and self._on_monitor_lost is not None:
            try:
                self._on_monitor_lost(exc)
            except Exception:
                pass

    def submit(self, od_block):
        """Schedule *od_block* monitoring frames without blocking the microphone capture thread."""
        frames = int(od_block)
        if frames <= 0 or self._closing or self._done_event.is_set():
            return False
        try:
            self._queue.put_nowait(frames)
            return True
        except queue.Full:
            with self._state_lock:
                self._underruns += 1
            return False

    def _worker_loop(self):
        n_ch = len(self._channel_states)
        overdub_tail = TailTracker()
        buffer_pool = MixBufferPool(self._buffer_size)
        overdub_smoother = MixGainSmoother()
        chunk_levels = [0.0] * n_ch
        master_levels = [0.0, 0.0]
        chunk_true_peaks = [0.0] * n_ch
        master_true_peaks = [0.0, 0.0]
        od_frame_bytes = 8 if self._out_fmt == "float32" else 4

        try:
            while not self._abort_event.is_set():
                if self._closing:
                    try:
                        item = self._queue.get_nowait()
                    except queue.Empty:
                        break
                else:
                    try:
                        item = self._queue.get(timeout=0.05)
                    except queue.Empty:
                        continue
                if item is None:
                    break

                od_block = int(item)
                for i in range(n_ch):
                    chunk_levels[i] = 0.0
                    chunk_true_peaks[i] = 0.0
                master_levels[0] = 0.0
                master_levels[1] = 0.0
                master_true_peaks[0] = 0.0
                master_true_peaks[1] = 0.0

                if overdub_tail.in_tail:
                    chunks = [[] for _ in self._readers]
                    any_data = False
                else:
                    try:
                        chunks, any_data = read_channel_chunks(self._readers, od_block)
                    except Exception as read_exc:
                        self._handle_failure(read_exc, "Overdub backing-track read failed")
                        break

                raw_snaps = [ch.snapshot() for ch in self._channel_states]
                # Mask armed channels so Solo on an armed channel never silences backing tracks
                snapshots = [
                    s._replace(solo=False, mute=True, filepath=None) if idx in self._armed_set else s
                    for idx, s in enumerate(raw_snaps)
                ]
                master_gain = float(self._get_master_volume())

                close_overdub = False
                if not any_data:
                    if not overdub_tail.in_tail:
                        if not overdub_tail.begin(
                            snapshots, self._overdub_rate, od_block, master_gain=master_gain
                        ):
                            close_overdub = True
                    if not close_overdub:
                        tail_len = overdub_tail.next_chunk_len(od_block)
                        tail_indices = _audible_tail_indices(snapshots, master_gain)
                        if tail_len <= 0 or not tail_indices:
                            close_overdub = True
                        else:
                            zero_chunk = buffer_pool.get_zero_chunk(tail_len)
                            for idx in tail_indices:
                                chunks[idx] = zero_chunk

                if close_overdub:
                    break

                active_limiter = (
                    self._get_master_limiter() if self._get_master_limiter is not None else None
                )
                try:
                    pcm_bytes = mix_stereo_chunk(
                        chunks,
                        snapshots,
                        self._overdub_rate,
                        out_levels=chunk_levels,
                        master_gain=master_gain,
                        out_master_levels=master_levels,
                        out_peaks=chunk_true_peaks,
                        out_master_peaks=master_true_peaks,
                        master_limiter=active_limiter,
                        out_format=self._out_fmt,
                        clamp_float=True,
                        buffer_pool=buffer_pool,
                        gain_smoother=overdub_smoother,
                    )
                except Exception as mix_exc:
                    self._handle_failure(mix_exc, "Overdub mix failed")
                    break

                if pcm_bytes:
                    with self._stream_lock:
                        stream = self._out_stream
                    if stream is None:
                        break
                    try:
                        stream.write(pcm_bytes)
                    except Exception as mon_exc:
                        self._handle_failure(mon_exc, "Overdub monitor failed")
                        break
                    block_frames = len(pcm_bytes) // od_frame_bytes
                    with self._state_lock:
                        self._frames_written += block_frames
                    with self._levels_lock:
                        self._chunk_levels = list(chunk_levels)
                        self._master_levels = list(master_levels)
                        self._chunk_true_peaks = list(chunk_true_peaks)
                        self._master_true_peaks = list(master_true_peaks)
                    if overdub_tail.should_stop_after_block(
                        master_true_peaks[0], master_true_peaks[1], block_frames
                    ):
                        break
        finally:
            self._done_event.set()
            self._clear_meters()
            self._close_output_stream()

    def close(self, drain_timeout=0.3):
        """Drain queued blocks briefly and shut down the overdub worker cleanly."""
        self._closing = True
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=max(0.0, float(drain_timeout)))
        if self._thread.is_alive():
            self._abort_event.set()
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
            self._thread.join(timeout=0.2)
        self._done_event.set()
        self._close_output_stream()


def compute_input_meters(raw_bytes, cap_fmt):
    """Compute AES-17 VU level and true peak for captured mono 'float32' or 'int16' bytes."""
    if not raw_bytes:
        return 0.0, 0.0

    if _dsp is not None and _dsp.AVAILABLE and getattr(_dsp, "HAS_INPUT_METER", False):
        vu_c = ctypes.c_double(0.0)
        pk_c = ctypes.c_double(0.0)
        if cap_fmt == "float32":
            _dsp.LIB.dsp_meter_f32_mono(raw_bytes, len(raw_bytes), ctypes.byref(vu_c), ctypes.byref(pk_c))
        else:
            _dsp.LIB.dsp_meter_i16_mono(raw_bytes, len(raw_bytes), ctypes.byref(vu_c), ctypes.byref(pk_c))
        return vu_c.value, pk_c.value

    if _dsp is not None and _dsp.USE_NUMPY:
        np = _dsp.NP
        if cap_fmt == "float32":
            usable = (len(raw_bytes) // 4) * 4
            if usable == 0:
                return 0.0, 0.0
            arr = np.frombuffer(memoryview(raw_bytes)[:usable], dtype="<f4").astype(np.float64)
            arr = np.where(np.isfinite(arr), arr, 0.0)
            vu = math.sqrt(float(np.dot(arr, arr)) / float(arr.size)) * _SQRT2
            pk = float(np.max(np.abs(arr)))
            return vu, pk
        usable = (len(raw_bytes) // 2) * 2
        if usable == 0:
            return 0.0, 0.0
        arr = np.frombuffer(memoryview(raw_bytes)[:usable], dtype="<i2").astype(np.float64)
        vu = math.sqrt(float(np.dot(arr, arr)) / float(arr.size)) * (_SQRT2 / 32768.0)
        pk = float(np.max(np.abs(arr))) / 32768.0
        return vu, pk

    if cap_fmt == "float32":
        usable = (len(raw_bytes) // 4) * 4
        if usable == 0:
            return 0.0, 0.0
        in_arr = array.array("f")
        in_arr.frombytes(raw_bytes[:usable])
        in_sq = 0.0
        in_max = 0.0
        isfinite = math.isfinite
        for v in in_arr:
            fv = float(v)
            if isfinite(fv):
                in_sq += fv * fv
                av = fv if fv >= 0.0 else -fv
                if av > in_max:
                    in_max = av
        return math.sqrt(in_sq / float(len(in_arr))) * _SQRT2, in_max

    usable = (len(raw_bytes) // 2) * 2
    if usable == 0:
        return 0.0, 0.0
    in_pcm = array.array("h")
    in_pcm.frombytes(raw_bytes[:usable])
    in_sq = 0
    in_max = 0
    for v in in_pcm:
        in_sq += v * v
        av = v if v >= 0 else -v
        if av > in_max:
            in_max = av
    return math.sqrt(in_sq / float(len(in_pcm))) * (_SQRT2 / 32768.0), in_max / 32768.0
