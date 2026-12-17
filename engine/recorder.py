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

from wav_io import (
    inspect_wav_payload,
    open_wav_read,
    open_wav_write,
    repair_unfinalized_wav_copy,
)

RECOVERY_PREFIX = "Mini-DAW_Recovery_"
RECOVERY_ARCHIVE_DIR = "Recovery Archive"
_LEGACY_TMP_PREFIX = ".minidaw_rec_"
_CHECKPOINT_INTERVAL_SEC = 1.0
_CHECKPOINT_INTERVAL_BYTES = 65536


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
    """Return paths of readable or repairable non-empty interrupted recordings (newest first).

    Detects finalized recovery WAVs as well as unfinalized PCM and 32-bit float WAV files
    whose headers still report 0 frames after an abrupt process crash.
    """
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
        info = inspect_wav_payload(full_path)
        if info is not None and info["payload_frames"] > 0:
            try:
                mtime = os.path.getmtime(full_path)
            except OSError:
                mtime = 0.0
            candidates.append((mtime, full_path))
    candidates.sort(key=lambda item: item[0], reverse=True)
    return [p for _mtime, p in candidates]


def is_reserved_recovery_filename(filepath):
    """Return True if basename uses a reserved recovery/temp prefix scanned at startup."""
    name = os.path.basename(str(filepath))
    return (name.startswith(RECOVERY_PREFIX) and name.endswith(".wav")) or (
        name.startswith(_LEGACY_TMP_PREFIX) and name.endswith(".tmp.wav")
    )


def default_recovered_save_path(src_path, dest_dir=None):
    """Generate a non-reserved, non-colliding default save path for a recovered recording."""
    target_dir = dest_dir or os.path.dirname(os.path.abspath(src_path)) or "."
    raw_stem = os.path.splitext(os.path.basename(src_path))[0].lstrip(".")
    if raw_stem.startswith(RECOVERY_PREFIX):
        suffix = raw_stem[len(RECOVERY_PREFIX) :]
        base = f"Recovered_Recording_{suffix}" if suffix else "Recovered_Recording"
    else:
        base = f"Recovered_Recording_{time.strftime('%Y%m%d_%H%M%S')}"
    candidate = os.path.join(target_dir, f"{base}.wav")
    idx = 2
    while os.path.exists(candidate):
        candidate = os.path.join(target_dir, f"{base}_{idx}.wav")
        idx += 1
    return candidate


def _archive_recovered_original(src_path):
    """Move an interrupted original WAV into 'Recovery Archive/' so it won't re-prompt on startup."""
    parent_dir = os.path.dirname(os.path.abspath(src_path)) or "."
    archive_dir = os.path.join(parent_dir, RECOVERY_ARCHIVE_DIR)
    os.makedirs(archive_dir, exist_ok=True)
    raw_name = os.path.basename(src_path)
    visible_name = raw_name.lstrip(".") or raw_name
    stem, ext = os.path.splitext(visible_name)
    dest = os.path.join(archive_dir, visible_name)
    idx = 2
    while os.path.exists(dest):
        dest = os.path.join(archive_dir, f"{stem}_{idx}{ext}")
        idx += 1
    shutil.move(src_path, dest)
    return dest


def recover_recording_to_path(src_path, dst_path, archive_original=True, return_details=False):
    """Save a recoverable WAV to dst_path, repairing a copy if its header was not finalized.

    If ``src_path`` has an unfinalized header (e.g., 32-bit float or PCM after a crash),
    rebuilds a validated WAV copy at ``dst_path`` and attempts to archive the original
    interrupted file into ``Recovery Archive/``. If archiving fails after the destination
    is safely written and verified, the save still succeeds and reports ``archive_warning``
    instead of raising a misleading save error.

    Returns ``(repaired_bool, recovered_frames)`` by default, or a details dict when
    ``return_details=True``.
    """
    src_real = os.path.realpath(src_path)
    dst_real = os.path.realpath(dst_path)
    if src_real == dst_real or (
        os.path.exists(src_path)
        and os.path.exists(dst_path)
        and os.path.samefile(src_path, dst_path)
    ):
        raise ValueError("Choose a different destination for the recovered recording.")

    src_dir_real = os.path.realpath(os.path.dirname(os.path.abspath(src_path)) or ".")
    dst_dir_real = os.path.realpath(os.path.dirname(os.path.abspath(dst_path)) or ".")
    if dst_dir_real == src_dir_real and is_reserved_recovery_filename(dst_path):
        raise ValueError(
            f"Recovered recording destination cannot use a reserved '{RECOVERY_PREFIX}' "
            "or temporary recovery filename in the same folder."
        )

    info = inspect_wav_payload(src_path)
    if info is None or info["payload_frames"] <= 0:
        raise ValueError(f"No recoverable audio payload found in {src_path}")
    if info["needs_repair"]:
        frames = repair_unfinalized_wav_copy(src_path, dst_path)
        with open_wav_read(dst_path) as verified_rdr:
            if verified_rdr.getnframes() != frames:
                raise ValueError(
                    f"Repaired WAV frame count mismatch (expected {frames}, got {verified_rdr.getnframes()})"
                )
        archived_path = None
        archive_warning = None
        if archive_original and os.path.exists(src_path):
            try:
                archived_path = _archive_recovered_original(src_path)
            except OSError as exc:
                archive_warning = str(exc)
        if return_details:
            return {
                "repaired": True,
                "frames": frames,
                "archived_path": archived_path,
                "archive_warning": archive_warning,
            }
        return True, frames

    shutil.move(src_path, dst_path)
    if return_details:
        return {
            "repaired": False,
            "frames": info["header_frames"],
            "archived_path": None,
            "archive_warning": None,
        }
    return False, info["header_frames"]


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
        self._writer_closed_event = threading.Event()
        self._file_lock = threading.Lock()
        self._defer_cleanup_to_writer = False
        self._drained_cleanly = False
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
        # Daemon thread avoids wedging Python exit on permanently hung disk mounts;
        # normal shutdown & finish() explicitly wait for clean drain before closing.
        self._thread = threading.Thread(
            target=self._writer_loop, name="MixerRecDiskWriter", daemon=True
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
        last_cp_time = time.monotonic()
        last_cp_bytes = 0
        has_checkpoint = hasattr(self._wf, "checkpoint")
        try:
            while not self._abort_event.is_set():
                try:
                    chunk = self._queue.get(timeout=0.05)
                except queue.Empty:
                    if self._drain_event.is_set():
                        self._drained_cleanly = True
                        break
                    continue
                packed = pack_recorded_mono(
                    chunk, self._cap_fmt, self._bit_depth, self._sample_format
                )
                if packed:
                    self._wf.writeframes(packed)
                    self._bytes_written += len(packed)
                    if has_checkpoint:
                        now = time.monotonic()
                        if (
                            self._bytes_written - last_cp_bytes >= _CHECKPOINT_INTERVAL_BYTES
                            or now - last_cp_time >= _CHECKPOINT_INTERVAL_SEC
                        ):
                            self._wf.checkpoint()
                            last_cp_bytes = self._bytes_written
                            last_cp_time = now
        except Exception as exc:
            self._error = exc
        finally:
            try:
                self._wf.close()
            except Exception as close_exc:
                if self._error is None:
                    self._error = close_exc
            with self._file_lock:
                self._writer_closed_event.set()
                if self._defer_cleanup_to_writer:
                    if self._bytes_written > 0:
                        self._promote_to_recovery_file_unlocked()
                    else:
                        self._remove_tmp_quietly_unlocked()

    def _stop_writer(self, timeout):
        """Signal writer to drain/stop without blocking on a full queue.

        Returns one of:
          - 'drained': writer processed all queued items cleanly and closed the file
          - 'aborted': writer closed the file after forced abort or write error
          - 'running': writer is still alive past timeout (still owns the temp file)
        """
        if not self._closed:
            self._closed = True
            self._drain_event.set()
        if self._thread.is_alive():
            self._thread.join(timeout=max(0.0, float(timeout)))
            if self._thread.is_alive():
                self._abort_event.set()
                self._thread.join(timeout=1.0)
        if not self._writer_closed_event.is_set() or self._thread.is_alive():
            return "running"
        if self._drained_cleanly and self._error is None and not self._abort_event.is_set():
            return "drained"
        return "aborted"

    def _promote_to_recovery_file_unlocked(self):
        """Rename non-empty temp WAV to a visible (non-dot) recovery filename (caller holds _file_lock)."""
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
        """Flush all queued audio, close temp WAV, and atomically publish only on clean drain."""
        state = self._stop_writer(timeout=timeout)
        with self._file_lock:
            if state == "running":
                # Writer still owns the open file handle; defer cleanup/recovery to it.
                self._defer_cleanup_to_writer = True
                raise TimeoutError("Timed out waiting for recording disk writer to finish")

            if self._error is not None:
                if self._bytes_written == 0:
                    self._remove_tmp_quietly_unlocked()
                else:
                    self._promote_to_recovery_file_unlocked()
                raise self._error

            if state != "drained":
                # Forced abort after timeout: NEVER silently publish a truncated file.
                if self._bytes_written == 0:
                    self._remove_tmp_quietly_unlocked()
                else:
                    self._promote_to_recovery_file_unlocked()
                raise TimeoutError(
                    "Recording finalization timed out before all buffered audio was written; "
                    "partial audio preserved for recovery"
                )

            if self._bytes_written == 0 or not out_paths:
                self._remove_tmp_quietly_unlocked()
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
        """Stop writer safely; never touch the file if the writer is still active."""
        state = self._stop_writer(timeout=timeout)
        with self._file_lock:
            if state == "running":
                self._defer_cleanup_to_writer = True
                return None
            if self._bytes_written == 0:
                self._remove_tmp_quietly_unlocked()
                return None
            return self._promote_to_recovery_file_unlocked()

    def _remove_tmp_quietly_unlocked(self):
        if self._tmp_path and os.path.exists(self._tmp_path):
            try:
                os.remove(self._tmp_path)
            except OSError:
                pass
            self._tmp_path = None
