"""PortAudio device discovery and audio stream negotiation helpers."""

try:
    import pyaudio as _pyaudio
except Exception:
    _pyaudio = None

SUPPORTED_BUFFER_SIZES = (128, 256, 512, 1024)


def list_audio_devices(pa):
    """Return available input and output audio devices from a PyAudio instance."""
    inputs = []
    outputs = []
    if pa is None:
        return {"inputs": inputs, "outputs": outputs}

    default_in = None
    default_out = None
    try:
        default_in = int(pa.get_default_input_device_info().get("index"))
    except Exception:
        pass
    try:
        default_out = int(pa.get_default_output_device_info().get("index"))
    except Exception:
        pass

    try:
        count = int(pa.get_device_count())
    except Exception:
        count = 0

    for idx in range(count):
        try:
            info = pa.get_device_info_by_index(idx)
        except Exception:
            continue
        entry = {
            "index": idx,
            "name": str(info.get("name", f"Device {idx}")),
            "max_input_channels": int(info.get("maxInputChannels", 0)),
            "max_output_channels": int(info.get("maxOutputChannels", 0)),
            "default_sample_rate": int(info.get("defaultSampleRate", 44100)),
        }
        if entry["max_input_channels"] > 0:
            inputs.append({**entry, "is_default": idx == default_in})
        if entry["max_output_channels"] > 0:
            outputs.append({**entry, "is_default": idx == default_out})

    return {"inputs": inputs, "outputs": outputs}


def _candidate_rates(pa, preferred_rate, is_input, device_index=None):
    rates = [int(preferred_rate)]
    try:
        if device_index is not None:
            info = pa.get_device_info_by_index(int(device_index))
        elif is_input:
            info = pa.get_default_input_device_info()
        else:
            info = pa.get_default_output_device_info()
        dev_rate = int(info.get("defaultSampleRate", 44100))
        if dev_rate > 0 and dev_rate not in rates:
            rates.append(dev_rate)
    except Exception:
        pass
    return rates


def open_output_stream(
    pa,
    preferred_rate,
    frames_per_buffer=1024,
    device_index=None,
    pa_module=None,
):
    """Open a stereo output stream preferring paFloat32, falling back to paInt16.

    Returns ``(stream, sample_rate, out_format, frame_bytes)``.
    """
    mod = pa_module if pa_module is not None else _pyaudio
    if mod is None:
        raise RuntimeError("PyAudio is required to open an audio output stream")

    rates = _candidate_rates(pa, preferred_rate, is_input=False, device_index=device_index)
    kwargs = {"output_device_index": int(device_index)} if device_index is not None else {}

    last_exc = None
    for pa_fmt, out_fmt, frame_bytes in (
        (mod.paFloat32, "float32", 8),
        (mod.paInt16, "pcm", 4),
    ):
        for sr in rates:
            try:
                stream = pa.open(
                    format=pa_fmt,
                    channels=2,
                    rate=sr,
                    output=True,
                    frames_per_buffer=int(frames_per_buffer),
                    **kwargs,
                )
                return stream, sr, out_fmt, frame_bytes
            except OSError as exc:
                last_exc = exc
    raise last_exc if last_exc is not None else OSError("Could not open audio output stream")


def open_input_stream(
    pa,
    preferred_rate,
    target_bitdepth=16,
    target_sample_format="pcm",
    frames_per_buffer=1024,
    device_index=None,
    pa_module=None,
):
    """Open a mono input stream preferring paFloat32 for 24-bit/32f capture, else paInt16.

    Returns ``(stream, sample_rate, capture_format, frame_bytes)``.
    """
    mod = pa_module if pa_module is not None else _pyaudio
    if mod is None:
        raise RuntimeError("PyAudio is required to open an audio input stream")

    rates = _candidate_rates(pa, preferred_rate, is_input=True, device_index=device_index)
    kwargs = {"input_device_index": int(device_index)} if device_index is not None else {}

    prefer_float = (target_sample_format == "float") or (int(target_bitdepth) >= 24)
    fmts = (
        ((mod.paFloat32, "float32", 4), (mod.paInt16, "int16", 2))
        if prefer_float
        else ((mod.paInt16, "int16", 2),)
    )
    last_exc = None
    for pa_fmt, cap_fmt, frame_bytes in fmts:
        for sr in rates:
            try:
                stream = pa.open(
                    format=pa_fmt,
                    channels=1,
                    rate=sr,
                    input=True,
                    frames_per_buffer=int(frames_per_buffer),
                    **kwargs,
                )
                return stream, sr, cap_fmt, frame_bytes
            except OSError as exc:
                last_exc = exc
    raise last_exc if last_exc is not None else OSError("Could not open audio input stream")


def open_overdub_output_stream(
    pa,
    session_rate,
    frames_per_buffer=1024,
    device_index=None,
    pa_module=None,
):
    """Open stereo monitoring output for overdubbing (prefers session_rate, falls back to device rate).

    Returns ``(stream, out_fmt, actual_rate, last_exc)``.
    """
    mod = pa_module if pa_module is not None else _pyaudio
    if mod is None:
        return None, "pcm", int(session_rate), RuntimeError("PyAudio unavailable")

    rates = _candidate_rates(pa, session_rate, is_input=False, device_index=device_index)
    kwargs = {"output_device_index": int(device_index)} if device_index is not None else {}
    last_exc = None
    for pa_fmt, fmt_name in ((mod.paFloat32, "float32"), (mod.paInt16, "pcm")):
        for sr in rates:
            try:
                stream = pa.open(
                    format=pa_fmt,
                    channels=2,
                    rate=sr,
                    output=True,
                    frames_per_buffer=int(frames_per_buffer),
                    **kwargs,
                )
                return stream, fmt_name, sr, None
            except Exception as exc:
                last_exc = exc
    return None, "pcm", int(session_rate), last_exc
