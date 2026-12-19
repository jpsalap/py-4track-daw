# 4-Channel Python Audio Mixer & Multitrack Recorder

[![Try Live Web Demo](https://img.shields.io/badge/Try_Live_Web_Demo-WASM_AudioWorklet-246e4c?style=for-the-badge&logo=webassembly&logoColor=white)](https://jpsalap.github.io/py-4track-daw/)
[![Download macOS App](https://img.shields.io/badge/Download-macOS_App_(arm64_%2F_x86__64)-245994?style=for-the-badge&logo=apple&logoColor=white)](https://github.com/jpsalap/py-4track-daw/releases/latest)

> **Try it in your browser before downloading:** [**Launch Mini-DAW Web Demo →**](https://jpsalap.github.io/py-4track-daw/) — runs the exact `dsp_accel.c` C99 engine compiled to WebAssembly (`AudioWorklet` + offline WAV bounce Web Worker) with a pre-loaded 4-track demo mix and drag-and-drop audio support.

A desktop 4-track multitrack recorder, real-time DSP mixer, and DAW-style arrange workstation built in Python with **PySide6 (Qt 6)** and **PyAudio**. Originally written in 2019 as a Tkinter prototype (preserved on the Tkinter branch), the codebase was re-architected into a 64-bit floating-point thread-safe audio engine with an optional native C DSP accelerator and migrated to a modern **Qt 6** interface featuring 30 FPS anti-aliased `QPainter` metering, Retina cached waveforms, drag-and-drop WAV loading, dynamic timeline zoom, and switchable **Studio Dark (Qt 6)** and **Classic Blue (v1.3)** themes.

![Mini-DAW Studio Dark Console](docs/screenshot.png)

---

## Architecture Evolution

| Subsystem | 2019 Baseline | 2026 PySide6 / Qt 6 Architecture (`v2.3`) |
| :--- | :--- | :--- |
| **GUI Framework** | Legacy Tkinter with PNG buttons & macOS Aqua workarounds | **PySide6 (Qt 6)** with modular `ui/` widgets, switchable **Studio Dark** & **Classic Blue (v1.3)** themes (`themes.py`), customizable track names & colors, Retina/HiDPI `QPainter` rendering, Audio Device/Buffer menu, and resizable `QSplitter` layout |
| **Project & Editing** | Session lost on exit; no undo | Versioned `.mdaw` JSON project save/load (`project/`), relative audio paths, **Collect All Audio**, automatic rotating backups & 60 s autosave, **Missing Audio File Recovery**, recent projects menu, unsaved-changes prompts, and drag-merged **Undo / Redo** (`Cmd/Ctrl+Z`) |
| **DSP Effects** | Incomplete, copy-pasted stubs with broken popups | Independent, thread-safe per-channel DSP processors (`Compressor`, `Chorus`, `Tremolo`, `Delay` with `tanh` feedback saturation) + stereo-linked `MasterLimiterProcessor` (`-0.3 dBFS`), with floating `QDialog` editors (`EffectDialogBase`) |
| **DSP Acceleration** | Pure-Python sample loops only | Universal `x86_64+arm64` `-O3` C99 DSP library (`dsp_accel.c` → `libminidaw_dsp.dylib`) via stdlib `ctypes` + 4-core parallel offline FX, with automatic NumPy & pure-Python fallbacks |
| **Audio I/O & Resampling** | Legacy Python `<3.9` calls and rigid WAV assumptions | 64-bit float internal summing, stdlib universal `wav_io.py` (8/16/24/32-bit PCM & 32/64-bit IEEE Float WAV), Blackman-windowed sinc resampling, `paFloat32`/`paInt16` output, selectable `128`–`1024`-frame buffers, and atomic `16`/`24`/`32i`/`32f` bounce with 1-LSB TPDF dithering |
| **Concurrency & Recording** | Blocking transport calls and unsafe shared state | Lock-protected `ChannelState` snapshots, non-blocking async-seek disk read-ahead (`PrefetchChannelReaders`), isolated `OverdubMonitor` worker, frozen per-session buffers, PortAudio input overflow detection, bounded-queue streaming WAV recorder with float32 checkpointing & crash recovery, zipper-free gain/pan smoothing, and queued Qt `Signal` UI marshaling (`_UiBridge`) |
| **Transport & Overdub** | Unreliable stop/playback state and incomplete recording | Glitch-free Pause/Resume, Spacebar / Cmd shortcuts, synchronized multithreaded `_rec_worker` overdubbing with sample-rate fallback, and live recording waveform overlay |
| **UI & Visualization** | Basic sliders and no visual feedback | Custom-painted hardware & classic DAW faders with dynamic dB scales, bipolar pan sliders, 30 FPS resize-cached VU + peak-hold dBFS meters, and a zoomable (`1×`–`50×`) 4-track Peak + RMS Arrange View with drag-and-drop and pinch zoom |

---

## Signal Flow & DSP Architecture

Each of the four channels processes audio through a deterministic real-time signal chain shared across **live playback**, **overdub monitoring**, and **offline bounce**:

```text
[WAV Track / Disk Prefetch] ──▶ [Blackman Windowed-Sinc Resampler]
                                              │
                                              ▼
                                      ┌────────────┐
                                      │ Compressor │  Threshold, Ratio, Attack, Release, Makeup Gain
                                      └─────┬──────┘
                                            ▼
                                      ┌────────────┐
                                      │   Chorus   │  LFO Rate, Depth, Base Delay, Dry/Wet Mix (Linear Interp)
                                      └─────┬──────┘
                                            ▼
                                      ┌────────────┐
                                      │  Tremolo   │  Continuous-Phase LFO Rate & Modulation Depth
                                      └─────┬──────┘
                                            ▼
                                      ┌────────────┐
                                      │   Delay    │  Ring-Buffer Delay, tanh Feedback Saturation, Tail Ring-Out
                                      └─────┬──────┘
                                            ▼
             [Polarity (Ø) · Mute/Solo · dB Fader (+6 to -∞ dB) · Constant-Power Pan]
                             (10 ms zipper-free gain/pan ramp on live audio)
                                            │
                                            ▼
     [Master Bus Gain] ──▶ [Master Limiter (-0.3 dBFS)] ──▶ [TPDF Dither / Float32] ──▶ [Output / Atomic WAV]
```

### Module Breakdown

* **`engine/`** — Headless, Qt-free audio engine package:
  * `engine/buffers.py` — Reusable per-block scratch buffer pool (`MixBufferPool`) eliminating hot-loop audio allocations.
  * `engine/channel.py` — Lock-protected `ChannelState` & immutable `ChannelSnapshot` records.
  * `engine/devices.py` — PortAudio device enumeration (`list_audio_devices()`), selectable buffer sizes (`128`/`256`/`512`/`1024`), and output/input/overdub stream negotiation with automatic sample-rate and format fallback.
  * `engine/mixer.py` — 64-bit stereo summing, parallel FX chain dispatch, zipper-free gain/pan/Mute smoothing (`MixGainSmoother`), constant-power pan, VU/peak metering, Master Limiter, and TPDF-dithered PCM/float packing.
  * `engine/exporter.py` — Atomic offline bounce (`render_offline_bounce()`) via temporary file + `os.replace()`, skipping FX on muted/non-soloed tracks.
  * `engine/recorder.py` — Deadlock-free bounded-queue disk recorder (`StreamingWavRecorder`), periodic float32 header checkpointing, and interrupted recording recovery (`find_recoverable_recordings()`, `recover_recording_to_path()`).
  * `engine/resampler.py` — Continuous phase-accurate streaming WAV reader (`StreamingWavReader`) with Blackman-windowed sinc resampling (automatic anti-aliasing cutoff on downsampling, C99 + NumPy + Pure Python) and dual-layer Peak + RMS waveform extraction.
  * `engine/tails.py` — Unified Delay & Chorus tail ring-out duration and continuous-silence cycle calculations.
  * `engine/transport.py` — Background disk read-ahead playback with non-blocking async seek (`PrefetchChannelReaders`), isolated overdub monitoring (`OverdubMonitor`), input overflow detection (`is_input_overflow_error`), channel handle lifecycle, `TailTracker`, and C99-accelerated mono input metering (`compute_input_meters()`).
* **`project/`** — Headless, Qt-free project persistence & undo/redo package:
  * `project/model.py` — Versioned `ProjectModel` (`format_version = 1`), track/effect/master/export dataclasses, and live engine capture/apply helpers.
  * `project/serializer.py` — Atomic `.mdaw` JSON save/load, portable relative audio paths, schema validation, and missing-audio folder search (`search_folder_for_missing()`).
  * `project/bundle.py` — Rotating pre-save backups in `Backups/`, periodic atomic autosaves (`write_autosave()`), and deduplicated **Collect All Audio** (`collect_all_audio()`).
  * `project/history.py` — Pure-Python `UndoManager` & `EditCommand` stack with time-windowed coalescing for continuous fader/pan/FX drags and clean-state tracking.
* **`ui/`** (re-exported via **`ui_widgets.py`**) — Modular HiDPI `QPainter` DAW controls (`ui/common.py`, `ui/meters.py`, `ui/faders.py`, `ui/controls.py`, `ui/timeline.py`, `ui/project_dialogs.py`): `WaveformTimeline`, `ChannelMeter` (resize-cached gradients), `PeakReadout`, `DawFader` + `FaderWithScale`, `PanSlider`, `InsertSlotWidget`, `TogglePadButton`, `TransportButton`, `ChannelFileWell`, and `MissingAudioDialog`.
* **`window.py`** — Main PySide6 `QMainWindow` DAW console, Audio Device & Buffer Size menu (`QSettings` persisted), PyAudio stream lifecycle, recording recovery dialog, asynchronous non-blocking recording shutdown, `_UiBridge` queued signal dispatcher, and meter/playhead loop.
* **`fx_dialog_base.py`** — Shared dark-studio `QDialog` base (`EffectDialogBase`) and `FloatSlider` with double-click default reset for all DSP popups.
* **`Compressor.py` / `Chorus.py` / `Tremolo.py` / `Delay.py` / `MasterLimiter.py`** — Independent headless-importable DSP processors (including `tanh` soft-clipped Delay feedback saturation above unity) and floating PySide6 parameter dialogs.
* **`benchmarks/bench_dsp.py`** — Zero-dependency cross-backend CLI benchmark measuring 4-channel full-FX mix latency, windowed-sinc vs. linear resampling throughput, and input metering across C, NumPy, and Pure Python backends.

---

## Offline Bounce Acceleration & DSP Benchmark

To explore how real-time audio engines eliminate Python interpreter overhead while preserving deterministic, bit-exact DSP math, two acceleration approaches were implemented and benchmarked against the pure-Python baseline on the same 4-track mixed-sample-rate workload (3 tracks at 44.1 kHz stereo + 1 track at 48 kHz mono resampled to 44.1 kHz, Python 3.15 on macOS x86_64):

| Workload (4 tracks, mixed 44.1 / 48 kHz) | Pure Python (Tier 3) | NumPy (Tier 2 Fallback) | Native C (Tier 1 Default) |
| :--- | :---: | :---: | :---: |
| **15 s mix, No FX** | `1.155 s` (13.0× RT) | `0.081 s` (185× RT) | **`0.022 s`** (**698× RT**) |
| **15 s mix, Chorus + Tremolo + Delay** (12 FX) | `5.309 s` (3.3× RT) | `0.228 s` (76.7× RT) | **`0.093 s`** (**188× RT**) |
| **15 s mix, ALL 16 FX** (incl. Compressor) | `5.469 s` (3.2× RT) | `0.906 s` (19.2× RT) | **`0.129 s`** (**135× RT**) |
| **3-minute song, Chorus + Tremolo + Delay** (12 FX) | *~64 s est.* | `2.14 s` (85.3× RT) | **`0.79 s`** (**230× RT**) |
| **3-minute song, ALL 16 FX** (incl. Compressor) | *~65 s est.* | `8.57 s` (21.3× RT) | **`1.19 s`** (**153× RT**) |
| **Output Parity vs. Pure Python** | Reference | **`0 LSB`** (bit-exact) | **`0 LSB`** (bit-exact) |
| **Extra Dependencies / `.app` Size Overhead** | None (0 KB) | Optional `numpy` (excluded from `.app`) | **~52 KB** (`.dylib`, stdlib `ctypes`) |

### Real-Time Block Latency Benchmark (`v2.2`, `benchmarks/bench_dsp.py`)

Measured at 48 kHz with all 4 channels running all 4 inserts (16 active FX) + Master Limiter + `MixBufferPool` + `MixGainSmoother`:

| Buffer Size | Backend | Mix Time / Block | Real-Time Headroom | CPU Budget | Sinc 44.1→48 kHz | Mono Float32 Meter |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| **`1024` frames** (`21.33 ms`) | **Native C (Tier 1)** | **`808.6 µs`** | **`26.4× RT`** | **`3.79%`** | **`76.4× RT`** | **`3.50 µs`** |
| **`1024` frames** (`21.33 ms`) | Pure Python (Tier 3) | `8770.1 µs` | `2.4× RT` | `41.11%` | `2.2× RT` | `169.89 µs` |
| **`128` frames** (`2.67 ms`) | **Native C (Tier 1)** | **`270.5 µs`** | **`9.9× RT`** | **`10.14%`** | **`91.9× RT`** | **`2.98 µs`** |
| **`128` frames** (`2.67 ms`) | Pure Python (Tier 3) | `978.9 µs` | `2.7× RT` | `36.71%` | `2.0× RT` | `21.25 µs` |

### Architectural Takeaways
* **Why NumPy bottlenecks on the Compressor:** Non-recursive effects (`Tremolo`, `Chorus`) and fixed-lag `Delay` (processed in dependency-free blocks of size `≤ delay_samples`) vectorize cleanly into NumPy C ufuncs (77–185× realtime). However, the dynamic range `Compressor` uses a **sample-by-sample asymmetric attack/release envelope follower** (`if |x[i]| > env: ... else: ...`), whose per-sample state dependency cannot be vectorized in pure NumPy and falls back to a Python loop — dropping a 3-minute 16-FX bounce from `2.14 s` to `8.57 s`.
* **3-Tier Automatic Fallback (`C → NumPy → Pure Python`):** `dsp_accel.py` loads the compiled C shared library (`libminidaw_dsp`) first for full speed (**153–698× realtime**) and GIL-free 4-core offline FX via `ThreadPoolExecutor`. When running from source on an OS/architecture without a compiled binary, it automatically falls back to **NumPy** if installed (excluded from `.app` bundles to avoid 30–50 MB overhead), and finally to **Pure Python** with zero external dependencies. The active tier is shown in the `STATUS` header badge (`DSP: C` / `DSP: NumPy` / `DSP: Python`) and can be overridden via `MINIDAW_DSP_BACKEND=c|numpy|python|auto`.

---

## Concurrency & Real-Time Threading Model

To prevent audio dropouts and GUI freezes on macOS:

* **Atomic State Snapshots:** UI controls mutate channel parameters behind a `threading.Lock`, allowing the audio callback and offline renderer to read consistent `ChannelState` snapshots without blocking.
* **Non-Blocking Transport:** `stop()` signals a `threading.Event` for immediate cancellation, while `press_pause()` suspends and resumes the PyAudio stream cleanly in place without losing the playhead timestamp.
* **Synchronized Overdub Recording:** `_rec_worker` captures audio on armed channels while playing back non-armed tracks in sync, automatically saving and reloading the recorded WAV file into the track slot upon completion.
* **Qt Signal UI Marshaling:** Background threads (recording, offline `bounce()`, and waveform peak extraction) emit updates via `_UiBridge` (`Qt.ConnectionType.QueuedConnection`) safely onto the Qt main thread, with clean resource release wired to `QMainWindow.closeEvent`.

---

## DAW Console, Metering & Arrange View

* **4-Track Waveform Arrange View (`WaveformTimeline`):**
  * Computes 2,400-bin dual-layer **Peak + RMS** overview waveforms in the background (with on-demand high-resolution zoomed detail, clip title headers, and Mute/Solo region dimming).
  * Supports **drag-and-drop `.wav`** loading onto any track lane or channel strip file slot.
  * Supports **timeline zoom** (mouse wheel / `+` / `−` / `100%` / `Cmd+0`) with horizontal scrollbar and auto-follow playhead.
  * Draws live crimson waveforms in real time during recording and supports click-and-drag playhead scrubbing while stopped, playing, or paused.
* **30 FPS VU & True-Peak Metering:**
  * Every channel strip and the Master Bus L/R meter feature ~300 ms rise/fall VU ballistics, resize-cached gradients, peak-hold indicators, and tabular monospace dBFS readouts with inter-tick peak latching, 2.5 s auto-clear, click-to-clear, and red digital clip alerts (`>= 0.0 dBFS`).
* **Console Ergonomics:**
  * Unified DAW insert slots with LED bypass toggles and `⚙` parameter dialogs.
  * Color-coded channel switches (`S Solo`, `M Mute`, `Ø Phase`, `● Rec` with synchronized arming flash and solid-red record state).
  * Custom-painted logarithmic dB faders (`+6.0 dB` to `-∞ dB`, `0.0 dB` unity default, double-click reset) with dynamically aligned painted dB tick scales, bipolar center-detented pan sliders, and per-channel format badges.

---

## Repository Structure

```text
.
├── engine/            # Headless Qt-free audio engine (buffers, channel, devices, exporter, mixer, recorder, resampler, tails, transport)
├── project/           # Headless project save/load (.mdaw), backups, Collect All Audio & Undo/Redo history
├── ui/                # Modular PySide6 QPainter widgets & dialogs (common, meters, faders, controls, timeline, project_dialogs)
├── ui_widgets.py      # Backward-compatible facade re-exporting ui/*
├── window.py          # Main PySide6 DAW console, Audio menu, transport, recovery UI & async shutdown
├── fx_dialog_base.py  # Shared PySide6 parameter dialog & FloatSlider for DSP effects
├── Compressor.py      # Per-channel dynamic range compressor & PySide6 dialog
├── Chorus.py          # Per-channel interpolated delay-line chorus & PySide6 dialog
├── Tremolo.py         # Per-channel continuous-phase LFO tremolo & PySide6 dialog
├── Delay.py           # Per-channel ring-buffer delay with tanh feedback saturation & tail ring-out
├── MasterLimiter.py   # Stereo-linked zero-latency Master Bus brickwall limiter
├── dsp_accel.c        # Shared C99 DSP kernels (compiled to .dylib for desktop & .wasm for web)
├── dsp_accel.py       # 3-tier desktop DSP loader (C -> NumPy -> Pure Python)
├── wav_io.py          # Universal stdlib WAV reader/writer + float32 checkpoint & crash-repair helpers
├── themes.py          # Studio Dark (Qt 6) & Classic Blue (v1.3) theme definitions
├── benchmarks/        # Cross-backend DSP throughput & latency CLI benchmark (bench_dsp.py)
├── tests/             # Automated unit, DSP parity, WAV I/O, bounce, prefetch & recovery test suite
├── web/               # Static WASM + AudioWorklet interactive web demo (GitHub Pages)
├── requirements.txt   # Python dependencies (PySide6-Essentials, pyaudio)
├── CHANGELOG.md       # Versioned release notes (also used by GitHub Release automation)
└── Mini-DAW.spec      # PyInstaller macOS .app bundle specification
```

---

## Getting Started

### Prerequisites

* **Python 3.10+** (uses `array.tobytes()` and PySide6)
* **PySide6-Essentials** (`pip install PySide6-Essentials`)
* **PyAudio** (requires PortAudio on macOS; note that offline Bounce works even without PyAudio)

### Installation & Run

```bash
# Install PortAudio on macOS (for live playback & recording)
brew install portaudio

# Create and activate a virtual environment
python3 -m venv .venv
source .venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Launch Mini-DAW
python3 window.py
```

### Running Automated Tests & Benchmarks

The headless audio engine, project persistence/undo, WAV I/O, bounce, prefetch, resampler, playback/overdub worker, and recording-recovery test suite (56 tests) runs with only the Python standard library (no PySide6 or PyAudio required):

```bash
# Run full test suite on Native C backend
MINIDAW_DSP_BACKEND=c python3 -m unittest discover -s tests -v

# Run full test suite on Pure Python fallback
MINIDAW_DSP_BACKEND=python python3 -m unittest discover -s tests -v

# Run cross-backend DSP latency & resampling benchmark (1024 or 128 frames)
python3 benchmarks/bench_dsp.py --buffer 1024
python3 benchmarks/bench_dsp.py --buffer 128
```
