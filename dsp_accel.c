/*
 * Mini-DAW Native C DSP Accelerator
 * Compiled to libminidaw_dsp.dylib and loaded via Python ctypes with automatic
 * pure-Python fallback. Uses IEEE-754 double precision to match Python DSP math.
 */
#include <float.h>
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

#define SQRT2_VAL 1.4142135623730951
#define DENORMAL_FLOOR 1e-30

/* Alignment- and strict-aliasing-safe scalar helpers (zero-overhead at -O3). */
static inline int16_t _read_i16(const uint8_t *p) {
    int16_t v;
    memcpy(&v, p, sizeof(v));
    return v;
}

static inline int32_t _read_i32(const uint8_t *p) {
    int32_t v;
    memcpy(&v, p, sizeof(v));
    return v;
}

static inline float _read_f32(const uint8_t *p) {
    float v;
    memcpy(&v, p, sizeof(v));
    return v;
}

static inline double _read_f64(const uint8_t *p) {
    double v;
    memcpy(&v, p, sizeof(v));
    return v;
}

static inline void _write_i16(uint8_t *p, int16_t v) {
    memcpy(p, &v, sizeof(v));
}

static inline void _write_i32(uint8_t *p, int32_t v) {
    memcpy(p, &v, sizeof(v));
}

static inline double _wrap_phase(double phase, double two_pi) {
    if (!isfinite(phase)) {
        return 0.0;
    }
    if (phase >= two_pi || phase < 0.0) {
        phase = fmod(phase, two_pi);
        if (phase < 0.0) {
            phase += two_pi;
        }
    }
    return phase;
}

/* Decode 8/16/24/32-bit little-endian PCM WAV bytes to mono double [-1.0, 1.0]. */
size_t dsp_decode_pcm_to_mono_f64(
    const uint8_t *raw,
    size_t nbytes,
    int sampwidth,
    int nchannels,
    double *out
) {
    if (!raw || !out || nbytes == 0 || sampwidth <= 0 || nchannels <= 0) {
        return 0;
    }

    size_t frame_bytes = (size_t)sampwidth * (size_t)nchannels;
    if (frame_bytes == 0) {
        return 0;
    }
    size_t n_frames = nbytes / frame_bytes;

    if (sampwidth == 2) {
        const double scale = 1.0 / 32768.0;
        if (nchannels == 1) {
            for (size_t i = 0; i < n_frames; ++i) {
                out[i] = (double)_read_i16(raw + i * 2) * scale;
            }
        } else if (nchannels == 2) {
            const double inv_ch = scale * 0.5;
            for (size_t i = 0; i < n_frames; ++i) {
                const uint8_t *p = raw + i * 4;
                out[i] = (double)((int32_t)_read_i16(p) + (int32_t)_read_i16(p + 2)) * inv_ch;
            }
        } else {
            const double inv_ch = scale / (double)nchannels;
            for (size_t f = 0; f < n_frames; ++f) {
                const uint8_t *base = raw + f * frame_bytes;
                int64_t total = 0;
                for (int c = 0; c < nchannels; ++c) {
                    total += (int64_t)_read_i16(base + (size_t)c * 2);
                }
                out[f] = (double)total * inv_ch;
            }
        }
        return n_frames;
    }

    if (sampwidth == 1) {
        const double scale = 1.0 / 128.0;
        if (nchannels == 1) {
            for (size_t i = 0; i < n_frames; ++i) {
                out[i] = (double)((int)raw[i] - 128) * scale;
            }
        } else {
            const double inv_ch = scale / (double)nchannels;
            for (size_t f = 0; f < n_frames; ++f) {
                size_t base = f * (size_t)nchannels;
                int64_t total = 0;
                for (int c = 0; c < nchannels; ++c) {
                    total += (int64_t)((int)raw[base + (size_t)c] - 128);
                }
                out[f] = (double)total * inv_ch;
            }
        }
        return n_frames;
    }

    if (sampwidth == 3) {
        const double inv_ch = (1.0 / 8388608.0) / (double)nchannels;
        for (size_t f = 0; f < n_frames; ++f) {
            size_t base = f * frame_bytes;
            int64_t total = 0;
            for (int c = 0; c < nchannels; ++c) {
                size_t off = base + (size_t)c * 3;
                int32_t val = (int32_t)raw[off]
                            | ((int32_t)raw[off + 1] << 8)
                            | ((int32_t)raw[off + 2] << 16);
                if (val & 0x800000) {
                    val -= 0x1000000;
                }
                total += (int64_t)val;
            }
            out[f] = (double)total * inv_ch;
        }
        return n_frames;
    }

    if (sampwidth == 4) {
        const double scale = 1.0 / 2147483648.0;
        if (nchannels == 1) {
            for (size_t i = 0; i < n_frames; ++i) {
                out[i] = (double)_read_i32(raw + i * 4) * scale;
            }
        } else {
            const double inv_ch = scale / (double)nchannels;
            for (size_t f = 0; f < n_frames; ++f) {
                const uint8_t *base = raw + f * frame_bytes;
                int64_t total = 0;
                for (int c = 0; c < nchannels; ++c) {
                    total += (int64_t)_read_i32(base + (size_t)c * 4);
                }
                out[f] = (double)total * inv_ch;
            }
        }
        return n_frames;
    }

    return 0;
}

/* Phase-accurate streaming linear resampler. */
size_t dsp_resample_linear_f64(
    const double *buf,
    size_t avail,
    double pos,
    double step,
    size_t max_out,
    double *out,
    double *out_pos
) {
    if (!buf || !out || avail == 0 || max_out == 0 || !isfinite(pos) || !isfinite(step) || pos < 0.0 || step < 0.0) {
        if (out_pos) {
            *out_pos = isfinite(pos) && pos >= 0.0 ? pos : 0.0;
        }
        return 0;
    }

    size_t produced = 0;
    size_t last = avail - 1;
    const double avail_d = (double)avail;
    for (size_t k = 0; k < max_out; ++k) {
        if (!isfinite(pos) || pos < 0.0 || pos >= avail_d) {
            break;
        }
        size_t i0 = (size_t)pos;
        if (i0 >= avail) {
            break;
        }
        if (i0 < last) {
            double frac = pos - (double)i0;
            out[produced++] = buf[i0] * (1.0 - frac) + buf[i0 + 1] * frac;
        } else {
            out[produced++] = buf[last];
        }
        pos += step;
    }

    if (out_pos) {
        *out_pos = pos;
    }
    return produced;
}

/* Peak dynamic range compressor with attack/release envelope and makeup gain. */
void dsp_compressor_process(
    const double *in,
    double *out,
    size_t n,
    double sample_rate,
    double threshold_db,
    double ratio,
    double attack_ms,
    double release_ms,
    double makeup_db,
    double *env_io
) {
    if (!in || !out || !env_io || n == 0) {
        return;
    }

    double sr = (isfinite(sample_rate) && sample_rate > 1.0) ? sample_rate : 1.0;
    if (!isfinite(attack_ms) || attack_ms < 0.0) attack_ms = 0.0;
    if (!isfinite(release_ms) || release_ms < 0.0) release_ms = 0.0;
    if (!isfinite(threshold_db)) threshold_db = 0.0;
    if (!isfinite(ratio) || ratio < 1.0) ratio = 1.0;
    if (!isfinite(makeup_db)) makeup_db = 0.0;

    double att_samples = attack_ms * 0.001 * sr;
    double rel_samples = release_ms * 0.001 * sr;
    if (att_samples < 1.0) att_samples = 1.0;
    if (rel_samples < 1.0) rel_samples = 1.0;

    double attack_c = exp(-1.0 / att_samples);
    double release_c = exp(-1.0 / rel_samples);
    double one_minus_att = 1.0 - attack_c;
    double one_minus_rel = 1.0 - release_c;

    double thresh_lin = pow(10.0, threshold_db / 20.0);
    if (!isfinite(thresh_lin) || thresh_lin < 1e-9) {
        thresh_lin = 1e-9;
    }
    double inv_thresh = 1.0 / thresh_lin;
    double slope = (1.0 / ratio) - 1.0;
    double makeup_lin = pow(10.0, makeup_db / 20.0);
    if (!isfinite(makeup_lin)) {
        makeup_lin = 1.0;
    }
    double env = *env_io;
    if (!isfinite(env) || env < 0.0) {
        env = 0.0;
    }

    for (size_t i = 0; i < n; ++i) {
        double x = in[i];
        if (!isfinite(x)) {
            x = 0.0;
        }
        double ax = x >= 0.0 ? x : -x;
        if (ax > env) {
            env = attack_c * env + one_minus_att * ax;
        } else {
            env = release_c * env + one_minus_rel * ax;
        }
        if (env < DENORMAL_FLOOR) {
            env = 0.0;
        }

        double gain = makeup_lin;
        if (env > thresh_lin && slope < 0.0) {
            gain = pow(env * inv_thresh, slope) * makeup_lin;
        }
        out[i] = x * gain;
    }

    *env_io = env;
}

/* Modulated delay-line chorus with fractional linear interpolation. */
void dsp_chorus_process(
    const double *in,
    double *out,
    size_t n,
    double sample_rate,
    double rate,
    double depth_ms,
    double base_delay_ms,
    double mix,
    double *buf,
    size_t buf_len,
    size_t *write_idx_io,
    double *phase_io
) {
    if (!in || !out || !buf || !write_idx_io || !phase_io || n == 0 || buf_len < 3) {
        return;
    }
    if (!isfinite(sample_rate) || sample_rate <= 0.0) {
        for (size_t i = 0; i < n; ++i) {
            out[i] = isfinite(in[i]) ? in[i] : 0.0;
        }
        return;
    }

    if (!isfinite(rate)) rate = 0.0;
    if (!isfinite(depth_ms) || depth_ms < 0.0) depth_ms = 0.0;
    if (!isfinite(base_delay_ms) || base_delay_ms < 0.0) base_delay_ms = 0.0;
    if (!isfinite(mix)) mix = 0.0;
    else if (mix < 0.0) mix = 0.0;
    else if (mix > 1.0) mix = 1.0;

    size_t write_idx = *write_idx_io;
    if (write_idx >= buf_len) {
        write_idx %= buf_len;
    }
    const double two_pi = 2.0 * M_PI;
    double phase = _wrap_phase(*phase_io, two_pi);
    const double phase_inc = two_pi * rate / sample_rate;
    const double ms_to_samples = sample_rate * 0.001;
    const double base_samples = base_delay_ms * ms_to_samples;
    const double depth_samples = depth_ms * ms_to_samples;
    const double max_d = (double)(buf_len - 2);
    const double dry = 1.0 - mix;
    const double buf_len_d = (double)buf_len;

    for (size_t i = 0; i < n; ++i) {
        double x = in[i];
        if (!isfinite(x)) {
            x = 0.0;
        }
        buf[write_idx] = x;

        double d = base_samples + depth_samples * sin(phase);
        if (!isfinite(d) || d < 1.0) {
            d = 1.0;
        } else if (d > max_d) {
            d = max_d;
        }

        double read_pos = (double)write_idx - d;
        if (read_pos < 0.0) {
            read_pos += buf_len_d;
        }
        if (read_pos < 0.0) {
            read_pos = 0.0;
        }

        size_t idx0 = (size_t)read_pos;
        double frac;
        if (idx0 >= buf_len) {
            idx0 = 0;
            frac = 0.0;
        } else {
            frac = read_pos - (double)idx0;
        }
        size_t idx1 = idx0 + 1;
        if (idx1 >= buf_len) {
            idx1 = 0;
        }

        double wet = buf[idx0] * (1.0 - frac) + buf[idx1] * frac;
        out[i] = x * dry + wet * mix;

        phase = _wrap_phase(phase + phase_inc, two_pi);

        write_idx += 1;
        if (write_idx >= buf_len) {
            write_idx = 0;
        }
    }

    *write_idx_io = write_idx;
    *phase_io = phase;
}

/* Continuous-phase LFO tremolo. */
void dsp_tremolo_process(
    const double *in,
    double *out,
    size_t n,
    double sample_rate,
    double rate,
    double depth,
    double *phase_io
) {
    if (!in || !out || !phase_io || n == 0) {
        return;
    }
    if (!isfinite(sample_rate) || sample_rate <= 0.0) {
        for (size_t i = 0; i < n; ++i) {
            out[i] = isfinite(in[i]) ? in[i] : 0.0;
        }
        return;
    }

    if (!isfinite(rate)) rate = 0.0;
    if (!isfinite(depth)) depth = 0.0;
    else if (depth < 0.0) depth = 0.0;
    else if (depth > 1.0) depth = 1.0;

    const double two_pi = 2.0 * M_PI;
    const double phase_inc = two_pi * rate / sample_rate;
    double phase = _wrap_phase(*phase_io, two_pi);

    if (depth <= 0.0) {
        for (size_t i = 0; i < n; ++i) {
            double x = in[i];
            out[i] = isfinite(x) ? x : 0.0;
        }
        *phase_io = _wrap_phase(phase + phase_inc * (double)n, two_pi);
        return;
    }

    const double base = 1.0 - depth;
    const double half_depth = 0.5 * depth;

    for (size_t i = 0; i < n; ++i) {
        double x = in[i];
        if (!isfinite(x)) {
            x = 0.0;
        }
        double gain = base + half_depth * (1.0 + sin(phase));
        out[i] = x * gain;
        phase = _wrap_phase(phase + phase_inc, two_pi);
    }

    *phase_io = phase;
}

/* Feedback ring-buffer delay. */
void dsp_delay_process(
    const double *in,
    double *out,
    size_t n,
    double sample_rate,
    double delay_ms,
    double feedback,
    double mix,
    double *buf,
    size_t buf_len,
    size_t *write_idx_io
) {
    if (!in || !out || !buf || !write_idx_io || n == 0 || buf_len < 2) {
        return;
    }
    if (!isfinite(sample_rate) || sample_rate <= 0.0) {
        for (size_t i = 0; i < n; ++i) {
            out[i] = isfinite(in[i]) ? in[i] : 0.0;
        }
        return;
    }

    if (!isfinite(feedback)) feedback = 0.0;
    else if (feedback < 0.0) feedback = 0.0;
    else if (feedback > 0.95) feedback = 0.95;
    if (!isfinite(mix)) mix = 0.0;
    else if (mix < 0.0) mix = 0.0;
    else if (mix > 1.0) mix = 1.0;

    size_t write_idx = *write_idx_io;
    if (write_idx >= buf_len) {
        write_idx %= buf_len;
    }
    double ds = delay_ms * sample_rate * 0.001;
    const double max_ds = (double)(buf_len - 1);
    if (!isfinite(ds) || ds < 1.0) {
        ds = 1.0;
    } else if (ds > max_ds) {
        ds = max_ds;
    }
    size_t delay_samples = (size_t)ds;
    const double dry = 1.0 - mix;

    for (size_t i = 0; i < n; ++i) {
        double x = in[i];
        if (!isfinite(x)) {
            x = 0.0;
        }
        size_t read_idx = (write_idx >= delay_samples)
            ? (write_idx - delay_samples)
            : (write_idx + buf_len - delay_samples);

        double delayed = buf[read_idx];
        if (!isfinite(delayed)) {
            delayed = 0.0;
        }
        double fb_val = x + delayed * feedback;
        if (fb_val > 1.0) {
            fb_val = 1.0 + 0.5 * tanh((fb_val - 1.0) * 2.0);
        } else if (fb_val < -1.0) {
            fb_val = -1.0 - 0.5 * tanh((-fb_val - 1.0) * 2.0);
        } else if (fb_val > -DENORMAL_FLOOR && fb_val < DENORMAL_FLOOR) {
            fb_val = 0.0;
        }
        buf[write_idx] = fb_val;
        out[i] = x * dry + delayed * mix;

        write_idx += 1;
        if (write_idx >= buf_len) {
            write_idx = 0;
        }
    }

    *write_idx_io = write_idx;
}

/* Accumulate a mono channel into stereo master buffers + optional VU/peak metering. */
void dsp_mix_channel_accum(
    const double *samples,
    size_t n,
    double l_gain,
    double r_gain,
    double abs_gain,
    double *master_left,
    double *master_right,
    int compute_meters,
    double *out_vu,
    double *out_peak
) {
    if (!samples || !master_left || !master_right || n == 0) {
        return;
    }

    if (compute_meters) {
        double sum_sq = 0.0;
        double ch_peak = 0.0;
        for (size_t j = 0; j < n; ++j) {
            double s = samples[j];
            if (!isfinite(s)) {
                s = 0.0;
            }
            sum_sq += s * s;
            double a = s >= 0.0 ? s : -s;
            if (a > ch_peak) {
                ch_peak = a;
            }
            master_left[j] += s * l_gain;
            master_right[j] += s * r_gain;
        }
        if (out_vu) {
            *out_vu = sqrt(sum_sq / (double)n) * SQRT2_VAL * abs_gain;
        }
        if (out_peak) {
            *out_peak = ch_peak * abs_gain;
        }
    } else {
        for (size_t j = 0; j < n; ++j) {
            double s = samples[j];
            if (!isfinite(s)) {
                s = 0.0;
            }
            master_left[j] += s * l_gain;
            master_right[j] += s * r_gain;
        }
    }
}

/* Apply master gain, meter L/R VU & pre-clip peaks, clip [-1, 1], pack int16 stereo PCM. */
void dsp_master_pack_i16(
    const double *master_left,
    const double *master_right,
    size_t n,
    double master_gain,
    int16_t *stereo_out,
    int compute_meters,
    double *out_vu_l,
    double *out_vu_r,
    double *out_pk_l,
    double *out_pk_r
) {
    if (!master_left || !master_right || !stereo_out || n == 0) {
        return;
    }

    if (compute_meters) {
        double l_sq = 0.0;
        double r_sq = 0.0;
        double l_pk = 0.0;
        double r_pk = 0.0;
        for (size_t j = 0; j < n; ++j) {
            double lv = master_left[j] * master_gain;
            double rv = master_right[j] * master_gain;
            if (!isfinite(lv)) lv = 0.0;
            if (!isfinite(rv)) rv = 0.0;
            l_sq += lv * lv;
            r_sq += rv * rv;
            double al = lv >= 0.0 ? lv : -lv;
            double ar = rv >= 0.0 ? rv : -rv;
            if (al > l_pk) l_pk = al;
            if (ar > r_pk) r_pk = ar;

            if (lv > 1.0) lv = 1.0;
            else if (lv < -1.0) lv = -1.0;
            if (rv > 1.0) rv = 1.0;
            else if (rv < -1.0) rv = -1.0;

            stereo_out[j * 2] = (int16_t)(lv * 32767.0);
            stereo_out[j * 2 + 1] = (int16_t)(rv * 32767.0);
        }
        double inv_n = 1.0 / (double)n;
        if (out_vu_l) *out_vu_l = sqrt(l_sq * inv_n) * SQRT2_VAL;
        if (out_vu_r) *out_vu_r = sqrt(r_sq * inv_n) * SQRT2_VAL;
        if (out_pk_l) *out_pk_l = l_pk;
        if (out_pk_r) *out_pk_r = r_pk;
    } else {
        for (size_t j = 0; j < n; ++j) {
            double lv = master_left[j] * master_gain;
            if (!isfinite(lv)) lv = 0.0;
            if (lv > 1.0) lv = 1.0;
            else if (lv < -1.0) lv = -1.0;
            double rv = master_right[j] * master_gain;
            if (!isfinite(rv)) rv = 0.0;
            if (rv > 1.0) rv = 1.0;
            else if (rv < -1.0) rv = -1.0;

            stereo_out[j * 2] = (int16_t)(lv * 32767.0);
            stereo_out[j * 2 + 1] = (int16_t)(rv * 32767.0);
        }
    }
}

/* Fast xorshift64* uniform [0.0, 1.0) generator for uncorrelated stereo TPDF dither. */
static inline double _rng_uniform(uint64_t *state) {
    uint64_t x = *state;
    if (x == 0) {
        x = 0x9E3779B97F4A7C15ULL;
    }
    x ^= x >> 12;
    x ^= x << 25;
    x ^= x >> 27;
    *state = x;
    uint64_t r = (x * 0x2545F4914F6CDD1DULL) >> 11;
    return (double)r * (1.0 / 9007199254740992.0);
}

/*
 * Apply master gain, optionally meter L/R VU & pre-clip true peaks, optionally apply
 * 1-LSB triangular PDF (TPDF) dither, round, clamp, and pack little-endian signed
 * stereo PCM at 16-bit (2B), 24-bit (3B), or 32-bit (4B).
 */
void dsp_master_pack_pcm(
    const double *master_left,
    const double *master_right,
    size_t n,
    double master_gain,
    int bit_depth,
    int dither_tpdf,
    uint64_t *rng_state,
    uint8_t *out_bytes,
    int compute_meters,
    double *out_vu_l,
    double *out_vu_r,
    double *out_pk_l,
    double *out_pk_r
) {
    if (!master_left || !master_right || !out_bytes || n == 0) {
        return;
    }
    if (bit_depth != 16 && bit_depth != 24 && bit_depth != 32) {
        bit_depth = 16;
    }

    uint64_t local_rng = (rng_state && *rng_state) ? *rng_state : 0xA0761D6478BD642FULL;
    int use_dither = (dither_tpdf != 0) && (bit_depth < 32);

    double scale;
    int64_t q_min;
    int64_t q_max;
    if (bit_depth == 24) {
        scale = 8388608.0;
        q_min = -8388608LL;
        q_max = 8388607LL;
    } else if (bit_depth == 32) {
        scale = 2147483648.0;
        q_min = -2147483648LL;
        q_max = 2147483647LL;
    } else {
        scale = 32768.0;
        q_min = -32768LL;
        q_max = 32767LL;
    }

    double l_sq = 0.0;
    double r_sq = 0.0;
    double l_pk = 0.0;
    double r_pk = 0.0;

    size_t off = 0;

    for (size_t j = 0; j < n; ++j) {
        double lv = master_left[j] * master_gain;
        double rv = master_right[j] * master_gain;
        if (!isfinite(lv)) lv = 0.0;
        if (!isfinite(rv)) rv = 0.0;

        if (compute_meters) {
            l_sq += lv * lv;
            r_sq += rv * rv;
            double al = lv >= 0.0 ? lv : -lv;
            double ar = rv >= 0.0 ? rv : -rv;
            if (al > l_pk) l_pk = al;
            if (ar > r_pk) r_pk = ar;
        }

        if (lv > 1.0) lv = 1.0;
        else if (lv < -1.0) lv = -1.0;
        if (rv > 1.0) rv = 1.0;
        else if (rv < -1.0) rv = -1.0;

        double sl = lv * scale;
        double sr = rv * scale;
        if (use_dither) {
            double u1 = _rng_uniform(&local_rng);
            double u2 = _rng_uniform(&local_rng);
            double u3 = _rng_uniform(&local_rng);
            double u4 = _rng_uniform(&local_rng);
            sl += u1 - u2;
            sr += u3 - u4;
        }

        int64_t ql = (int64_t)llrint(sl);
        int64_t qr = (int64_t)llrint(sr);
        if (ql > q_max) ql = q_max;
        else if (ql < q_min) ql = q_min;
        if (qr > q_max) qr = q_max;
        else if (qr < q_min) qr = q_min;

        if (bit_depth == 16) {
            _write_i16(out_bytes + off, (int16_t)ql);
            _write_i16(out_bytes + off + 2, (int16_t)qr);
            off += 4;
        } else if (bit_depth == 24) {
            uint32_t ul = (uint32_t)(int32_t)ql;
            uint32_t ur = (uint32_t)(int32_t)qr;
            out_bytes[off++] = (uint8_t)(ul & 0xFFu);
            out_bytes[off++] = (uint8_t)((ul >> 8) & 0xFFu);
            out_bytes[off++] = (uint8_t)((ul >> 16) & 0xFFu);
            out_bytes[off++] = (uint8_t)(ur & 0xFFu);
            out_bytes[off++] = (uint8_t)((ur >> 8) & 0xFFu);
            out_bytes[off++] = (uint8_t)((ur >> 16) & 0xFFu);
        } else {
            _write_i32(out_bytes + off, (int32_t)ql);
            _write_i32(out_bytes + off + 4, (int32_t)qr);
            off += 8;
        }
    }

    if (rng_state) {
        *rng_state = local_rng;
    }

    if (compute_meters) {
        double inv_n = 1.0 / (double)n;
        if (out_vu_l) *out_vu_l = sqrt(l_sq * inv_n) * SQRT2_VAL;
        if (out_vu_r) *out_vu_r = sqrt(r_sq * inv_n) * SQRT2_VAL;
        if (out_pk_l) *out_pk_l = l_pk;
        if (out_pk_r) *out_pk_r = r_pk;
    }
}

/* Return 1 if all int16 samples have abs(v) < threshold, else 0. */
int dsp_is_silent_i16(const int16_t *pcm, size_t n_samples, int threshold) {
    if (!pcm || n_samples == 0) {
        return 1;
    }
    for (size_t i = 0; i < n_samples; ++i) {
        int v = (int)pcm[i];
        if (v < 0) v = -v;
        if (v >= threshold) {
            return 0;
        }
    }
    return 1;
}

/* Decode 32-bit little-endian IEEE-754 float WAV bytes to mono double. */
size_t dsp_decode_f32_to_mono_f64(
    const uint8_t *raw,
    size_t nbytes,
    int nchannels,
    double *out
) {
    if (!raw || !out || nbytes == 0 || nchannels <= 0) {
        return 0;
    }
    size_t frame_bytes = (size_t)4 * (size_t)nchannels;
    size_t n_frames = nbytes / frame_bytes;
    if (nchannels == 1) {
        for (size_t i = 0; i < n_frames; ++i) {
            double v = (double)_read_f32(raw + i * 4);
            out[i] = isfinite(v) ? v : 0.0;
        }
    } else if (nchannels == 2) {
        for (size_t i = 0; i < n_frames; ++i) {
            const uint8_t *p = raw + i * 8;
            double v0 = (double)_read_f32(p);
            double v1 = (double)_read_f32(p + 4);
            if (!isfinite(v0)) v0 = 0.0;
            if (!isfinite(v1)) v1 = 0.0;
            out[i] = (v0 + v1) * 0.5;
        }
    } else {
        double inv_ch = 1.0 / (double)nchannels;
        for (size_t f = 0; f < n_frames; ++f) {
            const uint8_t *base = raw + f * frame_bytes;
            double total = 0.0;
            for (int c = 0; c < nchannels; ++c) {
                double v = (double)_read_f32(base + (size_t)c * 4);
                if (isfinite(v)) {
                    total += v;
                }
            }
            out[f] = total * inv_ch;
        }
    }
    return n_frames;
}

/* Decode 64-bit little-endian IEEE-754 double WAV bytes to mono double. */
size_t dsp_decode_f64_to_mono_f64(
    const uint8_t *raw,
    size_t nbytes,
    int nchannels,
    double *out
) {
    if (!raw || !out || nbytes == 0 || nchannels <= 0) {
        return 0;
    }
    size_t frame_bytes = (size_t)8 * (size_t)nchannels;
    size_t n_frames = nbytes / frame_bytes;
    if (nchannels == 1) {
        for (size_t i = 0; i < n_frames; ++i) {
            double v = _read_f64(raw + i * 8);
            out[i] = isfinite(v) ? v : 0.0;
        }
    } else {
        double inv_ch = 1.0 / (double)nchannels;
        for (size_t f = 0; f < n_frames; ++f) {
            const uint8_t *base = raw + f * frame_bytes;
            double total = 0.0;
            for (int c = 0; c < nchannels; ++c) {
                double v = _read_f64(base + (size_t)c * 8);
                if (isfinite(v)) {
                    total += v;
                }
            }
            out[f] = total * inv_ch;
        }
    }
    return n_frames;
}

/* Stereo-linked zero-latency peak brickwall master limiter with pre-gain & smooth release. */
void dsp_master_limiter_inplace(
    double *left,
    double *right,
    size_t n,
    double sample_rate,
    double pre_gain,
    double ceiling_db,
    double release_ms,
    double *env_io
) {
    if (!left || !right || !env_io || n == 0) {
        return;
    }
    double sr = (isfinite(sample_rate) && sample_rate > 1.0) ? sample_rate : 1.0;
    if (!isfinite(release_ms) || release_ms < 0.0) release_ms = 0.0;
    if (!isfinite(ceiling_db)) ceiling_db = -0.3;
    if (!isfinite(pre_gain)) pre_gain = 1.0;

    double rel_samples = release_ms * 0.001 * sr;
    if (rel_samples < 1.0) rel_samples = 1.0;
    double release_c = exp(-1.0 / rel_samples);
    double one_minus_rel = 1.0 - release_c;
    double ceiling_lin = pow(10.0, ceiling_db / 20.0);
    if (!isfinite(ceiling_lin) || ceiling_lin < 1e-12) ceiling_lin = 1e-12;
    double env = *env_io;
    if (!isfinite(env) || env < 0.0) {
        env = 0.0;
    }

    for (size_t i = 0; i < n; ++i) {
        double lv = left[i] * pre_gain;
        double rv = right[i] * pre_gain;
        if (!isfinite(lv)) lv = 0.0;
        if (!isfinite(rv)) rv = 0.0;
        double al = lv >= 0.0 ? lv : -lv;
        double ar = rv >= 0.0 ? rv : -rv;
        double pk = al >= ar ? al : ar;
        if (pk > env) {
            env = pk;
        } else {
            env = release_c * env + one_minus_rel * pk;
        }
        if (env < DENORMAL_FLOOR) {
            env = 0.0;
        }
        if (env > ceiling_lin && env > 1e-12) {
            double g = ceiling_lin / env;
            left[i] = lv * g;
            right[i] = rv * g;
        } else {
            left[i] = lv;
            right[i] = rv;
        }
    }
    *env_io = env;
}

/*
 * Apply master gain, optionally meter L/R VU & true peaks, optionally clamp to
 * [-1.0, 1.0] (1 for live paFloat32, 0 for unclipped 32-bit float WAV bounce),
 * and pack interleaved stereo IEEE-754 float32 samples.
 */
void dsp_master_pack_f32(
    const double *master_left,
    const double *master_right,
    size_t n,
    double master_gain,
    int clamp_output,
    float *out_f32,
    int compute_meters,
    double *out_vu_l,
    double *out_vu_r,
    double *out_pk_l,
    double *out_pk_r
) {
    if (!master_left || !master_right || !out_f32 || n == 0) {
        return;
    }

    double l_sq = 0.0;
    double r_sq = 0.0;
    double l_pk = 0.0;
    double r_pk = 0.0;

    for (size_t j = 0; j < n; ++j) {
        double lv = master_left[j] * master_gain;
        double rv = master_right[j] * master_gain;
        if (!isfinite(lv)) lv = 0.0;
        if (!isfinite(rv)) rv = 0.0;

        if (compute_meters) {
            l_sq += lv * lv;
            r_sq += rv * rv;
            double al = lv >= 0.0 ? lv : -lv;
            double ar = rv >= 0.0 ? rv : -rv;
            if (al > l_pk) l_pk = al;
            if (ar > r_pk) r_pk = ar;
        }

        if (clamp_output) {
            if (lv > 1.0) lv = 1.0;
            else if (lv < -1.0) lv = -1.0;
            if (rv > 1.0) rv = 1.0;
            else if (rv < -1.0) rv = -1.0;
        } else {
            const double fmax = (double)FLT_MAX;
            if (lv > fmax) lv = fmax;
            else if (lv < -fmax) lv = -fmax;
            if (rv > fmax) rv = fmax;
            else if (rv < -fmax) rv = -fmax;
        }

        out_f32[j * 2] = (float)lv;
        out_f32[j * 2 + 1] = (float)rv;
    }

    if (compute_meters) {
        double inv_n = 1.0 / (double)n;
        if (out_vu_l) *out_vu_l = sqrt(l_sq * inv_n) * SQRT2_VAL;
        if (out_vu_r) *out_vu_r = sqrt(r_sq * inv_n) * SQRT2_VAL;
        if (out_pk_l) *out_pk_l = l_pk;
        if (out_pk_r) *out_pk_r = r_pk;
    }
}

/* Convert mono IEEE-754 float32 samples into 24-bit signed little-endian PCM bytes. */
void dsp_pack_mono_f32_to_i24(
    const float *in_f32,
    size_t n,
    uint8_t *out_bytes
) {
    if (!in_f32 || !out_bytes || n == 0) {
        return;
    }
    const double scale = 8388608.0;
    size_t off = 0;
    for (size_t i = 0; i < n; ++i) {
        double v = (double)in_f32[i];
        if (!isfinite(v)) v = 0.0;
        if (v > 1.0) v = 1.0;
        else if (v < -1.0) v = -1.0;
        int64_t q = (int64_t)llrint(v * scale);
        if (q > 8388607LL) q = 8388607LL;
        else if (q < -8388608LL) q = -8388608LL;
        uint32_t u = (uint32_t)(int32_t)q;
        out_bytes[off++] = (uint8_t)(u & 0xFFu);
        out_bytes[off++] = (uint8_t)((u >> 8) & 0xFFu);
        out_bytes[off++] = (uint8_t)((u >> 16) & 0xFFu);
    }
}

/* Compute AES-17 VU (RMS * sqrt(2)) and true peak for mono float32 capture bytes. */
void dsp_meter_f32_mono(
    const uint8_t *raw,
    size_t nbytes,
    double *out_vu,
    double *out_peak
) {
    if (out_vu) *out_vu = 0.0;
    if (out_peak) *out_peak = 0.0;
    if (!raw || nbytes < 4) {
        return;
    }
    size_t n = nbytes / 4;
    double sq = 0.0;
    double pk = 0.0;
    for (size_t i = 0; i < n; ++i) {
        double fv = (double)_read_f32(raw + i * 4);
        if (isfinite(fv)) {
            sq += fv * fv;
            double av = fv >= 0.0 ? fv : -fv;
            if (av > pk) {
                pk = av;
            }
        }
    }
    if (out_vu) *out_vu = sqrt(sq / (double)n) * SQRT2_VAL;
    if (out_peak) *out_peak = pk;
}

/* Compute AES-17 VU (RMS * sqrt(2)) and true peak for mono signed int16 capture bytes. */
void dsp_meter_i16_mono(
    const uint8_t *raw,
    size_t nbytes,
    double *out_vu,
    double *out_peak
) {
    if (out_vu) *out_vu = 0.0;
    if (out_peak) *out_peak = 0.0;
    if (!raw || nbytes < 2) {
        return;
    }
    size_t n = nbytes / 2;
    double sq = 0.0;
    int32_t pk = 0;
    for (size_t i = 0; i < n; ++i) {
        int32_t v = (int32_t)_read_i16(raw + i * 2);
        sq += (double)v * (double)v;
        int32_t av = v >= 0 ? v : -v;
        if (av > pk) {
            pk = av;
        }
    }
    if (out_vu) *out_vu = sqrt(sq / (double)n) * (SQRT2_VAL / 32768.0);
    if (out_peak) *out_peak = (double)pk / 32768.0;
}

/*
 * Band-limited Blackman-windowed sinc resampler with automatic anti-aliasing
 * cutoff scaling when downsampling (step > 1.0). Uses angle-addition phasor
 * recurrences so each output frame executes only 2 trig calls regardless of
 * tap count, while keeping double-precision DC gain exact (1.000000).
 */
size_t dsp_resample_sinc_f64(
    const double *src,
    size_t src_len,
    double start_pos,
    double step,
    size_t max_out,
    size_t half_width,
    double *out,
    double *out_pos
) {
    if (!src || !out || src_len == 0 || max_out == 0 || !isfinite(step) || step <= 0.0) {
        if (out_pos) {
            *out_pos = start_pos;
        }
        return 0;
    }
    if (!isfinite(start_pos) || start_pos < 0.0) {
        start_pos = 0.0;
    }

    size_t half = half_width;
    if (half < 4) {
        half = 4;
    } else if (half > 64) {
        half = 64;
    }

    const double cutoff = (step > 1.0) ? (0.96 / step) : 1.0;
    const double inv_half = 1.0 / (double)half;
    const double da = -M_PI * cutoff;
    const double cs_a = cos(da);
    const double sn_a = sin(da);
    const double db = -M_PI * inv_half;
    const double cs_b = cos(db);
    const double sn_b = sin(db);

    const ptrdiff_t half_i = (ptrdiff_t)half;
    const ptrdiff_t last_i = (ptrdiff_t)(src_len - 1);
    double pos = start_pos;
    size_t produced = 0;

    for (size_t j = 0; j < max_out; ++j) {
        if (pos >= (double)src_len) {
            break;
        }
        ptrdiff_t center = (ptrdiff_t)floor(pos);
        ptrdiff_t k_start = center - half_i + 1;
        ptrdiff_t k_end = center + half_i;

        double x = pos - (double)k_start;
        double a0 = M_PI * cutoff * x;
        double s_a = sin(a0);
        double c_a = cos(a0);
        double b0 = M_PI * x * inv_half;
        double s_b = sin(b0);
        double c_b = cos(b0);

        double acc = 0.0;
        double wsum = 0.0;

        for (ptrdiff_t k = k_start; k <= k_end; ++k) {
            double sinc_v;
            if (x > -1e-12 && x < 1e-12) {
                sinc_v = cutoff;
            } else {
                sinc_v = s_a / (M_PI * x);
            }
            double w = 0.42 + 0.5 * c_b + 0.08 * (2.0 * c_b * c_b - 1.0);
            if (w < 0.0) {
                w = 0.0;
            }
            double coeff = w * sinc_v;
            ptrdiff_t idx = k < 0 ? 0 : (k > last_i ? last_i : k);
            double sv = src[idx];
            if (!isfinite(sv)) {
                sv = 0.0;
            }
            acc += sv * coeff;
            wsum += coeff;

            x -= 1.0;
            double next_sa = s_a * cs_a + c_a * sn_a;
            double next_ca = c_a * cs_a - s_a * sn_a;
            s_a = next_sa;
            c_a = next_ca;

            double next_sb = s_b * cs_b + c_b * sn_b;
            double next_cb = c_b * cs_b - s_b * sn_b;
            s_b = next_sb;
            c_b = next_cb;
        }

        if (wsum > 1e-12 || wsum < -1e-12) {
            out[produced] = acc / wsum;
        } else {
            ptrdiff_t ci = center < 0 ? 0 : (center > last_i ? last_i : center);
            out[produced] = isfinite(src[ci]) ? src[ci] : 0.0;
        }
        produced += 1;
        pos += step;
    }

    if (out_pos) {
        *out_pos = pos;
    }
    return produced;
}

/*
 * Accumulate a mono channel into stereo master buffers with linear per-sample
 * gain/pan ramp smoothing over the first ramp_n frames (eliminates zipper noise
 * and Mute/Solo/fader clicks).
 */
void dsp_mix_channel_accum_ramp(
    const double *samples,
    size_t n,
    double l_start,
    double l_end,
    double r_start,
    double r_end,
    size_t ramp_n,
    double abs_gain_end,
    double *master_left,
    double *master_right,
    int compute_meters,
    double *out_vu,
    double *out_peak
) {
    if (!samples || !master_left || !master_right || n == 0) {
        return;
    }
    if (ramp_n > n) {
        ramp_n = n;
    }
    const double inv_ramp = (ramp_n > 0) ? (1.0 / (double)ramp_n) : 0.0;
    const double dl = (l_end - l_start) * inv_ramp;
    const double dr = (r_end - r_start) * inv_ramp;
    double lg = l_start;
    double rg = r_start;

    if (compute_meters) {
        double sum_sq = 0.0;
        double ch_peak = 0.0;
        for (size_t j = 0; j < n; ++j) {
            if (j < ramp_n) {
                lg += dl;
                rg += dr;
            } else {
                lg = l_end;
                rg = r_end;
            }
            double s = samples[j];
            if (!isfinite(s)) {
                s = 0.0;
            }
            sum_sq += s * s;
            double a = s >= 0.0 ? s : -s;
            if (a > ch_peak) {
                ch_peak = a;
            }
            master_left[j] += s * lg;
            master_right[j] += s * rg;
        }
        if (out_vu) {
            *out_vu = sqrt(sum_sq / (double)n) * SQRT2_VAL * abs_gain_end;
        }
        if (out_peak) {
            *out_peak = ch_peak * abs_gain_end;
        }
    } else {
        for (size_t j = 0; j < n; ++j) {
            if (j < ramp_n) {
                lg += dl;
                rg += dr;
            } else {
                lg = l_end;
                rg = r_end;
            }
            double s = samples[j];
            if (!isfinite(s)) {
                s = 0.0;
            }
            master_left[j] += s * lg;
            master_right[j] += s * rg;
        }
    }
}
