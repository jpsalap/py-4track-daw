"""64-bit stereo bus summing, FX chain execution, metering, limiting, and PCM/float packing."""
import array
import ctypes
import math
import random

try:
    import dsp_accel as _dsp
except Exception:
    _dsp = None


class MixGainSmoother:
    """Tracks per-channel L/R and master gains across live blocks for zipper-free linear ramping."""

    def __init__(self, num_channels=4, ramp_ms=10.0):
        self._num_channels = max(1, int(num_channels))
        self._ramp_ms = max(1.0, float(ramp_ms))
        self.reset()

    def reset(self):
        self._ch_gains = {}
        self._master_gain = None

    def ramp_frames(self, sample_rate, block_len):
        sr = max(1.0, float(sample_rate))
        return max(1, min(int(block_len), int(round(sr * self._ramp_ms * 0.001))))

    def step_channel(self, ch_idx, target_l, target_r):
        prev = self._ch_gains.get(ch_idx)
        self._ch_gains[ch_idx] = (target_l, target_r)
        if prev is None:
            return target_l, target_r
        return prev

    def step_master(self, target_gain):
        prev = self._master_gain
        self._master_gain = target_gain
        if prev is None:
            return target_gain
        return prev


def mix_stereo_chunk(
    channel_chunks,
    snapshots,
    sample_rate,
    offline_processors=None,
    out_levels=None,
    master_gain=1.0,
    out_master_levels=None,
    out_peaks=None,
    out_master_peaks=None,
    fx_executor=None,
    out_bit_depth=16,
    dither_tpdf=False,
    dither_rng=None,
    master_limiter=None,
    out_format="pcm",
    clamp_float=True,
    buffer_pool=None,
    skip_inaudible_fx=False,
    gain_smoother=None,
):
    """
    Process per-channel mono float chunks through enabled effects, polarity inversion,
    mute/solo logic, volume faders, constant-power stereo panning, master gain, and sum
    to stereo PCM or IEEE float32 bytes.
    """
    if out_levels is not None:
        for i in range(len(out_levels)):
            out_levels[i] = 0.0
    if out_peaks is not None:
        for i in range(len(out_peaks)):
            out_peaks[i] = 0.0
    if out_master_levels is not None:
        for i in range(len(out_master_levels)):
            out_master_levels[i] = 0.0
    if out_master_peaks is not None:
        for i in range(len(out_master_peaks)):
            out_master_peaks[i] = 0.0

    max_len = 0
    for chunk in channel_chunks:
        if len(chunk) > max_len:
            max_len = len(chunk)

    if max_len == 0:
        return b""

    any_solo = any(snap.solo for snap in snapshots)
    use_c = _dsp is not None and _dsp.AVAILABLE
    use_np = (not use_c) and (_dsp is not None and _dsp.USE_NUMPY)
    if buffer_pool is not None:
        master_left, master_right = buffer_pool.get_master_buffers(max_len)
        if use_c:
            ml_ptr = _dsp.f64_ptr(master_left)
            mr_ptr = _dsp.f64_ptr(master_right)
        elif use_np:
            np = _dsp.NP
    elif use_c:
        master_left = _dsp.alloc_f64(max_len)
        master_right = _dsp.alloc_f64(max_len)
        ml_ptr = _dsp.f64_ptr(master_left)
        mr_ptr = _dsp.f64_ptr(master_right)
    elif use_np:
        np = _dsp.NP
        master_left = np.zeros(max_len, dtype=np.float64)
        master_right = np.zeros(max_len, dtype=np.float64)
    else:
        master_left = [0.0] * max_len
        master_right = [0.0] * max_len
    half_pi = math.pi * 0.5
    sqrt2 = 1.4142135623730951
    inv_len = 1.0 / float(max_len)

    def _process_channel_fx(i, snap, samples):
        if offline_processors is not None:
            comp_proc, chorus_proc, trem_proc, delay_proc = offline_processors[i]
        else:
            comp_proc = snap.compressor
            chorus_proc = snap.chorus
            trem_proc = snap.tremolo
            delay_proc = snap.delay

        # Signal chain: Compressor -> Chorus -> Tremolo -> Delay
        if snap.compressor_enabled:
            samples = comp_proc.process(samples, sample_rate)
        if snap.chorus_enabled:
            samples = chorus_proc.process(samples, sample_rate)
        if snap.tremolo_enabled:
            samples = trem_proc.process(samples, sample_rate)
        if snap.delay_enabled:
            samples = delay_proc.process(samples, sample_rate)
        return samples

    prepared = []
    for i, snap in enumerate(snapshots):
        if skip_inaudible_fx:
            is_audible = (not snap.mute) and (not any_solo or snap.solo) and snap.volume > 0.0
            if not is_audible:
                continue
        chunk = channel_chunks[i]
        if len(chunk) == 0:
            if snap.filepath and (snap.delay_enabled or snap.chorus_enabled):
                if use_c:
                    samples = _dsp.alloc_f64(max_len)
                elif use_np:
                    samples = np.zeros(max_len, dtype=np.float64)
                else:
                    samples = [0.0] * max_len
            else:
                continue
        elif len(chunk) < max_len:
            pad_len = max_len - len(chunk)
            if use_c:
                samples = _dsp.as_f64_array(chunk) + _dsp.alloc_f64(pad_len)
            elif use_np:
                samples = np.concatenate(
                    (np.asarray(chunk, dtype=np.float64), np.zeros(pad_len, dtype=np.float64))
                )
            else:
                samples = list(chunk) + [0.0] * pad_len
        else:
            samples = chunk
        prepared.append((i, snap, samples))

    has_parallel_fx = (
        fx_executor is not None
        and (use_c or use_np)
        and sum(
            1
            for _, s, _ in prepared
            if s.compressor_enabled or s.chorus_enabled or s.tremolo_enabled or s.delay_enabled
        )
        >= 2
    )
    if has_parallel_fx:
        futures = [
            (i, snap, fx_executor.submit(_process_channel_fx, i, snap, samples))
            for i, snap, samples in prepared
        ]
        processed = [(i, snap, fut.result()) for i, snap, fut in futures]
    else:
        processed = [
            (i, snap, _process_channel_fx(i, snap, samples))
            for i, snap, samples in prepared
        ]

    for i, snap, samples in processed:
        is_audible = (not snap.mute) and (not any_solo or snap.solo)
        if not is_audible or snap.volume <= 0.0:
            l_gain = 0.0
            r_gain = 0.0
            abs_gain = 0.0
        else:
            gain = -snap.volume if snap.polarity_invert else snap.volume
            abs_gain = abs(gain)
            angle = snap.pan * half_pi
            l_gain = gain * math.cos(angle)
            r_gain = gain * math.sin(angle)

        if gain_smoother is not None:
            prev_l, prev_r = gain_smoother.step_channel(i, l_gain, r_gain)
            needs_ramp = abs(prev_l - l_gain) > 1e-9 or abs(prev_r - r_gain) > 1e-9
        else:
            prev_l, prev_r = l_gain, r_gain
            needs_ramp = False

        if not needs_ramp and l_gain == 0.0 and r_gain == 0.0:
            continue

        want_vu = out_levels is not None and i < len(out_levels)
        want_pk = out_peaks is not None and i < len(out_peaks)

        if needs_ramp:
            ramp_n = gain_smoother.ramp_frames(sample_rate, max_len)
            if use_c and getattr(_dsp, "HAS_MIX_RAMP", False):
                s_arr = _dsp.as_f64_array(samples)
                if want_vu or want_pk:
                    vu_c = ctypes.c_double(0.0)
                    pk_c = ctypes.c_double(0.0)
                    _dsp.LIB.dsp_mix_channel_accum_ramp(
                        _dsp.f64_ptr(s_arr),
                        max_len,
                        prev_l,
                        l_gain,
                        prev_r,
                        r_gain,
                        ramp_n,
                        abs_gain,
                        ml_ptr,
                        mr_ptr,
                        1,
                        ctypes.byref(vu_c),
                        ctypes.byref(pk_c),
                    )
                    if want_vu:
                        out_levels[i] = vu_c.value
                    if want_pk:
                        out_peaks[i] = pk_c.value
                else:
                    _dsp.LIB.dsp_mix_channel_accum_ramp(
                        _dsp.f64_ptr(s_arr),
                        max_len,
                        prev_l,
                        l_gain,
                        prev_r,
                        r_gain,
                        ramp_n,
                        abs_gain,
                        ml_ptr,
                        mr_ptr,
                        0,
                        None,
                        None,
                    )
            elif use_np:
                s_np = np.asarray(samples, dtype=np.float64)
                t_ramp = (np.arange(1, ramp_n + 1, dtype=np.float64)) / float(ramp_n)
                if ramp_n < max_len:
                    lg_vec = np.empty(max_len, dtype=np.float64)
                    rg_vec = np.empty(max_len, dtype=np.float64)
                    lg_vec[:ramp_n] = prev_l + (l_gain - prev_l) * t_ramp
                    rg_vec[:ramp_n] = prev_r + (r_gain - prev_r) * t_ramp
                    lg_vec[ramp_n:] = l_gain
                    rg_vec[ramp_n:] = r_gain
                else:
                    lg_vec = prev_l + (l_gain - prev_l) * t_ramp
                    rg_vec = prev_r + (r_gain - prev_r) * t_ramp
                master_left += s_np * lg_vec
                master_right += s_np * rg_vec
                if want_vu:
                    out_levels[i] = math.sqrt(float(np.dot(s_np, s_np)) * inv_len) * sqrt2 * abs_gain
                if want_pk:
                    out_peaks[i] = float(np.max(np.abs(s_np))) * abs_gain
            else:
                inv_ramp = 1.0 / float(ramp_n)
                dl = (l_gain - prev_l) * inv_ramp
                dr = (r_gain - prev_r) * inv_ramp
                lg = prev_l
                rg = prev_r
                sum_sq = 0.0
                ch_peak = 0.0
                for j in range(max_len):
                    if j < ramp_n:
                        lg += dl
                        rg += dr
                    else:
                        lg = l_gain
                        rg = r_gain
                    s = samples[j]
                    if want_vu or want_pk:
                        sum_sq += s * s
                        a = s if s >= 0.0 else -s
                        if a > ch_peak:
                            ch_peak = a
                    master_left[j] += s * lg
                    master_right[j] += s * rg
                if want_vu:
                    out_levels[i] = math.sqrt(sum_sq * inv_len) * sqrt2 * abs_gain
                if want_pk:
                    out_peaks[i] = ch_peak * abs_gain
            continue

        if use_c:
            s_arr = _dsp.as_f64_array(samples)
            if want_vu or want_pk:
                vu_c = ctypes.c_double(0.0)
                pk_c = ctypes.c_double(0.0)
                _dsp.LIB.dsp_mix_channel_accum(
                    _dsp.f64_ptr(s_arr),
                    max_len,
                    l_gain,
                    r_gain,
                    abs_gain,
                    ml_ptr,
                    mr_ptr,
                    1,
                    ctypes.byref(vu_c),
                    ctypes.byref(pk_c),
                )
                if want_vu:
                    out_levels[i] = vu_c.value
                if want_pk:
                    out_peaks[i] = pk_c.value
            else:
                _dsp.LIB.dsp_mix_channel_accum(
                    _dsp.f64_ptr(s_arr),
                    max_len,
                    l_gain,
                    r_gain,
                    abs_gain,
                    ml_ptr,
                    mr_ptr,
                    0,
                    None,
                    None,
                )
        elif use_np:
            s_np = np.asarray(samples, dtype=np.float64)
            master_left += s_np * l_gain
            master_right += s_np * r_gain
            if want_vu:
                out_levels[i] = math.sqrt(float(np.dot(s_np, s_np)) * inv_len) * sqrt2 * abs_gain
            if want_pk:
                out_peaks[i] = float(np.max(np.abs(s_np))) * abs_gain
        elif want_vu or want_pk:
            sum_sq = 0.0
            ch_peak = 0.0
            for j in range(max_len):
                s = samples[j]
                sum_sq += s * s
                a = s if s >= 0.0 else -s
                if a > ch_peak:
                    ch_peak = a
                master_left[j] += s * l_gain
                master_right[j] += s * r_gain
            if want_vu:
                out_levels[i] = math.sqrt(sum_sq * inv_len) * sqrt2 * abs_gain
            if want_pk:
                out_peaks[i] = ch_peak * abs_gain
        else:
            for j in range(max_len):
                s = samples[j]
                master_left[j] += s * l_gain
                master_right[j] += s * r_gain

    m_gain = float(master_gain)
    if gain_smoother is not None:
        prev_m = gain_smoother.step_master(m_gain)
        if abs(prev_m - m_gain) > 1e-9:
            m_ramp_n = gain_smoother.ramp_frames(sample_rate, max_len)
            if use_np:
                t_m = (np.arange(1, m_ramp_n + 1, dtype=np.float64)) / float(m_ramp_n)
                if m_ramp_n < max_len:
                    mg_vec = np.empty(max_len, dtype=np.float64)
                    mg_vec[:m_ramp_n] = prev_m + (m_gain - prev_m) * t_m
                    mg_vec[m_ramp_n:] = m_gain
                else:
                    mg_vec = prev_m + (m_gain - prev_m) * t_m
                master_left *= mg_vec
                master_right *= mg_vec
            else:
                dm = (m_gain - prev_m) / float(m_ramp_n)
                mg = prev_m
                for j in range(max_len):
                    if j < m_ramp_n:
                        mg += dm
                    else:
                        mg = m_gain
                    master_left[j] *= mg
                    master_right[j] *= mg
            m_gain = 1.0
    if master_limiter is not None:
        master_limiter.process_stereo_inplace(
            master_left, master_right, max_len, sample_rate, pre_gain=m_gain
        )
        pack_gain = 1.0
    else:
        pack_gain = m_gain

    want_m_vu = out_master_levels is not None and len(out_master_levels) >= 2
    want_m_pk = out_master_peaks is not None and len(out_master_peaks) >= 2

    if out_format == "float32":
        clamp_flag = 1 if clamp_float else 0
        if use_c and getattr(_dsp, "HAS_FLOAT_IO", False):
            out_n = max_len * 2
            out_f32 = (
                buffer_pool.get_out_f32(out_n) if buffer_pool is not None else _dsp.alloc_f32(out_n)
            )
            if want_m_vu or want_m_pk:
                vl_c = ctypes.c_double(0.0)
                vr_c = ctypes.c_double(0.0)
                pl_c = ctypes.c_double(0.0)
                pr_c = ctypes.c_double(0.0)
                _dsp.LIB.dsp_master_pack_f32(
                    ml_ptr,
                    mr_ptr,
                    max_len,
                    pack_gain,
                    clamp_flag,
                    _dsp.f32_ptr(out_f32),
                    1,
                    ctypes.byref(vl_c),
                    ctypes.byref(vr_c),
                    ctypes.byref(pl_c),
                    ctypes.byref(pr_c),
                )
                if want_m_vu:
                    out_master_levels[0] = vl_c.value
                    out_master_levels[1] = vr_c.value
                if want_m_pk:
                    out_master_peaks[0] = pl_c.value
                    out_master_peaks[1] = pr_c.value
            else:
                _dsp.LIB.dsp_master_pack_f32(
                    ml_ptr,
                    mr_ptr,
                    max_len,
                    pack_gain,
                    clamp_flag,
                    _dsp.f32_ptr(out_f32),
                    0,
                    None,
                    None,
                    None,
                    None,
                )
            if len(out_f32) == out_n:
                return out_f32.tobytes()
            return memoryview(out_f32)[:out_n].tobytes()

        if use_np:
            lv = master_left * pack_gain
            rv = master_right * pack_gain
            lv = np.where(np.isfinite(lv), lv, 0.0)
            rv = np.where(np.isfinite(rv), rv, 0.0)
            if want_m_vu:
                out_master_levels[0] = math.sqrt(float(np.dot(lv, lv)) * inv_len) * sqrt2
                out_master_levels[1] = math.sqrt(float(np.dot(rv, rv)) * inv_len) * sqrt2
            if want_m_pk:
                out_master_peaks[0] = float(np.max(np.abs(lv)))
                out_master_peaks[1] = float(np.max(np.abs(rv)))
            if clamp_flag:
                lv = np.clip(lv, -1.0, 1.0)
                rv = np.clip(rv, -1.0, 1.0)
            out_f32 = np.empty(max_len * 2, dtype="<f4")
            out_f32[0::2] = lv
            out_f32[1::2] = rv
            return out_f32.tobytes()

        stereo_f32 = array.array("f", [0.0] * (max_len * 2))
        l_sq = 0.0
        r_sq = 0.0
        l_pk = 0.0
        r_pk = 0.0
        isfinite = math.isfinite
        for j in range(max_len):
            lv = master_left[j] * pack_gain
            rv = master_right[j] * pack_gain
            if not isfinite(lv):
                lv = 0.0
            if not isfinite(rv):
                rv = 0.0
            if want_m_vu or want_m_pk:
                l_sq += lv * lv
                r_sq += rv * rv
                al = lv if lv >= 0.0 else -lv
                ar = rv if rv >= 0.0 else -rv
                if al > l_pk:
                    l_pk = al
                if ar > r_pk:
                    r_pk = ar
            if clamp_flag:
                if lv > 1.0:
                    lv = 1.0
                elif lv < -1.0:
                    lv = -1.0
                if rv > 1.0:
                    rv = 1.0
                elif rv < -1.0:
                    rv = -1.0
            stereo_f32[j * 2] = lv
            stereo_f32[j * 2 + 1] = rv
        if want_m_vu:
            out_master_levels[0] = math.sqrt(l_sq * inv_len) * sqrt2
            out_master_levels[1] = math.sqrt(r_sq * inv_len) * sqrt2
        if want_m_pk:
            out_master_peaks[0] = l_pk
            out_master_peaks[1] = r_pk
        return stereo_f32.tobytes()

    bit_depth = int(out_bit_depth) if int(out_bit_depth) in (16, 24, 32) else 16
    use_dither = bool(dither_tpdf) and (bit_depth < 32)
    sampwidth = bit_depth // 8

    if use_c:
        out_nbytes = max_len * 2 * sampwidth
        out_u8 = (
            buffer_pool.get_out_u8(out_nbytes)
            if buffer_pool is not None
            else _dsp.alloc_u8(out_nbytes)
        )
        rng_ptr = ctypes.byref(dither_rng) if (use_dither and dither_rng is not None) else None
        if want_m_vu or want_m_pk:
            vl_c = ctypes.c_double(0.0)
            vr_c = ctypes.c_double(0.0)
            pl_c = ctypes.c_double(0.0)
            pr_c = ctypes.c_double(0.0)
            _dsp.LIB.dsp_master_pack_pcm(
                ml_ptr,
                mr_ptr,
                max_len,
                pack_gain,
                bit_depth,
                1 if use_dither else 0,
                rng_ptr,
                _dsp.u8_ptr(out_u8),
                1,
                ctypes.byref(vl_c),
                ctypes.byref(vr_c),
                ctypes.byref(pl_c),
                ctypes.byref(pr_c),
            )
            if want_m_vu:
                out_master_levels[0] = vl_c.value
                out_master_levels[1] = vr_c.value
            if want_m_pk:
                out_master_peaks[0] = pl_c.value
                out_master_peaks[1] = pr_c.value
        else:
            _dsp.LIB.dsp_master_pack_pcm(
                ml_ptr,
                mr_ptr,
                max_len,
                pack_gain,
                bit_depth,
                1 if use_dither else 0,
                rng_ptr,
                _dsp.u8_ptr(out_u8),
                0,
                None,
                None,
                None,
                None,
            )
        if len(out_u8) == out_nbytes:
            return out_u8.tobytes()
        return memoryview(out_u8)[:out_nbytes].tobytes()

    if use_np:
        if bit_depth == 24:
            scale, q_min, q_max = 8388608.0, -8388608.0, 8388607.0
        elif bit_depth == 32:
            scale, q_min, q_max = 2147483648.0, -2147483648.0, 2147483647.0
        else:
            scale, q_min, q_max = 32768.0, -32768.0, 32767.0

        lv = master_left * pack_gain
        rv = master_right * pack_gain
        lv = np.where(np.isfinite(lv), lv, 0.0)
        rv = np.where(np.isfinite(rv), rv, 0.0)
        if want_m_vu:
            out_master_levels[0] = math.sqrt(float(np.dot(lv, lv)) * inv_len) * sqrt2
            out_master_levels[1] = math.sqrt(float(np.dot(rv, rv)) * inv_len) * sqrt2
        if want_m_pk:
            out_master_peaks[0] = float(np.max(np.abs(lv)))
            out_master_peaks[1] = float(np.max(np.abs(rv)))

        sl = np.clip(lv, -1.0, 1.0) * scale
        sr = np.clip(rv, -1.0, 1.0) * scale
        if use_dither:
            if dither_rng is not None:
                seed = int(dither_rng.value) & 0xFFFFFFFFFFFFFFFF
                rng = np.random.default_rng(seed)
                dither_rng.value = int(rng.integers(1, (1 << 63) - 1))
            else:
                rng = np.random.default_rng()
            sl = sl + (rng.random(max_len) - rng.random(max_len))
            sr = sr + (rng.random(max_len) - rng.random(max_len))

        ql = np.clip(np.rint(sl), q_min, q_max)
        qr = np.clip(np.rint(sr), q_min, q_max)

        if bit_depth == 16:
            out16 = np.empty(max_len * 2, dtype="<i2")
            out16[0::2] = ql.astype(np.int16)
            out16[1::2] = qr.astype(np.int16)
            return out16.tobytes()
        if bit_depth == 32:
            out32 = np.empty(max_len * 2, dtype="<i4")
            out32[0::2] = ql.astype(np.int32)
            out32[1::2] = qr.astype(np.int32)
            return out32.tobytes()
        out32 = np.empty(max_len * 2, dtype="<i4")
        out32[0::2] = ql.astype(np.int32)
        out32[1::2] = qr.astype(np.int32)
        return out32.view(np.uint8).reshape(max_len * 2, 4)[:, :3].tobytes()

    if bit_depth == 24:
        scale, q_min, q_max = 8388608.0, -8388608, 8388607
        out_24 = bytearray(max_len * 6)
    elif bit_depth == 32:
        scale, q_min, q_max = 2147483648.0, -2147483648, 2147483647
        stereo32 = array.array("i", [0] * (max_len * 2))
    else:
        scale, q_min, q_max = 32768.0, -32768, 32767
        stereo16 = array.array("h", [0] * (max_len * 2))

    rand = random.random
    l_sq = 0.0
    r_sq = 0.0
    l_pk = 0.0
    r_pk = 0.0
    off24 = 0

    for j in range(max_len):
        lv = master_left[j] * pack_gain
        rv = master_right[j] * pack_gain
        if not math.isfinite(lv):
            lv = 0.0
        if not math.isfinite(rv):
            rv = 0.0
        if want_m_vu or want_m_pk:
            l_sq += lv * lv
            r_sq += rv * rv
            al = lv if lv >= 0.0 else -lv
            ar = rv if rv >= 0.0 else -rv
            if al > l_pk:
                l_pk = al
            if ar > r_pk:
                r_pk = ar
        if lv > 1.0:
            lv = 1.0
        elif lv < -1.0:
            lv = -1.0
        if rv > 1.0:
            rv = 1.0
        elif rv < -1.0:
            rv = -1.0

        sl = lv * scale
        sr = rv * scale
        if use_dither:
            sl += rand() - rand()
            sr += rand() - rand()
        ql = int(round(sl))
        qr = int(round(sr))
        if ql > q_max:
            ql = q_max
        elif ql < q_min:
            ql = q_min
        if qr > q_max:
            qr = q_max
        elif qr < q_min:
            qr = q_min

        if bit_depth == 16:
            stereo16[j * 2] = ql
            stereo16[j * 2 + 1] = qr
        elif bit_depth == 24:
            ul = ql & 0xFFFFFF
            ur = qr & 0xFFFFFF
            out_24[off24] = ul & 0xFF
            out_24[off24 + 1] = (ul >> 8) & 0xFF
            out_24[off24 + 2] = (ul >> 16) & 0xFF
            out_24[off24 + 3] = ur & 0xFF
            out_24[off24 + 4] = (ur >> 8) & 0xFF
            out_24[off24 + 5] = (ur >> 16) & 0xFF
            off24 += 6
        else:
            stereo32[j * 2] = ql
            stereo32[j * 2 + 1] = qr

    if want_m_vu:
        out_master_levels[0] = math.sqrt(l_sq * inv_len) * sqrt2
        out_master_levels[1] = math.sqrt(r_sq * inv_len) * sqrt2
    if want_m_pk:
        out_master_peaks[0] = l_pk
        out_master_peaks[1] = r_pk

    if bit_depth == 24:
        return bytes(out_24)
    if bit_depth == 32:
        return stereo32.tobytes()
    return stereo16.tobytes()
