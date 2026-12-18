"""
Optional DSP accelerator loader with 3-tier automatic fallback:
  1. Native C shared library (libminidaw_dsp.dylib / .so / .dll) via ctypes
  2. Vectorized NumPy fallback (if numpy is installed and C is unavailable)
  3. Pure-Python fallback (zero external dependencies)

Set environment variable MINIDAW_DSP_BACKEND=c|numpy|python|auto to override
selection (primarily for testing and benchmarking).
"""
import array
import ctypes
import os
import sys

_c_double_p = ctypes.POINTER(ctypes.c_double)
_c_float_p = ctypes.POINTER(ctypes.c_float)
_c_int16_p = ctypes.POINTER(ctypes.c_int16)
_c_uint8_p = ctypes.POINTER(ctypes.c_uint8)
_c_uint64_p = ctypes.POINTER(ctypes.c_uint64)
_c_size_p = ctypes.POINTER(ctypes.c_size_t)


def _candidate_lib_paths():
    if sys.platform == "darwin":
        names = ("libminidaw_dsp.dylib",)
    elif sys.platform == "win32":
        names = ("minidaw_dsp.dll", "libminidaw_dsp.dll")
    else:
        names = ("libminidaw_dsp.so",)

    dirs = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            dirs.append(meipass)
        exe_dir = os.path.dirname(sys.executable)
        dirs.append(exe_dir)
        dirs.append(os.path.normpath(os.path.join(exe_dir, "..", "Frameworks")))
        dirs.append(os.path.normpath(os.path.join(exe_dir, "..", "Resources")))
    dirs.append(os.path.dirname(os.path.abspath(__file__)))

    paths = []
    for d in dirs:
        for name in names:
            paths.append(os.path.join(d, name))
    return paths


def _load_library():
    for path in _candidate_lib_paths():
        if not os.path.exists(path):
            continue
        try:
            lib = ctypes.CDLL(path)

            lib.dsp_decode_pcm_to_mono_f64.argtypes = [
                ctypes.c_char_p,
                ctypes.c_size_t,
                ctypes.c_int,
                ctypes.c_int,
                _c_double_p,
            ]
            lib.dsp_decode_pcm_to_mono_f64.restype = ctypes.c_size_t

            lib.dsp_resample_linear_f64.argtypes = [
                _c_double_p,
                ctypes.c_size_t,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_size_t,
                _c_double_p,
                _c_double_p,
            ]
            lib.dsp_resample_linear_f64.restype = ctypes.c_size_t

            lib.dsp_compressor_process.argtypes = [
                _c_double_p,
                _c_double_p,
                ctypes.c_size_t,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                _c_double_p,
            ]
            lib.dsp_compressor_process.restype = None

            lib.dsp_chorus_process.argtypes = [
                _c_double_p,
                _c_double_p,
                ctypes.c_size_t,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                _c_double_p,
                ctypes.c_size_t,
                _c_size_p,
                _c_double_p,
            ]
            lib.dsp_chorus_process.restype = None

            lib.dsp_tremolo_process.argtypes = [
                _c_double_p,
                _c_double_p,
                ctypes.c_size_t,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                _c_double_p,
            ]
            lib.dsp_tremolo_process.restype = None

            lib.dsp_delay_process.argtypes = [
                _c_double_p,
                _c_double_p,
                ctypes.c_size_t,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                _c_double_p,
                ctypes.c_size_t,
                _c_size_p,
            ]
            lib.dsp_delay_process.restype = None

            lib.dsp_mix_channel_accum.argtypes = [
                _c_double_p,
                ctypes.c_size_t,
                ctypes.c_double,
                ctypes.c_double,
                ctypes.c_double,
                _c_double_p,
                _c_double_p,
                ctypes.c_int,
                _c_double_p,
                _c_double_p,
            ]
            lib.dsp_mix_channel_accum.restype = None

            lib.dsp_master_pack_i16.argtypes = [
                _c_double_p,
                _c_double_p,
                ctypes.c_size_t,
                ctypes.c_double,
                _c_int16_p,
                ctypes.c_int,
                _c_double_p,
                _c_double_p,
                _c_double_p,
                _c_double_p,
            ]
            lib.dsp_master_pack_i16.restype = None

            lib.dsp_master_pack_pcm.argtypes = [
                _c_double_p,
                _c_double_p,
                ctypes.c_size_t,
                ctypes.c_double,
                ctypes.c_int,
                ctypes.c_int,
                _c_uint64_p,
                _c_uint8_p,
                ctypes.c_int,
                _c_double_p,
                _c_double_p,
                _c_double_p,
                _c_double_p,
            ]
            lib.dsp_master_pack_pcm.restype = None

            lib.dsp_is_silent_i16.argtypes = [
                ctypes.c_char_p,
                ctypes.c_size_t,
                ctypes.c_int,
            ]
            lib.dsp_is_silent_i16.restype = ctypes.c_int

            # Optional newer kernels (strictly additive ABI; fall back to Python if absent)
            has_float_io = False
            try:
                lib.dsp_decode_f32_to_mono_f64.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_size_t,
                    ctypes.c_int,
                    _c_double_p,
                ]
                lib.dsp_decode_f32_to_mono_f64.restype = ctypes.c_size_t

                lib.dsp_decode_f64_to_mono_f64.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_size_t,
                    ctypes.c_int,
                    _c_double_p,
                ]
                lib.dsp_decode_f64_to_mono_f64.restype = ctypes.c_size_t

                lib.dsp_master_pack_f32.argtypes = [
                    _c_double_p,
                    _c_double_p,
                    ctypes.c_size_t,
                    ctypes.c_double,
                    ctypes.c_int,
                    _c_float_p,
                    ctypes.c_int,
                    _c_double_p,
                    _c_double_p,
                    _c_double_p,
                    _c_double_p,
                ]
                lib.dsp_master_pack_f32.restype = None

                lib.dsp_pack_mono_f32_to_i24.argtypes = [
                    _c_float_p,
                    ctypes.c_size_t,
                    _c_uint8_p,
                ]
                lib.dsp_pack_mono_f32_to_i24.restype = None
                has_float_io = True
            except AttributeError:
                has_float_io = False

            has_limiter = False
            try:
                lib.dsp_master_limiter_inplace.argtypes = [
                    _c_double_p,
                    _c_double_p,
                    ctypes.c_size_t,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    _c_double_p,
                ]
                lib.dsp_master_limiter_inplace.restype = None
                has_limiter = True
            except AttributeError:
                has_limiter = False

            has_input_meter = False
            try:
                lib.dsp_meter_f32_mono.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_size_t,
                    _c_double_p,
                    _c_double_p,
                ]
                lib.dsp_meter_f32_mono.restype = None

                lib.dsp_meter_i16_mono.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_size_t,
                    _c_double_p,
                    _c_double_p,
                ]
                lib.dsp_meter_i16_mono.restype = None
                has_input_meter = True
            except AttributeError:
                has_input_meter = False

            has_sinc_resampler = False
            try:
                lib.dsp_resample_sinc_f64.argtypes = [
                    _c_double_p,
                    ctypes.c_size_t,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_size_t,
                    ctypes.c_size_t,
                    _c_double_p,
                    _c_double_p,
                ]
                lib.dsp_resample_sinc_f64.restype = ctypes.c_size_t
                has_sinc_resampler = True
            except AttributeError:
                has_sinc_resampler = False

            has_mix_ramp = False
            try:
                lib.dsp_mix_channel_accum_ramp.argtypes = [
                    _c_double_p,
                    ctypes.c_size_t,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_double,
                    ctypes.c_size_t,
                    ctypes.c_double,
                    _c_double_p,
                    _c_double_p,
                    ctypes.c_int,
                    _c_double_p,
                    _c_double_p,
                ]
                lib.dsp_mix_channel_accum_ramp.restype = None
                has_mix_ramp = True
            except AttributeError:
                has_mix_ramp = False

            return lib, has_float_io, has_limiter, has_input_meter, has_sinc_resampler, has_mix_ramp
        except (OSError, AttributeError):
            continue
    return None, False, False, False, False, False


def _init_backend():
    pref = os.environ.get("MINIDAW_DSP_BACKEND", "auto").strip().lower()
    if pref not in ("auto", "c", "numpy", "python"):
        pref = "auto"

    if pref in ("auto", "c"):
        lib, has_float_io, has_limiter, has_input_meter, has_sinc, has_ramp = _load_library()
        if lib is not None:
            return (
                lib,
                has_float_io,
                has_limiter,
                has_input_meter,
                has_sinc,
                has_ramp,
                None,
                "C",
                "Native C DSP accelerator (libminidaw_dsp)",
            )

    if pref in ("auto", "c", "numpy"):
        try:
            import numpy as _np

            return (
                None,
                False,
                False,
                False,
                False,
                False,
                _np,
                "NumPy",
                f"NumPy {getattr(_np, '__version__', '')} vectorized DSP fallback (native C library unavailable)".strip(),
            )
        except Exception:
            pass

    return (
        None,
        False,
        False,
        False,
        False,
        False,
        None,
        "Python",
        "Pure-Python DSP fallback (native C library and NumPy unavailable)",
    )


(
    LIB,
    HAS_FLOAT_IO,
    HAS_LIMITER,
    HAS_INPUT_METER,
    HAS_SINC_RESAMPLER,
    HAS_MIX_RAMP,
    NP,
    BACKEND,
    BACKEND_DETAIL,
) = _init_backend()
AVAILABLE = LIB is not None
USE_NUMPY = (not AVAILABLE) and (NP is not None)


def as_np_f64(samples):
    """Return samples as a float64 NumPy ndarray without copying if already one."""
    return NP.asarray(samples, dtype=NP.float64)


def alloc_np_f64(n):
    """Return a zero-initialized float64 NumPy ndarray of length n."""
    return NP.zeros(n, dtype=NP.float64)


def as_f64_array(samples):
    """Return samples as array.array('d') without copying if already one."""
    if isinstance(samples, array.array) and samples.typecode == "d":
        return samples
    return array.array("d", samples)


def f64_ptr(arr):
    """Return ctypes POINTER(c_double) to an array.array('d') buffer."""
    if not isinstance(arr, array.array) or arr.typecode != "d":
        raise TypeError("f64_ptr requires array.array('d')")
    return ctypes.cast(arr.buffer_info()[0], _c_double_p)


def f32_ptr(arr):
    """Return ctypes POINTER(c_float) to an array.array('f') buffer."""
    if not isinstance(arr, array.array) or arr.typecode != "f":
        raise TypeError("f32_ptr requires array.array('f')")
    return ctypes.cast(arr.buffer_info()[0], _c_float_p)


def i16_ptr(arr):
    """Return ctypes POINTER(c_int16) to an array.array('h') buffer."""
    if not isinstance(arr, array.array) or arr.typecode != "h":
        raise TypeError("i16_ptr requires array.array('h')")
    return ctypes.cast(arr.buffer_info()[0], _c_int16_p)


def alloc_f64(n):
    """Fast zero-initialized array.array('d') of length n."""
    out = array.array("d")
    out.frombytes(bytes(n * 8))
    return out


def alloc_f32(n):
    """Fast zero-initialized array.array('f') of length n."""
    out = array.array("f")
    out.frombytes(bytes(n * 4))
    return out


def alloc_i16(n):
    """Fast zero-initialized array.array('h') of length n."""
    out = array.array("h")
    out.frombytes(bytes(n * 2))
    return out


def alloc_u8(n):
    """Fast zero-initialized array.array('B') of length n."""
    out = array.array("B")
    out.frombytes(bytes(n))
    return out


def u8_ptr(arr):
    """Return ctypes POINTER(c_uint8) to an array.array('B') buffer."""
    if not isinstance(arr, array.array) or arr.typecode != "B":
        raise TypeError("u8_ptr requires array.array('B')")
    return ctypes.cast(arr.buffer_info()[0], _c_uint8_p)
