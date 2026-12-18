"""Preallocated reusable audio buffers to eliminate per-block heap churn."""
import array
import ctypes

try:
    import dsp_accel as _dsp
except Exception:
    _dsp = None


class MixBufferPool:
    """Reusable stereo master, zero-padding, and output packing buffers for one audio worker.

    Not shared across threads; create one instance per playback, overdub, or bounce session.
    """

    def __init__(self, initial_frames=0):
        self._c_master_l = None
        self._c_master_r = None
        self._c_master_cap = 0

        self._np_master_l = None
        self._np_master_r = None
        self._np_master_cap = 0

        self._py_master_l = None
        self._py_master_r = None

        self._c_out_f32 = None
        self._c_out_f32_cap = 0

        self._c_out_u8 = None
        self._c_out_u8_cap = 0

        self._zero_cache = {}
        if initial_frames > 0:
            self.get_master_buffers(initial_frames)

    def get_master_buffers(self, n_frames):
        """Return zeroed (master_left, master_right) buffers of at least n_frames."""
        n = int(n_frames)
        use_c = _dsp is not None and _dsp.AVAILABLE
        use_np = (not use_c) and (_dsp is not None and _dsp.USE_NUMPY)

        if use_c:
            if n > self._c_master_cap:
                self._c_master_l = _dsp.alloc_f64(n)
                self._c_master_r = _dsp.alloc_f64(n)
                self._c_master_cap = n
            elif n > 0:
                ctypes.memset(_dsp.f64_ptr(self._c_master_l), 0, n * 8)
                ctypes.memset(_dsp.f64_ptr(self._c_master_r), 0, n * 8)
            return self._c_master_l, self._c_master_r

        if use_np:
            np = _dsp.NP
            if n > self._np_master_cap:
                self._np_master_l = np.zeros(n, dtype=np.float64)
                self._np_master_r = np.zeros(n, dtype=np.float64)
                self._np_master_cap = n
            l_view = self._np_master_l[:n]
            r_view = self._np_master_r[:n]
            l_view.fill(0.0)
            r_view.fill(0.0)
            return l_view, r_view

        if self._py_master_l is None or len(self._py_master_l) != n:
            self._py_master_l = [0.0] * n
            self._py_master_r = [0.0] * n
        else:
            self._py_master_l[:] = [0.0] * n
            self._py_master_r[:] = [0.0] * n
        return self._py_master_l, self._py_master_r

    def get_out_f32(self, n_samples):
        """Return a reusable C array.array('f') of capacity >= n_samples."""
        n = int(n_samples)
        if n > self._c_out_f32_cap or self._c_out_f32 is None:
            self._c_out_f32 = _dsp.alloc_f32(n) if _dsp is not None else array.array("f", [0.0] * n)
            self._c_out_f32_cap = n
        return self._c_out_f32

    def get_out_u8(self, n_bytes):
        """Return a reusable C array.array('B') of capacity >= n_bytes."""
        n = int(n_bytes)
        if n > self._c_out_u8_cap or self._c_out_u8 is None:
            self._c_out_u8 = _dsp.alloc_u8(n) if _dsp is not None else array.array("B", bytes(n))
            self._c_out_u8_cap = n
        return self._c_out_u8

    def get_zero_chunk(self, n_frames):
        """Return a cached read-only zero buffer of exact length n_frames for tail ring-out."""
        n = int(n_frames)
        use_c = _dsp is not None and _dsp.AVAILABLE
        use_np = (not use_c) and (_dsp is not None and _dsp.USE_NUMPY)
        key = ("c" if use_c else ("np" if use_np else "py"), n)
        cached = self._zero_cache.get(key)
        if cached is None:
            if len(self._zero_cache) >= 8:
                self._zero_cache.clear()
            if use_c:
                cached = _dsp.alloc_f64(n)
            elif use_np:
                cached = _dsp.alloc_np_f64(n)
            else:
                cached = [0.0] * n
            self._zero_cache[key] = cached
        return cached
