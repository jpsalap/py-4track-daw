"""Unit tests for v2.2 engine modules: buffers, devices, transport, prefetch, and FX skipping."""
import array
import ctypes
import math
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import dsp_accel
import engine
import window as daw_window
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


class _FakeAudioStream:
    """In-memory PyAudio stream stand-in for headless playback & overdub integration tests."""

    def __init__(self, on_write=None, read_blocks=None, on_read_done=None):
        self.written = []
        self._on_write = on_write
        self._read_blocks = list(read_blocks) if read_blocks is not None else []
        self._read_idx = 0
        self._on_read_done = on_read_done
        self.closed = False

    def write(self, data):
        self.written.append(data)
        if self._on_write is not None:
            self._on_write(len(self.written), data)

    def read(self, n_frames, exception_on_overflow=False):
        if self._read_idx < len(self._read_blocks):
            blk = self._read_blocks[self._read_idx]
            self._read_idx += 1
            if self._read_idx >= len(self._read_blocks) and self._on_read_done is not None:
                self._on_read_done()
            return blk
        if self._on_read_done is not None:
            self._on_read_done()
        return b"\x00" * (n_frames * 2)

    def stop_stream(self):
        pass

    def start_stream(self):
        pass

    def close(self):
        self.closed = True


class _FakeWorkerPyAudioModule:
    paFloat32 = 1
    paInt16 = 8

    def __init__(self, out_stream=None, in_stream=None):
        self._out_stream = out_stream
        self._in_stream = in_stream

    def PyAudio(self):
        out_s = self._out_stream
        in_s = self._in_stream

        class _PA:
            def get_device_count(self):
                return 0

            def open(self, **kwargs):
                if kwargs.get("input"):
                    return in_s
                return out_s

            def terminate(self):
                pass

        return _PA()


class _DummyTimeline:
    def set_position(self, _sec):
        pass

    def update_live_recording(self, *_args, **_kwargs):
        pass


class _DummyWell:
    class _Btn:
        def setToolTip(self, _tip):
            pass

    def __init__(self):
        self.file_btn = self._Btn()

    def set_file_text(self, _txt):
        pass

    def set_meta_text(self, _txt):
        pass


def _make_headless_window(buffer_size=1024, rate=48000):
    """Build a minimal Window instance without PySide6 for worker integration testing."""
    win = daw_window.Window.__new__(daw_window.Window)
    win.buffer = buffer_size
    win.rate = rate
    win.bitdepth = 16
    win.rec_bitdepth = 16
    win.rec_sample_format = "pcm"
    win._input_device_index = None
    win._output_device_index = None
    win._input_device_name = ""
    win._output_device_name = ""
    win._state_lock = threading.Lock()
    win._stop_event = threading.Event()
    win._pause_event = threading.Event()
    win._pause_event.set()
    win._transport_gen = 1
    win.playing = True
    win.paused = False
    win.recording = False
    win.bouncing = False
    win._closing = False
    win._meter_lock = threading.Lock()
    win._channel_peaks = [0.0] * 4
    win._master_peaks = [0.0, 0.0]
    win._channel_true_peaks = [0.0] * 4
    win._master_true_peaks = [0.0, 0.0]
    win._master_lock = threading.Lock()
    win._master_volume = 1.0
    win._master_limiter_enabled = False
    win._seek_lock = threading.Lock()
    win._session_duration_sec = 0.0
    win._playhead_sec = 0.0
    win._pending_seek_sec = None
    win._rec_wave_lock = threading.Lock()
    win._rec_wave_armed = []
    win._rec_wave_peaks = []
    win._rec_wave_stride = 1
    win._rec_wave_accum = 0.0
    win._rec_wave_count = 0
    win._rec_wave_elapsed = 0.0
    win._rec_wave_active = False
    win.channel_states = [engine.ChannelState(i + 1) for i in range(4)]
    win.timeline = _DummyTimeline()
    win._ch_widgets = [{"file_well": _DummyWell()} for _ in range(4)]
    win._statuses = []
    win._errors = []
    win._ui_call = lambda fn, *args, **kwargs: None
    win._set_status = lambda txt: win._statuses.append(txt)
    win._show_error = lambda title, msg: win._errors.append((title, msg))
    win._show_recording_recovery_dialog = lambda path, reason: win._errors.append(("recovery", reason))
    win._update_session_duration = lambda: None
    win._load_channel_waveform_async = lambda idx, path: None
    win._set_play_lit = lambda _lit: None
    win._set_pause_lit = lambda _lit: None
    win._set_rec_lit = lambda _lit: None
    return win


class TestPlaybackAndOverdubIntegration(unittest.TestCase):
    def _write_final_impulse_wav(self, path, sr=48000, nframes=4800):
        samples = [0] * nframes
        samples[-1] = 28000
        with open_wav_write(path, 1, sr, 16, "pcm") as wf:
            wf.writeframes(array.array("h", samples).tobytes())

    def test_playback_finishes_with_delay_tail(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = os.path.join(tmpdir, "impulse.wav")
            self._write_final_impulse_wav(wav_path, sr=48000, nframes=4800)

            win = _make_headless_window(buffer_size=1024, rate=48000)
            win.channel_states[0].set_filepath(wav_path)
            win.channel_states[0].delay.set_params(delay_ms=100.0, feedback=0.45, mix=0.5)
            win.channel_states[0].set_effect_enabled("delay", True)

            out_stream = _FakeAudioStream()
            fake_pa = _FakeWorkerPyAudioModule(out_stream=out_stream)

            with mock.patch.object(daw_window, "pyaudio", fake_pa):
                t = threading.Thread(target=win._play_worker, args=(1,), daemon=True)
                t.start()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive(), "Playback hung during Delay effect tail")

            self.assertEqual(win._errors, [])
            # 4800 frames = 5 dry blocks; feedback delay tail must produce many more blocks and finish
            self.assertGreater(len(out_stream.written), 12)
            self.assertIn("Playback finished", win._statuses)

            # Verify echo energy appears in tail blocks beyond the 5 dry source blocks
            tail_bytes = b"".join(out_stream.written[5:])
            tail_f32 = array.array("f")
            tail_f32.frombytes(tail_bytes)
            self.assertGreater(max(abs(v) for v in tail_f32), 0.1)

    def test_playback_finishes_with_chorus_tail(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = os.path.join(tmpdir, "impulse.wav")
            self._write_final_impulse_wav(wav_path, sr=48000, nframes=4800)

            win = _make_headless_window(buffer_size=1024, rate=48000)
            win.channel_states[0].set_filepath(wav_path)
            win.channel_states[0].chorus.set_params(rate=1.0, depth_ms=5.0, base_delay_ms=15.0, mix=1.0)
            win.channel_states[0].set_effect_enabled("chorus", True)

            out_stream = _FakeAudioStream()
            fake_pa = _FakeWorkerPyAudioModule(out_stream=out_stream)

            with mock.patch.object(daw_window, "pyaudio", fake_pa):
                t = threading.Thread(target=win._play_worker, args=(1,), daemon=True)
                t.start()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive(), "Playback hung during Chorus effect tail")

            self.assertEqual(win._errors, [])
            self.assertGreater(len(out_stream.written), 5)
            tail_bytes = b"".join(out_stream.written[5:])
            tail_f32 = array.array("f")
            tail_f32.frombytes(tail_bytes)
            self.assertGreater(max(abs(v) for v in tail_f32), 0.1)

    def test_stop_interrupts_blocked_prefetch(self):
        release_disk = threading.Event()

        class _BlockedReader:
            def read(self, _n):
                release_disk.wait(timeout=5.0)
                return []

            def seek(self, _sec):
                pass

        stop_ev = threading.Event()
        prefetch = engine.PrefetchChannelReaders(
            [_BlockedReader()], 512, prefetch_blocks=2, stop_event=stop_ev
        )
        result = []

        def _consumer():
            result.append(prefetch.read())

        try:
            t = threading.Thread(target=_consumer, daemon=True)
            t.start()
            stop_ev.set()
            t.join(timeout=1.0)
            self.assertFalse(t.is_alive(), "PrefetchChannelReaders.read() did not unblock on stop_event")
            self.assertEqual(result, [([[]], False)])
        finally:
            release_disk.set()
            prefetch.close()

        # Also confirm repeated reads after EOF never block
        class _OneBlockReader:
            def __init__(self):
                self.done = False

            def read(self, _n):
                if self.done:
                    return []
                self.done = True
                return [0.25] * 64

            def seek(self, _sec):
                self.done = False

        prefetch2 = engine.PrefetchChannelReaders([_OneBlockReader()], 64, prefetch_blocks=2)
        try:
            c1, any1 = prefetch2.read()
            self.assertTrue(any1)
            self.assertEqual(len(c1[0]), 64)
            _c2, any2 = prefetch2.read()
            self.assertFalse(any2)
            # Second and third EOF reads must return immediately without hanging
            _c3, any3 = prefetch2.read()
            _c4, any4 = prefetch2.read()
            self.assertFalse(any3)
            self.assertFalse(any4)
        finally:
            prefetch2.close()

    def test_seek_during_effect_tail(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = os.path.join(tmpdir, "impulse.wav")
            self._write_final_impulse_wav(wav_path, sr=48000, nframes=4800)

            win = _make_headless_window(buffer_size=1024, rate=48000)
            win.channel_states[0].set_filepath(wav_path)
            win.channel_states[0].delay.set_params(delay_ms=100.0, feedback=0.45, mix=0.5)
            win.channel_states[0].set_effect_enabled("delay", True)

            did_seek = {"done": False}

            def _on_write(block_num, _data):
                # Trigger a seek back to 0.0 once playback is well inside the delay tail
                if block_num == 8 and not did_seek["done"]:
                    did_seek["done"] = True
                    with win._seek_lock:
                        win._pending_seek_sec = 0.0

            out_stream = _FakeAudioStream(on_write=_on_write)
            fake_pa = _FakeWorkerPyAudioModule(out_stream=out_stream)

            with mock.patch.object(daw_window, "pyaudio", fake_pa):
                t = threading.Thread(target=win._play_worker, args=(1,), daemon=True)
                t.start()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive(), "Playback hung after seeking during Delay effect tail")

            self.assertTrue(did_seek["done"])
            self.assertEqual(win._errors, [])
            # Must have played at least 8 blocks before seek + 5 dry blocks + tail after seek
            self.assertGreater(len(out_stream.written), 20)
            self.assertIn("Playback finished", win._statuses)

    def test_overdub_output_failure_does_not_interrupt_recording(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            backing_path = os.path.join(tmpdir, "backing.wav")
            backing_pcm = array.array(
                "h", [int(round(12000.0 * math.sin(2.0 * math.pi * 440.0 * i / 48000.0))) for i in range(16384)]
            ).tobytes()
            with open_wav_write(backing_path, 1, 48000, 16, "pcm") as wf:
                wf.writeframes(backing_pcm)

            win = _make_headless_window(buffer_size=1024, rate=48000)
            win.recording = True
            win.channel_states[1].set_filepath(backing_path)

            # 10 microphone capture blocks = 10,240 frames
            mic_block = array.array("h", [4000] * 1024).tobytes()
            mic_blocks = [mic_block] * 10

            def _fail_monitor_on_block_2(block_num, _data):
                if block_num >= 2:
                    raise OSError("Simulated headphone output disconnect")

            in_stream = _FakeAudioStream(
                read_blocks=mic_blocks, on_read_done=lambda: win._stop_event.set()
            )
            out_stream = _FakeAudioStream(on_write=_fail_monitor_on_block_2)
            fake_pa = _FakeWorkerPyAudioModule(out_stream=out_stream, in_stream=in_stream)

            with mock.patch.object(daw_window, "pyaudio", fake_pa), mock.patch.object(
                daw_window, "BASE_DIR", tmpdir
            ):
                t = threading.Thread(
                    target=win._rec_worker, args=([0], "take_resilient", 16, "pcm", 1), daemon=True
                )
                t.start()
                t.join(timeout=10.0)
                self.assertFalse(t.is_alive(), "Recording worker hung after overdub output failure")

            self.assertEqual(win._errors, [])
            self.assertIn("Monitoring unavailable — recording continues", win._statuses)
            saved_path = win.channel_states[0].get_filepath()
            self.assertIsNotNone(saved_path)
            self.assertTrue(os.path.exists(saved_path))
            with open_wav_read(saved_path) as wf:
                self.assertEqual(wf.getnframes(), 10240)

    def test_buffer_size_change_during_recording_preserves_session_frames(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            backing_path = os.path.join(tmpdir, "backing.wav")
            backing_pcm = array.array("h", [8000] * 16384).tobytes()
            with open_wav_write(backing_path, 1, 48000, 16, "pcm") as wf:
                wf.writeframes(backing_pcm)

            win = _make_headless_window(buffer_size=1024, rate=48000)
            win.recording = True
            win.channel_states[1].set_filepath(backing_path)

            read_requests = []

            class _MutatingInStream(_FakeAudioStream):
                def read(self, n_frames, exception_on_overflow=False):
                    read_requests.append(n_frames)
                    # Simulate changing menu buffer preference from 1024 -> 128 mid-recording
                    if len(read_requests) == 1:
                        win.buffer = 128
                    return super().read(n_frames, exception_on_overflow=exception_on_overflow)

            mic_blocks = [array.array("h", [3000] * 1024).tobytes() for _ in range(5)]
            in_stream = _MutatingInStream(
                read_blocks=mic_blocks, on_read_done=lambda: win._stop_event.set()
            )
            out_stream = _FakeAudioStream()
            fake_pa = _FakeWorkerPyAudioModule(out_stream=out_stream, in_stream=in_stream)

            with mock.patch.object(daw_window, "pyaudio", fake_pa), mock.patch.object(
                daw_window, "BASE_DIR", tmpdir
            ):
                t = threading.Thread(
                    target=win._rec_worker, args=([0], "take_frozen_buf", 16, "pcm", 1), daemon=True
                )
                t.start()
                t.join(timeout=10.0)
                self.assertFalse(t.is_alive())

            self.assertEqual(win._errors, [])
            self.assertEqual(read_requests, [1024, 1024, 1024, 1024, 1024])
            # Float32 stereo = 8 bytes/frame -> every monitoring block must remain 1024 frames
            mon_frames = [len(b) // 8 for b in out_stream.written]
            self.assertEqual(mon_frames, [1024, 1024, 1024, 1024, 1024])
            saved_path = win.channel_states[0].get_filepath()
            with open_wav_read(saved_path) as wf:
                self.assertEqual(wf.getnframes(), 5120)

    def test_buffer_size_change_during_playback_preserves_session_frames(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wav_path = os.path.join(tmpdir, "impulse.wav")
            self._write_final_impulse_wav(wav_path, sr=48000, nframes=4096)

            win = _make_headless_window(buffer_size=1024, rate=48000)
            win.channel_states[0].set_filepath(wav_path)
            win.channel_states[0].delay.set_params(delay_ms=100.0, feedback=0.4, mix=0.5)
            win.channel_states[0].set_effect_enabled("delay", True)

            def _mutate_buf_on_first_write(block_num, _data):
                if block_num == 1:
                    win.buffer = 128

            out_stream = _FakeAudioStream(on_write=_mutate_buf_on_first_write)
            fake_pa = _FakeWorkerPyAudioModule(out_stream=out_stream)

            with mock.patch.object(daw_window, "pyaudio", fake_pa):
                t = threading.Thread(target=win._play_worker, args=(1,), daemon=True)
                t.start()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive())

            self.assertEqual(win._errors, [])
            # Every dry + tail block (except possibly final remainder) must keep frozen 1024 frames
            block_frames = [len(b) // 8 for b in out_stream.written]
            self.assertGreater(len(block_frames), 8)
            for n in block_frames[:-1]:
                self.assertEqual(n, 1024)

    def test_prefetch_seek_does_not_block_on_stalled_disk_read(self):
        in_read = threading.Event()
        release_read = threading.Event()
        caller_tid = threading.get_ident()
        read_tids = []
        seek_tids = []
        seek_targets = []

        class _StallOnceReader:
            def __init__(self):
                self.pos_sec = 0.0
                self.first_read = True

            def read(self, n):
                read_tids.append(threading.get_ident())
                if self.first_read:
                    self.first_read = False
                    in_read.set()
                    release_read.wait(timeout=5.0)
                    return [0.1] * n
                return [self.pos_sec] * n

            def seek(self, target_sec):
                seek_tids.append(threading.get_ident())
                seek_targets.append(target_sec)
                self.pos_sec = float(target_sec)

        prefetch = engine.PrefetchChannelReaders([_StallOnceReader()], 64, prefetch_blocks=2)
        try:
            self.assertTrue(in_read.wait(timeout=2.0), "Prefetch thread did not enter read()")
            t0 = time.monotonic()
            prefetch.seek(1.5)
            prefetch.seek(2.5)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.2, "seek() blocked while disk read was stalled")

            # Unblock disk read and verify stale pre-seek block is discarded and latest seek applies
            release_read.set()
            chunks, any_data = prefetch.read()
            self.assertTrue(any_data)
            self.assertEqual(len(chunks[0]), 64)
            self.assertAlmostEqual(chunks[0][0], 2.5, places=6)
            self.assertEqual(seek_targets, [2.5])
            self.assertTrue(all(tid != caller_tid for tid in seek_tids))
            self.assertEqual(set(seek_tids), set(read_tids))
        finally:
            release_read.set()
            prefetch.close()

    def test_overdub_stalled_and_failing_backing_track_isolated_from_capture(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            backing_path = os.path.join(tmpdir, "backing.wav")
            with open_wav_write(backing_path, 1, 48000, 16, "pcm") as wf:
                wf.writeframes(array.array("h", [5000] * 16384).tobytes())

            # 1) Stalled backing-track read must never stall microphone capture
            release_disk = threading.Event()

            class _StalledBackingReader:
                def read(self, _n):
                    release_disk.wait(timeout=5.0)
                    return []

                def seek(self, _sec):
                    pass

            win = _make_headless_window(buffer_size=1024, rate=48000)
            win.recording = True
            win.channel_states[1].set_filepath(backing_path)
            mic_blocks = [array.array("h", [2500] * 1024).tobytes() for _ in range(12)]
            in_stream = _FakeAudioStream(
                read_blocks=mic_blocks, on_read_done=lambda: win._stop_event.set()
            )
            out_stream = _FakeAudioStream()
            fake_pa = _FakeWorkerPyAudioModule(out_stream=out_stream, in_stream=in_stream)

            t0 = time.monotonic()
            try:
                with mock.patch.object(daw_window, "pyaudio", fake_pa), mock.patch.object(
                    daw_window, "BASE_DIR", tmpdir
                ), mock.patch.object(
                    daw_window,
                    "build_channel_readers",
                    return_value=[None, _StalledBackingReader(), None, None],
                ):
                    t = threading.Thread(
                        target=win._rec_worker,
                        args=([0], "take_stalled_backing", 16, "pcm", 1),
                        daemon=True,
                    )
                    t.start()
                    t.join(timeout=3.0)
                    self.assertFalse(t.is_alive(), "Recording stalled on blocked backing-track read")
            finally:
                release_disk.set()

            self.assertLess(time.monotonic() - t0, 2.5)
            self.assertEqual(win._errors, [])
            self.assertGreater(win._last_monitor_underruns, 0)
            saved_path = win.channel_states[0].get_filepath()
            with open_wav_read(saved_path) as wf:
                self.assertEqual(wf.getnframes(), 12 * 1024)

            # 2) Unreadable backing track at startup must not abort recording
            win2 = _make_headless_window(buffer_size=1024, rate=48000)
            win2.recording = True
            win2.channel_states[1].set_filepath(os.path.join(tmpdir, "missing_backing.wav"))
            in_stream2 = _FakeAudioStream(
                read_blocks=mic_blocks[:4], on_read_done=lambda: win2._stop_event.set()
            )
            fake_pa2 = _FakeWorkerPyAudioModule(out_stream=_FakeAudioStream(), in_stream=in_stream2)

            with mock.patch.object(daw_window, "pyaudio", fake_pa2), mock.patch.object(
                daw_window, "BASE_DIR", tmpdir
            ):
                t2 = threading.Thread(
                    target=win2._rec_worker,
                    args=([0], "take_missing_backing", 16, "pcm", 1),
                    daemon=True,
                )
                t2.start()
                t2.join(timeout=5.0)
                self.assertFalse(t2.is_alive())

            self.assertEqual(win2._errors, [])
            self.assertIn("Monitoring unavailable — recording continues", win2._statuses)
            with open_wav_read(win2.channel_states[0].get_filepath()) as wf:
                self.assertEqual(wf.getnframes(), 4 * 1024)

            # 3) Mid-recording backing-track read exception must not abort recording
            class _FailingMidStreamReader:
                def __init__(self):
                    self.calls = 0

                def read(self, n):
                    self.calls += 1
                    if self.calls >= 2:
                        raise OSError("Simulated backing drive disconnect")
                    return [0.1] * n

                def seek(self, _sec):
                    pass

            win3 = _make_headless_window(buffer_size=1024, rate=48000)
            win3.recording = True
            win3.channel_states[1].set_filepath(backing_path)
            in_stream3 = _FakeAudioStream(
                read_blocks=mic_blocks[:6], on_read_done=lambda: win3._stop_event.set()
            )
            fake_pa3 = _FakeWorkerPyAudioModule(out_stream=_FakeAudioStream(), in_stream=in_stream3)

            with mock.patch.object(daw_window, "pyaudio", fake_pa3), mock.patch.object(
                daw_window, "BASE_DIR", tmpdir
            ), mock.patch.object(
                daw_window,
                "build_channel_readers",
                return_value=[None, _FailingMidStreamReader(), None, None],
            ):
                t3 = threading.Thread(
                    target=win3._rec_worker,
                    args=([0], "take_failing_backing", 16, "pcm", 1),
                    daemon=True,
                )
                t3.start()
                t3.join(timeout=5.0)
                self.assertFalse(t3.is_alive())

            self.assertEqual(win3._errors, [])
            self.assertIn("Monitoring unavailable — recording continues", win3._statuses)
            with open_wav_read(win3.channel_states[0].get_filepath()) as wf:
                self.assertEqual(wf.getnframes(), 6 * 1024)

    def test_recording_detects_and_reports_input_overflow(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            win = _make_headless_window(buffer_size=1024, rate=48000)
            win.recording = True
            mic_blocks = [array.array("h", [3200] * 1024).tobytes() for _ in range(5)]

            class _OverflowInStream(_FakeAudioStream):
                def __init__(self, **kwargs):
                    super().__init__(**kwargs)
                    self._raised_once = False

                def read(self, n_frames, exception_on_overflow=False):
                    if exception_on_overflow and self._read_idx == 2 and not self._raised_once:
                        self._raised_once = True
                        raise OSError(-9981, "Input overflowed")
                    return super().read(n_frames, exception_on_overflow=exception_on_overflow)

            in_stream = _OverflowInStream(
                read_blocks=mic_blocks, on_read_done=lambda: win._stop_event.set()
            )
            fake_pa = _FakeWorkerPyAudioModule(out_stream=_FakeAudioStream(), in_stream=in_stream)

            with mock.patch.object(daw_window, "pyaudio", fake_pa), mock.patch.object(
                daw_window, "BASE_DIR", tmpdir
            ):
                t = threading.Thread(
                    target=win._rec_worker,
                    args=([0], "take_overflow", 16, "pcm", 1),
                    daemon=True,
                )
                t.start()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive())

            self.assertEqual(win._errors, [])
            self.assertEqual(win._last_rec_overflows, 1)
            self.assertTrue(
                any("1 input drop detected" in s for s in win._statuses),
                f"Expected input drop summary in statuses, got: {win._statuses}",
            )
            saved_path = win.channel_states[0].get_filepath()
            with open_wav_read(saved_path) as wf:
                self.assertEqual(wf.getnframes(), 5 * 1024)


if __name__ == "__main__":
    unittest.main()
