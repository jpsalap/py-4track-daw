import { createDspEngine } from './dsp-engine.js';

const NUM_CHANNELS = 4;
const METER_EVERY_QUANTA = 6; // ~62 Hz at 48 kHz (128 samples/quantum)

class MiniDawWorkletProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.engine = null;
    this.tracks = [null, null, null, null]; // Float32Array mono at AudioContext.sampleRate
    this.fxEnabled = [
      { comp: false, chorus: false, trem: false, delay: false },
      { comp: false, chorus: false, trem: false, delay: false },
      { comp: false, chorus: false, trem: false, delay: false },
      { comp: false, chorus: false, trem: false, delay: false },
    ];
    this.maxTrackFrames = 0;
    this.playFrame = 0;
    this.playing = false;
    this.paused = false;
    this.loop = true;
    this.inTail = false;
    this.tailFrames = 0;
    this.maxTailFrames = Math.floor(sampleRate * 10.0);

    // Accumulated meters over METER_EVERY_QUANTA so transient peaks aren't missed
    this.meterCounter = 0;
    this.accChVu = new Float64Array(4);
    this.accChPk = new Float64Array(4);
    this.accMVu = new Float64Array(2);
    this.accMPk = new Float64Array(2);
    this.pendingStateQueue = [];

    this.port.onmessage = (ev) => this._handleMessage(ev.data);
  }

  _recalcMaxFrames() {
    let m = 0;
    for (let i = 0; i < NUM_CHANNELS; i++) {
      if (this.tracks[i] && this.tracks[i].length > m) {
        m = this.tracks[i].length;
      }
    }
    this.maxTrackFrames = m;
    if (this.playFrame > m) {
      this.playFrame = m;
    }
  }

  async _handleMessage(msg) {
    if (!msg || !msg.type) return;

    if (msg.type === 'init') {
      this.engine = await createDspEngine(sampleRate, msg.wasmBytes || null);
      for (const queued of this.pendingStateQueue) {
        this._applyStateMessage(queued);
      }
      this.pendingStateQueue.length = 0;
      this.port.postMessage({
        type: 'ready',
        backend: this.engine.backend,
        sampleRate,
      });
      return;
    }

    if (!this.engine) {
      this.pendingStateQueue.push(msg);
      return;
    }
    this._applyStateMessage(msg);
  }

  _applyStateMessage(msg) {
    switch (msg.type) {
      case 'loadTrack': {
        const ch = msg.ch | 0;
        if (ch >= 0 && ch < NUM_CHANNELS) {
          this.tracks[ch] = msg.samples ? new Float32Array(msg.samples) : null;
          this._recalcMaxFrames();
        }
        break;
      }
      case 'clearTrack': {
        const ch = msg.ch | 0;
        if (ch >= 0 && ch < NUM_CHANNELS) {
          this.tracks[ch] = null;
          this._recalcMaxFrames();
        }
        break;
      }
      case 'setChannelMix': {
        this.engine.setChannelMix(
          msg.ch,
          msg.volume,
          msg.pan,
          msg.mute,
          msg.solo,
          msg.polarityInvert
        );
        break;
      }
      case 'setFxEnabled': {
        const ch = msg.ch | 0;
        if (ch >= 0 && ch < NUM_CHANNELS) {
          this.fxEnabled[ch] = {
            comp: !!msg.comp,
            chorus: !!msg.chorus,
            trem: !!msg.trem,
            delay: !!msg.delay,
          };
          this.engine.setFxEnabled(ch, msg.comp, msg.chorus, msg.trem, msg.delay);
        }
        break;
      }
      case 'setFxParams': {
        const p = msg.params;
        if (msg.fx === 'compressor') {
          this.engine.setCompressor(msg.ch, p.thresholdDb, p.ratio, p.attackMs, p.releaseMs, p.makeupDb);
        } else if (msg.fx === 'chorus') {
          this.engine.setChorus(msg.ch, p.rate, p.depthMs, p.baseDelayMs, p.mix);
        } else if (msg.fx === 'tremolo') {
          this.engine.setTremolo(msg.ch, p.rate, p.depth);
        } else if (msg.fx === 'delay') {
          this.engine.setDelay(msg.ch, p.delayMs, p.feedback, p.mix);
        }
        break;
      }
      case 'setMaster': {
        this.engine.setMaster(msg.gain, msg.limiterEnabled, msg.ceilingDb, msg.releaseMs);
        break;
      }
      case 'setLoop': {
        this.loop = Boolean(msg.loop);
        break;
      }
      case 'transport': {
        if (msg.action === 'play') {
          if (typeof msg.timeSec === 'number') {
            this.playFrame = Math.max(0, Math.min(this.maxTrackFrames, Math.floor(msg.timeSec * sampleRate)));
            this.engine.resetState();
          } else if (!this.paused) {
            if (this.playFrame >= this.maxTrackFrames) {
              this.playFrame = 0;
            }
            this.engine.resetState();
          }
          this.playing = true;
          this.paused = false;
          this.inTail = false;
          this.tailFrames = 0;
        } else if (msg.action === 'pause') {
          if (this.playing) {
            this.playing = false;
            this.paused = true;
            this._emitMeters(true);
          }
        } else if (msg.action === 'stop') {
          this.playing = false;
          this.paused = false;
          this.inTail = false;
          this.tailFrames = 0;
          this.playFrame = 0;
          this.engine.resetState();
          this._emitMeters(true);
        } else if (msg.action === 'seek') {
          const target = Math.max(0, Math.min(this.maxTrackFrames, Math.floor((msg.timeSec || 0) * sampleRate)));
          this.playFrame = target;
          this.inTail = false;
          this.tailFrames = 0;
          this.engine.resetState();
          this._emitMeters(false);
        }
        break;
      }
      default:
        break;
    }
  }

  _emitMeters(zero = false) {
    if (zero) {
      this.accChVu.fill(0);
      this.accChPk.fill(0);
      this.accMVu.fill(0);
      this.accMPk.fill(0);
    }
    this.port.postMessage({
      type: 'meters',
      timeSec: this.playFrame / sampleRate,
      chVu: [this.accChVu[0], this.accChVu[1], this.accChVu[2], this.accChVu[3]],
      chPk: [this.accChPk[0], this.accChPk[1], this.accChPk[2], this.accChPk[3]],
      mVu: [this.accMVu[0], this.accMVu[1]],
      mPk: [this.accMPk[0], this.accMPk[1]],
    });
    this.accChVu.fill(0);
    this.accChPk.fill(0);
    this.accMVu.fill(0);
    this.accMPk.fill(0);
    this.meterCounter = 0;
  }

  _hasTailFx() {
    for (let i = 0; i < NUM_CHANNELS; i++) {
      if (this.tracks[i] && (this.fxEnabled[i].delay || this.fxEnabled[i].chorus)) {
        return true;
      }
    }
    return false;
  }

  process(_inputs, outputs) {
    const outL = outputs[0][0];
    const outR = outputs[0][1] || outL;
    const n = outL.length;

    if (!this.engine || !this.playing || this.maxTrackFrames === 0) {
      outL.fill(0);
      if (outR !== outL) outR.fill(0);
      return true;
    }

    let activeMask = 0;

    if (!this.inTail) {
      const start = this.playFrame;
      for (let ch = 0; ch < NUM_CHANNELS; ch++) {
        const track = this.tracks[ch];
        if (!track) continue;
        const dst = this.engine.inputViews[ch];
        const trackLen = track.length;

        if (start < trackLen) {
          activeMask |= 1 << ch;
          const avail = Math.min(n, trackLen - start);
          for (let j = 0; j < avail; j++) {
            dst[j] = track[start + j];
          }
          if (avail < n) {
            if (this.loop && this.maxTrackFrames === trackLen) {
              const rem = n - avail;
              for (let j = 0; j < rem; j++) {
                dst[avail + j] = track[j % trackLen];
              }
            } else {
              for (let j = avail; j < n; j++) dst[j] = 0.0;
            }
          }
        } else if (this.fxEnabled[ch].delay || this.fxEnabled[ch].chorus) {
          activeMask |= 1 << ch;
          dst.fill(0, 0, n);
        }
      }

      this.playFrame += n;
      if (this.playFrame >= this.maxTrackFrames) {
        if (this.loop) {
          this.playFrame = this.playFrame % this.maxTrackFrames;
        } else if (this._hasTailFx()) {
          this.playFrame = this.maxTrackFrames;
          this.inTail = true;
          this.tailFrames = 0;
        } else {
          this.playFrame = 0;
          this.playing = false;
          this.paused = false;
          this.engine.resetState();
          outL.fill(0);
          if (outR !== outL) outR.fill(0);
          this._emitMeters(true);
          this.port.postMessage({ type: 'ended' });
          return true;
        }
      }
    } else {
      // Tail ring-out mode (feed silence into channels with delay/chorus)
      for (let ch = 0; ch < NUM_CHANNELS; ch++) {
        if (this.tracks[ch] && (this.fxEnabled[ch].delay || this.fxEnabled[ch].chorus)) {
          activeMask |= 1 << ch;
          this.engine.inputViews[ch].fill(0, 0, n);
        }
      }
      this.tailFrames += n;
    }

    this.engine.processBlock(n, activeMask, true);

    const f32 = this.engine.outputF32;
    for (let j = 0; j < n; j++) {
      outL[j] = f32[j * 2];
      if (outR !== outL) outR[j] = f32[j * 2 + 1];
    }

    const m = this.engine.meters;
    for (let i = 0; i < 4; i++) {
      if (m[i] > this.accChVu[i]) this.accChVu[i] = m[i];
      if (m[4 + i] > this.accChPk[i]) this.accChPk[i] = m[4 + i];
    }
    if (m[8] > this.accMVu[0]) this.accMVu[0] = m[8];
    if (m[9] > this.accMVu[1]) this.accMVu[1] = m[9];
    if (m[10] > this.accMPk[0]) this.accMPk[0] = m[10];
    if (m[11] > this.accMPk[1]) this.accMPk[1] = m[11];

    if (this.inTail) {
      const silent = this.engine.isBlockSilent(n, 2e-4);
      if (silent || this.tailFrames >= this.maxTailFrames) {
        this.inTail = false;
        this.playing = false;
        this.paused = false;
        this.playFrame = 0;
        this.engine.resetState();
        this._emitMeters(true);
        this.port.postMessage({ type: 'ended' });
        return true;
      }
    }

    this.meterCounter += 1;
    if (this.meterCounter >= METER_EVERY_QUANTA) {
      this._emitMeters(false);
    }

    return true;
  }
}

registerProcessor('minidaw-worklet-processor', MiniDawWorkletProcessor);
