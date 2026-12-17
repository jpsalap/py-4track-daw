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

    def test_finish_timeout_never_silently_publishes_truncated_recording(self):
        """Regression: forced abort after finish() timeout must NEVER publish a truncated WAV."""
        sr = 48000
        chunk = array.array("h", [400, -400] * 128).tobytes()
        with tempfile.TemporaryDirectory() as tmp:
            rec = engine.StreamingWavRecorder(
                tmp, sr, "int16", 16, "pcm", max_queue=16, stall_timeout=2.0
            )
            first_done = threading.Event()
            release_second = threading.Event()
            orig_wf = rec._wf.writeframes
            calls = {"n": 0}

            def _slow_writeframes(data):
                calls["n"] += 1
                if calls["n"] == 1:
                    orig_wf(data)
                    first_done.set()
                    return
                # Block past finish(timeout=0.05) so _abort_event is set, then resume
                # within the 1s grace window before returning.
                release_second.wait(timeout=0.25)
                orig_wf(data)

            rec._wf.writeframes = _slow_writeframes

            rec.write(chunk)
            self.assertTrue(first_done.wait(timeout=2.0))
            for _ in range(10):
                rec.write(chunk)

            final_path = os.path.join(tmp, "should_not_exist.wav")
            with self.assertRaises(TimeoutError):
                rec.finish([final_path], timeout=0.05)

            self.assertFalse(
                os.path.exists(final_path),
                "Truncated recording must NOT be published to final_path",
            )
            self.assertIsNotNone(rec.recovery_path)
            self.assertTrue(os.path.exists(rec.recovery_path))
            with open_wav_read(rec.recovery_path) as rdr:
                self.assertGreaterEqual(rdr.getnframes(), 256)

    def test_abort_does_not_delete_file_while_writer_is_still_running(self):
        """Regression: abort() must leave file ownership with a still-running writer thread."""
        sr = 48000
        chunk = array.array("h", [300, -300] * 128).tobytes()
        with tempfile.TemporaryDirectory() as tmp:
            rec = engine.StreamingWavRecorder(
                tmp, sr, "int16", 16, "pcm", max_queue=4, stall_timeout=2.0
            )
            entered_write = threading.Event()
            allow_write = threading.Event()
            orig_wf = rec._wf.writeframes

            def _blocked_writeframes(data):
                entered_write.set()
                allow_write.wait(timeout=3.0)
                orig_wf(data)

            rec._wf.writeframes = _blocked_writeframes
            tmp_path = rec.tmp_path
            rec.write(chunk)
            self.assertTrue(entered_write.wait(timeout=2.0))

            # abort() times out while writer is still blocked with bytes_written == 0
            res = rec.abort(timeout=0.05)
            self.assertIsNone(res)
            self.assertTrue(rec._thread.is_alive())
            self.assertTrue(
                os.path.exists(tmp_path),
                "abort() deleted temp file while writer thread was still alive!",
            )

            # Now unblock the writer; it finishes writing and promotes the file itself
            allow_write.set()
            rec._thread.join(timeout=2.0)
            self.assertFalse(rec._thread.is_alive())
            self.assertIsNotNone(rec.recovery_path)
            self.assertTrue(os.path.exists(rec.recovery_path))
            with open_wav_read(rec.recovery_path) as rdr:
                self.assertEqual(rdr.getnframes(), 256)

    def test_unfinalized_float32_wav_crash_detection_and_repair(self):
        """Regression: crash-interrupted 32-bit float WAVs (0-frame header) are detected & repaired."""
        sr = 48000
        samples = array.array("f", [0.125 * ((i % 7) - 3) for i in range(256)])
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Simulate abrupt SIGKILL before close(): header has data_size=0, payload exists on disk
            crashed = os.path.join(tmp, ".minidaw_rec_crash.tmp.wav")
            wf = open_wav_write(crashed, 1, sr, bit_depth=32, sample_format="float")
            wf.writeframes(samples.tobytes())
            wf._fp.flush()
            # Close underlying fd directly without calling wf.close() (simulating process crash)
            wf._fp.close()
            wf._fp = None

            found = engine.find_recoverable_recordings(tmp)
            self.assertIn(crashed, found)

            repaired_dst = os.path.join(tmp, "repaired_take.wav")
            was_repaired, frames = engine.recover_recording_to_path(crashed, repaired_dst)
            self.assertTrue(was_repaired)
            self.assertEqual(frames, 256)
            # Repaired original must be archived out of startup discovery (no repeated prompts)
            self.assertEqual(engine.find_recoverable_recordings(tmp), [])
            archive_dir = os.path.join(tmp, engine.RECOVERY_ARCHIVE_DIR)
            self.assertTrue(os.path.isdir(archive_dir))
            archived_files = os.listdir(archive_dir)
            self.assertEqual(len(archived_files), 1)
            self.assertFalse(archived_files[0].startswith("."))
            with open_wav_read(repaired_dst) as rdr:
                self.assertEqual(rdr.getsampleformat(), "float")
                self.assertEqual(rdr.getnframes(), 256)
                out_f = array.array("f")
                out_f.frombytes(rdr.readframes(256))
                for a, b in zip(samples, out_f):
                    self.assertAlmostEqual(a, b, places=6)

            # 2. Verify periodic checkpoint() makes an open float32 WAV immediately readable
            cp_path = os.path.join(tmp, "checkpointed.wav")
            wf2 = open_wav_write(cp_path, 1, sr, bit_depth=32, sample_format="float")
            try:
                wf2.writeframes(samples.tobytes())
                wf2.checkpoint()
                with open_wav_read(cp_path) as rdr2:
                    self.assertEqual(rdr2.getnframes(), 256)
            finally:
                wf2.close()

    def test_byte_exact_unfinalized_wav_recovery_across_formats(self):
        """Regression: 24-bit (>65536 B), 16-bit, and 32f recovery must preserve every byte identically."""
        sr = 48000
        # 32,768 frames at 24-bit mono = 98,304 bytes (> 65,536, crosses the 21,845-frame boundary!)
        n_frames = 32768
        # Build distinct, deterministic payloads for 16-bit, 24-bit, and 32f
        payload_16 = array.array("h", [((i * 131) % 65535) - 32768 for i in range(n_frames)]).tobytes()
        payload_24 = bytearray(n_frames * 3)
        for i in range(n_frames):
            v = ((i * 7919) % 16777215) - 8388608
            u = v & 0xFFFFFF
            payload_24[i * 3] = u & 0xFF
            payload_24[i * 3 + 1] = (u >> 8) & 0xFF
            payload_24[i * 3 + 2] = (u >> 16) & 0xFF
        payload_24 = bytes(payload_24)
        payload_32f = array.array(
            "f", [(((i * 97) % 2000) - 1000) / 1000.0 for i in range(n_frames)]
        ).tobytes()

        cases = [
            ("pcm16", 16, "pcm", payload_16),
            ("pcm24", 24, "pcm", payload_24),
            ("f32", 32, "float", payload_32f),
        ]
        for label, bit_depth, sfmt, payload in cases:
            with self.subTest(format=label), tempfile.TemporaryDirectory() as tmp:
                crashed = os.path.join(tmp, f".minidaw_rec_{label}.tmp.wav")
                if sfmt == "float":
                    wf = open_wav_write(crashed, 1, sr, bit_depth=32, sample_format="float")
                    wf.writeframes(payload)
                    wf._fp.flush()
                    wf._fp.close()
                    wf._fp = None
                else:
                    # Write unfinalized PCM WAV header (data_size = 0) + raw payload
                    import struct
                    sw = bit_depth // 8
                    fmt_body = struct.pack("<HHIIHH", 1, 1, sr, sr * sw, sw, bit_depth)
                    hdr = (
                        struct.pack("<4sI4s", b"RIFF", 36, b"WAVE")
                        + struct.pack("<4sI", b"fmt ", len(fmt_body))
                        + fmt_body
                        + struct.pack("<4sI", b"data", 0)
                    )
                    with open(crashed, "wb") as fp:
                        fp.write(hdr)
                        fp.write(payload)

                self.assertIn(crashed, engine.find_recoverable_recordings(tmp))

                dst = os.path.join(tmp, f"recovered_{label}.wav")
                repaired, frames = engine.recover_recording_to_path(crashed, dst)
                self.assertTrue(repaired)
                self.assertEqual(frames, n_frames)

                # Startup discovery no longer returns the recovered file
                self.assertEqual(engine.find_recoverable_recordings(tmp), [])

                # Byte-for-byte payload verification across all 32,768 frames
                with open_wav_read(dst) as rdr:
                    self.assertEqual(rdr.getnframes(), n_frames)
                    self.assertEqual(rdr.getsampwidth(), bit_depth // 8)
                    self.assertEqual(rdr.getsampleformat(), sfmt)
                    recovered_bytes = rdr.readframes(n_frames)
                    self.assertEqual(
                        recovered_bytes,
                        payload,
                        f"Recovered {label} payload corrupted or misaligned",
                    )

    def test_recovery_rejects_same_path_and_reserved_prefix(self):
        """Regression: same-path recovery & reserved recovery prefixes in same dir must be rejected."""
        sr = 48000
        samples = array.array("f", [0.25, -0.25] * 128)
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Unfinalized recovery WAV
            unfin = os.path.join(tmp, f"{engine.RECOVERY_PREFIX}20261217_010101.wav")
            wf = open_wav_write(unfin, 1, sr, bit_depth=32, sample_format="float")
            wf.writeframes(samples.tobytes())
            wf._fp.flush()
            wf._fp.close()
            wf._fp = None

            # Reject identical source & destination
            with self.assertRaises(ValueError):
                engine.recover_recording_to_path(unfin, unfin)
            self.assertTrue(os.path.exists(unfin))

            # Reject reserved recovery prefix in the same directory
            reserved_dst = os.path.join(tmp, f"{engine.RECOVERY_PREFIX}other.wav")
            with self.assertRaises(ValueError):
                engine.recover_recording_to_path(unfin, reserved_dst)
            self.assertTrue(os.path.exists(unfin))
            self.assertFalse(os.path.exists(reserved_dst))

            # Default save path is distinct, non-reserved, and succeeds cleanly
            default_dst = engine.default_recovered_save_path(unfin, tmp)
            self.assertNotEqual(os.path.realpath(default_dst), os.path.realpath(unfin))
            self.assertFalse(engine.is_reserved_recovery_filename(default_dst))
            repaired, frames = engine.recover_recording_to_path(unfin, default_dst)
            self.assertTrue(repaired)
            self.assertEqual(frames, 256)
            self.assertTrue(os.path.exists(default_dst))
            self.assertEqual(engine.find_recoverable_recordings(tmp), [])

            # 2. Finalized recovery WAV (no repair needed)
            fin = os.path.join(tmp, f"{engine.RECOVERY_PREFIX}20261217_020202.wav")
            _write_mono_pcm16(fin, [0.5, -0.5] * 128, sr)

            with self.assertRaises(ValueError):
                engine.recover_recording_to_path(fin, fin)
            self.assertTrue(os.path.exists(fin))

            with self.assertRaises(ValueError):
                engine.recover_recording_to_path(
                    fin, os.path.join(tmp, f"{engine.RECOVERY_PREFIX}copy.wav")
                )
            self.assertTrue(os.path.exists(fin))

            fin_dst = engine.default_recovered_save_path(fin, tmp)
            repaired2, frames2 = engine.recover_recording_to_path(fin, fin_dst)
            self.assertFalse(repaired2)
            self.assertEqual(frames2, 256)
            self.assertTrue(os.path.exists(fin_dst))
            self.assertFalse(os.path.exists(fin))
            self.assertEqual(engine.find_recoverable_recordings(tmp), [])

    def test_recovery_archive_failure_still_reports_successful_save(self):
        """Archive directory failure must NOT raise a misleading save error after dst is verified."""
        sr = 48000
        samples = array.array("f", [0.3, -0.3] * 128)
        with tempfile.TemporaryDirectory() as tmp:
            crashed = os.path.join(tmp, ".minidaw_rec_archfail.tmp.wav")
            wf = open_wav_write(crashed, 1, sr, bit_depth=32, sample_format="float")
            wf.writeframes(samples.tobytes())
            wf._fp.flush()
            wf._fp.close()
            wf._fp = None

            # Create a regular file where 'Recovery Archive' dir would be created -> forces OSError
            blocker = os.path.join(tmp, engine.RECOVERY_ARCHIVE_DIR)
            with open(blocker, "wb") as f:
                f.write(b"not-a-directory")

            dst = os.path.join(tmp, "saved_ok.wav")
            details = engine.recover_recording_to_path(crashed, dst, return_details=True)
            self.assertTrue(details["repaired"])
            self.assertEqual(details["frames"], 256)
            self.assertIsNone(details["archived_path"])
            self.assertIsNotNone(details["archive_warning"])
            self.assertTrue(os.path.exists(dst))
            self.assertTrue(os.path.exists(crashed))
            with open_wav_read(dst) as rdr:
                self.assertEqual(rdr.getnframes(), 256)

    def test_normal_recording_rejects_reserved_recovery_prefix(self):
        """Normal recordings must not produce filenames matched by the startup recovery scanner."""
        self.assertEqual(window.sanitize_filename_stem("Mini-DAW_Recovery_demo"), "")
        self.assertEqual(window.sanitize_filename_stem("Mini-DAW_Recovery_demo.wav"), "")
        self.assertEqual(window.sanitize_filename_stem("normal_take"), "normal_take")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                window.unique_recording_paths(tmp, "Mini-DAW_Recovery_demo", [0])

    def test_channel_state_rejects_invalid_effect_name(self):
        ch = window.ChannelState(0)
        with self.assertRaises(ValueError):
            ch.set_effect_enabled("nonexistent_fx", True)
        with self.assertRaises(ValueError):
            ch.get_processor("nonexistent_fx")


if __name__ == "__main__":
    unittest.main()
