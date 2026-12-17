"""Deadlock-free disk-streaming WAV recorder and crash-recovery discovery."""
import array
import math
import os
import queue
import shutil
import tempfile
import threading
import time

try:
    import dsp_accel as _dsp
except Exception:
    _dsp = None

from wav_io import open_wav_read, open_wav_write

RECOVERY_PREFIX = "Mini-DAW_Recovery_"
_LEGACY_TMP_PREFIX = ".minidaw_rec_"


def pack_recorded_mono(raw_bytes, captured_fmt, target_bitdepth=16, target_sample_format="pcm"):
    """Convert captured mono input bytes ('int16' or 'float32') to target WAV format bytes."""
    if not raw_bytes:
        return b""
    use_np = _dsp is not None and _dsp.USE_NUMPY
    if target_sample_format == "float":
        if captured_fmt == "float32":
            return raw_bytes
        if use_np:
            np = _dsp.NP
            arr = np.frombuffer(raw_bytes[: (len(raw_bytes) // 2) * 2], dtype="<i2").astype(
                np.float64
            )
            return (arr * (1.0 / 32768.0)).astype("<f4").tobytes()
        src = array.array("h")
        src.frombytes(raw_bytes[: (len(raw_bytes) // 2) * 2])
        scale = 1.0 / 32768.0
        out = array.array("f", (s * scale for s in src))
        return out.tobytes()

    if target_bitdepth == 24:
        if captured_fmt == "float32":
            n = len(raw_bytes) // 4
            if n == 0:
                return b""
            if _dsp is not None and _dsp.AVAILABLE and getattr(_dsp, "HAS_FLOAT_IO", False):
                src = array.array("f")
                src.frombytes(raw_bytes[: n * 4])
                out_u8 = _dsp.alloc_u8(n * 3)
                _dsp.LIB.dsp_pack_mono_f32_to_i24(_dsp.f32_ptr(src), n, _dsp.u8_ptr(out_u8))
                return out_u8.tobytes()
            if use_np:
                np = _dsp.NP
                arr = np.frombuffer(raw_bytes[: n * 4], dtype="<f4").astype(np.float64)
                arr = np.where(np.isfinite(arr), np.clip(arr, -1.0, 1.0), 0.0)
                q = np.clip(np.rint(arr * 8388608.0), -8388608.0, 8388607.0).astype("<i4")
                return q.view(np.uint8).reshape(n, 4)[:, :3].tobytes()
            src = array.array("f")
            src.frombytes(raw_bytes[: n * 4])
            out_24 = bytearray(n * 3)
            off = 0
            isfinite = math.isfinite
            for v in src:
                fv = float(v)
                if not isfinite(fv):
                    fv = 0.0
                elif fv > 1.0:
                    fv = 1.0
                elif fv < -1.0:
                    fv = -1.0
                q = int(round(fv * 8388608.0))
                if q > 8388607:
                    q = 8388607
                elif q < -8388608:
                    q = -8388608
                u = q & 0xFFFFFF
                out_24[off] = u & 0xFF
                out_24[off + 1] = (u >> 8) & 0xFF
                out_24[off + 2] = (u >> 16) & 0xFF
                off += 3
            return bytes(out_24)
        n = len(raw_bytes) // 2
        if use_np:
            np = _dsp.NP
            b = np.frombuffer(raw_bytes[: n * 2], dtype=np.uint8).reshape(n, 2)
            out_np = np.zeros((n, 3), dtype=np.uint8)
            out_np[:, 1:3] = b
            return out_np.tobytes()
        out_24 = bytearray(n * 3)
        for i in range(n):
            out_24[i * 3] = 0
            out_24[i * 3 + 1] = raw_bytes[i * 2]
            out_24[i * 3 + 2] = raw_bytes[i * 2 + 1]
        return bytes(out_24)

    if captured_fmt == "int16":
        return raw_bytes
    n = len(raw_bytes) // 4
    if use_np:
        np = _dsp.NP
        arr = np.frombuffer(raw_bytes[: n * 4], dtype="<f4").astype(np.float64)
        arr = np.where(np.isfinite(arr), np.clip(arr, -1.0, 1.0), 0.0)
        q = np.clip(np.rint(arr * 32768.0), -32768.0, 32767.0).astype("<i2")
        return q.tobytes()
    src = array.array("f")
    src.frombytes(raw_bytes[: n * 4])
    out16 = array.array("h", [0] * n)
    isfinite = math.isfinite
    for i, v in enumerate(src):
        fv = float(v)
        if not isfinite(fv):
            fv = 0.0
        elif fv > 1.0:
            fv = 1.0
        elif fv < -1.0:
            fv = -1.0
        q = int(round(fv * 32768.0))
        if q > 32767:
            q = 32767
        elif q < -32768:
            q = -32768
        out16[i] = q
    return out16.tobytes()


def _unique_recovery_path(out_dir):
    stamp = time.strftime("%Y%m%d_%H%M%S")
    base = f"{RECOVERY_PREFIX}{stamp}"
    candidate = os.path.join(out_dir, f"{base}.wav")
    idx = 2
    while os.path.exists(candidate):
        candidate = os.path.join(out_dir, f"{base}_{idx}.wav")
        idx += 1
    return candidate


def find_recoverable_recordings(search_dir):
    """Return paths of readable, non-empty interrupted recording files (newest first)."""
    if not search_dir or not os.path.isdir(search_dir):
        return []
    candidates = []
    try:
        entries = os.listdir(search_dir)
    except OSError:
        return []
    for name in entries:
        is_recovery = name.startswith(RECOVERY_PREFIX) and name.endswith(".wav")
        is_legacy = name.startswith(_LEGACY_TMP_PREFIX) and name.endswith(".tmp.wav")
        if not (is_recovery or is_legacy):
            continue
        full_path = os.path.join(search_dir, name)
        if not os.path.isfile(full_path):
            continue
        try:
            with open_wav_read(full_path) as rdr:
                if rdr.getnframes() > 0:
                    mtime = os.path.getmtime(full_path)
                    candidates.append((mtime, full_path))
        except Exception:
            continue
    candidates.sort(key=lambda item: item[0], reverse=True)
    return [p for _mtime, p in candidates]


class StreamingWavRecorder:
    """Deadlock-free, bounded-memory background disk WAV recorder with atomic finalization."""

    def __init__(
        self,
        out_dir,
        sample_rate,
        cap_fmt,
        bit_depth,
        sample_format,
        max_queue=64,
        stall_timeout=5.0,
    ):
        os.makedirs(out_dir, exist_ok=True)
        self._out_dir = out_dir
        self._sample_rate = int(sample_rate)
        self._cap_fmt = cap_fmt
        self._bit_depth = int(bit_depth)
        self._sample_format = sample_format
        self._stall_timeout = max(0.1, float(stall_timeout))
        self._queue = queue.Queue(maxsize=max_queue)
        self._drain_event = threading.Event()
        self._abort_event = threading.Event()
        self._error = None
        self._bytes_written = 0
        self._closed = False
        self.recovery_path = None

        fd, tmp_path = tempfile.mkstemp(
            prefix=_LEGACY_TMP_PREFIX, suffix=".tmp.wav", dir=out_dir
        )
        os.close(fd)
        self._tmp_path = tmp_path
        self._wf = open_wav_write(
            tmp_path,
            1,
            self._sample_rate,
            bit_depth=self._bit_depth,
            sample_format=self._sample_format,
        )
        self._thread = threading.Thread(
            target=self._writer_loop, name="MixerRecDiskWriter", daemon=False
        )
        self._thread.start()

    @property
    def tmp_path(self):
        return self._tmp_path

    @property
    def bytes_written(self):
        return self._bytes_written

    def write(self, raw_chunk, timeout=None):
        """Enqueue a captured audio block with writer health checks and stall timeout."""
        if self._error is not None:
            raise self._error
        if not raw_chunk:
            return
        if self._closed:
            raise RuntimeError("Cannot write to a closed StreamingWavRecorder")

        limit = self._stall_timeout if timeout is None else max(0.05, float(timeout))
        deadline = time.monotonic() + limit
        while True:
            if self._error is not None:
                raise self._error
            if not self._thread.is_alive():
                raise RuntimeError("Recording disk writer stopped unexpectedly")
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                self._abort_event.set()
                raise TimeoutError("Recording disk writer stalled while writing audio")
            try:
                self._queue.put(raw_chunk, timeout=min(0.05, remaining))
                return
            except queue.Full:
                continue

    def _writer_loop(self):
        try:
            while not self._abort_event.is_set():
                try:
                    chunk = self._queue.get(timeout=0.05)
                except queue.Empty:
                    if self._drain_event.is_set():
                        break
                    continue
                packed = pack_recorded_mono(
                    chunk, self._cap_fmt, self._bit_depth, self._sample_format
                )
                if packed:
                    self._wf.writeframes(packed)
                    self._bytes_written += len(packed)
        except Exception as exc:
            self._error = exc
        finally:
            try:
                self._wf.close()
            except Exception as close_exc:
                if self._error is None:
                    self._error = close_exc

    def _stop_writer(self, timeout):
        """Signal the writer thread to drain/stop without ever blocking on a full queue."""
        if not self._closed:
            self._closed = True
            self._drain_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)
            if self._thread.is_alive():
                self._abort_event.set()
                self._thread.join(timeout=1.0)
                if self._thread.is_alive():
                    return False
        return True

    def _promote_to_recovery_file(self):
        """Rename non-empty temp WAV to a visible (non-dot) recovery filename."""
        if self.recovery_path and os.path.exists(self.recovery_path):
            return self.recovery_path
        if not self._tmp_path or not os.path.exists(self._tmp_path):
            return None
        rec_path = _unique_recovery_path(self._out_dir)
        try:
            os.replace(self._tmp_path, rec_path)
            self._tmp_path = None
            self.recovery_path = rec_path
            return rec_path
        except OSError:
            self.recovery_path = self._tmp_path
            return self._tmp_path

    def finish(self, out_paths=None, timeout=30.0):
        """Flush queued audio, close temp WAV, and atomically publish to out_paths."""
        stopped = self._stop_writer(timeout=timeout)
        if not stopped:
            raise TimeoutError("Timed out waiting for recording disk writer to finish")

        if self._error is not None:
            if self._bytes_written == 0:
                self._remove_tmp_quietly()
            else:
                self._promote_to_recovery_file()
            raise self._error

        if self._bytes_written == 0 or not out_paths:
            self._remove_tmp_quietly()
            return 0

        primary = out_paths[0]
        os.replace(self._tmp_path, primary)
        self._tmp_path = None
        for extra_path in out_paths[1:]:
            extra_dir = os.path.dirname(os.path.abspath(extra_path)) or "."
            fd, copy_tmp = tempfile.mkstemp(
                prefix=".minidaw_rec_dup_", suffix=".tmp.wav", dir=extra_dir
            )
            os.close(fd)
            try:
                shutil.copy2(primary, copy_tmp)
                os.replace(copy_tmp, extra_path)
            except Exception:
                try:
                    if os.path.exists(copy_tmp):
                        os.remove(copy_tmp)
                except OSError:
                    pass
                raise
        return self._bytes_written

    def abort(self, timeout=10.0):
        """Stop writer safely; delete empty temp file or promote non-empty recovery WAV."""
        self._stop_writer(timeout=timeout)
        if self._bytes_written == 0:
            self._remove_tmp_quietly()
            return None
        return self._promote_to_recovery_file()

    def _remove_tmp_quietly(self):
        if self._tmp_path and os.path.exists(self._tmp_path):
            try:
                os.remove(self._tmp_path)
            except OSError:
                pass
            self._tmp_path = None
