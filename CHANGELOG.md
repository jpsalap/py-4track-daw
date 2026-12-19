# Changelog

All notable changes to **Mini-DAW** are documented in this file.

## [v2.3.0] — Project Management, Track Customization & Undo/Redo

### Added
- **Project Save & Load (`.mdaw`):** Versioned JSON project format (`format_version: 1`) with atomic saves (`tempfile` + `fsync` + `os.replace`) preserving audio file references (portable relative paths + absolute fallback), track names & colors, fader levels, pan, mute/solo/polarity/rec-arm states, all 4 effects and their parameters, master volume & limiter configuration, playhead position, sample rate, tempo, and recording/bounce export preferences.
- **File Menu & Shortcuts:** `New Project` (`Cmd/Ctrl+N`), `Open Project…` (`Cmd/Ctrl+O`), `Open Recent` submenu (last 10 projects persisted in `QSettings`), `Save Project` (`Cmd/Ctrl+S`), `Save Project As…` (`Cmd/Ctrl+Shift+S`), and `Collect All Audio into Project…`.
- **Automatic Backups & Autosave:** Rotating pre-save backups stored in `<project_dir>/Backups/` (up to 10 snapshots) plus periodic 60-second atomic autosaves while unsaved changes are pending.
- **Collect All Audio:** Copies referenced external WAV tracks into `<project_dir>/Audio/` with content deduplication, collision-safe naming, and automatic relative path rewriting.
- **Missing Audio File Recovery (`ui/project_dialogs.py`):** Interactive recovery dialog on project load when audio files have been moved or renamed, supporting per-track **Locate…**, recursive **Search Folder…** auto-relinking, or continuing with missing tracks cleared.
- **Unsaved Changes Protection:** Window title dirty indicator (`Mini-DAW — <Project>*`) and Save / Discard / Cancel confirmation before New, Open, or Exit.
- **Undo / Redo Engine (`project/history.py`):** `Edit → Undo` (`Cmd/Ctrl+Z`) and `Edit → Redo` (`Cmd/Ctrl+Shift+Z` / `Ctrl+Y`) with time-windowed coalescing for continuous fader, pan, and FX parameter drags, covering channel & master volume, pan, mute/solo/phase, master limiter, FX enable/disable, FX dialog sliders & Reset (live-synced while popups are open), track rename/color, and audio file load/clear.
- **Track Naming & Colors:** Double-click any channel strip header to rename or right-click (and **Edit → Tracks**) to pick from 8 studio color presets or a custom color—synced across channel headers, fader accents, and the Arrange timeline.
- **Web Demo Polish:** Added track renaming, right-click track color picker, and Undo/Redo (`Cmd/Ctrl+Z`, `Cmd/Ctrl+Shift+Z`, plus top-bar buttons) to the browser demo.
- **Automated Tests:** Added 9 headless unit tests in `tests/test_project_management.py` covering full project round-trip, portable folder moves, missing-file folder search, Collect All Audio deduplication/disambiguation, backup rotation & autosave, schema validation, and undo/redo merging (56 total tests across C, NumPy, and Pure Python).

---

## [v2.2.2] — Transport, Buffering & Overdub Capture Hardening

### Fixed
- **Frozen Session Buffer Size:** Snapshotted `session_buffer` once at the start of `_play_worker` and `_rec_worker` (and derived matching-rate overdub frame blocks from `len(raw_in) // in_frame_bytes`) so changing the Audio → Buffer Size preference mid-session strictly applies on the next Play/Rec with zero capture/monitoring frame discrepancy.
- **Non-Blocking Asynchronous Prefetch Seek:** Refactored `PrefetchChannelReaders` (`engine/transport.py`) so the background prefetch thread exclusively owns all channel reader `read()` and `seek()` calls; consumer `seek()` requests now coalesce asynchronously and return immediately without blocking on stalled disk reads.
- **Isolated Overdub Monitoring Worker:** Extracted overdub backing-track reading, DSP mixing, and monitoring output into a dedicated `OverdubMonitor` background worker (`engine/transport.py`) driven by non-blocking frame-budget submissions, preventing slow, missing, or failing backing tracks from stalling or aborting microphone capture.
- **Microphone Input Overflow Detection:** Enabled explicit PortAudio overflow detection (`exception_on_overflow=True`) with graceful immediate recovery and live/post-save input drop status reporting (`is_input_overflow_error`).
- **Automated Tests:** Added 5 regression tests in `tests/test_engine_modules.py` verifying frozen session buffers during playback and recording, non-blocking seek during stalled disk I/O, stalled/missing/failing backing-track isolation, and input overflow reporting (47 total tests).

---

## [v2.2.1] — Playback Effect-Tail & Overdub Resilience Hotfix

### Fixed
- Resolved a playback deadlock when entering Delay or Chorus effect tails at EOF (`TailTracker` silence-cycle tracking).
- Made `PrefetchChannelReaders` immediately cancellable via `stop_event` during stalled disk reads.
- Isolated overdub monitor output write errors so headphone/output disconnects never interrupt an active microphone recording.
- Added headless playback and overdub worker integration tests (42 total tests).

---

## [v2.2.0] — Architecture, Real-Time Performance & DSP Quality

### Added
- Extracted modular headless `engine/` package (`buffers`, `channel`, `devices`, `exporter`, `mixer`, `recorder`, `resampler`, `tails`, `transport`) and modular `ui/` widgets.
- Implemented Blackman-windowed sinc resampling with automatic anti-aliasing cutoff across Native C, NumPy, and Pure Python backends.
- Added 10 ms zipper-free gain/pan/mute smoothing (`MixGainSmoother`), `tanh` soft-clipped Delay feedback saturation, background disk prefetching, C99-accelerated input metering, selectable Audio Device & Buffer Size menu (`128`–`1024` frames), and cross-backend benchmark CLI (`benchmarks/bench_dsp.py`).
