"""Unit, edge-case, safety, and cross-backend parity tests for Mini-DAW DSP processors."""
import array
import ctypes
import json
import math
import os
import subprocess
import sys
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import dsp_accel
from Chorus import ChorusProcessor
from Compressor import CompressorProcessor
from Delay import DelayProcessor
from MasterLimiter import MasterLimiterProcessor
from Tremolo import TremoloProcessor


class TestDspSafetyAndBounds(unittest.TestCase):
    def test_constructor_clamping(self):
        comp = CompressorProcessor(
            threshold_db=-200.0, ratio=0.0, attack_ms=-5.0, release_ms=1e6, makeup_db=99.0
        )
        t, r, a, rel, m = comp.get_params()
        self.assertEqual((t, r, a, rel, m), (-40.0, 1.0, 1.0, 500.0, 24.0))

        chorus = ChorusProcessor(rate=-2.0, depth_ms=100.0, base_delay_ms=1.0, mix=3.0)
        self.assertEqual(chorus.get_params(), (0.1, 15.0, 5.0, 1.0))

        trem = TremoloProcessor(rate=-1.0, depth=5.0)
        self.assertEqual(trem.get_params(), (0.1, 1.0))

        delay = DelayProcessor(delay_ms=0.0, feedback=2.5, mix=-1.0)
        self.assertEqual(delay.get_params(), (10.0, 0.85, 0.0))

        lim = MasterLimiterProcessor(ceiling_db=20.0, release_ms=-10.0)
        self.assertEqual(lim.get_params(), (0.0, 10.0))

    def test_nan_params_ignored(self):
        comp = CompressorProcessor(threshold_db=float("nan"), ratio=float("nan"))
        self.assertEqual(comp.get_params()[0], CompressorProcessor.DEFAULT_THRESHOLD_DB)
        self.assertEqual(comp.get_params()[1], CompressorProcessor.DEFAULT_RATIO)

    def test_nan_inf_sanitization_no_state_poisoning(self):
        sr = 48000
        poison = [0.25, float("nan"), float("inf"), float("-inf"), 0.5] + [0.0] * 64
        clean = [0.8] * 128

        # Compressor must not latch NaN or +Inf
        comp = CompressorProcessor(threshold_db=-12.0, ratio=4.0, attack_ms=5.0, release_ms=50.0)
        out1 = comp.process(poison, sr)
        self.assertTrue(all(math.isfinite(x) for x in out1))
        out2 = comp.process(clean, sr)
        self.assertTrue(all(math.isfinite(x) for x in out2))
        self.assertGreater(max(abs(x) for x in out2), 0.1)
        self.assertLess(abs(out2[-1]), 0.8)  # still actively compressing

        # Delay must not recirculate NaN even at feedback=0.0
        delay = DelayProcessor(delay_ms=10.0, feedback=0.0, mix=1.0)
        out_d1 = delay.process([float("nan")] + [0.0] * 600, sr)
        out_d2 = delay.process([0.0] * 600, sr)
        self.assertTrue(all(math.isfinite(x) for x in out_d1))
        self.assertTrue(all(x == 0.0 for x in out_d2))

        # Chorus & Tremolo produce only finite output
        chorus = ChorusProcessor()
        self.assertTrue(all(math.isfinite(x) for x in chorus.process(poison, sr)))
        trem = TremoloProcessor()
        self.assertTrue(all(math.isfinite(x) for x in trem.process(poison, sr)))

        # MasterLimiter sanitizes NaN/Inf and enforces ceiling
        lim = MasterLimiterProcessor(ceiling_db=-0.3, release_ms=60.0)
        left = array.array("d", poison)
        right = array.array("d", poison)
        lim.process_stereo_inplace(left, right, len(left), sr, pre_gain=2.0)
        self.assertTrue(all(math.isfinite(x) for x in left))
        self.assertTrue(all(math.isfinite(x) for x in right))
        ceil_lin = 10.0 ** (-0.3 / 20.0) + 1e-9
        self.assertLessEqual(max(abs(x) for x in left), ceil_lin)

    def test_master_limiter_bounds_check_and_array_input(self):
        lim = MasterLimiterProcessor()
        left = array.array("d", [0.5] * 16)
        right = array.array("d", [0.5] * 16)
        with self.assertRaises(ValueError):
            lim.process_stereo_inplace(left, right, 32, 48000)

        # Valid array.array('d') works cleanly across all backends
        lim.process_stereo_inplace(left, right, 16, 48000, pre_gain=4.0)
        ceil_lin = 10.0 ** (lim.DEFAULT_CEILING_DB / 20.0) + 1e-9
        self.assertLessEqual(max(abs(x) for x in left), ceil_lin)

    def test_zero_sample_rate_does_not_crash(self):
        samples = [0.25, -0.5, 0.1]
        for proc in (
            CompressorProcessor(),
            ChorusProcessor(),
            TremoloProcessor(),
            DelayProcessor(),
        ):
            out = proc.process(samples, 0)
            self.assertEqual(len(out), len(samples))
            self.assertTrue(all(math.isfinite(x) for x in out))

    @unittest.skipUnless(dsp_accel.AVAILABLE, "Native C accelerator not active")
    def test_c_kernel_hardening(self):
        # Typecode guard on f64_ptr
        with self.assertRaises(TypeError):
            dsp_accel.f64_ptr(array.array("f", [0.0] * 4))

        # Out-of-bounds write_idx is normalized safely in C ring buffers
        n = 32
        in_arr = dsp_accel.as_f64_array([0.5] * n)
        out_arr = dsp_accel.alloc_f64(n)
        buf_arr = dsp_accel.alloc_f64(64)
        w_idx = ctypes.c_size_t(99999)
        dsp_accel.LIB.dsp_delay_process(
            dsp_accel.f64_ptr(in_arr),
            dsp_accel.f64_ptr(out_arr),
            n,
            48000.0,
            10.0,
            0.3,
            0.5,
            dsp_accel.f64_ptr(buf_arr),
            64,
            ctypes.byref(w_idx),
        )
        self.assertLess(w_idx.value, 64)

        w_idx2 = ctypes.c_size_t(99999)
        phase = ctypes.c_double(0.0)
        dsp_accel.LIB.dsp_chorus_process(
            dsp_accel.f64_ptr(in_arr),
            dsp_accel.f64_ptr(out_arr),
            n,
            48000.0,
            1.2,
            5.0,
            15.0,
            0.5,
            dsp_accel.f64_ptr(buf_arr),
            64,
            ctypes.byref(w_idx2),
            ctypes.byref(phase),
        )
        self.assertLess(w_idx2.value, 64)

        # dsp_master_pack_pcm sanitizes NaN -> 0 (no full-scale -32768 pop) and uses llrint
        l_arr = dsp_accel.as_f64_array([float("nan"), 0.5 / 32768.0, 1.5 / 32768.0])
        r_arr = dsp_accel.as_f64_array([float("inf"), -0.5 / 32768.0, -1.5 / 32768.0])
        out_u8 = dsp_accel.alloc_u8(3 * 4)
        rng = ctypes.c_uint64(1)
        vu_l = ctypes.c_double(0.0)
        vu_r = ctypes.c_double(0.0)
        pk_l = ctypes.c_double(0.0)
        pk_r = ctypes.c_double(0.0)
        dsp_accel.LIB.dsp_master_pack_pcm(
            dsp_accel.f64_ptr(l_arr),
            dsp_accel.f64_ptr(r_arr),
            3,
            1.0,
            16,
            0,
            ctypes.byref(rng),
            dsp_accel.u8_ptr(out_u8),
            1,
            ctypes.byref(vu_l),
            ctypes.byref(vu_r),
            ctypes.byref(pk_l),
            ctypes.byref(pk_r),
        )
        pcm = array.array("h")
        pcm.frombytes(out_u8.tobytes())
        self.assertEqual(list(pcm[:2]), [0, 0])  # NaN/Inf sanitized to 0
        self.assertEqual(list(pcm[2:6]), [0, 0, 2, -2])  # round-half-to-even (llrint)
        self.assertTrue(math.isfinite(vu_l.value) and math.isfinite(pk_l.value))


class TestBackendParity(unittest.TestCase):
    def _run_backend_vector(self, backend_name):
        code = (
            "import json, math, dsp_accel; "
            "from Compressor import CompressorProcessor; "
            "from Chorus import ChorusProcessor; "
            "from Tremolo import TremoloProcessor; "
            "from Delay import DelayProcessor; "
            "from MasterLimiter import MasterLimiterProcessor; "
            "sr = 48000; "
            "x = [0.7 * math.sin(2.0 * math.pi * 440.0 * i / sr) for i in range(512)]; "
            "y = CompressorProcessor().process(x, sr); "
            "y = ChorusProcessor().process(y, sr); "
            "y = TremoloProcessor().process(y, sr); "
            "y = DelayProcessor(delay_ms=20.0, feedback=0.45, mix=0.5).process(y, sr); "
            "l = list(y); r = [v * 0.8 for v in y]; "
            "MasterLimiterProcessor().process_stereo_inplace(l, r, len(l), sr, pre_gain=2.0); "
            "print(json.dumps({'backend': dsp_accel.BACKEND, 'l': l, 'r': r}))"
        )
        env = dict(os.environ)
        env["MINIDAW_DSP_BACKEND"] = backend_name
        raw = subprocess.check_output(
            [sys.executable, "-c", code], cwd=ROOT_DIR, env=env, text=True
        )
        return json.loads(raw)

    @unittest.skipUnless(dsp_accel.AVAILABLE, "Native C library unavailable")
    def test_c_vs_python_parity(self):
        res_c = self._run_backend_vector("c")
        res_py = self._run_backend_vector("python")
        self.assertEqual(res_c["backend"], "C")
        self.assertEqual(res_py["backend"], "Python")
        max_diff_l = max(abs(a - b) for a, b in zip(res_c["l"], res_py["l"]))
        max_diff_r = max(abs(a - b) for a, b in zip(res_c["r"], res_py["r"]))
        self.assertLess(max_diff_l, 1e-12)
        self.assertLess(max_diff_r, 1e-12)


if __name__ == "__main__":
    unittest.main()
