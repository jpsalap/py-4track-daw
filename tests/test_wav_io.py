"""Unit and edge-case tests for wav_io.py (PCM, IEEE Float, 0-byte chunks, malformed headers)."""
import array
import os
import struct
import sys
import tempfile
import unittest
import wave

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from wav_io import open_wav_read, open_wav_write


class TestWavIO(unittest.TestCase):
    def test_pcm16_and_float32_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            p16 = os.path.join(tmp, "pcm16.wav")
            samples_i16 = array.array("h", [0, 16384, -16384, 32767, -32768, 1234])
            with open_wav_write(p16, 2, 48000, bit_depth=16, sample_format="pcm") as wf:
                wf.writeframes(samples_i16.tobytes())
            with open_wav_read(p16) as rdr:
                self.assertEqual(rdr.getnchannels(), 2)
                self.assertEqual(rdr.getframerate(), 48000)
                self.assertEqual(rdr.getsampwidth(), 2)
                self.assertEqual(rdr.getnframes(), 3)
                self.assertEqual(rdr.getsampleformat(), "pcm")
                self.assertEqual(rdr.readframes(3), samples_i16.tobytes())

            p32f = os.path.join(tmp, "f32.wav")
            samples_f32 = array.array("f", [0.0, 0.5, -0.5, 1.25, -1.75, 0.125])
            with open_wav_write(p32f, 2, 48000, bit_depth=32, sample_format="float") as wf:
                wf.writeframes(samples_f32.tobytes())
            with open_wav_read(p32f) as rdr:
                self.assertEqual(rdr.getnchannels(), 2)
                self.assertEqual(rdr.getframerate(), 48000)
                self.assertEqual(rdr.getsampwidth(), 4)
                self.assertEqual(rdr.getnframes(), 3)
                self.assertEqual(rdr.getsampleformat(), "float")
                out_f32 = array.array("f")
                out_f32.frombytes(rdr.readframes(3))
                for a, b in zip(samples_f32, out_f32):
                    self.assertAlmostEqual(a, b, places=6)

    def test_zero_byte_riff_chunk_parses_cleanly(self):
        """A legal 0-byte JUNK chunk before fmt/data must not abort header parsing."""
        pcm = array.array("h", [1000, -1000, 2000, -2000]).tobytes()
        junk_chunk = struct.pack("<4sI", b"JUNK", 0)
        fmt_body = struct.pack("<HHIIHH", 1, 1, 48000, 96000, 2, 16)
        fmt_chunk = struct.pack("<4sI", b"fmt ", len(fmt_body)) + fmt_body
        data_chunk = struct.pack("<4sI", b"data", len(pcm)) + pcm
        body = b"WAVE" + junk_chunk + fmt_chunk + data_chunk
        wav_bytes = struct.pack("<4sI", b"RIFF", len(body)) + body

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "with_empty_junk.wav")
            with open(path, "wb") as f:
                f.write(wav_bytes)
            with open_wav_read(path) as rdr:
                self.assertEqual(rdr.getnchannels(), 1)
                self.assertEqual(rdr.getframerate(), 48000)
                self.assertEqual(rdr.getnframes(), 4)
                self.assertEqual(rdr.readframes(4), pcm)

    def test_malformed_huge_fmt_chunk_does_not_oom(self):
        """A crafted fmt chunk claiming ~2 GB must cap its read instead of OOMing."""
        fmt_body = struct.pack("<HHIIHH", 1, 1, 48000, 96000, 2, 16)
        header = struct.pack("<4sI4s4sI", b"RIFF", 100, b"WAVE", b"fmt ", 0x7FFFFFFF) + fmt_body
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "huge_fmt.wav")
            with open(path, "wb") as f:
                f.write(header)
            with self.assertRaises(wave.Error):
                open_wav_read(path)

    def test_closed_reader_and_writer_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "test.wav")
            with open_wav_write(path, 1, 44100, bit_depth=16, sample_format="pcm") as wf:
                wf.writeframes(b"\x00\x00" * 10)
            rdr = open_wav_read(path)
            self.assertFalse(hasattr(rdr, "checkpoint"), "WavReader must not expose writer checkpoint()")
            rdr.close()
            with self.assertRaises(wave.Error):
                rdr.readframes(4)
            with self.assertRaises(wave.Error):
                rdr.setpos(0)

            bad_f32 = os.path.join(tmp, "bad_f32.wav")
            with self.assertRaises(ValueError):
                open_wav_write(bad_f32, 0, 48000, bit_depth=32, sample_format="float")
            with self.assertRaises(ValueError):
                open_wav_write(bad_f32, 2, 48000, bit_depth=64, sample_format="float")
            with open_wav_write(bad_f32, 2, 48000, bit_depth=32, sample_format="float") as wf:
                with self.assertRaises(ValueError):
                    wf.writeframes(b"\x00\x01\x02")  # misaligned frame bytes


if __name__ == "__main__":
    unittest.main()
