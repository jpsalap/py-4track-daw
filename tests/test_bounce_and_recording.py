"""Regression tests for atomic offline bounce, Delay/Chorus tails, and StreamingWavRecorder."""
import array
import os
import sys
import tempfile
import threading
import time
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import engine
import window
from wav_io import open_wav_read, open_wav_write


def _write_mono_pcm16(path, samples, sample_rate=48000):
    pcm = array.array("h", [max(-32768, min(32767, int(round(s * 32767.0)))) for s in samples])
    with open_wav_write(path, 1, sample_rate, bit_depth=16, sample_format="pcm") as wf:
        wf.writeframes(pcm.tobytes())


def _read_stereo_float(path):
    with open_wav_read(path) as rdr:
        nframes = rdr.getnframes()
        sr = rdr.getframerate()
        raw = rdr.readframes(nframes)
        sfmt = rdr.getsampleformat()
        sw = rdr.getsampwidth()
    if sfmt == "float" and sw == 4:
        arr = array.array("f")
        arr.frombytes(raw)
        return sr, list(arr[0::2]), list(arr[1::2])
    if sfmt == "pcm" and sw == 2:
        arr = array.array("h")
        arr.frombytes(raw)
        return sr, [v / 32768.0 for v in arr[0::2]], [v / 32768.0 for v in arr[1::2]]
    raise AssertionError(f"Unexpected format {sfmt}/{sw}")


class TestOfflineBounceAndRecording(unittest.TestCase):
    def _make_channels(self):
        return [window.ChannelState(i) for i in range(4)]

    def test_bounce_cancellation_preserves_existing_file(self):
        """Critical regression: cancelling an overwrite must NOT delete the existing file."""
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "track1.wav")
            _write_mono_pcm16(src, [0.5] * 48000, 48000)

            out_path = os.path.join(tmp, "existing_mix.wav")
            sentinel = b"ORIGINAL_USER_MIX_SENTINEL_BYTES_12345"
            with open(out_path, "wb") as f:
                f.write(sentinel)

            channels = self._make_channels()
            channels[0].set_filepath(src)

            stop_ev = threading.Event()
            stop_ev.set()

            res = window.render_offline_bounce(
                channels,
                out_path,
                bit_depth=16,
                sample_format="pcm",
                use_dither=False,
                stop_event=stop_ev,
            )
            self.assertTrue(res["cancelled"])
            self.assertTrue(os.path.exists(out_path))
            with open(out_path, "rb") as f:
                self.assertEqual(f.read(), sentinel)

            # No leftover temp files in output directory
            leftovers = [n for n in os.listdir(tmp) if n.startswith(".minidaw_bounce_")]
            self.assertEqual(leftovers, [])

    def test_delay_feedback_preserves_multiple_echoes(self):
        """Regression: 300 ms feedback delay must preserve Echo 1, Echo 2, and Echo 3."""
        sr = 48000
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "impulse.wav")
            # Short 50 ms clip with a strong impulse at t=0
            clip = [0.9] + [0.0] * (int(sr * 0.05) - 1)
            _write_mono_pcm16(src, clip, sr)

            out_path = os.path.join(tmp, "delay_out.wav")
            channels = self._make_channels()
            channels[0].set_filepath(src)
            channels[0].delay.set_params(delay_ms=300.0, feedback=0.5, mix=1.0)
            channels[0].set_effect_enabled("delay", True)

            res = window.render_offline_bounce(
                channels,
                out_path,
                bit_depth=32,
                sample_format="float",
                use_dither=False,
            )
            self.assertFalse(res["cancelled"])

            out_sr, left, _right = _read_stereo_float(out_path)
            self.assertEqual(out_sr, sr)

            def peak_near(ms):
                center = int(round(ms * sr / 1000.0))
                lo = max(0, center - 16)
                hi = min(len(left), center + 16)
                return max((abs(v) for v in left[lo:hi]), default=0.0)

            e1 = peak_near(300.0)
            e2 = peak_near(600.0)
            e3 = peak_near(900.0)
            self.assertGreater(e1, 0.4, f"Echo 1 missing/weak: {e1}")
            self.assertGreater(e2, 0.2, f"Echo 2 prematurely truncated: {e2}")
            self.assertGreater(e3, 0.1, f"Echo 3 prematurely truncated: {e3}")

    def test_chorus_tail_preserves_final_sample_impulse(self):
        """Regression: impulse at final sample with 100% wet Chorus must appear in tail."""
        sr = 48000
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "end_impulse.wav")
            clip = [0.0] * 1023 + [0.9]
            _write_mono_pcm16(src, clip, sr)

            out_path = os.path.join(tmp, "chorus_out.wav")
            channels = self._make_channels()
            channels[0].set_filepath(src)
            channels[0].chorus.set_params(rate=1.0, depth_ms=5.0, base_delay_ms=15.0, mix=1.0)
            channels[0].set_effect_enabled("chorus", True)

            res = window.render_offline_bounce(
                channels,
                out_path,
                bit_depth=32,
                sample_format="float",
                use_dither=False,
            )
            self.assertFalse(res["cancelled"])

            _out_sr, left, _right = _read_stereo_float(out_path)
            self.assertGreater(len(left), len(clip), "Chorus tail was not appended")
            tail_peak = max(abs(v) for v in left[len(clip) :])
            self.assertGreater(tail_peak, 0.2, f"Final wet chorus impulse lost: {tail_peak}")

    def test_bounce_refuses_self_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "track1.wav")
            _write_mono_pcm16(src, [0.25] * 1024, 48000)
            channels = self._make_channels()
            channels[0].set_filepath(src)
            with self.assertRaises(ValueError):
                window.render_offline_bounce(channels, src)

    def test_streaming_wav_recorder_multi_format_and_recovery(self):
        sr = 48000
        with tempfile.TemporaryDirectory() as tmp:
            # 16-bit PCM streaming to two armed channels
            rec = window.StreamingWavRecorder(tmp, sr, "int16", 16, "pcm")
            chunk = array.array("h", [1000, -1000, 2000, -2000] * 64).tobytes()
            for _ in range(4):
                rec.write(chunk)
            out1 = os.path.join(tmp, "take_ch1.wav")
            out2 = os.path.join(tmp, "take_ch2.wav")
            written = rec.finish([out1, out2])
            self.assertEqual(written, len(chunk) * 4)
            for p in (out1, out2):
                with open_wav_read(p) as rdr:
                    self.assertEqual(rdr.getnchannels(), 1)
                    self.assertEqual(rdr.getframerate(), sr)
                    self.assertEqual(rdr.getnframes(), 256 * 4)

            # 32-bit float streaming + abort recovery check (must be visible non-dot filename)
            rec_f = window.StreamingWavRecorder(tmp, sr, "float32", 32, "float")
            fchunk = array.array("f", [0.25, -0.25] * 64).tobytes()
            rec_f.write(fchunk)
            recovery = rec_f.abort()
            self.assertIsNotNone(recovery)
            self.assertTrue(os.path.exists(recovery))
            self.assertFalse(
                os.path.basename(recovery).startswith("."),
                f"Recovery file should not be hidden: {recovery}",
            )
            self.assertTrue(os.path.basename(recovery).startswith(engine.RECOVERY_PREFIX))
            with open_wav_read(recovery) as rdr:
                self.assertEqual(rdr.getsampleformat(), "float")
                self.assertEqual(rdr.getnframes(), 128)
            self.assertIn(recovery, engine.find_recoverable_recordings(tmp))

            # Empty abort cleans up temp file
            rec_empty = window.StreamingWavRecorder(tmp, sr, "int16", 16, "pcm")
            tmp_empty = rec_empty.tmp_path
            self.assertIsNone(rec_empty.abort())
            self.assertFalse(os.path.exists(tmp_empty))

    def test_full_queue_with_disk_failure_does_not_deadlock(self):
        """High-priority regression: full queue + failed disk writer must never block finish/abort/write."""
        sr = 48000
        chunk = array.array("h", [500, -500] * 128).tobytes()

        for finalize_mode in ("finish", "abort"):
            with tempfile.TemporaryDirectory() as tmp:
                rec = engine.StreamingWavRecorder(
                    tmp, sr, "int16", 16, "pcm", max_queue=2, stall_timeout=1.0
                )
                first_done = threading.Event()
                release_fail = threading.Event()
                orig_writeframes = rec._wf.writeframes
                calls = {"n": 0}

                def _failing_writeframes(data):
                    calls["n"] += 1
                    if calls["n"] == 1:
                        orig_writeframes(data)
                        first_done.set()
                        return
                    # Hold until queue is completely full, then simulate ENOSPC
                    release_fail.wait(timeout=2.0)
                    raise OSError("Simulated disk full (ENOSPC)")

                rec._wf.writeframes = _failing_writeframes

                # Chunk 1 succeeds on disk
                rec.write(chunk)
                self.assertTrue(first_done.wait(timeout=2.0))

                # Chunk 2 enters _failing_writeframes and blocks; chunks 3 & 4 fill max_queue=2
                rec.write(chunk)
                rec.write(chunk)
                rec.write(chunk)

                # Release the failure so writer terminates while queue is still full
                release_fail.set()
                rec._thread.join(timeout=2.0)
                self.assertFalse(rec._thread.is_alive(), "Writer thread should have exited on disk error")
                self.assertTrue(rec._queue.full(), "Queue should remain full after writer crash")

                t0 = time.monotonic()
                with self.assertRaises(OSError):
                    rec.write(chunk)
                self.assertLess(time.monotonic() - t0, 1.0, "write() blocked on dead writer")

                t1 = time.monotonic()
                if finalize_mode == "finish":
                    with self.assertRaises(OSError):
                        rec.finish([os.path.join(tmp, "final.wav")], timeout=2.0)
                    recovery = rec.recovery_path
                else:
                    recovery = rec.abort(timeout=2.0)
                self.assertLess(
                    time.monotonic() - t1,
                    1.0,
                    f"{finalize_mode}() deadlocked on full queue + dead writer",
                )

                # Partial audio written before disk failure must be preserved visibly
                self.assertIsNotNone(recovery)
                self.assertTrue(os.path.exists(recovery))
                self.assertFalse(os.path.basename(recovery).startswith("."))
                with open_wav_read(recovery) as rdr:
                    self.assertEqual(rdr.getnframes(), 256)

    def test_stalled_disk_writer_times_out_cleanly(self):
        """A live but stalled disk writer must raise TimeoutError instead of hanging forever."""
        sr = 48000
        chunk = array.array("h", [100, -100] * 64).tobytes()
        with tempfile.TemporaryDirectory() as tmp:
            rec = engine.StreamingWavRecorder(
                tmp, sr, "int16", 16, "pcm", max_queue=1, stall_timeout=0.15
            )
            unblock = threading.Event()

            def _stalled_writeframes(_data):
                unblock.wait(timeout=2.0)

            rec._wf.writeframes = _stalled_writeframes
            rec.write(chunk)  # picked up by writer and stalls inside _stalled_writeframes
            rec.write(chunk)  # fills max_queue=1

            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                rec.write(chunk)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.0, f"Stalled write waited too long: {elapsed:.2f}s")

            unblock.set()
            rec.abort(timeout=2.0)

    def test_channel_state_rejects_invalid_effect_name(self):
        ch = window.ChannelState(0)
        with self.assertRaises(ValueError):
            ch.set_effect_enabled("nonexistent_fx", True)
        with self.assertRaises(ValueError):
            ch.get_processor("nonexistent_fx")


if __name__ == "__main__":
    unittest.main()
