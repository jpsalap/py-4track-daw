"""Unit tests for v2.2 engine modules: buffers, devices, transport, prefetch, and FX skipping."""
import array
import ctypes
import math
import os
import sys
import tempfile
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import dsp_accel
import engine
from wav_io import open_wav_read, open_wav_write


class _FakePaModule:
    paFloat32 = 1
    paInt16 = 8


class _FakePyAudio:
    def __init__(self, fail_formats=(), fail_rates=()):
        self.fail_formats = set(fail_formats)
        self.fail_rates = set(fail_rates)
        self.opened = []
        self._devices = [
            {
                "index": 0,
                "name": "Built-in Mic",
                "maxInputChannels": 1,
                "maxOutputChannels": 0,
                "defaultSampleRate": 48000.0,
            },
            {
                "index": 1,
                "name": "Built-in Output",
                "maxInputChannels": 0,
                "maxOutputChannels": 2,
                "defaultSampleRate": 48000.0,
            },
            {
                "index": 2,
                "name": "USB Interface",
                "maxInputChannels": 2,
                "maxOutputChannels": 2,
                "defaultSampleRate": 96000.0,
            },
        ]

    def get_device_count(self):
        return len(self._devices)

    def get_device_info_by_index(self, idx):
        return self._devices[idx]

    def get_default_input_device_info(self):
        return self._devices[0]

    def get_default_output_device_info(self):
        return self._devices[1]

    def open(self, **kwargs):
        if kwargs["format"] in self.fail_formats or kwargs["rate"] in self.fail_rates:
            raise OSError(f"Unsupported format={kwargs['format']} rate={kwargs['rate']}")
        self.opened.append(kwargs)
        return {"stream_cfg": kwargs}


class TestMixBufferPool(unittest.TestCase):
    def test_pool_reuses_and_zeroes_buffers_with_mix_parity(self):
        pool = engine.MixBufferPool(512)
        l1, r1 = pool.get_master_buffers(512)
        l1[0] = 0.99
        r1[0] = -0.99
        l2, r2 = pool.get_master_buffers(512)
        self.assertEqual(l2[0], 0.0)
        self.assertEqual(r2[0], 0.0)

        # Grows cleanly and slices exact output sizes when shrinking back down
        ch = engine.ChannelState(0)
        ch.set_filepath("virtual.wav")
        snaps = [ch.snapshot()]
        sig_big = [0.5 * math.sin(2.0 * math.pi * 440.0 * i / 48000.0) for i in range(1024)]
        sig_small = sig_big[:257]

        b_big_no_pool = engine.mix_stereo_chunk([sig_big], snaps, 48000, out_format="pcm")
        b_big_pool = engine.mix_stereo_chunk(
            [sig_big], snaps, 48000, out_format="pcm", buffer_pool=pool
        )
        self.assertEqual(b_big_no_pool, b_big_pool)

        b_small_no_pool = engine.mix_stereo_chunk([sig_small], snaps, 48000, out_format="pcm")
        b_small_pool = engine.mix_stereo_chunk(
            [sig_small], snaps, 48000, out_format="pcm", buffer_pool=pool
        )
        self.assertEqual(len(b_small_pool), 257 * 4)
        self.assertEqual(b_small_no_pool, b_small_pool)

        f_small_no_pool = engine.mix_stereo_chunk([sig_small], snaps, 48000, out_format="float32")
        f_small_pool = engine.mix_stereo_chunk(
            [sig_small], snaps, 48000, out_format="float32", buffer_pool=pool
        )
        self.assertEqual(len(f_small_pool), 257 * 8)
        self.assertEqual(f_small_no_pool, f_small_pool)


class TestDevicesAndTransport(unittest.TestCase):
    def test_device_listing_and_stream_fallback(self):
        pa = _FakePyAudio(fail_formats={_FakePaModule.paFloat32}, fail_rates={44100})
        devs = engine.list_audio_devices(pa)
        self.assertEqual([d["index"] for d in devs["inputs"]], [0, 2])
        self.assertEqual([d["index"] for d in devs["outputs"]], [1, 2])
        self.assertTrue(devs["inputs"][0]["is_default"])
        self.assertTrue(devs["outputs"][0]["is_default"])

        # Falls back from paFloat32 -> paInt16 and from 44100 -> device native 48000
        _stream, sr, fmt, fbytes = engine.open_output_stream(
            pa, 44100, frames_per_buffer=256, pa_module=_FakePaModule
        )
        self.assertEqual((sr, fmt, fbytes), (48000, "pcm", 4))
        self.assertEqual(pa.opened[-1]["frames_per_buffer"], 256)

        # Explicit USB device index uses its 96 kHz native fallback
        _in_stream, in_sr, in_fmt, in_fb = engine.open_input_stream(
            pa,
            44100,
            target_bitdepth=24,
            target_sample_format="pcm",
            frames_per_buffer=128,
            device_index=2,
            pa_module=_FakePaModule,
        )
        self.assertEqual((in_sr, in_fmt, in_fb), (96000, "int16", 2))
        self.assertEqual(pa.opened[-1]["input_device_index"], 2)

    def test_tail_tracker_requires_full_silent_cycle(self):
        ch = engine.ChannelState(0)
        ch.set_filepath("clip.wav")
        ch.delay.set_params(delay_ms=300.0, feedback=0.5, mix=0.5)
        ch.set_effect_enabled("delay", True)
        snaps = [ch.snapshot()]

        tracker = engine.TailTracker()
        self.assertTrue(tracker.begin(snaps, 48000, 1024, master_gain=1.0))
        self.assertGreaterEqual(tracker.silence_cycle_frames, 14400)

        # Partial silence shorter than 1 full delay cycle must NOT stop tail
        self.assertFalse(tracker.should_stop_after_block(0.0, 0.0, 8192))
        # Echo resets consecutive silent counter
        self.assertFalse(tracker.should_stop_after_block(0.2, 0.2, 1024))
        self.assertEqual(tracker.consecutive_silent_frames, 0)
        # Full uninterrupted silent cycle stops tail
        self.assertTrue(
            tracker.should_stop_after_block(0.0, 0.0, tracker.silence_cycle_frames)
        )

    def test_compute_input_meters(self):
        # Full-scale sine wave -> peak ~1.0, AES-17 VU (RMS * sqrt(2)) ~1.0
        n = 4800
        sine_f32 = array.array(
            "f", [math.sin(2.0 * math.pi * 1000.0 * i / 48000.0) for i in range(n)]
        ).tobytes()
        vu_f, pk_f = engine.compute_input_meters(sine_f32, "float32")
        self.assertAlmostEqual(pk_f, 1.0, places=3)
        self.assertAlmostEqual(vu_f, 1.0, places=2)

        sine_i16 = array.array(
            "h", [int(round(16384.0 * math.sin(2.0 * math.pi * 1000.0 * i / 48000.0))) for i in range(n)]
        ).tobytes()
        vu_i, pk_i = engine.compute_input_meters(sine_i16, "int16")
        self.assertAlmostEqual(pk_i, 0.5, places=3)
        self.assertAlmostEqual(vu_i, 0.5, places=2)

    def test_overdub_output_stream_rate_fallback(self):
        pa = _FakePyAudio(fail_formats={_FakePaModule.paFloat32}, fail_rates={44100})
        stream, fmt, actual_rate, last_exc = engine.open_overdub_output_stream(
            pa, 44100, frames_per_buffer=256, pa_module=_FakePaModule
        )
        self.assertIsNotNone(stream)
        self.assertEqual(fmt, "pcm")
        self.assertEqual(actual_rate, 48000)
        self.assertIsNone(last_exc)

    def test_compute_input_meters_nonfinite_and_c_parity(self):
        samples = [0.25, float("nan"), -0.75, float("inf"), float("-inf"), 0.5]
        raw_f32 = array.array("f", samples).tobytes()
        vu, pk = engine.compute_input_meters(raw_f32, "float32")
        self.assertTrue(math.isfinite(vu))
        self.assertTrue(math.isfinite(pk))
        self.assertAlmostEqual(pk, 0.75, places=5)
        expected_rms = math.sqrt((0.25**2 + 0.75**2 + 0.5**2) / len(samples))
        self.assertAlmostEqual(vu, min(1.0, expected_rms * math.sqrt(2.0)), places=5)

        # Direct parity check against native C kernel when compiled/loaded
        if dsp_accel.LIB is not None and getattr(dsp_accel, "HAS_INPUT_METER", False):
            c_vu = ctypes.c_double(0.0)
            c_pk = ctypes.c_double(0.0)
            dsp_accel.LIB.dsp_meter_f32_mono(raw_f32, len(raw_f32), ctypes.byref(c_vu), ctypes.byref(c_pk))
            self.assertAlmostEqual(c_vu.value, vu, places=6)
            self.assertAlmostEqual(c_pk.value, pk, places=6)

            i16_vals = [-32768, 0, 16384, -16384, 8192]
            raw_i16 = array.array("h", i16_vals).tobytes()
            py_vu_i, py_pk_i = engine.compute_input_meters(raw_i16, "int16")
            dsp_accel.LIB.dsp_meter_i16_mono(raw_i16, len(raw_i16), ctypes.byref(c_vu), ctypes.byref(c_pk))
            self.assertAlmostEqual(c_vu.value, py_vu_i, places=6)
            self.assertAlmostEqual(c_pk.value, py_pk_i, places=6)

    def test_prefetch_channel_readers_sequential_seek_eof_close(self):
        sr = 8000
        total_frames = 4096
        ramp = [int(round(((i % 1000) / 1000.0 - 0.5) * 20000.0)) for i in range(total_frames)]
        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = os.path.join(tmpdir, "ramp.wav")
            with open_wav_write(wav_path, 1, sr, 16, "pcm") as wf:
                wf.writeframes(array.array("h", ramp).tobytes())

            # Compare PrefetchChannelReaders against direct read_channel_chunks
            with open_wav_read(wav_path) as wf_ref, open_wav_read(wav_path) as wf_pre:
                ref_readers = engine.build_channel_readers([wf_ref, None, None, None], sr)
                pre_readers = engine.build_channel_readers([wf_pre, None, None, None], sr)
                prefetch = engine.PrefetchChannelReaders(pre_readers, 512, prefetch_blocks=4)
                try:
                    # Read 3 sequential blocks and assert exact sample parity
                    for _ in range(3):
                        c_ref, any_ref = engine.read_channel_chunks(ref_readers, 512)
                        c_pre, any_pre = prefetch.read()
                        self.assertEqual(any_ref, any_pre)
                        self.assertEqual(list(c_ref[0]), list(c_pre[0]))

                    # Seek mid-stream and verify stale queued blocks are flushed cleanly
                    target_sec = 2048 / float(sr)
                    ref_readers[0].seek(target_sec)
                    prefetch.seek(target_sec)
                    c_ref_s, any_ref_s = engine.read_channel_chunks(ref_readers, 512)
                    c_pre_s, any_pre_s = prefetch.read()
                    self.assertTrue(any_ref_s and any_pre_s)
                    self.assertEqual(list(c_ref_s[0]), list(c_pre_s[0]))

                    # Drain to EOF
                    blocks_left = 0
                    while True:
                        _c, has_data = prefetch.read()
                        if not has_data:
                            break
                        blocks_left += 1
                        self.assertLess(blocks_left, 32)
                    self.assertEqual(blocks_left, 3)
                finally:
                    prefetch.close()
                    self.assertFalse(prefetch._thread.is_alive())

    def test_skip_inaudible_fx_preserves_output_and_skips_muted_fx(self):
        class _CountingFx:
            def __init__(self):
                self.calls = 0

            def process(self, samples, sample_rate):
                self.calls += 1
                return [s * 0.5 for s in samples]

            def reset(self):
                pass

        ch0 = engine.ChannelState(0)
        ch0.set_filepath("audible.wav")
        ch0.set_effect_enabled("delay", True)
        ch0.delay.set_params(delay_ms=100.0, feedback=0.4, mix=0.5)

        ch1 = engine.ChannelState(1)
        ch1.set_filepath("muted.wav")
        ch1.set_mute(True)
        spy_fx = _CountingFx()
        ch1.delay = spy_fx
        ch1.set_effect_enabled("delay", True)

        sig0 = [0.4 * math.sin(2.0 * math.pi * 440.0 * i / 48000.0) for i in range(512)]
        sig1 = [0.6 * math.cos(2.0 * math.pi * 220.0 * i / 48000.0) for i in range(512)]

        snaps = [ch0.snapshot(), ch1.snapshot()]
        ch0.delay.reset()
        out_default = engine.mix_stereo_chunk([sig0, sig1], snaps, 48000, skip_inaudible_fx=False)
        self.assertEqual(spy_fx.calls, 1)

        spy_fx.calls = 0
        ch0.delay.reset()
        out_skipped = engine.mix_stereo_chunk([sig0, sig1], snaps, 48000, skip_inaudible_fx=True)
        self.assertEqual(spy_fx.calls, 0)
        self.assertEqual(out_default, out_skipped)

    def test_windowed_sinc_resampler_dc_aliasing_seek_and_c_parity(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            # 1) Exact DC preservation (44.1 kHz -> 48 kHz)
            dc_path = os.path.join(tmpdir, "dc_44k.wav")
            dc_pcm = array.array("h", [16384] * 2048).tobytes()
            with open_wav_write(dc_path, 1, 44100, 16, "pcm") as wf:
                wf.writeframes(dc_pcm)
            with open_wav_read(dc_path) as wf:
                rdr = engine.StreamingWavReader(wf, 48000, quality="sinc")
                blk1 = list(rdr.read(512))
                blk2 = list(rdr.read(512))
                self.assertEqual(len(blk1), 512)
                self.assertEqual(len(blk2), 512)
                for v in blk1 + blk2:
                    self.assertAlmostEqual(v, 0.5, places=6)

            # 2) Anti-aliasing rejection on 96 kHz -> 48 kHz downsampling of a 36 kHz tone
            # (36 kHz is above 24 kHz target Nyquist; linear aliases badly at 12 kHz, sinc suppresses it)
            alias_path = os.path.join(tmpdir, "tone_36k_at_96k.wav")
            n96 = 8192
            tone_36k = array.array(
                "h",
                [int(round(24000.0 * math.sin(2.0 * math.pi * 36000.0 * i / 96000.0))) for i in range(n96)],
            ).tobytes()
            with open_wav_write(alias_path, 1, 96000, 16, "pcm") as wf:
                wf.writeframes(tone_36k)

            with open_wav_read(alias_path) as wf_s, open_wav_read(alias_path) as wf_l:
                rdr_s = engine.StreamingWavReader(wf_s, 48000, quality="sinc")
                rdr_l = engine.StreamingWavReader(wf_l, 48000, quality="linear")
                out_s = list(rdr_s.read(2048))
                out_l = list(rdr_l.read(2048))
            # Skip startup edge samples
            mid_s = out_s[128:1920]
            mid_l = out_l[128:1920]
            rms_s = math.sqrt(sum(x * x for x in mid_s) / len(mid_s))
            rms_l = math.sqrt(sum(x * x for x in mid_l) / len(mid_l))
            self.assertGreater(rms_l, 0.1)
            rejection_db = 20.0 * math.log10(max(1e-12, rms_s) / rms_l)
            self.assertLess(rejection_db, -45.0)

            # 3) Passband continuity across block boundary & mid-stream seek (1 kHz sine 44.1 -> 48 kHz)
            sine_path = os.path.join(tmpdir, "sine_1k_44k.wav")
            n44 = 8820
            sine_1k = array.array(
                "h",
                [int(round(20000.0 * math.sin(2.0 * math.pi * 1000.0 * i / 44100.0))) for i in range(n44)],
            ).tobytes()
            with open_wav_write(sine_path, 1, 44100, 16, "pcm") as wf:
                wf.writeframes(sine_1k)
            with open_wav_read(sine_path) as wf_a, open_wav_read(sine_path) as wf_b:
                rdr_a = engine.StreamingWavReader(wf_a, 48000, quality="sinc")
                rdr_b = engine.StreamingWavReader(wf_b, 48000, quality="sinc")
                a1 = list(rdr_a.read(480))
                a2 = list(rdr_a.read(480))
                rdr_b.seek(480 / 48000.0)
                b2 = list(rdr_b.read(480))
                # Seeking to 0.01s matches continuous streaming right at the seek boundary
                max_diff = max(abs(x - y) for x, y in zip(a2, b2))
                self.assertLess(max_diff, 1e-6)

            # 4) C vs Pure Python kernel numerical parity
            if dsp_accel.LIB is not None and getattr(dsp_accel, "HAS_SINC_RESAMPLER", False):
                src_vals = [math.sin(2.0 * math.pi * 1000.0 * i / 44100.0) for i in range(512)]
                src_arr = dsp_accel.as_f64_array(src_vals)
                out_c = dsp_accel.alloc_f64(256)
                out_pos = ctypes.c_double(12.37)
                n_c = dsp_accel.LIB.dsp_resample_sinc_f64(
                    dsp_accel.f64_ptr(src_arr),
                    len(src_vals),
                    12.37,
                    44100.0 / 48000.0,
                    256,
                    8,
                    dsp_accel.f64_ptr(out_c),
                    ctypes.byref(out_pos),
                )
                self.assertEqual(n_c, 256)
                # Verify against pure-Python reader on identical waveform
                with open_wav_read(sine_path) as wf_p:
                    rdr_p = engine.StreamingWavReader(wf_p, 48000, quality="sinc")
                    rdr_p._use_c = False
                    rdr_p._use_c_sinc = False
                    rdr_p._use_np = False
                    rdr_p._buf = []
                    py_blk = list(rdr_p.read(256))
                with open_wav_read(sine_path) as wf_c:
                    rdr_c = engine.StreamingWavReader(wf_c, 48000, quality="sinc")
                    c_blk = list(rdr_c.read(256))
                self.assertLess(max(abs(x - y) for x, y in zip(py_blk, c_blk)), 1e-11)

    def test_gain_smoother_ramps_without_step_clicks(self):
        ch = engine.ChannelState(0)
        ch.set_filepath("dc.wav")
        ch.set_volume(1.0)
        ch.set_pan(0.5)
        dc = [0.5] * 1024
        smoother = engine.MixGainSmoother(ramp_ms=10.0)

        # Block 1 initializes smoother cleanly at steady-state unity (no fade-in)
        raw1 = engine.mix_stereo_chunk(
            [dc], [ch.snapshot()], 48000, out_format="float32", gain_smoother=smoother
        )
        f1 = array.array("f")
        f1.frombytes(raw1)
        expected_steady = 0.5 * math.cos(math.pi * 0.25)
        self.assertAlmostEqual(f1[0], expected_steady, places=5)
        self.assertAlmostEqual(f1[-2], expected_steady, places=5)

        # Block 2 mutes channel: must ramp smoothly from steady -> 0 over ~480 samples (no step click)
        ch.set_mute(True)
        raw2 = engine.mix_stereo_chunk(
            [dc], [ch.snapshot()], 48000, out_format="float32", gain_smoother=smoother
        )
        f2 = array.array("f")
        f2.frombytes(raw2)
        left2 = [f2[i] for i in range(0, len(f2), 2)]
        self.assertGreater(left2[0], expected_steady * 0.95)
        self.assertAlmostEqual(left2[479], 0.0, places=5)
        self.assertAlmostEqual(left2[-1], 0.0, places=5)
        max_step = max(abs(left2[k] - left2[k - 1]) for k in range(1, len(left2)))
        self.assertLess(max_step, 0.002)

        # Block 3 stays muted -> silent
        raw3 = engine.mix_stereo_chunk(
            [dc], [ch.snapshot()], 48000, out_format="float32", gain_smoother=smoother
        )
        f3 = array.array("f")
        f3.frombytes(raw3)
        self.assertTrue(all(v == 0.0 for v in f3))

    def test_delay_soft_clipping_saturation_smooth_above_unity(self):
        from Delay import DelayProcessor

        sr = 48000
        d = DelayProcessor(delay_ms=10.0, feedback=0.85, mix=1.0)
        # Drive delay with hot DC=1.2 for 100 ms so feedback exceeds 1.0 -> soft tanh saturation < 1.5
        hot = [1.2] * 4800
        out = list(d.process(hot, sr))
        self.assertTrue(all(math.isfinite(x) for x in out))
        peak = max(abs(x) for x in out)
        # Must soft-saturate smoothly between 1.0 and 1.5 (never exceeding 1.5)
        self.assertGreater(peak, 1.15)
        self.assertLess(peak, 1.5)


if __name__ == "__main__":
    unittest.main()
