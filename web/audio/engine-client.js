/**
 * Main-thread Audio Engine Client
 * Manages AudioContext lifecycle, WASM binary loading, AudioWorklet messaging,
 * universal audio file decoding (WAV + browser-native MP3/OGG/M4A/FLAC),
 * waveform peak/RMS extraction, and Web Worker offline bounce.
 */

import {
  parseWavBuffer,
  resampleMonoLinear,
  extractWaveformBins,
  formatAudioMeta,
} from './wav-codec.js';

export class MiniDawAudioClient {
  constructor({ onMeters, onEnded, onReady }) {
    this.onMeters = onMeters || (() => {});
    this.onEnded = onEnded || (() => {});
    this.onReady = onReady || (() => {});

    this.ctx = null;
    this.workletNode = null;
    this.wasmBytes = null;
    this.wasmFetchPromise = null;
    this.backend = 'JS';
    this.readyPromise = null;
    this.sampleRate = 48000;

    // Raw mono Float32Array tracks at this.sampleRate for playback & bounce
    this.tracks = [null, null, null, null];
    this.trackMeta = [null, null, null, null];
    this.loadGens = [0, 0, 0, 0];
    this.activeBounceWorker = null;
    this._activeBounceReject = null;
  }

  _fetchWasmBytes() {
    if (this.wasmFetchPromise) return this.wasmFetchPromise;
    this.wasmFetchPromise = (async () => {
      try {
        const resp = await fetch('./wasm/minidaw_dsp.wasm', { cache: 'no-cache' });
        if (resp.ok) {
          const buf = await resp.arrayBuffer();
          // Verify WASM magic header (\0asm)
          if (buf.byteLength >= 4) {
            const magic = new Uint8Array(buf, 0, 4);
            if (magic[0] === 0x00 && magic[1] === 0x61 && magic[2] === 0x73 && magic[3] === 0x6d) {
              this.wasmBytes = buf;
              return this.wasmBytes;
            }
          }
        }
      } catch {
        // Expected if running locally without compiling wasm yet -> graceful JS fallback
      }
      this.wasmBytes = null;
      return null;
    })();
    return this.wasmFetchPromise;
  }

  /**
   * Pre-check whether minidaw_dsp.wasm is hosted so the DSP badge is accurate even before Play.
   */
  async probeBackend() {
    const bytes = await this._fetchWasmBytes();
    this.backend = bytes ? 'WASM' : 'JS';
    return this.backend;
  }

  async ensureReady(initialStateSyncFn) {
    if (this.readyPromise) {
      await this.readyPromise;
      if (this.ctx && this.ctx.state === 'suspended') {
        await this.ctx.resume();
      }
      return;
    }

    this.readyPromise = (async () => {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      this.ctx = new AudioCtx({ latencyHint: 'interactive' });
      if (!this.ctx.audioWorklet) {
        throw new Error(
          'AudioWorklet is unavailable (serve this app over HTTPS or localhost, not file://).'
        );
      }
      this.sampleRate = this.ctx.sampleRate;

      const wasmBytes = await this._fetchWasmBytes();
      await this.ctx.audioWorklet.addModule('./audio/worklet-processor.js');

      this.workletNode = new AudioWorkletNode(this.ctx, 'minidaw-worklet-processor', {
        numberOfInputs: 0,
        numberOfOutputs: 1,
        outputChannelCount: [2],
      });
      this.workletNode.connect(this.ctx.destination);

      const readyWait = new Promise((resolve) => {
        this.workletNode.port.onmessage = (ev) => {
          const msg = ev.data;
          if (!msg) return;
          if (msg.type === 'ready') {
            this.backend = msg.backend || 'JS';
            this.onReady({ backend: this.backend, sampleRate: msg.sampleRate });
            resolve();
          } else if (msg.type === 'meters') {
            this.onMeters(msg);
          } else if (msg.type === 'ended') {
            this.onEnded();
          }
        };
      });

      // Pass a copy of wasmBytes so we keep our cached copy for offline bounce workers
      const wasmCopy = wasmBytes ? wasmBytes.slice(0) : null;
      this.workletNode.port.postMessage(
        { type: 'init', wasmBytes: wasmCopy },
        wasmCopy ? [wasmCopy] : []
      );
      await readyWait;

      // Resample any tracks that were loaded before AudioContext existed
      for (let i = 0; i < 4; i++) {
        if (this.tracks[i] && this.trackMeta[i]) {
          if (this.trackMeta[i].renderRate !== this.sampleRate) {
            this.tracks[i] = resampleMonoLinear(
              this.tracks[i],
              this.trackMeta[i].renderRate,
              this.sampleRate
            );
            this.trackMeta[i].renderRate = this.sampleRate;
          }
          this._sendTrackToWorklet(i, this.tracks[i]);
        }
      }

      if (typeof initialStateSyncFn === 'function') {
        initialStateSyncFn();
      }
      if (this.ctx.state === 'suspended') {
        await this.ctx.resume();
      }
    })().catch((err) => {
      if (this.ctx && this.ctx.close) {
        this.ctx.close().catch(() => {});
      }
      this.ctx = null;
      this.workletNode = null;
      this.readyPromise = null;
      throw err;
    });

    await this.readyPromise;
  }

  _sendTrackToWorklet(ch, samples) {
    if (!this.workletNode) return;
    if (!samples) {
      this.workletNode.port.postMessage({ type: 'clearTrack', ch });
      return;
    }
    const copy = samples.slice(0);
    this.workletNode.port.postMessage({ type: 'loadTrack', ch, samples: copy }, [copy.buffer]);
  }

  /**
   * Load raw mono Float32Array directly (used for synthesized demo stems).
   */
  loadMonoSamples(ch, { name, mono, sampleRate, bitDepth = 16, channels = 2, sampleFormat = 'pcm' }, expectedGen = null) {
    if (expectedGen !== null && expectedGen !== this.loadGens[ch]) {
      return null;
    }
    if (expectedGen === null) {
      this.loadGens[ch] += 1;
    }
    const targetRate = this.ctx ? this.ctx.sampleRate : sampleRate;
    const resampled = targetRate !== sampleRate ? resampleMonoLinear(mono, sampleRate, targetRate) : mono;
    const duration = mono.length / sampleRate;
    const bins = extractWaveformBins(mono, 1200);

    this.tracks[ch] = resampled;
    this.trackMeta[ch] = {
      name,
      sampleRate,
      renderRate: targetRate,
      bitDepth,
      channels,
      sampleFormat,
      metaText: formatAudioMeta(sampleRate, bitDepth, channels, sampleFormat),
      duration,
      peaks: bins.peaks,
      rms: bins.rms,
    };

    if (this.workletNode) {
      this._sendTrackToWorklet(ch, resampled);
    }
    return this.trackMeta[ch];
  }

  /**
   * Decode a user-dropped or file-picker audio File (WAV via wav-codec, or MP3/OGG/FLAC/M4A via Web Audio).
   */
  async loadAudioFile(ch, file) {
    const gen = ++this.loadGens[ch];
    const arrayBuf = await file.arrayBuffer();
    if (gen !== this.loadGens[ch]) return null;
    const isWav = file.name.toLowerCase().endsWith('.wav');

    if (isWav) {
      try {
        const parsed = parseWavBuffer(arrayBuf);
        return this.loadMonoSamples(
          ch,
          {
            name: file.name,
            mono: parsed.mono,
            sampleRate: parsed.sampleRate,
            bitDepth: parsed.bitDepth,
            channels: parsed.channels,
            sampleFormat: parsed.sampleFormat,
          },
          gen
        );
      } catch (wavErr) {
        console.warn('[Mini-DAW] Custom WAV parse fallback to decodeAudioData:', wavErr);
      }
    }

    // Fallback or compressed formats (MP3, OGG, FLAC, AAC, etc.)
    const decodeCtx = this.ctx || new (window.AudioContext || window.webkitAudioContext)();
    const shouldClose = !this.ctx;
    try {
      const audioBuf = await decodeCtx.decodeAudioData(arrayBuf.slice(0));
      if (gen !== this.loadGens[ch]) return null;
      const len = audioBuf.length;
      const nCh = audioBuf.numberOfChannels;
      const mono = new Float32Array(len);
      const invCh = 1.0 / nCh;
      for (let c = 0; c < nCh; c++) {
        const chData = audioBuf.getChannelData(c);
        for (let i = 0; i < len; i++) {
          mono[i] += chData[i] * invCh;
        }
      }
      return this.loadMonoSamples(
        ch,
        {
          name: file.name,
          mono,
          sampleRate: audioBuf.sampleRate,
          bitDepth: 32,
          channels: nCh,
          sampleFormat: 'float',
        },
        gen
      );
    } finally {
      if (shouldClose && decodeCtx.close) {
        decodeCtx.close().catch(() => {});
      }
    }
  }

  clearTrack(ch) {
    this.loadGens[ch] += 1;
    this.tracks[ch] = null;
    this.trackMeta[ch] = null;
    if (this.workletNode) {
      this._sendTrackToWorklet(ch, null);
    }
  }

  getSessionDuration() {
    let maxDur = 0;
    for (let i = 0; i < 4; i++) {
      if (this.trackMeta[i] && this.trackMeta[i].duration > maxDur) {
        maxDur = this.trackMeta[i].duration;
      }
    }
    return maxDur;
  }

  post(msg) {
    if (this.workletNode) {
      this.workletNode.port.postMessage(msg);
    }
  }

  setChannelMix(ch, mix) {
    this.post({
      type: 'setChannelMix',
      ch,
      volume: mix.volume,
      pan: mix.pan,
      mute: mix.mute,
      solo: mix.solo,
      polarityInvert: mix.polarityInvert,
    });
  }

  setFxEnabled(ch, fx) {
    this.post({
      type: 'setFxEnabled',
      ch,
      comp: fx.compressor.enabled,
      chorus: fx.chorus.enabled,
      trem: fx.tremolo.enabled,
      delay: fx.delay.enabled,
    });
  }

  setFxParams(ch, fxName, params) {
    this.post({ type: 'setFxParams', ch, fx: fxName, params });
  }

  setMaster(master) {
    this.post({
      type: 'setMaster',
      gain: master.gain,
      limiterEnabled: master.limiterEnabled,
      ceilingDb: master.ceilingDb,
      releaseMs: master.releaseMs,
    });
  }

  setLoop(loop) {
    this.post({ type: 'setLoop', loop });
  }

  play(timeSec) {
    this.post({ type: 'transport', action: 'play', timeSec });
  }

  pause() {
    this.post({ type: 'transport', action: 'pause' });
  }

  stop() {
    this.post({ type: 'transport', action: 'stop' });
  }

  seek(timeSec) {
    this.post({ type: 'transport', action: 'seek', timeSec });
  }

  /**
   * Cancel an in-progress offline bounce Web Worker immediately.
   */
  cancelBounce() {
    if (!this.activeBounceWorker) return false;
    const worker = this.activeBounceWorker;
    const rejectFn = this._activeBounceReject;
    this.activeBounceWorker = null;
    this._activeBounceReject = null;
    try {
      worker.terminate();
    } catch {
      // ignore
    }
    if (rejectFn) {
      const err = new Error('Bounce cancelled');
      err.cancelled = true;
      rejectFn(err);
    }
    return true;
  }

  /**
   * Run offline WAV bounce in a dedicated module Web Worker.
   */
  async bounceMix({ channels, master, format, onProgress }) {
    if (this.activeBounceWorker) {
      this.cancelBounce();
    }
    const wasmBytes = await this._fetchWasmBytes();
    const sr = this.ctx ? this.ctx.sampleRate : (this.trackMeta.find(Boolean)?.renderRate || 44100);

    // Prepare copies of tracks at unified bounce sample rate
    const trackCopies = [null, null, null, null];
    const transfers = [];
    for (let i = 0; i < 4; i++) {
      if (this.tracks[i] && this.trackMeta[i]) {
        const buf =
          this.trackMeta[i].renderRate !== sr
            ? resampleMonoLinear(this.tracks[i], this.trackMeta[i].renderRate, sr)
            : this.tracks[i].slice(0);
        trackCopies[i] = buf;
        transfers.push(buf.buffer);
      }
    }
    const wasmCopy = wasmBytes ? wasmBytes.slice(0) : null;
    if (wasmCopy) transfers.push(wasmCopy);

    return new Promise((resolve, reject) => {
      const worker = new Worker('./audio/bounce-worker.js', { type: 'module' });
      this.activeBounceWorker = worker;
      this._activeBounceReject = reject;

      const cleanup = () => {
        if (this.activeBounceWorker === worker) {
          this.activeBounceWorker = null;
          this._activeBounceReject = null;
        }
        worker.terminate();
      };

      worker.onmessage = (ev) => {
        const msg = ev.data;
        if (!msg) return;
        if (msg.type === 'progress') {
          if (onProgress) onProgress(msg.fraction, msg.label);
        } else if (msg.type === 'done') {
          cleanup();
          resolve(msg);
        } else if (msg.type === 'error') {
          cleanup();
          reject(new Error(msg.message || 'Bounce failed'));
        }
      };
      worker.onerror = (err) => {
        cleanup();
        reject(new Error(err.message || 'Bounce worker error'));
      };
      worker.postMessage(
        {
          wasmBytes: wasmCopy,
          sampleRate: sr,
          tracks: trackCopies,
          channels,
          master,
          format,
        },
        transfers
      );
    });
  }
}
