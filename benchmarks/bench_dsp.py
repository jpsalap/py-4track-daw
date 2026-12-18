#!/usr/bin/env python3
"""Cross-backend DSP performance benchmark for Mini-DAW (Native C, NumPy, Pure Python).

Usage:
    python3 benchmarks/bench_dsp.py
    python3 benchmarks/bench_dsp.py --backend c --blocks 200
"""
import argparse
import array
import json
import math
import os
import subprocess
import sys
import tempfile
import time

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)


def _run_single_backend(blocks=120, buffer_size=1024, sample_rate=48000):
    import dsp_accel
    import engine
    from MasterLimiter import MasterLimiterProcessor
    from wav_io import open_wav_read, open_wav_write

    # Prepare 4 realistic channels with all 4 effects enabled
    channels = []
    sigs = []
    freqs = (220.0, 330.0, 440.0, 554.37)
    for idx in range(4):
        ch = engine.ChannelState(idx + 1)
        ch.set_filepath(f"bench_ch{idx + 1}.wav")
        ch.set_pan(0.15 + 0.23 * idx)
        ch.set_effect_enabled("compressor", True)
        ch.set_effect_enabled("chorus", True)
        ch.set_effect_enabled("tremolo", True)
        ch.set_effect_enabled("delay", True)
        channels.append(ch)
        sigs.append(
            [0.35 * math.sin(2.0 * math.pi * freqs[idx] * i / sample_rate) for i in range(buffer_size)]
        )

    snaps = [ch.snapshot() for ch in channels]
    limiter = MasterLimiterProcessor()
    pool = engine.MixBufferPool(buffer_size)
    smoother = engine.MixGainSmoother()
    ch_vu = [0.0] * 4
    ch_pk = [0.0] * 4
    m_vu = [0.0, 0.0]
    m_pk = [0.0, 0.0]

    # Warmup
    for _ in range(5):
        engine.mix_stereo_chunk(
            sigs,
            snaps,
            sample_rate,
            out_levels=ch_vu,
            master_gain=1.0,
            out_master_levels=m_vu,
            out_peaks=ch_pk,
            out_master_peaks=m_pk,
            master_limiter=limiter,
            out_format="float32",
            buffer_pool=pool,
            gain_smoother=smoother,
        )

    t0 = time.perf_counter()
    for _ in range(blocks):
        engine.mix_stereo_chunk(
            sigs,
            snaps,
            sample_rate,
            out_levels=ch_vu,
            master_gain=1.0,
            out_master_levels=m_vu,
            out_peaks=ch_pk,
            out_master_peaks=m_pk,
            master_limiter=limiter,
            out_format="float32",
            buffer_pool=pool,
            gain_smoother=smoother,
        )
    mix_elapsed = time.perf_counter() - t0
    mix_audio_sec = (blocks * buffer_size) / float(sample_rate)

    # Benchmark windowed-sinc vs linear resampling (44.1 kHz -> 48 kHz)
    src_sr = 44100
    n_src = src_sr  # 1.0 second of mono audio
    src_pcm = array.array(
        "h", [int(round(20000.0 * math.sin(2.0 * math.pi * 1000.0 * i / src_sr))) for i in range(n_src)]
    ).tobytes()
    sinc_rt = 0.0
    lin_rt = 0.0
    with tempfile.TemporaryDirectory() as td:
        wav_path = os.path.join(td, "tone_44k.wav")
        with open_wav_write(wav_path, 1, src_sr, 16, "pcm") as wf:
            wf.writeframes(src_pcm)

        for qual in ("sinc", "linear"):
            t_rs0 = time.perf_counter()
            with open_wav_read(wav_path) as wf:
                rdr = engine.StreamingWavReader(wf, sample_rate, quality=qual)
                total_out = 0
                while True:
                    blk = rdr.read(buffer_size)
                    if len(blk) == 0:
                        break
                    total_out += len(blk)
            rs_elapsed = max(1e-9, time.perf_counter() - t_rs0)
            rt = (total_out / float(sample_rate)) / rs_elapsed
            if qual == "sinc":
                sinc_rt = rt
            else:
                lin_rt = rt

    # Benchmark mono float32 input metering
    raw_f32 = array.array(
        "f", [0.6 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate) for i in range(buffer_size)]
    ).tobytes()
    t_m0 = time.perf_counter()
    for _ in range(blocks * 4):
        engine.compute_input_meters(raw_f32, "float32")
    meter_us = ((time.perf_counter() - t_m0) / float(blocks * 4)) * 1e6

    return {
        "backend": dsp_accel.BACKEND,
        "detail": dsp_accel.BACKEND_DETAIL,
        "buffer_size": buffer_size,
        "sample_rate": sample_rate,
        "blocks": blocks,
        "mix_us_per_block": (mix_elapsed / float(blocks)) * 1e6,
        "mix_realtime_x": mix_audio_sec / max(1e-9, mix_elapsed),
        "mix_cpu_pct": (mix_elapsed / max(1e-9, mix_audio_sec)) * 100.0,
        "sinc_44k_to_48k_x": sinc_rt,
        "linear_44k_to_48k_x": lin_rt,
        "input_meter_us": meter_us,
    }


def main():
    parser = argparse.ArgumentParser(description="Benchmark Mini-DAW DSP backends.")
    parser.add_argument("--backend", choices=("all", "c", "numpy", "python"), default="all")
    parser.add_argument("--blocks", type=int, default=120)
    parser.add_argument("--buffer", type=int, default=1024)
    parser.add_argument("--rate", type=int, default=48000)
    parser.add_argument("--json-worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.json_worker:
        res = _run_single_backend(args.blocks, args.buffer, args.rate)
        print(json.dumps(res))
        return 0

    targets = ["c", "numpy", "python"] if args.backend == "all" else [args.backend]
    rows = []
    seen = set()
    for b in targets:
        env = os.environ.copy()
        env["MINIDAW_DSP_BACKEND"] = b
        proc = subprocess.run(
            [
                sys.executable,
                os.path.abspath(__file__),
                "--json-worker",
                "--blocks",
                str(args.blocks),
                "--buffer",
                str(args.buffer),
                "--rate",
                str(args.rate),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        # Skip duplicate fallback rows (e.g. 'numpy' falling back to 'Python' when numpy isn't installed)
        if b != "all" and data["backend"].lower() != b and args.backend == "all":
            continue
        if data["backend"] in seen:
            continue
        seen.add(data["backend"])
        rows.append(data)

    block_ms = (args.buffer / float(args.rate)) * 1000.0
    print(f"Mini-DAW DSP Benchmark ({args.buffer} frames @ {args.rate} Hz = {block_ms:.2f} ms/block, 4ch full FX + limiter)")
    print("-" * 96)
    print(
        f"{'Backend':<10} {'Mix us/blk':>12} {'Mix RT':>10} {'CPU %':>8} "
        f"{'Sinc 44->48':>13} {'Lin 44->48':>12} {'InMeter us':>12}"
    )
    print("-" * 96)
    for r in rows:
        print(
            f"{r['backend']:<10} {r['mix_us_per_block']:>11.1f} {r['mix_realtime_x']:>9.1f}x "
            f"{r['mix_cpu_pct']:>7.2f}% {r['sinc_44k_to_48k_x']:>12.1f}x "
            f"{r['linear_44k_to_48k_x']:>11.1f}x {r['input_meter_us']:>11.2f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
