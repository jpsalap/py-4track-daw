"""Effect tail duration calculations for Delay and Chorus ring-out."""
import math


def _audible_tail_indices(snapshots, master_gain=1.0):
    """Return indices of loaded, audible channels with any tail-producing FX (Delay or Chorus)."""
    if float(master_gain) <= 0.0:
        return []
    any_solo = any(s.solo for s in snapshots)
    return [
        idx
        for idx, s in enumerate(snapshots)
        if s.filepath
        and (s.delay_enabled or s.chorus_enabled)
        and (not s.mute)
        and (not any_solo or s.solo)
        and s.volume > 0.0
    ]


def _estimate_effect_tail_frames(
    tail_indices, snapshots, session_rate, step_frames, offline_procs=None, max_tail_sec=15.0
):
    """Compute (silence_cycle_frames, max_tail_frames) across Delay and Chorus tails.

    ``silence_cycle_frames`` is the uninterrupted silence duration required before
    terminating tail ring-out early (at least one full delay/chorus cycle + one step),
    preventing premature cutoff of sparse feedback echoes or fully-wet chorus impulses.
    """
    max_cycle_ms = 0.0
    max_total_frames = 0
    has_delay = False
    cap_frames = max(step_frames, int(session_rate * max_tail_sec))

    for idx in tail_indices:
        snap = snapshots[idx]
        if offline_procs is not None:
            chorus_proc = offline_procs[idx][1]
            delay_proc = offline_procs[idx][3]
        else:
            chorus_proc = snap.chorus
            delay_proc = snap.delay

        if snap.chorus_enabled and chorus_proc is not None:
            _r, depth_ms, base_ms, mix = chorus_proc.get_params()
            if mix > 0.0:
                chorus_ms = base_ms + depth_ms
                if chorus_ms > max_cycle_ms:
                    max_cycle_ms = chorus_ms
                c_frames = int(math.ceil(chorus_ms * session_rate / 1000.0)) + step_frames * 2
                if c_frames > max_total_frames:
                    max_total_frames = c_frames

        if snap.delay_enabled and delay_proc is not None:
            delay_ms, fb, mix = delay_proc.get_params()
            if mix > 0.0:
                has_delay = True
                if delay_ms > max_cycle_ms:
                    max_cycle_ms = delay_ms
                cycle_frames = max(1, int(math.ceil(delay_ms * session_rate / 1000.0)))
                if fb <= 1e-3:
                    cycles = 2
                else:
                    cycles = max(2, int(math.ceil(math.log(1e-4) / math.log(min(0.99, fb)))) + 1)
                est = min(cap_frames, cycle_frames * cycles + step_frames)
                if est > max_total_frames:
                    max_total_frames = est

    if max_cycle_ms <= 0.0:
        return 0, 0

    silence_cycle_frames = int(math.ceil(max_cycle_ms * session_rate / 1000.0)) + step_frames
    if has_delay:
        tail_frames = max(int(session_rate * 2.5), silence_cycle_frames * 2, max_total_frames)
    else:
        tail_frames = max(silence_cycle_frames, max_total_frames)
    return silence_cycle_frames, min(cap_frames, tail_frames)


def _estimate_delay_tail_frames(delay_procs, session_rate, step_frames, max_tail_sec=15.0):
    """Compute (silence_cycle_frames, max_tail_frames) for Delay processors."""
    max_delay_ms = 0.0
    max_total_frames = 0
    cap_frames = max(step_frames, int(session_rate * max_tail_sec))
    for proc in delay_procs:
        delay_ms, fb, _mix = proc.get_params()
        if delay_ms > max_delay_ms:
            max_delay_ms = delay_ms
        cycle_frames = max(1, int(math.ceil(delay_ms * session_rate / 1000.0)))
        if fb <= 1e-3:
            cycles = 2
        else:
            cycles = max(2, int(math.ceil(math.log(1e-4) / math.log(min(0.99, fb)))) + 1)
        est = min(cap_frames, cycle_frames * cycles + step_frames)
        if est > max_total_frames:
            max_total_frames = est
    min_tail_frames = int(math.ceil(max_delay_ms * session_rate / 1000.0)) + step_frames
    tail_frames = max(int(session_rate * 2.5), min_tail_frames * 2, max_total_frames)
    return min_tail_frames, min(cap_frames, tail_frames)
