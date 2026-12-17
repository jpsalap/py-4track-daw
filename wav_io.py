"""
Universal stdlib-only WAV reader and writer for Mini-DAW.
Supports integer PCM (8/16/24/32-bit, format tag 1) as well as IEEE-754
floating-point WAV (32-bit & 64-bit, format tag 3) and WAVE_FORMAT_EXTENSIBLE (0xFFFE).
Exposes a drop-in wave.Wave_read / wave.Wave_write compatible interface.
"""
import os
import struct
import tempfile
import wave

WAVE_FORMAT_PCM = 1
WAVE_FORMAT_IEEE_FLOAT = 3
WAVE_FORMAT_EXTENSIBLE = 0xFFFE

_GUID_TAIL = b"\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"


class WavReader:
    """Drop-in replacement for wave.Wave_read supporting integer PCM and IEEE Float WAVs."""

    def __init__(self, filepath):
        self._fp = open(filepath, "rb")
        try:
            self._parse_headers()
        except Exception:
            self._fp.close()
            raise

    def _parse_headers(self):
        fp = self._fp
        riff = fp.read(12)
        if len(riff) < 12 or riff[:4] != b"RIFF" or riff[8:12] != b"WAVE":
            raise wave.Error("file does not start with RIFF/WAVE id")

        fmt_parsed = False
        data_found = False
        self._nchannels = 0
        self._framerate = 0
        self._sampwidth = 0
        self._sample_format = "pcm"
        self._data_offset = 0
        self._data_size = 0

        fp.seek(0, 2)
        file_size = fp.tell()
        fp.seek(12)

        while fp.tell() + 8 <= file_size:
            hdr = fp.read(8)
            if len(hdr) < 8:
                break
            chunk_id, chunk_size = struct.unpack("<4sI", hdr)
            chunk_start = fp.tell()

            if chunk_id == b"fmt ":
                if chunk_size < 16:
                    raise wave.Error("invalid fmt chunk size")
                fmt_bytes = fp.read(min(chunk_size, 64))
                if len(fmt_bytes) < 16:
                    raise wave.Error("truncated fmt chunk")
                audio_fmt, nch, fr, _byte_rate, _block_align, bits = struct.unpack_from(
                    "<HHIIHH", fmt_bytes, 0
                )
                if audio_fmt == WAVE_FORMAT_EXTENSIBLE:
                    if len(fmt_bytes) < 40:
                        raise wave.Error("truncated WAVE_FORMAT_EXTENSIBLE fmt chunk")
                    sub_tag = struct.unpack_from("<I", fmt_bytes, 24)[0]
                    sub_tail = fmt_bytes[28:40]
                    if sub_tail != _GUID_TAIL:
                        raise wave.Error("unsupported WAVE_FORMAT_EXTENSIBLE SubFormat GUID")
                    audio_fmt = sub_tag

                if audio_fmt == WAVE_FORMAT_PCM:
                    self._sample_format = "pcm"
                    if bits not in (8, 16, 24, 32):
                        raise ValueError(f"Unsupported PCM WAV bit depth: {bits}-bit")
                elif audio_fmt == WAVE_FORMAT_IEEE_FLOAT:
                    self._sample_format = "float"
                    if bits not in (32, 64):
                        raise ValueError(f"Unsupported IEEE Float WAV bit depth: {bits}-bit")
                else:
                    raise wave.Error(f"unsupported WAV format tag: {audio_fmt}")

                if nch <= 0 or fr <= 0:
                    raise ValueError(f"Invalid WAV header (channels={nch}, rate={fr})")

                self._nchannels = int(nch)
                self._framerate = int(fr)
                self._sampwidth = int(bits // 8)
                fmt_parsed = True

            elif chunk_id == b"data":
                self._data_offset = chunk_start
                avail_bytes = max(0, file_size - chunk_start)
                self._data_size = min(chunk_size, avail_bytes)
                data_found = True
                if fmt_parsed:
                    break

            next_pos = chunk_start + chunk_size + (chunk_size & 1)
            if next_pos < chunk_start or next_pos > file_size:
                break
            fp.seek(next_pos)

        if not fmt_parsed:
            raise wave.Error("fmt chunk not found")
        if not data_found:
            raise wave.Error("data chunk not found")

        self._frame_bytes = self._nchannels * self._sampwidth
        if self._frame_bytes <= 0:
            raise wave.Error("invalid frame size")
        self._nframes = self._data_size // self._frame_bytes
        self._pos = 0
        self._fp.seek(self._data_offset)

    def getnchannels(self):
        return self._nchannels

    def getsampwidth(self):
        return self._sampwidth

    def getframerate(self):
        return self._framerate

    def getnframes(self):
        return self._nframes

    def getsampleformat(self):
        return self._sample_format

    def tell(self):
        return self._pos

    def setpos(self, pos):
        if self._fp is None:
            raise wave.Error("cannot seek on closed WAV file")
        pos_i = int(pos)
        if pos_i < 0 or pos_i > self._nframes:
            raise wave.Error("position not in range")
        self._pos = pos_i
        self._fp.seek(self._data_offset + self._pos * self._frame_bytes)

    def readframes(self, nframes):
        if self._fp is None:
            raise wave.Error("cannot read from closed WAV file")
        if nframes <= 0 or self._pos >= self._nframes:
            return b""
        remaining = self._nframes - self._pos
        to_read = min(int(nframes), remaining)
        raw = self._fp.read(to_read * self._frame_bytes)
        actual_frames = len(raw) // self._frame_bytes
        self._pos += actual_frames
        usable = actual_frames * self._frame_bytes
        return raw[:usable] if len(raw) != usable else raw

    def checkpoint(self):
        """Update RIFF/fact/data sizes in place and flush so abrupt termination stays readable."""
        if self._fp is None:
            return
        nframes = self._bytes_written // self._frame_bytes
        self._write_header(self._bytes_written, nframes)
        self._fp.seek(0, 2)
        self._fp.flush()

    def close(self):
        if self._fp is not None:
            try:
                self._fp.close()
            finally:
                self._fp = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class _Float32WavWriter:
    """Spec-compliant 32-bit IEEE-754 floating-point WAV writer (format tag 3 + fact chunk)."""

    def __init__(self, filepath, channels, sample_rate):
        self._channels = int(channels)
        self._sample_rate = int(sample_rate)
        if self._channels <= 0 or self._sample_rate <= 0:
            raise ValueError(
                f"Invalid WAV write parameters (channels={self._channels}, sample_rate={self._sample_rate})"
            )
        self._sampwidth = 4
        self._frame_bytes = self._channels * self._sampwidth
        self._bytes_written = 0
        self._fp = open(filepath, "wb")
        try:
            self._write_header(0, 0)
        except Exception:
            self._fp.close()
            self._fp = None
            raise

    def _write_header(self, data_size, nframes):
        byte_rate = self._sample_rate * self._frame_bytes
        block_align = self._frame_bytes
        # 4 ("WAVE") + 26 (fmt chunk) + 12 (fact chunk) + 8 (data header) + data_size (+ pad)
        pad = data_size & 1
        riff_size = 4 + 26 + 12 + 8 + data_size + pad
        if riff_size > 0xFFFFFFFF or data_size > 0xFFFFFFFF or nframes > 0xFFFFFFFF:
            raise wave.Error("WAV file exceeds 4 GB RIFF size limit")
        header = struct.pack(
            "<4sI4s4sIHHIIHHH4sII4sI",
            b"RIFF",
            riff_size,
            b"WAVE",
            b"fmt ",
            18,
            WAVE_FORMAT_IEEE_FLOAT,
            self._channels,
            self._sample_rate,
            byte_rate,
            block_align,
            32,
            0,
            b"fact",
            4,
            nframes,
            b"data",
            data_size,
        )
        self._fp.seek(0)
        self._fp.write(header)

    def writeframes(self, raw_bytes):
        if not raw_bytes:
            return
        if self._fp is None:
            raise wave.Error("cannot write to closed WAV file")
        if len(raw_bytes) % self._frame_bytes != 0:
            raise ValueError("raw_bytes length must be a multiple of frame size")
        new_size = self._bytes_written + len(raw_bytes)
        if 4 + 26 + 12 + 8 + new_size + (new_size & 1) > 0xFFFFFFFF:
            raise wave.Error("WAV file exceeds 4 GB RIFF size limit")
        self._fp.write(raw_bytes)
        self._bytes_written = new_size

    def checkpoint(self):
        """Update RIFF/fact/data sizes in place and flush so abrupt termination stays readable."""
        if self._fp is None:
            return
        nframes = self._bytes_written // self._frame_bytes
        self._write_header(self._bytes_written, nframes)
        self._fp.seek(0, 2)
        self._fp.flush()

    def close(self):
        if self._fp is not None:
            try:
                if self._bytes_written & 1:
                    self._fp.write(b"\x00")
                nframes = self._bytes_written // self._frame_bytes
                self._write_header(self._bytes_written, nframes)
                self._fp.flush()
            finally:
                self._fp.close()
                self._fp = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def inspect_wav_payload(filepath):
    """Inspect a WAV file's fmt/data chunks, including unfinalized payloads where header size is 0.

    Returns a metadata dict if the file has valid RIFF/WAVE/fmt/data headers, else None.
    """
    try:
        with open(filepath, "rb") as fp:
            riff = fp.read(12)
            if len(riff) < 12 or riff[:4] != b"RIFF" or riff[8:12] != b"WAVE":
                return None

            fp.seek(0, 2)
            file_size = fp.tell()
            fp.seek(12)

            fmt_parsed = False
            data_found = False
            nch = fr = bits = sw = 0
            sfmt = "pcm"
            data_offset = 0
            header_data_size = 0

            while fp.tell() + 8 <= file_size:
                hdr = fp.read(8)
                if len(hdr) < 8:
                    break
                chunk_id, chunk_size = struct.unpack("<4sI", hdr)
                chunk_start = fp.tell()

                if chunk_id == b"fmt ":
                    if chunk_size < 16:
                        return None
                    fmt_bytes = fp.read(min(chunk_size, 64))
                    if len(fmt_bytes) < 16:
                        return None
                    audio_fmt, nch, fr, _br, _ba, bits = struct.unpack_from("<HHIIHH", fmt_bytes, 0)
                    if audio_fmt == WAVE_FORMAT_EXTENSIBLE:
                        if len(fmt_bytes) < 40 or fmt_bytes[28:40] != _GUID_TAIL:
                            return None
                        audio_fmt = struct.unpack_from("<I", fmt_bytes, 24)[0]
                    if audio_fmt == WAVE_FORMAT_PCM and bits in (8, 16, 24, 32):
                        sfmt = "pcm"
                    elif audio_fmt == WAVE_FORMAT_IEEE_FLOAT and bits in (32, 64):
                        sfmt = "float"
                    else:
                        return None
                    if nch <= 0 or fr <= 0:
                        return None
                    sw = bits // 8
                    fmt_parsed = True
                elif chunk_id == b"data":
                    data_offset = chunk_start
                    header_data_size = chunk_size
                    data_found = True
                    if fmt_parsed:
                        break

                next_pos = chunk_start + chunk_size + (chunk_size & 1)
                if next_pos < chunk_start or next_pos > file_size:
                    break
                fp.seek(next_pos)

            if not (fmt_parsed and data_found):
                return None
            frame_bytes = nch * sw
            if frame_bytes <= 0:
                return None
            avail_bytes = max(0, file_size - data_offset)
            payload_frames = avail_bytes // frame_bytes
            payload_bytes = payload_frames * frame_bytes
            header_frames = min(header_data_size, avail_bytes) // frame_bytes
            return {
                "channels": int(nch),
                "sample_rate": int(fr),
                "sampwidth": int(sw),
                "bit_depth": int(bits),
                "sample_format": sfmt,
                "data_offset": data_offset,
                "header_data_size": int(header_data_size),
                "payload_bytes": int(payload_bytes),
                "header_frames": int(header_frames),
                "payload_frames": int(payload_frames),
                "needs_repair": (header_data_size == 0 and payload_frames > 0)
                or (payload_frames > header_frames),
            }
    except OSError:
        return None


def repair_unfinalized_wav_copy(src_path, dst_path):
    """Rebuild a valid WAV copy from an unfinalized recording while leaving src_path untouched.

    Returns the number of recovered audio frames.
    """
    info = inspect_wav_payload(src_path)
    if info is None or info["payload_frames"] <= 0:
        raise wave.Error("No recoverable audio payload found in WAV file")
    if info["sample_format"] == "float" and info["bit_depth"] != 32:
        raise ValueError(f"Cannot repair unsupported float bit depth: {info['bit_depth']}-bit")

    dst_dir = os.path.dirname(os.path.abspath(dst_path)) or "."
    os.makedirs(dst_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".minidaw_repair_", suffix=".tmp.wav", dir=dst_dir)
    os.close(fd)
    try:
        with open(src_path, "rb") as src_fp:
            src_fp.seek(info["data_offset"])
            remaining = info["payload_bytes"]
            with open_wav_write(
                tmp_path,
                info["channels"],
                info["sample_rate"],
                bit_depth=info["bit_depth"],
                sample_format=info["sample_format"],
            ) as out_wf:
                while remaining > 0:
                    chunk = src_fp.read(min(65536, remaining))
                    if not chunk:
                        break
                    # Keep frame alignment on unexpected EOF
                    frame_bytes = info["channels"] * info["sampwidth"]
                    usable = (len(chunk) // frame_bytes) * frame_bytes
                    if usable > 0:
                        out_wf.writeframes(chunk[:usable])
                    remaining -= len(chunk)
        os.replace(tmp_path, dst_path)
        tmp_path = None
        return info["payload_frames"]
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def open_wav_read(filepath):
    """Open a WAV file for reading (integer PCM 8/16/24/32-bit or IEEE Float 32/64-bit)."""
    return WavReader(filepath)


def open_wav_write(filepath, channels, sample_rate, bit_depth=16, sample_format="pcm"):
    """Open a WAV file for writing (integer PCM 16/24/32-bit or IEEE Float 32-bit)."""
    if sample_format == "float":
        if int(bit_depth) != 32:
            raise ValueError(f"Unsupported IEEE Float WAV write bit depth: {bit_depth}-bit")
        return _Float32WavWriter(filepath, channels, sample_rate)
    wf = wave.open(filepath, "wb")
    try:
        wf.setnchannels(int(channels))
        wf.setsampwidth(int(bit_depth) // 8)
        wf.setframerate(int(sample_rate))
    except Exception:
        wf.close()
        raise
    return wf
