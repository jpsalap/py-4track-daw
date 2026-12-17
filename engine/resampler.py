"""WAV decoding, continuous linear resampling, and waveform peak extraction."""
import array
import ctypes
import math

try:
    import dsp_accel as _dsp
except Exception:
    _dsp = None

from wav_io import open_wav_read


def decode_pcm_to_mono_float(raw_bytes, sampwidth, nchannels, sample_format="pcm"):
    """Decode WAV bytes (8/16/24/32-bit integer PCM or 32/64-bit IEEE float) to mono float64."""
    use_np = _dsp is not None and _dsp.USE_NUMPY
    if not raw_bytes:
        return _dsp.NP.empty(0, dtype=_dsp.NP.float64) if use_np else []

    if sample_format == "float":
        if sampwidth not in (4, 8) or nchannels <= 0:
            raise ValueError(f"Unsupported IEEE Float WAV sample width: {sampwidth} bytes")
        frame_bytes = sampwidth * nchannels
        n_frames = len(raw_bytes) // frame_bytes
        if n_frames == 0:
            return _dsp.NP.empty(0, dtype=_dsp.NP.float64) if use_np else []
        if _dsp is not None and _dsp.AVAILABLE and getattr(_dsp, "HAS_FLOAT_IO", False):
            out = _dsp.alloc_f64(n_frames)
            if sampwidth == 4:
                _dsp.LIB.dsp_decode_f32_to_mono_f64(
                    raw_bytes, len(raw_bytes), nchannels, _dsp.f64_ptr(out)
                )
            else:
                _dsp.LIB.dsp_decode_f64_to_mono_f64(
                    raw_bytes, len(raw_bytes), nchannels, _dsp.f64_ptr(out)
                )
            return out

        if use_np:
            np = _dsp.NP
            usable = n_frames * frame_bytes
            dtype = "<f4" if sampwidth == 4 else "<f8"
            arr = np.frombuffer(memoryview(raw_bytes)[:usable], dtype=dtype).astype(np.float64)
            arr = np.where(np.isfinite(arr), arr, 0.0)
            if nchannels == 1:
                return arr
            return arr.reshape(n_frames, nchannels).mean(axis=1)

        usable = n_frames * frame_bytes
        arr = array.array("f" if sampwidth == 4 else "d")
        arr.frombytes(raw_bytes[:usable])
        isfinite = math.isfinite
        if nchannels == 1:
            return [float(v) if isfinite(v) else 0.0 for v in arr]
        inv_ch = 1.0 / float(nchannels)
        if nchannels == 2:
            out = [0.0] * n_frames
            for f in range(n_frames):
                v0 = float(arr[f * 2])
                v1 = float(arr[f * 2 + 1])
                out[f] = ((v0 if isfinite(v0) else 0.0) + (v1 if isfinite(v1) else 0.0)) * 0.5
            return out
        out = [0.0] * n_frames
        for f in range(n_frames):
            base = f * nchannels
            total = 0.0
            for c in range(nchannels):
                v = float(arr[base + c])
                if isfinite(v):
                    total += v
            out[f] = total * inv_ch
        return out

    if _dsp is not None and _dsp.AVAILABLE and sampwidth in (1, 2, 3, 4) and nchannels > 0:
        frame_bytes = sampwidth * nchannels
        n_frames = len(raw_bytes) // frame_bytes
        if n_frames == 0:
            return []
        out = _dsp.alloc_f64(n_frames)
        _dsp.LIB.dsp_decode_pcm_to_mono_f64(
            raw_bytes, len(raw_bytes), sampwidth, nchannels, _dsp.f64_ptr(out)
        )
        return out

    if use_np and sampwidth in (1, 2, 3, 4) and nchannels > 0:
        np = _dsp.NP
        frame_bytes = sampwidth * nchannels
        n_frames = len(raw_bytes) // frame_bytes
        if n_frames == 0:
            return np.empty(0, dtype=np.float64)
        used = n_frames * frame_bytes
        buf = memoryview(raw_bytes)[:used]
        if sampwidth == 2:
            pcm = np.frombuffer(buf, dtype="<i2").astype(np.float64)
            scale = 1.0 / 32768.0
        elif sampwidth == 1:
            pcm = np.frombuffer(buf, dtype=np.uint8).astype(np.float64) - 128.0
            scale = 1.0 / 128.0
        elif sampwidth == 4:
            pcm = np.frombuffer(buf, dtype="<i4").astype(np.float64)
            scale = 1.0 / 2147483648.0
        else:
            b = np.frombuffer(buf, dtype=np.uint8).reshape(n_frames * nchannels, 3)
            vals = (
                b[:, 0].astype(np.int32)
                | (b[:, 1].astype(np.int32) << 8)
                | (b[:, 2].astype(np.int32) << 16)
            )
            vals = np.where(vals & 0x800000, vals - 0x1000000, vals)
            pcm = vals.astype(np.float64)
            scale = 1.0 / 8388608.0
        if nchannels == 1:
            return pcm * scale
        return pcm.reshape(n_frames, nchannels).mean(axis=1) * scale

    if sampwidth == 2:
        usable = (len(raw_bytes) // (2 * nchannels)) * (2 * nchannels)
        if usable == 0:
            return []
        pcm = array.array("h")
        pcm.frombytes(raw_bytes[:usable])
        scale = 1.0 / 32768.0
        if nchannels == 1:
            return [s * scale for s in pcm]
        inv_ch = scale / float(nchannels)
        n_frames = len(pcm) // nchannels
        if nchannels == 2:
            return [(pcm[i] + pcm[i + 1]) * inv_ch for i in range(0, n_frames * 2, 2)]
        out = [0.0] * n_frames
        for f in range(n_frames):
            base = f * nchannels
            total = 0
            for c in range(nchannels):
                total += pcm[base + c]
            out[f] = total * inv_ch
        return out

    if sampwidth == 1:
        scale = 1.0 / 128.0
        if nchannels == 1:
            return [(b - 128) * scale for b in raw_bytes]
        inv_ch = scale / float(nchannels)
        n_frames = len(raw_bytes) // nchannels
        out = [0.0] * n_frames
        for f in range(n_frames):
            base = f * nchannels
            total = 0
            for c in range(nchannels):
                total += raw_bytes[base + c] - 128
            out[f] = total * inv_ch
        return out

    if sampwidth == 3:
        scale = 1.0 / 8388608.0
        frame_bytes = 3 * nchannels
        n_frames = len(raw_bytes) // frame_bytes
        inv_ch = scale / float(nchannels)
        out = [0.0] * n_frames
        for f in range(n_frames):
            total = 0
            base = f * frame_bytes
            for c in range(nchannels):
                off = base + c * 3
                val = raw_bytes[off] | (raw_bytes[off + 1] << 8) | (raw_bytes[off + 2] << 16)
                if val & 0x800000:
                    val -= 0x1000000
                total += val
            out[f] = total * inv_ch
        return out

    if sampwidth == 4:
        usable = (len(raw_bytes) // (4 * nchannels)) * (4 * nchannels)
        if usable == 0:
            return []
        pcm = array.array("i")
        pcm.frombytes(raw_bytes[:usable])
        scale = 1.0 / 2147483648.0
        if nchannels == 1:
            return [s * scale for s in pcm]
        inv_ch = scale / float(nchannels)
        n_frames = len(pcm) // nchannels
        out = [0.0] * n_frames
        for f in range(n_frames):
            base = f * nchannels
            total = 0
            for c in range(nchannels):
                total += pcm[base + c]
            out[f] = total * inv_ch
        return out

    raise ValueError(f"Unsupported WAV sample width: {sampwidth} bytes")


def resample_linear(samples, target_len):
    """Linearly resample a list of floats to target_len frames."""
    src_len = len(samples)
    if src_len == 0 or target_len <= 0:
        return []
    if src_len == target_len:
        return samples
    if src_len == 1:
        return [samples[0]] * target_len

    ratio = (src_len - 1) / float(max(1, target_len - 1))
    out = [0.0] * target_len
    last = src_len - 1
    for i in range(target_len):
        pos = i * ratio
        idx = int(pos)
        if idx >= last:
            out[i] = samples[last]
        else:
            frac = pos - idx
            out[i] = samples[idx] * (1.0 - frac) + samples[idx + 1] * frac
    return out


class StreamingWavReader:
    """Phase-accurate streaming WAV reader with continuous linear resampling."""

    def __init__(self, wf, dst_rate):
        self.wf = wf
        self.nch = wf.getnchannels()
        self.sw = wf.getsampwidth()
        self.sample_format = wf.getsampleformat() if hasattr(wf, "getsampleformat") else "pcm"
        self.src_rate = max(1, wf.getframerate())
        self.dst_rate = max(1, int(dst_rate))
        self.step = self.src_rate / float(self.dst_rate)
        self._use_c = _dsp is not None and _dsp.AVAILABLE
        self._use_np = (not self._use_c) and (_dsp is not None and _dsp.USE_NUMPY)
        if self._use_c:
            self._buf = array.array("d")
        elif self._use_np:
            self._buf = _dsp.NP.empty(0, dtype=_dsp.NP.float64)
        else:
            self._buf = []
        self._pos = 0.0
        self._eof = False

    def read(self, out_frames):
        """Read and resample up to out_frames mono floats at dst_rate with zero drift."""
        if out_frames <= 0:
            return _dsp.NP.empty(0, dtype=_dsp.NP.float64) if self._use_np else []
        if self.src_rate == self.dst_rate:
            raw = self.wf.readframes(out_frames)
            if not raw:
                return _dsp.NP.empty(0, dtype=_dsp.NP.float64) if self._use_np else []
            return decode_pcm_to_mono_float(raw, self.sw, self.nch, self.sample_format)

        needed = int(math.floor(self._pos + (out_frames - 1) * self.step)) + 2
        if self._use_np:
            np = _dsp.NP
            chunks = [self._buf] if self._buf.size > 0 else []
            cur_len = int(self._buf.size)
            while not self._eof and cur_len < needed:
                to_read = max(256, needed - cur_len)
                raw = self.wf.readframes(to_read)
                if not raw:
                    self._eof = True
                    break
                dec = decode_pcm_to_mono_float(raw, self.sw, self.nch, self.sample_format)
                if len(dec) > 0:
                    chunks.append(dec)
                    cur_len += len(dec)
            if not chunks:
                self._buf = np.empty(0, dtype=np.float64)
                return np.empty(0, dtype=np.float64)
            buf = chunks[0] if len(chunks) == 1 else np.concatenate(chunks)
            avail = int(buf.size)
            if avail == 0:
                self._buf = buf
                return np.empty(0, dtype=np.float64)

            if self._pos >= avail:
                count = 0
            else:
                max_steps = int(math.floor((avail - 1e-12 - self._pos) / self.step)) + 1
                count = min(out_frames, max(0, max_steps))
            if count <= 0:
                self._buf = buf
                return np.empty(0, dtype=np.float64)

            positions = self._pos + np.arange(count, dtype=np.float64) * self.step
            i0 = positions.astype(np.intp)
            valid = i0 < avail
            if not np.all(valid):
                positions = positions[valid]
                i0 = i0[valid]
                count = int(i0.size)
            if count == 0:
                self._buf = buf
                return np.empty(0, dtype=np.float64)

            frac = positions - i0
            i1 = np.minimum(i0 + 1, avail - 1)
            out = buf[i0] * (1.0 - frac) + buf[i1] * frac
            pos = self._pos + count * self.step

            drop = int(pos)
            if drop > 0:
                if drop >= avail:
                    self._buf = np.empty(0, dtype=np.float64)
                    self._pos = 0.0 if self._eof else (pos - avail)
                else:
                    self._buf = buf[drop:].copy()
                    self._pos = pos - drop
            else:
                self._buf = buf
                self._pos = pos
            return out

        while not self._eof and len(self._buf) < needed:
            to_read = max(256, needed - len(self._buf))
            raw = self.wf.readframes(to_read)
            if not raw:
                self._eof = True
                break
            self._buf.extend(decode_pcm_to_mono_float(raw, self.sw, self.nch, self.sample_format))

        buf = self._buf
        avail = len(buf)
        if avail == 0:
            return []

        if self._use_c:
            out = _dsp.alloc_f64(out_frames)
            out_pos = ctypes.c_double(self._pos)
            produced = _dsp.LIB.dsp_resample_linear_f64(
                _dsp.f64_ptr(buf),
                avail,
                self._pos,
                self.step,
                out_frames,
                _dsp.f64_ptr(out),
                ctypes.byref(out_pos),
            )
            pos = out_pos.value
            if produced < out_frames:
                out = out[:produced]
        else:
            pos = self._pos
            step = self.step
            out = []
            append = out.append
            last = avail - 1

            for _ in range(out_frames):
                i0 = int(pos)
                if i0 >= avail:
                    break
                if i0 < last:
                    frac = pos - i0
                    append(buf[i0] * (1.0 - frac) + buf[i0 + 1] * frac)
                else:
                    append(buf[last])
                pos += step

        drop = int(pos)
        if drop > 0:
            if drop >= avail:
                self._buf = array.array("d") if self._use_c else []
                self._pos = 0.0 if self._eof else (pos - avail)
            else:
                del self._buf[:drop]
                self._pos = pos - drop
        else:
            self._pos = pos
        return out

    def seek(self, target_sec):
        """Seek to target_sec preserving fractional sample alignment."""
        exact_frame = max(0.0, float(target_sec) * self.src_rate)
        nframes = self.wf.getnframes()
        if self._use_c:
            empty = array.array("d")
        elif self._use_np:
            empty = _dsp.NP.empty(0, dtype=_dsp.NP.float64)
        else:
            empty = []
        if exact_frame >= nframes:
            self.wf.setpos(nframes)
            self._buf = empty
            self._pos = 0.0
            self._eof = True
        else:
            base_frame = int(math.floor(exact_frame))
            self.wf.setpos(base_frame)
            self._buf = empty
            self._pos = exact_frame - base_frame
            self._eof = False

    def close(self):
        self.wf.close()


def _bin_stats(mono, use_np):
    if use_np and isinstance(mono, _dsp.NP.ndarray):
        np = _dsp.NP
        lo = min(0.0, float(np.min(mono)))
        hi = max(0.0, float(np.max(mono)))
        rms = math.sqrt(float(np.dot(mono, mono)) / float(mono.size))
    else:
        lo = 0.0
        hi = 0.0
        sum_sq = 0.0
        for s in mono:
            if s < lo:
                lo = s
            if s > hi:
                hi = s
            sum_sq += s * s
        rms = math.sqrt(sum_sq / float(len(mono)))
    return (max(-1.0, lo), min(1.0, hi), min(1.0, rms))


def extract_waveform_peaks(filepath, num_bins=2400, start_sec=None, end_sec=None):
    """
    Fast stdlib WAV envelope extractor for pro DAW waveform display.
    Supports both full-file overview extraction and high-resolution zoomed window extraction.
    Returns (bins_list, duration_sec) where each bin is (min_val, max_val, rms_val) in [-1.0, 1.0].
    """
    with open_wav_read(filepath) as wf:
        nch = wf.getnchannels()
        sw = wf.getsampwidth()
        sfmt = wf.getsampleformat()
        fr = max(1, wf.getframerate())
        nframes = wf.getnframes()
        duration_sec = nframes / float(fr)
        if nframes <= 0:
            return [], 0.0

        if start_sec is None:
            win_start_f = 0
        else:
            win_start_f = max(0, min(nframes - 1, int(math.floor(float(start_sec) * fr))))

        if end_sec is None:
            win_end_f = nframes
        else:
            win_end_f = max(win_start_f + 1, min(nframes, int(math.ceil(float(end_sec) * fr))))

        span_frames = win_end_f - win_start_f
        if span_frames <= 0:
            return [], duration_sec

        bins = min(int(num_bins), span_frames)
        frames_per_bin = span_frames / float(bins)
        sample_cap = 256 if start_sec is None else 512
        envelope = [(0.0, 0.0, 0.0)] * bins

        use_np = _dsp is not None and _dsp.USE_NUMPY
        if frames_per_bin <= sample_cap:
            wf.setpos(win_start_f)
            prev_f = win_start_f
            for b in range(bins):
                end_f = win_start_f + int((b + 1) * frames_per_bin)
                count = max(1, end_f - prev_f)
                prev_f += count
                raw = wf.readframes(count)
                if not raw:
                    break
                mono = decode_pcm_to_mono_float(raw, sw, nch, sfmt)
                if len(mono) > 0:
                    envelope[b] = _bin_stats(mono, use_np)
        else:
            for b in range(bins):
                start_f = win_start_f + int(b * frames_per_bin)
                end_f = win_start_f + int((b + 1) * frames_per_bin)
                count = max(1, min(sample_cap, end_f - start_f))
                wf.setpos(start_f)
                raw = wf.readframes(count)
                if not raw:
                    break
                mono = decode_pcm_to_mono_float(raw, sw, nch, sfmt)
                if len(mono) > 0:
                    envelope[b] = _bin_stats(mono, use_np)

        return envelope, duration_sec
