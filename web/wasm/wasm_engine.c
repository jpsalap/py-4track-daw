/*
 * Mini-DAW WebAssembly DSP Engine Bridge
 *
 * Wraps the shared single-source-of-truth C99 kernels in ../../dsp_accel.c
 * inside a self-contained static-memory 4-channel DAW engine suitable for
 * AudioWorklet real-time playback (128-frame blocks) and Web Worker offline
 * bounce (up to 4096-frame blocks) with zero heap allocations.
 */

#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#ifdef __EMSCRIPTEN__
#include <emscripten.h>
#define WASM_EXPORT EMSCRIPTEN_KEEPALIVE
#else
#define WASM_EXPORT
#endif

#include "../../dsp_accel.c"

#define ENGINE_NUM_CHANNELS 4
#define ENGINE_MAX_BLOCK    4096
#define CHORUS_BUF_CAP      20000   /* > 100 ms @ 192 kHz */
#define DELAY_BUF_CAP       220000  /* > 1.1 s  @ 192 kHz */

typedef struct {
    /* Mix state */
    double volume;
    double pan;             /* 0.0 (L) .. 0.5 (C) .. 1.0 (R) */
    int mute;
    int solo;
    int polarity_invert;

    /* FX bypass flags */
    int comp_on;
    int chorus_on;
    int trem_on;
    int delay_on;

    /* Compressor params & state */
    double comp_thresh_db;
    double comp_ratio;
    double comp_attack_ms;
    double comp_release_ms;
    double comp_makeup_db;
    double comp_env;

    /* Chorus params & state */
    double chorus_rate;
    double chorus_depth_ms;
    double chorus_base_delay_ms;
    double chorus_mix;
    double chorus_phase;
    size_t chorus_write_idx;

    /* Tremolo params & state */
    double trem_rate;
    double trem_depth;
    double trem_phase;

    /* Delay params & state */
    double delay_ms;
    double delay_feedback;
    double delay_mix;
    size_t delay_write_idx;
} ChannelEngine;

static double g_sample_rate = 44100.0;
static size_t g_chorus_buf_len = 4414;
static size_t g_delay_buf_len = 48512;

static ChannelEngine g_ch[ENGINE_NUM_CHANNELS];

/* Ring buffers in static linear memory (zero malloc) */
static double g_chorus_buf[ENGINE_NUM_CHANNELS][CHORUS_BUF_CAP];
static double g_delay_buf[ENGINE_NUM_CHANNELS][DELAY_BUF_CAP];

/* Per-block audio & scratch buffers */
static double g_input_buf[ENGINE_NUM_CHANNELS][ENGINE_MAX_BLOCK];
static double g_scratch_a[ENGINE_MAX_BLOCK];
static double g_scratch_b[ENGINE_MAX_BLOCK];
static double g_master_left[ENGINE_MAX_BLOCK];
static double g_master_right[ENGINE_MAX_BLOCK];
static float  g_output_f32[ENGINE_MAX_BLOCK * 2];
static union {
    uint8_t bytes[ENGINE_MAX_BLOCK * 8];
    float   f32[ENGINE_MAX_BLOCK * 2];
    double  align_guard;
} g_pack_buf;

/*
 * Contiguous meter readout array:
 *   [0..3]   ch0..ch3 VU
 *   [4..7]   ch0..ch3 Peak
 *   [8..9]   master L/R VU
 *   [10..11] master L/R Peak
 */
static double g_meters[12];

/* Master bus state */
static double g_master_gain = 1.0;
static int    g_limiter_enabled = 1;
static double g_limiter_ceiling_db = -0.3;
static double g_limiter_release_ms = 60.0;
static double g_limiter_env = 0.0;
static double g_last_pack_gain = 1.0;
static uint64_t g_dither_rng = 0xA0761D6478BD642FULL;

static double clamp_d(double v, double lo, double hi) {
    if (!isfinite(v)) return lo;
    if (v < lo) return lo;
    if (v > hi) return hi;
    return v;
}

static void update_ring_lengths(double sr) {
    size_t clen = (size_t)(sr * 0.1) + 4;
    if (clen < 4) clen = 4;
    if (clen > CHORUS_BUF_CAP) clen = CHORUS_BUF_CAP;
    g_chorus_buf_len = clen;

    size_t dlen = (size_t)(sr * 1.1) + 2;
    if (dlen < 4) dlen = 4;
    if (dlen > DELAY_BUF_CAP) dlen = DELAY_BUF_CAP;
    g_delay_buf_len = dlen;
}

WASM_EXPORT void engine_reset_state(void) {
    for (int i = 0; i < ENGINE_NUM_CHANNELS; ++i) {
        g_ch[i].comp_env = 0.0;
        g_ch[i].chorus_phase = 0.0;
        g_ch[i].chorus_write_idx = 0;
        g_ch[i].trem_phase = 0.0;
        g_ch[i].delay_write_idx = 0;
        memset(g_chorus_buf[i], 0, g_chorus_buf_len * sizeof(double));
        memset(g_delay_buf[i], 0, g_delay_buf_len * sizeof(double));
    }
    g_limiter_env = 0.0;
    g_dither_rng = 0xA0761D6478BD642FULL;
    memset(g_meters, 0, sizeof(g_meters));
}

WASM_EXPORT void engine_init(double sample_rate) {
    if (sample_rate < 8000.0 || !isfinite(sample_rate)) {
        sample_rate = 44100.0;
    }
    g_sample_rate = sample_rate;
    update_ring_lengths(g_sample_rate);

    for (int i = 0; i < ENGINE_NUM_CHANNELS; ++i) {
        g_ch[i].volume = 1.0;
        g_ch[i].pan = 0.5;
        g_ch[i].mute = 0;
        g_ch[i].solo = 0;
        g_ch[i].polarity_invert = 0;

        g_ch[i].comp_on = 0;
        g_ch[i].chorus_on = 0;
        g_ch[i].trem_on = 0;
        g_ch[i].delay_on = 0;

        g_ch[i].comp_thresh_db = -18.0;
        g_ch[i].comp_ratio = 4.0;
        g_ch[i].comp_attack_ms = 10.0;
        g_ch[i].comp_release_ms = 100.0;
        g_ch[i].comp_makeup_db = 0.0;

        g_ch[i].chorus_rate = 1.2;
        g_ch[i].chorus_depth_ms = 5.0;
        g_ch[i].chorus_base_delay_ms = 15.0;
        g_ch[i].chorus_mix = 0.50;

        g_ch[i].trem_rate = 4.0;
        g_ch[i].trem_depth = 0.60;

        g_ch[i].delay_ms = 300.0;
        g_ch[i].delay_feedback = 0.40;
        g_ch[i].delay_mix = 0.40;
    }

    g_master_gain = 1.0;
    g_limiter_enabled = 1;
    g_limiter_ceiling_db = -0.3;
    g_limiter_release_ms = 60.0;

    engine_reset_state();
}

WASM_EXPORT void engine_set_channel_mix(
    int ch,
    double volume,
    double pan,
    int mute,
    int solo,
    int polarity_invert
) {
    if (ch < 0 || ch >= ENGINE_NUM_CHANNELS) return;
    g_ch[ch].volume = volume < 0.0 ? 0.0 : volume;
    g_ch[ch].pan = clamp_d(pan, 0.0, 1.0);
    g_ch[ch].mute = mute ? 1 : 0;
    g_ch[ch].solo = solo ? 1 : 0;
    g_ch[ch].polarity_invert = polarity_invert ? 1 : 0;
}

WASM_EXPORT void engine_set_fx_enabled(
    int ch,
    int comp_on,
    int chorus_on,
    int trem_on,
    int delay_on
) {
    if (ch < 0 || ch >= ENGINE_NUM_CHANNELS) return;
    g_ch[ch].comp_on = comp_on ? 1 : 0;
    g_ch[ch].chorus_on = chorus_on ? 1 : 0;
    g_ch[ch].trem_on = trem_on ? 1 : 0;
    g_ch[ch].delay_on = delay_on ? 1 : 0;
}

WASM_EXPORT void engine_set_compressor(
    int ch,
    double thresh_db,
    double ratio,
    double attack_ms,
    double release_ms,
    double makeup_db
) {
    if (ch < 0 || ch >= ENGINE_NUM_CHANNELS) return;
    g_ch[ch].comp_thresh_db = clamp_d(thresh_db, -40.0, 0.0);
    g_ch[ch].comp_ratio = clamp_d(ratio, 1.0, 20.0);
    g_ch[ch].comp_attack_ms = clamp_d(attack_ms, 1.0, 100.0);
    g_ch[ch].comp_release_ms = clamp_d(release_ms, 10.0, 500.0);
    g_ch[ch].comp_makeup_db = clamp_d(makeup_db, 0.0, 24.0);
}

WASM_EXPORT void engine_set_chorus(
    int ch,
    double rate,
    double depth_ms,
    double base_delay_ms,
    double mix
) {
    if (ch < 0 || ch >= ENGINE_NUM_CHANNELS) return;
    g_ch[ch].chorus_rate = clamp_d(rate, 0.1, 5.0);
    g_ch[ch].chorus_depth_ms = clamp_d(depth_ms, 0.5, 15.0);
    g_ch[ch].chorus_base_delay_ms = clamp_d(base_delay_ms, 5.0, 35.0);
    g_ch[ch].chorus_mix = clamp_d(mix, 0.0, 1.0);
}

WASM_EXPORT void engine_set_tremolo(int ch, double rate, double depth) {
    if (ch < 0 || ch >= ENGINE_NUM_CHANNELS) return;
    g_ch[ch].trem_rate = clamp_d(rate, 0.1, 20.0);
    g_ch[ch].trem_depth = clamp_d(depth, 0.0, 1.0);
}

WASM_EXPORT void engine_set_delay(int ch, double delay_ms, double feedback, double mix) {
    if (ch < 0 || ch >= ENGINE_NUM_CHANNELS) return;
    g_ch[ch].delay_ms = clamp_d(delay_ms, 10.0, 1000.0);
    g_ch[ch].delay_feedback = clamp_d(feedback, 0.0, 0.85);
    g_ch[ch].delay_mix = clamp_d(mix, 0.0, 1.0);
}

WASM_EXPORT void engine_set_master(
    double master_gain,
    int limiter_enabled,
    double ceiling_db,
    double release_ms
) {
    g_master_gain = master_gain < 0.0 ? 0.0 : master_gain;
    g_limiter_enabled = limiter_enabled ? 1 : 0;
    g_limiter_ceiling_db = clamp_d(ceiling_db, -6.0, 0.0);
    g_limiter_release_ms = clamp_d(release_ms, 10.0, 500.0);
}

WASM_EXPORT double *engine_get_input_buf(int ch) {
    if (ch < 0 || ch >= ENGINE_NUM_CHANNELS) return NULL;
    return g_input_buf[ch];
}

WASM_EXPORT float *engine_get_output_f32(void) {
    return g_output_f32;
}

WASM_EXPORT double *engine_get_meters(void) {
    return g_meters;
}

WASM_EXPORT uint8_t *engine_get_pack_buf(void) {
    return g_pack_buf.bytes;
}

WASM_EXPORT int engine_get_max_block(void) {
    return ENGINE_MAX_BLOCK;
}

/*
 * Run the full 4-channel Mini-DAW signal chain for nframes:
 *   Compressor -> Chorus -> Tremolo -> Delay -> Polarity/Mute/Solo/Fader/Pan
 *   -> Master Bus Limiter -> Clamped Float32 Stereo Output + VU/Peak Meters
 *
 * Also leaves post-limiter stereo float64 in g_master_left / g_master_right
 * and stores g_last_pack_gain for optional engine_bounce_pack().
 */
WASM_EXPORT void engine_process_block(size_t nframes, int active_mask, int compute_meters) {
    if (nframes == 0) return;
    if (nframes > ENGINE_MAX_BLOCK) nframes = ENGINE_MAX_BLOCK;

    memset(g_master_left, 0, nframes * sizeof(double));
    memset(g_master_right, 0, nframes * sizeof(double));
    memset(g_meters, 0, sizeof(g_meters));

    int any_solo = 0;
    for (int i = 0; i < ENGINE_NUM_CHANNELS; ++i) {
        if (g_ch[i].solo) {
            any_solo = 1;
            break;
        }
    }

    const double half_pi = M_PI * 0.5;

    for (int i = 0; i < ENGINE_NUM_CHANNELS; ++i) {
        if (!(active_mask & (1 << i))) {
            continue;
        }

        ChannelEngine *c = &g_ch[i];
        const double *src = g_input_buf[i];
        double *dst = g_scratch_a;
        int using_a = 1;

        if (c->comp_on) {
            dsp_compressor_process(
                src, dst, nframes, g_sample_rate,
                c->comp_thresh_db, c->comp_ratio,
                c->comp_attack_ms, c->comp_release_ms,
                c->comp_makeup_db, &c->comp_env
            );
            src = dst;
            dst = using_a ? g_scratch_b : g_scratch_a;
            using_a = !using_a;
        }

        if (c->chorus_on) {
            dsp_chorus_process(
                src, dst, nframes, g_sample_rate,
                c->chorus_rate, c->chorus_depth_ms,
                c->chorus_base_delay_ms, c->chorus_mix,
                g_chorus_buf[i], g_chorus_buf_len,
                &c->chorus_write_idx, &c->chorus_phase
            );
            src = dst;
            dst = using_a ? g_scratch_b : g_scratch_a;
            using_a = !using_a;
        }

        if (c->trem_on) {
            dsp_tremolo_process(
                src, dst, nframes, g_sample_rate,
                c->trem_rate, c->trem_depth, &c->trem_phase
            );
            src = dst;
            dst = using_a ? g_scratch_b : g_scratch_a;
            using_a = !using_a;
        }

        if (c->delay_on) {
            dsp_delay_process(
                src, dst, nframes, g_sample_rate,
                c->delay_ms, c->delay_feedback, c->delay_mix,
                g_delay_buf[i], g_delay_buf_len, &c->delay_write_idx
            );
            src = dst;
        }

        int is_audible = (!c->mute) && (!any_solo || c->solo);
        if (!is_audible || c->volume <= 0.0) {
            continue;
        }

        double gain = c->polarity_invert ? -c->volume : c->volume;
        double abs_gain = gain >= 0.0 ? gain : -gain;
        double angle = c->pan * half_pi;
        double l_gain = gain * cos(angle);
        double r_gain = gain * sin(angle);

        double ch_vu = 0.0;
        double ch_pk = 0.0;
        dsp_mix_channel_accum(
            src, nframes, l_gain, r_gain, abs_gain,
            g_master_left, g_master_right,
            compute_meters ? 1 : 0,
            compute_meters ? &ch_vu : NULL,
            compute_meters ? &ch_pk : NULL
        );

        if (compute_meters) {
            g_meters[i] = ch_vu;
            g_meters[4 + i] = ch_pk;
        }
    }

    double pack_gain = g_master_gain;
    if (g_limiter_enabled) {
        dsp_master_limiter_inplace(
            g_master_left, g_master_right, nframes,
            g_sample_rate, g_master_gain,
            g_limiter_ceiling_db, g_limiter_release_ms,
            &g_limiter_env
        );
        pack_gain = 1.0;
    }
    g_last_pack_gain = pack_gain;

    double m_vu_l = 0.0, m_vu_r = 0.0, m_pk_l = 0.0, m_pk_r = 0.0;
    dsp_master_pack_f32(
        g_master_left, g_master_right, nframes,
        pack_gain, 1 /* clamp for live DAC */,
        g_output_f32,
        compute_meters ? 1 : 0,
        compute_meters ? &m_vu_l : NULL,
        compute_meters ? &m_vu_r : NULL,
        compute_meters ? &m_pk_l : NULL,
        compute_meters ? &m_pk_r : NULL
    );

    if (compute_meters) {
        g_meters[8]  = m_vu_l;
        g_meters[9]  = m_vu_r;
        g_meters[10] = m_pk_l;
        g_meters[11] = m_pk_r;
    }
}

/*
 * Pack the most recently processed block into g_pack_buf for WAV offline bounce.
 * - is_float != 0: 32-bit IEEE float stereo (unclipped, clamp_output = 0)
 * - is_float == 0: 16 / 24 / 32-bit signed PCM stereo with optional 1-LSB TPDF dither
 * Returns number of bytes written to g_pack_buf.
 */
WASM_EXPORT size_t engine_bounce_pack(
    size_t nframes,
    int bit_depth,
    int is_float,
    int dither_tpdf
) {
    if (nframes == 0) return 0;
    if (nframes > ENGINE_MAX_BLOCK) nframes = ENGINE_MAX_BLOCK;

    if (is_float) {
        dsp_master_pack_f32(
            g_master_left, g_master_right, nframes,
            g_last_pack_gain, 0 /* unclipped 32f WAV */,
            g_pack_buf.f32, 0,
            NULL, NULL, NULL, NULL
        );
        return nframes * 8;
    }

    if (bit_depth != 16 && bit_depth != 24 && bit_depth != 32) {
        bit_depth = 16;
    }
    dsp_master_pack_pcm(
        g_master_left, g_master_right, nframes,
        g_last_pack_gain, bit_depth, dither_tpdf ? 1 : 0,
        &g_dither_rng, g_pack_buf.bytes, 0,
        NULL, NULL, NULL, NULL
    );
    return nframes * 2 * (size_t)(bit_depth / 8);
}

/* Return 1 if current g_master_left/right (scaled by g_last_pack_gain) is silent below eps. */
WASM_EXPORT int engine_block_is_silent(size_t nframes, double threshold) {
    if (nframes > ENGINE_MAX_BLOCK) nframes = ENGINE_MAX_BLOCK;
    for (size_t i = 0; i < nframes; ++i) {
        double lv = g_master_left[i] * g_last_pack_gain;
        double rv = g_master_right[i] * g_last_pack_gain;
        if (!isfinite(lv)) lv = 0.0;
        if (!isfinite(rv)) rv = 0.0;
        if (lv < 0.0) lv = -lv;
        if (rv < 0.0) rv = -rv;
        if (lv >= threshold || rv >= threshold) {
            return 0;
        }
    }
    return 1;
}
