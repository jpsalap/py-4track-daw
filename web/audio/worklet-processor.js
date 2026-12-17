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
    this.chMix = [
      { volume: 1.0, mute: false, solo: false },
      { volume: 1.0, mute: false, solo: false },
      { volume: 1.0, mute: false, solo: false },
      { volume: 1.0, mute: false, solo: false },
    ];
    this.delayMs = [300.0, 300.0, 300.0, 300.0];
    this.delayMix = [0.4, 0.4, 0.4, 0.4];
    this.chorusMaxMs = [20.0, 20.0, 20.0, 20.0];
    this.chorusMix = [0.5, 0.5, 0.5, 0.5];
    this.masterGain = 1.0;
    this.maxTrackFrames = 0;
    this.playFrame = 0;
    this.playing = false;
    this.paused = false;
    this.loop = true;
    this.inTail = false;
    this.tailFrames = 0;
    this.consecutiveSilentFrames = 0;
    this.silenceCycleFrames = 0;
    this.maxTailFrames = Math.floor(sampleRate * 15.0);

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
          if (this.maxTrackFrames === 0 && (this.playing || this.paused)) {
            this.playing = false;
            this.paused = false;
            this.inTail = false;
            this.tailFrames = 0;
            this.consecutiveSilentFrames = 0;
            this.playFrame = 0;
            this.engine.resetState();
            this._emitMeters(true);
            this.port.postMessage({ type: 'ended' });
          }
        }
        break;
      }
      case 'setChannelMix': {
        const ch = msg.ch | 0;
        if (ch >= 0 && ch < NUM_CHANNELS) {
          this.chMix[ch] = {
            volume: Number(msg.volume) || 0,
            mute: !!msg.mute,
            solo: !!msg.solo,
          };
        }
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
          const ch = msg.ch | 0;
          if (ch >= 0 && ch < NUM_CHANNELS) {
            this.chorusMaxMs[ch] = (Number(p.baseDelayMs) || 15) + (Number(p.depthMs) || 5);
            this.chorusMix[ch] = Number(p.mix) || 0;
          }
          this.engine.setChorus(msg.ch, p.rate, p.depthMs, p.baseDelayMs, p.mix);
        } else if (msg.fx === 'tremolo') {
          this.engine.setTremolo(msg.ch, p.rate, p.depth);
        } else if (msg.fx === 'delay') {
          const ch = msg.ch | 0;
          if (ch >= 0 && ch < NUM_CHANNELS) {
            this.delayMs[ch] = Number(p.delayMs) || 300;
            this.delayMix[ch] = Number(p.mix) || 0;
          }
          this.engine.setDelay(msg.ch, p.delayMs, p.feedback, p.mix);
        }
        break;
      }
      case 'setMaster': {
        this.masterGain = Number(msg.gain) || 0;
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
            let target = Math.max(0, Math.min(this.maxTrackFrames, Math.floor(msg.timeSec * sampleRate)));
            if (target >= this.maxTrackFrames) target = 0;
            this.playFrame = target;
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
          this.consecutiveSilentFrames = 0;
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
          this.consecutiveSilentFrames = 0;
          this.playFrame = 0;
          this.engine.resetState();
          this._emitMeters(true);
        } else if (msg.action === 'seek') {
          const target = Math.max(0, Math.min(this.maxTrackFrames, Math.floor((msg.timeSec || 0) * sampleRate)));
          this.playFrame = target;
          this.inTail = false;
          this.tailFrames = 0;
          this.consecutiveSilentFrames = 0;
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

  _audibleTailCycleMs() {
    if (this.masterGain <= 0) return 0;
    let anySolo = false;
    for (let i = 0; i < NUM_CHANNELS; i++) {
      if (this.tracks[i] && this.chMix[i].solo) {
        anySolo = true;
        break;
      }
    }
    let maxMs = 0;
    for (let i = 0; i < NUM_CHANNELS; i++) {
      if (!this.tracks[i]) continue;
      const mix = this.chMix[i];
      if (mix.mute || (anySolo && !mix.solo) || mix.volume <= 0) continue;
      if (this.fxEnabled[i].delay && this.delayMix[i] > 0 && this.delayMs[i] > maxMs) {
        maxMs = this.delayMs[i];
      }
      if (this.fxEnabled[i].chorus && this.chorusMix[i] > 0 && this.chorusMaxMs[i] > maxMs) {
        maxMs = this.chorusMaxMs[i];
      }
    }
    return maxMs;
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
    let finishAfterBlock = false;
    let enteredTailThisBlock = false;

    if (!this.inTail) {
      const start = this.playFrame;
      const wrapsLoop = this.loop && start + n >= this.maxTrackFrames;
      const framesBeforeWrap = this.maxTrackFrames - start;

      for (let ch = 0; ch < NUM_CHANNELS; ch++) {
        const track = this.tracks[ch];
        if (!track) continue;
        const dst = this.engine.inputViews[ch];
        const trackLen = track.length;

        if (start < trackLen || wrapsLoop) {
          activeMask |= 1 << ch;
          if (!wrapsLoop) {
            const avail = Math.min(n, trackLen - start);
            for (let j = 0; j < avail; j++) {
              dst[j] = track[start + j];
            }
            for (let j = avail; j < n; j++) dst[j] = 0.0;
          } else {
            for (let j = 0; j < n; j++) {
              const idx = j < framesBeforeWrap ? start + j : (j - framesBeforeWrap) % this.maxTrackFrames;
              dst[j] = idx < trackLen ? track[idx] : 0.0;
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
        } else {
          const tailMs = this._audibleTailCycleMs();
          if (tailMs > 0) {
            this.playFrame = this.maxTrackFrames;
            this.inTail = true;
            this.tailFrames = 0;
            this.consecutiveSilentFrames = 0;
            this.silenceCycleFrames = Math.ceil((tailMs * sampleRate) / 1000.0) + n;
            enteredTailThisBlock = true;
          } else {
            finishAfterBlock = true;
          }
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

    if (finishAfterBlock) {
      this.playFrame = 0;
      this.playing = false;
      this.paused = false;
      this.engine.resetState();
      this._emitMeters(true);
      this.port.postMessage({ type: 'ended' });
      return true;
    }

    if (this.inTail && !enteredTailThisBlock) {
      const silent = this.engine.isBlockSilent(n, 1.2e-4);
      if (silent) {
        this.consecutiveSilentFrames += n;
      } else {
        this.consecutiveSilentFrames = 0;
      }
      if (this.consecutiveSilentFrames >= this.silenceCycleFrames || this.tailFrames >= this.maxTailFrames) {
        this.inTail = false;
        this.playing = false;
        this.paused = false;
        this.playFrame = 0;
        this.consecutiveSilentFrames = 0;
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
