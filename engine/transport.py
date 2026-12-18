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
    """Background read-ahead buffer decoupling disk WAV reads from the real-time audio loop."""

    def __init__(self, readers, chunk_frames, prefetch_blocks=8, stop_event=None):
        self._readers = list(readers)
        self._chunk_frames = max(1, int(chunk_frames))
        self._queue = queue.Queue(maxsize=max(2, int(prefetch_blocks)))
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._ext_stop_event = stop_event
        self._wake_event = threading.Event()
        self._gen = 0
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
                if eof_gen == gen:
                    need_wait = True
                    chunks = None
                    any_data = False
                else:
                    need_wait = False
                    try:
                        chunks, any_data = read_channel_chunks(self._readers, self._chunk_frames)
                    except Exception as exc:
                        self._error = exc
                        return
                    if not any_data:
                        eof_gen = gen

            if need_wait:
                self._wake_event.wait(timeout=0.05)
                self._wake_event.clear()
                continue

            item = (gen, chunks, any_data)
            while not self._is_stopped():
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
            if self._error is not None:
                raise self._error
            if self._is_stopped():
                return [[] for _ in range(len(self._readers))], False
            target_gen = self._gen
            if self._read_eof_gen == target_gen:
                return [[] for _ in range(len(self._readers))], False
            try:
                gen, chunks, any_data = self._queue.get(timeout=0.05)
            except queue.Empty:
                if self._error is not None:
                    raise self._error
                if self._is_stopped() or not self._thread.is_alive():
                    return [[] for _ in range(len(self._readers))], False
                continue
            if gen != target_gen:
                continue
            if not any_data:
                self._read_eof_gen = gen
            return chunks, any_data

    def seek(self, target_sec):
        """Seek all readers atomically and flush stale prefetched blocks."""
        with self._lock:
            self._gen += 1
            self._read_eof_gen = -1
            for rdr in self._readers:
                if rdr is not None:
                    rdr.seek(target_sec)
            self._drain_queue_nowait()
            self._wake_event.set()

    def close(self):
        """Stop the prefetch producer thread cleanly."""
        self._stop_event.set()
        self._wake_event.set()
        self._drain_queue_nowait()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)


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
