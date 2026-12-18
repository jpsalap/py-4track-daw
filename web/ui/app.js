/**
 * Mini-DAW Web Console Main Application Controller
 * Orchestrates the 4-channel console, Master Bus, Arrange Timeline,
 * AudioWorklet real-time engine, FX parameter dialogs, and offline WAV bounce.
 */

import { MiniDawAudioClient } from '../audio/engine-client.js';
import { buildDemoSession } from '../audio/demo-stems.js';
import { WaveformTimeline, TRACK_ACCENTS, formatTimecode } from './timeline-canvas.js';
import { LevelMeterCanvas, formatPeakDb } from './meter-canvas.js';
import { DawFaderCanvas, dbToLinear, formatFaderDb } from './fader-control.js';
import { FxModalController, FX_SPECS } from './fx-modals.js';

const FX_KEYS = [
  { key: 'compressor', label: 'Compressor' },
  { key: 'chorus', label: 'Chorus' },
  { key: 'tremolo', label: 'Tremolo' },
  { key: 'delay', label: 'Delay' },
];

function createDefaultChannelState(index) {
  return {
    index,
    volumeDb: 0.0,
    volume: 1.0,
    pan: 0.5,
    mute: false,
    solo: false,
    polarityInvert: false,
    fx: {
      compressor: { enabled: false, ...FX_SPECS.compressor.defaults },
      chorus: { enabled: false, ...FX_SPECS.chorus.defaults },
      tremolo: { enabled: false, ...FX_SPECS.tremolo.defaults },
      delay: { enabled: false, ...FX_SPECS.delay.defaults },
    },
  };
}

function formatPanLabel(pan) {
  const delta = Math.round((pan - 0.5) * 200);
  if (Math.abs(delta) <= 1) return 'Pan: C';
  return delta < 0 ? `Pan: ${Math.abs(delta)}% L` : `Pan: ${delta}% R`;
}

function sanitizeStemName(raw) {
  const clean = (raw || '').trim().replace(/[^a-zA-Z0-9._-]+/g, '_').replace(/^[._-]+|[._-]+$/g, '');
  return clean || 'minidaw_mix';
}

class MiniDawWebApp {
  constructor() {
    this.channels = [0, 1, 2, 3].map(createDefaultChannelState);
    this.master = {
      volumeDb: 0.0,
      gain: 1.0,
      limiterEnabled: true,
      ceilingDb: FX_SPECS.limiter.defaults.ceilingDb,
      releaseMs: FX_SPECS.limiter.defaults.releaseMs,
    };
    this.bounceFormat = {
      key: '16',
      bitDepth: 16,
      isFloat: false,
      ditherTpdf: true,
    };

    this.transportState = 'stopped'; // 'stopped' | 'playing' | 'paused'
    this.playheadSec = 0.0;
    this.loop = true;
    this.bouncing = false;
    this._bounceHideTimer = null;
    this.pickingChannel = 0;

    // Peak badge hold latches (2.5 s auto-clear, click to clear)
    this.chPeakLatch = [0, 0, 0, 0];
    this.chPeakUntil = [0, 0, 0, 0];
    this.masterPeakLatch = 0;
    this.masterPeakUntil = 0;

    // UI widget references
    this.chDom = [];
    this.chMeters = [];
    this.chFaders = [];
    this.masterMeter = null;
    this.masterFader = null;
    this.timeline = null;
    this.fxModal = null;

    this.audio = new MiniDawAudioClient({
      onReady: ({ backend }) => this._updateDspBadge(backend),
      onMeters: (m) => this._handleMeterSnapshot(m),
      onEnded: () => this._handlePlaybackEnded(),
    });

    this._initTheme();
    this._buildChannelStrips();
    this._initMasterStrip();
    this._initTimeline();
    this._initModals();
    this._initTransportAndExport();
    this._initKeyboardShortcuts();

    // Probe WASM availability and auto-load the synthesized 4-track demo session
    this.audio.probeBackend().then((b) => this._updateDspBadge(b));
    this.loadDemoSession();

    // 60 FPS meter ballistics animation loop
    this._lastFrameMs = performance.now();
    const loopTick = (now) => {
      const dt = Math.min(0.05, Math.max(0.001, (now - this._lastFrameMs) / 1000));
      this._lastFrameMs = now;
      this._tickMeters(dt, now);
      requestAnimationFrame(loopTick);
    };
    requestAnimationFrame(loopTick);
  }

  _initTheme() {
    let saved = 'studio';
    try {
      saved = localStorage.getItem('minidaw_web_theme') || 'studio';
    } catch {
      saved = 'studio';
    }
    const sel = document.getElementById('themeSelect');
    const apply = (key) => {
      const valid = key === 'classic' ? 'classic' : 'studio';
      document.documentElement.setAttribute('data-theme', valid);
      sel.value = valid;
      try {
        localStorage.setItem('minidaw_web_theme', valid);
      } catch {
        // Ignore storage restrictions in sandboxed/private browsing contexts
      }
      this._redrawAllCanvases();
    };
    apply(saved);
    sel.addEventListener('change', () => apply(sel.value));
  }

  _redrawAllCanvases() {
    if (this.timeline) this.timeline.refreshTheme();
    for (const m of this.chMeters) m?.refreshTheme();
    for (const f of this.chFaders) f?.render();
    this.masterMeter?.refreshTheme();
    this.masterFader?.render();
  }

  _updateDspBadge(backend) {
    const el = document.getElementById('dspBadge');
    if (el) {
      el.textContent = `DSP: ${backend}`;
      el.title =
        backend === 'WASM'
          ? 'Running compiled C99 dsp_accel.c inside WebAssembly'
          : 'Running bit-exact Float64 JS DSP fallback (compile wasm_engine.c with emcc for WASM)';
    }
  }

  _setStatus(text) {
    const el = document.getElementById('statusBox');
    if (el) el.textContent = text;
  }

  _buildChannelStrips() {
    const fileInput = document.getElementById('channelFileInput');
    fileInput.addEventListener('change', async () => {
      const file = fileInput.files?.[0];
      fileInput.value = '';
      if (file) {
        await this.loadFileIntoChannel(this.pickingChannel, file);
      }
    });

    for (let i = 0; i < 4; i++) {
      const strip = document.getElementById(`chStrip${i}`);
      const accent = TRACK_ACCENTS[i];

      strip.innerHTML = `
        <div class="strip-header">CHANNEL ${i + 1}</div>
        <div class="strip-body">
          <div class="file-well" data-ch="${i}">
            <div class="file-well-top">
              <button class="file-pick-btn empty" title="Click to load audio or drop a file here">Drop / Load Audio…</button>
              <button class="file-clear-btn" title="Clear track" style="display:none;">×</button>
            </div>
            <div class="file-meta mono">No file loaded</div>
          </div>

          <div class="section-label">INSERTS</div>
          <div class="inserts-list">
            ${FX_KEYS.map(
              (fx) => `
              <div class="insert-slot" data-fx="${fx.key}">
                <button class="insert-toggle" title="Toggle ${fx.label} bypass">
                  <span class="insert-led"></span>
                  <span>${fx.label}</span>
                </button>
                <button class="insert-gear" title="Edit ${fx.label} parameters">⚙</button>
              </div>
            `
            ).join('')}
          </div>

          <div class="pan-block">
            <div class="pan-readout">Pan: C</div>
            <div class="pan-row">
              <span class="pan-end">L</span>
              <input class="pan-slider" type="range" min="0" max="100" step="1" value="50" title="Double-click to center" />
              <span class="pan-end">R</span>
            </div>
          </div>

          <div class="readout-pair">
            <div class="db-badge peak-badge mono" title="Click to clear peak hold">-∞ dB</div>
            <div class="db-badge fader-badge unity mono">0.0 dB</div>
          </div>

          <div class="meter-fader-stage">
            <div class="meter-col">
              <canvas class="meter-canvas"></canvas>
            </div>
            <div class="fader-col">
              <canvas class="fader-canvas"></canvas>
            </div>
          </div>

          <div class="pad-grid">
            <button class="pad-btn solo" title="Solo Channel ${i + 1}">S Solo</button>
            <button class="pad-btn mute" title="Mute Channel ${i + 1}">M Mute</button>
            <button class="pad-btn phase" title="Invert Polarity (180°)">Ø Phase</button>
            <button class="pad-btn rec" title="Overdub recording is available in the macOS desktop app">● Rec</button>
          </div>
        </div>
      `;

      const fileWell = strip.querySelector('.file-well');
      const pickBtn = strip.querySelector('.file-pick-btn');
      const clearBtn = strip.querySelector('.file-clear-btn');
      const fileMeta = strip.querySelector('.file-meta');
      const panReadout = strip.querySelector('.pan-readout');
      const panSlider = strip.querySelector('.pan-slider');
      const peakBadge = strip.querySelector('.peak-badge');
      const faderBadge = strip.querySelector('.fader-badge');
      const meterCanvas = strip.querySelector('.meter-canvas');
      const faderCanvas = strip.querySelector('.fader-canvas');
      const btnSolo = strip.querySelector('.pad-btn.solo');
      const btnMute = strip.querySelector('.pad-btn.mute');
      const btnPhase = strip.querySelector('.pad-btn.phase');
      const btnRec = strip.querySelector('.pad-btn.rec');

      const insertSlots = {};
      for (const fx of FX_KEYS) {
        const slot = strip.querySelector(`.insert-slot[data-fx="${fx.key}"]`);
        insertSlots[fx.key] = slot;
        slot.querySelector('.insert-toggle').addEventListener('click', () => {
          const fxObj = this.channels[i].fx[fx.key];
          fxObj.enabled = !fxObj.enabled;
          slot.classList.toggle('active', fxObj.enabled);
          this.audio.setFxEnabled(i, this.channels[i].fx);
        });
        slot.querySelector('.insert-gear').addEventListener('click', () => {
          this.fxModal.open(i, fx.key, this.channels[i].fx[fx.key]);
        });
      }

      // File well pick, clear & drag-and-drop
      pickBtn.addEventListener('click', () => {
        this.pickingChannel = i;
        fileInput.click();
      });
      clearBtn.addEventListener('click', () => this.clearChannel(i));
      fileWell.addEventListener('dragover', (e) => {
        e.preventDefault();
        fileWell.classList.add('drag-over');
      });
      fileWell.addEventListener('dragleave', () => fileWell.classList.remove('drag-over'));
      fileWell.addEventListener('drop', async (e) => {
        e.preventDefault();
        fileWell.classList.remove('drag-over');
        const file = e.dataTransfer?.files?.[0];
        if (file) await this.loadFileIntoChannel(i, file);
      });

      // Pan slider
      const updatePan = (val0to1) => {
        this.channels[i].pan = val0to1;
        panReadout.textContent = formatPanLabel(val0to1);
        panSlider.classList.toggle('panned', Math.abs(val0to1 - 0.5) > 0.015);
        this.audio.setChannelMix(i, this.channels[i]);
      };
      panSlider.addEventListener('input', () => {
        let v = Number(panSlider.value) / 100;
        if (Math.abs(v - 0.5) <= 0.015) {
          v = 0.5;
          panSlider.value = '50';
        }
        updatePan(v);
      });
      panSlider.addEventListener('dblclick', () => {
        panSlider.value = '50';
        updatePan(0.5);
      });

      // Peak badge click-to-clear
      peakBadge.addEventListener('click', () => {
        this.chPeakLatch[i] = 0;
        this.chPeakUntil[i] = 0;
        this._renderPeakBadge(peakBadge, 0);
      });

      // Meters & Faders
      const meter = new LevelMeterCanvas(meterCanvas, { stereo: false });
      const fader = new DawFaderCanvas(faderCanvas, {
        initialDb: 0.0,
        accent,
        onChange: (db) => this._setChannelVolumeDb(i, db),
      });
      this.chMeters.push(meter);
      this.chFaders.push(fader);

      // Pads
      btnSolo.addEventListener('click', () => {
        this.channels[i].solo = !this.channels[i].solo;
        btnSolo.classList.toggle('active', this.channels[i].solo);
        this.audio.setChannelMix(i, this.channels[i]);
        this._syncTimelineFlags();
      });
      btnMute.addEventListener('click', () => {
        this.channels[i].mute = !this.channels[i].mute;
        btnMute.classList.toggle('active', this.channels[i].mute);
        this.audio.setChannelMix(i, this.channels[i]);
        this._syncTimelineFlags();
      });
      btnPhase.addEventListener('click', () => {
        this.channels[i].polarityInvert = !this.channels[i].polarityInvert;
        btnPhase.classList.toggle('active', this.channels[i].polarityInvert);
        this.audio.setChannelMix(i, this.channels[i]);
      });
      btnRec.addEventListener('click', () => this._openDesktopCta());

      this.chDom.push({
        pickBtn,
        clearBtn,
        fileMeta,
        insertSlots,
        panReadout,
        panSlider,
        peakBadge,
        faderBadge,
        btnSolo,
        btnMute,
        btnPhase,
      });
    }
  }

  _initMasterStrip() {
    const masterPeakBadge = document.getElementById('masterPeakBadge');
    const masterFaderBadge = document.getElementById('masterFaderBadge');
    const btnLimiter = document.getElementById('btnMasterLimiter');
    const btnLimiterGear = document.getElementById('btnMasterLimiterGear');
    const btnUnity = document.getElementById('btnMasterUnity');

    this.masterMeter = new LevelMeterCanvas(document.getElementById('masterMeterCanvas'), {
      stereo: true,
    });
    this.masterFader = new DawFaderCanvas(document.getElementById('masterFaderCanvas'), {
      initialDb: 0.0,
      accent: '#f5c542',
      onChange: (db) => {
        this.master.volumeDb = db;
        this.master.gain = dbToLinear(db);
        this._updateFaderBadge(masterFaderBadge, db);
        this.audio.setMaster(this.master);
      },
    });

    masterPeakBadge.addEventListener('click', () => {
      this.masterPeakLatch = 0;
      this.masterPeakUntil = 0;
      this._renderPeakBadge(masterPeakBadge, 0);
    });

    const refreshLimiterLabel = () => {
      btnLimiter.classList.toggle('active', this.master.limiterEnabled);
      btnLimiter.textContent = this.master.limiterEnabled
        ? `LIM ${this.master.ceilingDb.toFixed(1)} dB`
        : 'LIM Bypass';
    };
    this._refreshLimiterLabel = refreshLimiterLabel;
    refreshLimiterLabel();

    btnLimiter.addEventListener('click', () => {
      this.master.limiterEnabled = !this.master.limiterEnabled;
      refreshLimiterLabel();
      this.audio.setMaster(this.master);
    });

    btnLimiterGear.addEventListener('click', () => {
      this.fxModal.open('master', 'limiter', this.master);
    });

    btnUnity.addEventListener('click', () => {
      this.masterFader.setDb(0.0, true);
    });

    window.addEventListener('resize', () => {
      for (const m of this.chMeters) m.resize();
      for (const f of this.chFaders) f.resize();
      this.masterMeter.resize();
      this.masterFader.resize();
    });
  }

  _initTimeline() {
    const vZoomVal = document.getElementById('vZoomVal');
    const hZoomVal = document.getElementById('hZoomVal');

    this.timeline = new WaveformTimeline(
      document.getElementById('timelineCanvas'),
      document.getElementById('timelineWrap'),
      document.getElementById('timelineScroll'),
      {
        onSeek: (sec) => {
          this.playheadSec = sec;
          document.getElementById('tcCurrent').textContent = formatTimecode(sec);
          this.audio.seek(sec);
        },
        onDropFile: (ch, file) => this.loadFileIntoChannel(ch, file),
        onZoomChange: ({ hZoom, vZoom }) => {
          hZoomVal.textContent = `${hZoom.toFixed(1)}x`;
          vZoomVal.textContent = `${vZoom.toFixed(1)}x`;
        },
      }
    );

    document.getElementById('vZoomIn').addEventListener('click', () => this.timeline.setVZoom(this.timeline.vZoom * 1.35));
    document.getElementById('vZoomOut').addEventListener('click', () => this.timeline.setVZoom(this.timeline.vZoom / 1.35));
    document.getElementById('vZoomReset').addEventListener('click', () => this.timeline.setVZoom(1.0));
    document.getElementById('hZoomIn').addEventListener('click', () => this.timeline.setHZoom(this.timeline.hZoom * 1.5));
    document.getElementById('hZoomOut').addEventListener('click', () => this.timeline.setHZoom(this.timeline.hZoom / 1.5));
    document.getElementById('hZoomFit').addEventListener('click', () => this.timeline.setHZoom(1.0));
  }

  _initModals() {
    this.fxModal = new FxModalController({
      onParamChange: (ch, fxKey, stateObj) => {
        if (ch === 'master') {
          this._refreshLimiterLabel();
          this.audio.setMaster(this.master);
        } else {
          this.audio.setFxParams(ch, fxKey, stateObj);
        }
      },
    });

    const ctaBackdrop = document.getElementById('desktopCtaBackdrop');
    const closeCta = () => ctaBackdrop.classList.remove('open');
    document.getElementById('ctaModalClose').addEventListener('click', closeCta);
    document.getElementById('ctaModalDismiss').addEventListener('click', closeCta);
    ctaBackdrop.addEventListener('click', (e) => {
      if (e.target === ctaBackdrop) closeCta();
    });
  }

  _openDesktopCta() {
    document.getElementById('desktopCtaBackdrop').classList.add('open');
  }

  _initTransportAndExport() {
    document.getElementById('btnPlay').addEventListener('click', () => this.play());
    document.getElementById('btnPause').addEventListener('click', () => this.pause());
    document.getElementById('btnStop').addEventListener('click', () => this.stop());
    document.getElementById('btnRec').addEventListener('click', () => this._openDesktopCta());

    const btnLoop = document.getElementById('btnLoop');
    btnLoop.addEventListener('click', () => {
      this.loop = !this.loop;
      btnLoop.classList.toggle('active', this.loop);
      btnLoop.textContent = this.loop ? '↻ Loop: ON' : '↻ Loop: OFF';
      this.audio.setLoop(this.loop);
    });

    document.getElementById('btnLoadDemo').addEventListener('click', () => {
      this.stop();
      this.loadDemoSession();
    });

    // Bounce format pills
    const pills = document.querySelectorAll('#bounceFormatPills .fmt-pill');
    const btnDither = document.getElementById('btnDither');
    const syncDitherUi = () => {
      const canDither = !this.bounceFormat.isFloat && this.bounceFormat.bitDepth < 32;
      btnDither.disabled = !canDither;
      btnDither.classList.toggle('active', canDither && this.bounceFormat.ditherTpdf);
    };

    pills.forEach((pill) => {
      pill.addEventListener('click', () => {
        pills.forEach((p) => p.classList.remove('active'));
        pill.classList.add('active');
        const fmt = pill.dataset.fmt;
        this.bounceFormat.key = fmt;
        if (fmt === '32f') {
          this.bounceFormat.bitDepth = 32;
          this.bounceFormat.isFloat = true;
        } else if (fmt === '32i') {
          this.bounceFormat.bitDepth = 32;
          this.bounceFormat.isFloat = false;
        } else {
          this.bounceFormat.bitDepth = Number(fmt);
          this.bounceFormat.isFloat = false;
        }
        syncDitherUi();
      });
    });

    btnDither.addEventListener('click', () => {
      this.bounceFormat.ditherTpdf = !this.bounceFormat.ditherTpdf;
      syncDitherUi();
    });
    syncDitherUi();

    document.getElementById('btnBounce').addEventListener('click', () => this.bounce());
  }

  _initKeyboardShortcuts() {
    window.addEventListener('keydown', (e) => {
      const tag = document.activeElement?.tagName;
      const inInput = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';

      if (e.key === 'Escape') {
        if (this.fxModal.isOpen()) this.fxModal.close();
        document.getElementById('desktopCtaBackdrop').classList.remove('open');
        return;
      }

      if (e.code === 'Space' && !inInput) {
        e.preventDefault();
        if (this.transportState === 'playing') this.pause();
        else this.play();
      }

      if ((e.metaKey || e.ctrlKey) && e.key === '0') {
        e.preventDefault();
        this.timeline.setHZoom(1.0);
      }
    });
  }

  _setChannelVolumeDb(ch, db) {
    this.channels[ch].volumeDb = db;
    this.channels[ch].volume = dbToLinear(db);
    this._updateFaderBadge(this.chDom[ch].faderBadge, db);
    this.audio.setChannelMix(ch, this.channels[ch]);
  }

  _updateFaderBadge(el, db) {
    el.textContent = formatFaderDb(db);
    el.classList.toggle('unity', Math.abs(db) < 0.05);
    el.classList.toggle('boost', db > 0.05);
  }

  _renderPeakBadge(el, linearPeak) {
    el.textContent = formatPeakDb(linearPeak);
    const clip = linearPeak >= 0.999;
    const warm = !clip && linearPeak >= 0.5;
    el.classList.toggle('clip', clip);
    el.classList.toggle('warm', warm);
  }

  _syncTimelineFlags() {
    this.timeline.setChannelFlags(
      this.channels.map((c) => ({ mute: c.mute, solo: c.solo }))
    );
  }

  _syncAllStateToWorklet() {
    for (let i = 0; i < 4; i++) {
      const c = this.channels[i];
      this.audio.setChannelMix(i, c);
      this.audio.setFxEnabled(i, c.fx);
      for (const fx of FX_KEYS) {
        this.audio.setFxParams(i, fx.key, c.fx[fx.key]);
      }
    }
    this.audio.setMaster(this.master);
    this.audio.setLoop(this.loop);
  }

  _updateTransportButtons() {
    document.getElementById('btnPlay').classList.toggle('active', this.transportState === 'playing');
    document.getElementById('btnPause').classList.toggle('active', this.transportState === 'paused');
  }

  loadDemoSession() {
    const demo = buildDemoSession();
    for (let i = 0; i < 4; i++) {
      const stem = demo.stems[i];
      const meta = this.audio.loadMonoSamples(i, stem);
      this._updateChannelFileUi(i, meta);

      // Apply showcase preset (matching screenshot.png)
      const ch = this.channels[i];
      ch.mute = false;
      ch.solo = false;
      ch.polarityInvert = false;
      this.chDom[i].btnMute.classList.remove('active');
      this.chDom[i].btnSolo.classList.remove('active');
      this.chDom[i].btnPhase.classList.remove('active');

      this.chFaders[i].setDb(stem.preset.volumeDb, true);
      ch.pan = stem.preset.pan;
      this.chDom[i].panSlider.value = String(Math.round(ch.pan * 100));
      this.chDom[i].panReadout.textContent = formatPanLabel(ch.pan);
      this.chDom[i].panSlider.classList.toggle('panned', Math.abs(ch.pan - 0.5) > 0.015);

      for (const fx of FX_KEYS) {
        Object.assign(ch.fx[fx.key], FX_SPECS[fx.key].defaults);
        ch.fx[fx.key].enabled = Boolean(stem.preset.fx[fx.key]);
        this.chDom[i].insertSlots[fx.key].classList.toggle('active', ch.fx[fx.key].enabled);
      }
    }

    this._syncAllStateToWorklet();
    this._refreshSessionTimeline();
    this._setStatus('Demo Loaded — Press Play');
  }

  async loadFileIntoChannel(ch, file) {
    try {
      this._setStatus(`Loading ${file.name}…`);
      const meta = await this.audio.loadAudioFile(ch, file);
      this._updateChannelFileUi(ch, meta);
      this._refreshSessionTimeline();
      this._setStatus(`Loaded CH ${ch + 1}: ${file.name}`);
    } catch (err) {
      console.error(err);
      this._setStatus(`Error: ${err.message || 'Could not decode file'}`);
    }
  }

  clearChannel(ch) {
    this.audio.clearTrack(ch);
    this._updateChannelFileUi(ch, null);
    this._refreshSessionTimeline();
  }

  _updateChannelFileUi(ch, meta) {
    const dom = this.chDom[ch];
    if (meta) {
      dom.pickBtn.textContent = meta.name;
      dom.pickBtn.classList.remove('empty');
      dom.clearBtn.style.display = 'inline-flex';
      dom.fileMeta.textContent = meta.metaText;
    } else {
      dom.pickBtn.textContent = 'Drop / Load Audio…';
      dom.pickBtn.classList.add('empty');
      dom.clearBtn.style.display = 'none';
      dom.fileMeta.textContent = 'No file loaded';
    }
  }

  _refreshSessionTimeline() {
    const dur = this.audio.getSessionDuration();
    this.timeline.setTracks(this.audio.trackMeta, dur || 16.0);
    this._syncTimelineFlags();
    document.getElementById('tcTotal').textContent = formatTimecode(dur);
    if (this.playheadSec > dur) {
      this.playheadSec = 0;
      document.getElementById('tcCurrent').textContent = '00:00';
      this.timeline.setPlayhead(0, false);
    }
  }

  async play() {
    if (this.audio.getSessionDuration() <= 0) {
      this._setStatus('Load audio first');
      return;
    }
    try {
      await this.audio.ensureReady(() => this._syncAllStateToWorklet());
      const startAt = this.transportState === 'paused' ? undefined : this.playheadSec;
      this.audio.play(startAt);
      this.transportState = 'playing';
      this._updateTransportButtons();
      this._setStatus(`Playing ${formatTimecode(this.playheadSec)}`);
    } catch (err) {
      console.error(err);
      this._setStatus(`Audio error: ${err.message}`);
    }
  }

  pause() {
    if (this.transportState !== 'playing') return;
    this.audio.pause();
    this.transportState = 'paused';
    const now = performance.now();
    for (let i = 0; i < 4; i++) {
      this.chMeters[i].pushSamples([0], [0], now);
    }
    this.masterMeter.pushSamples([0, 0], [0, 0], now);
    this._updateTransportButtons();
    this._setStatus(`Paused ${formatTimecode(this.playheadSec)}`);
  }

  stop() {
    this.audio.stop();
    this.transportState = 'stopped';
    this.playheadSec = 0;
    this._updateTransportButtons();
    this.timeline.setPlayhead(0, false);
    document.getElementById('tcCurrent').textContent = '00:00';
    for (let i = 0; i < 4; i++) {
      this.chMeters[i].reset();
      this.chPeakLatch[i] = 0;
      this._renderPeakBadge(this.chDom[i].peakBadge, 0);
    }
    this.masterMeter.reset();
    this.masterPeakLatch = 0;
    this._renderPeakBadge(document.getElementById('masterPeakBadge'), 0);
    this._setStatus('Stopped');
  }

  _handlePlaybackEnded() {
    this.transportState = 'stopped';
    this.playheadSec = 0;
    const now = performance.now();
    for (let i = 0; i < 4; i++) {
      this.chMeters[i].pushSamples([0], [0], now);
    }
    this.masterMeter.pushSamples([0, 0], [0, 0], now);
    this._updateTransportButtons();
    this.timeline.setPlayhead(0, false);
    document.getElementById('tcCurrent').textContent = '00:00';
    this._setStatus('Playback complete');
  }

  _handleMeterSnapshot(m) {
    const now = performance.now();
    if (this.transportState === 'playing' && !this.timeline?.scrubbing) {
      this.playheadSec = m.timeSec || 0;
      document.getElementById('tcCurrent').textContent = formatTimecode(this.playheadSec);
      this._setStatus(`Playing ${formatTimecode(this.playheadSec)}`);
      this.timeline.setPlayhead(this.playheadSec, true);
    }

    for (let i = 0; i < 4; i++) {
      const vu = m.chVu[i] || 0;
      const pk = m.chPk[i] || 0;
      this.chMeters[i].pushSamples([vu], [pk], now);
      if (pk >= this.chPeakLatch[i] || now > this.chPeakUntil[i]) {
        if (pk > 1e-4) {
          this.chPeakLatch[i] = Math.max(pk, now > this.chPeakUntil[i] ? 0 : this.chPeakLatch[i]);
          this.chPeakUntil[i] = now + 2500;
        }
      }
      this._renderPeakBadge(this.chDom[i].peakBadge, this.chPeakLatch[i]);
    }

    const mVu = m.mVu || [0, 0];
    const mPk = m.mPk || [0, 0];
    this.masterMeter.pushSamples(mVu, mPk, now);
    const maxMPk = Math.max(mPk[0] || 0, mPk[1] || 0);
    if (maxMPk >= this.masterPeakLatch || now > this.masterPeakUntil) {
      if (maxMPk > 1e-4) {
        this.masterPeakLatch = Math.max(
          maxMPk,
          now > this.masterPeakUntil ? 0 : this.masterPeakLatch
        );
        this.masterPeakUntil = now + 2500;
      }
    }
    this._renderPeakBadge(document.getElementById('masterPeakBadge'), this.masterPeakLatch);
  }

  _tickMeters(dt, now) {
    for (let i = 0; i < 4; i++) {
      this.chMeters[i].tick(dt, now);
      if (this.transportState !== 'playing' && now > this.chPeakUntil[i] && this.chPeakLatch[i] > 0) {
        this.chPeakLatch[i] = 0;
        this._renderPeakBadge(this.chDom[i].peakBadge, 0);
      }
    }
    this.masterMeter.tick(dt, now);
    if (this.transportState !== 'playing' && now > this.masterPeakUntil && this.masterPeakLatch > 0) {
      this.masterPeakLatch = 0;
      this._renderPeakBadge(document.getElementById('masterPeakBadge'), 0);
    }
  }

  async bounce() {
    if (this.bouncing) {
      this.audio.cancelBounce();
      return;
    }
    if (this.audio.getSessionDuration() <= 0) {
      document.getElementById('bounceStatus').textContent = 'Bounce: load audio first';
      return;
    }

    const btn = document.getElementById('btnBounce');
    const track = document.getElementById('bounceProgressTrack');
    const fill = document.getElementById('bounceProgressFill');
    const status = document.getElementById('bounceStatus');

    if (this._bounceHideTimer !== null) {
      clearTimeout(this._bounceHideTimer);
      this._bounceHideTimer = null;
    }

    const defaultBtnLabel = btn.dataset.defaultLabel || btn.textContent;
    btn.dataset.defaultLabel = defaultBtnLabel;

    this.bouncing = true;
    btn.textContent = 'Cancel Bounce';
    track.classList.add('visible');
    fill.style.width = '5%';
    status.textContent = 'Rendering offline…';

    try {
      const res = await this.audio.bounceMix({
        channels: JSON.parse(JSON.stringify(this.channels)),
        master: { ...this.master },
        format: { ...this.bounceFormat },
        onProgress: (frac, label) => {
          fill.style.width = `${Math.round(frac * 100)}%`;
          status.textContent = label || 'Rendering…';
        },
      });

      fill.style.width = '100%';
      const stem = sanitizeStemName(document.getElementById('mixNameInput').value);
      const tag = this.bounceFormat.isFloat ? '32f' : `${this.bounceFormat.bitDepth}bit`;
      const filename = `${stem}_${tag}.wav`;

      const blob = new Blob([res.wavBuffer], { type: 'audio/wav' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 10000);

      const rt = res.elapsedMs > 0 ? (res.durationSec * 1000) / res.elapsedMs : 0;
      status.textContent = `Saved ${filename} (${(res.elapsedMs / 1000).toFixed(2)}s · ${rt.toFixed(0)}× RT · ${res.backend})`;
    } catch (err) {
      if (err && err.cancelled) {
        status.textContent = 'Bounce cancelled';
      } else {
        console.error(err);
        status.textContent = `Bounce failed: ${err.message}`;
      }
    } finally {
      this.bouncing = false;
      btn.textContent = defaultBtnLabel;
      this._bounceHideTimer = setTimeout(() => {
        this._bounceHideTimer = null;
        track.classList.remove('visible');
        fill.style.width = '0%';
      }, 1500);
    }
  }
}

window.addEventListener('DOMContentLoaded', () => {
  window.__minidaw = new MiniDawWebApp();
});
