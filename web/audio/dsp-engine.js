/**
 * Unified Mini-DAW DSP Engine for AudioWorklet & Offline Bounce Web Worker.
 *
 * Tier 1: Compiled WebAssembly (minidaw_dsp.wasm from dsp_accel.c + wasm_engine.c)
 * Tier 2: Bit-exact Float64 JavaScript fallback (matching dsp_accel.c math 1:1)
 */

const NUM_CHANNELS = 4;
const MAX_BLOCK = 4096;
const SQRT2_VAL = 1.4142135623730951;
const TWO_PI = Math.PI * 2.0;
const HALF_PI = Math.PI * 0.5;

function clamp(v, lo, hi) {
  if (!Number.isFinite(v)) return lo;
  return v < lo ? lo : v > hi ? hi : v;
}

/**
 * Instantiate the WASM backend from a pre-fetched ArrayBuffer.
 */
async function createWasmBackend(sampleRate, wasmBytes) {
  // Defensive WASI no-op stubs in case an Emscripten toolchain emits unused imports
  const wasiStub = {
    fd_close: () => 0,
    fd_write: () => 0,
    fd_seek: () => 0,
    proc_exit: () => {},
  };
  const { instance } = await WebAssembly.instantiate(wasmBytes, {
    wasi_snapshot_preview1: wasiStub,
  });
  const ex = instance.exports;
  if (typeof ex._initialize === 'function') {
    ex._initialize();
  }
  ex.engine_init(sampleRate);

  const memBuf = ex.memory.buffer;
  const maxBlock = ex.engine_get_max_block ? ex.engine_get_max_block() : MAX_BLOCK;
  const inputViews = [];
  for (let i = 0; i < NUM_CHANNELS; i++) {
    const ptr = ex.engine_get_input_buf(i);
    inputViews.push(new Float64Array(memBuf, ptr, maxBlock));
  }
  const outputF32 = new Float32Array(memBuf, ex.engine_get_output_f32(), maxBlock * 2);
  const meters = new Float64Array(memBuf, ex.engine_get_meters(), 12);
  const packBuf = new Uint8Array(memBuf, ex.engine_get_pack_buf(), maxBlock * 8);

  return {
    backend: 'WASM',
    maxBlock,
    inputViews,
    outputF32,
    meters,
    packBuf,
    resetState() {
      ex.engine_reset_state();
    },
    setChannelMix(ch, volume, pan, mute, solo, polarityInvert) {
      ex.engine_set_channel_mix(ch, volume, pan, mute ? 1 : 0, solo ? 1 : 0, polarityInvert ? 1 : 0);
    },
    setFxEnabled(ch, compOn, chorusOn, tremOn, delayOn) {
      ex.engine_set_fx_enabled(ch, compOn ? 1 : 0, chorusOn ? 1 : 0, tremOn ? 1 : 0, delayOn ? 1 : 0);
    },
    setCompressor(ch, threshDb, ratio, attackMs, releaseMs, makeupDb) {
      ex.engine_set_compressor(ch, threshDb, ratio, attackMs, releaseMs, makeupDb);
    },
    setChorus(ch, rate, depthMs, baseDelayMs, mix) {
      ex.engine_set_chorus(ch, rate, depthMs, baseDelayMs, mix);
    },
    setTremolo(ch, rate, depth) {
      ex.engine_set_tremolo(ch, rate, depth);
    },
    setDelay(ch, delayMs, feedback, mix) {
      ex.engine_set_delay(ch, delayMs, feedback, mix);
    },
    setMaster(gain, limiterEnabled, ceilingDb, releaseMs) {
      ex.engine_set_master(gain, limiterEnabled ? 1 : 0, ceilingDb, releaseMs);
    },
    processBlock(nframes, activeMask, computeMeters) {
      ex.engine_process_block(nframes, activeMask, computeMeters ? 1 : 0);
    },
    bouncePack(nframes, bitDepth, isFloat, ditherTpdf) {
      return ex.engine_bounce_pack(nframes, bitDepth, isFloat ? 1 : 0, ditherTpdf ? 1 : 0);
    },
    isBlockSilent(nframes, threshold = 1e-4) {
      return ex.engine_block_is_silent(nframes, threshold) !== 0;
    },
  };
}

/**
 * Pure Float64 JS fallback implementing the exact same algorithms as dsp_accel.c.
 */
function createJsBackend(sampleRate) {
  const sr = Number.isFinite(sampleRate) && sampleRate >= 8000 ? sampleRate : 44100.0;
  const chorusBufLen = Math.max(4, Math.floor(sr * 0.1) + 4);
  const delayBufLen = Math.max(4, Math.floor(sr * 1.1) + 2);

  const channels = [];
  const inputViews = [];
  for (let i = 0; i < NUM_CHANNELS; i++) {
    inputViews.push(new Float64Array(MAX_BLOCK));
    channels.push({
      volume: 1.0,
      pan: 0.5,
      mute: false,
      solo: false,
      polarityInvert: false,

      compOn: false,
      chorusOn: false,
      tremOn: false,
      delayOn: false,

      compThreshDb: -18.0,
      compRatio: 4.0,
      compAttackMs: 10.0,
      compReleaseMs: 100.0,
      compMakeupDb: 0.0,
      compEnv: 0.0,

      chorusRate: 1.2,
      chorusDepthMs: 5.0,
      chorusBaseDelayMs: 15.0,
      chorusMix: 0.5,
      chorusPhase: 0.0,
      chorusWriteIdx: 0,
      chorusBuf: new Float64Array(chorusBufLen),

      tremRate: 4.0,
      tremDepth: 0.6,
      tremPhase: 0.0,

      delayMs: 300.0,
      delayFeedback: 0.4,
      delayMix: 0.4,
      delayWriteIdx: 0,
      delayBuf: new Float64Array(delayBufLen),
    });
  }

  const scratchA = new Float64Array(MAX_BLOCK);
  const scratchB = new Float64Array(MAX_BLOCK);
  const masterLeft = new Float64Array(MAX_BLOCK);
  const masterRight = new Float64Array(MAX_BLOCK);
  const outputF32 = new Float32Array(MAX_BLOCK * 2);
  const meters = new Float64Array(12);
  const packBuf = new Uint8Array(MAX_BLOCK * 8);
  const packView = new DataView(packBuf.buffer);

  let masterGain = 1.0;
  let limiterEnabled = true;
  let limiterCeilingDb = -0.3;
  let limiterReleaseMs = 60.0;
  let limiterEnv = 0.0;
  let lastPackGain = 1.0;

  // Deterministic xorshift32 pair for fast allocation-free TPDF dither in JS
  let rngA = 0x243f6a88;
  let rngB = 0x85a308d3;
  function nextUniform() {
    let x = rngA | 0;
    x ^= x << 13;
    x ^= x >>> 17;
    x ^= x << 5;
    rngA = x;
    let y = rngB | 0;
    y ^= y << 13;
    y ^= y >>> 17;
    y ^= y << 5;
    rngB = y;
    return ((x ^ y) >>> 0) * (1.0 / 4294967296.0);
  }

  function resetState() {
    for (let i = 0; i < NUM_CHANNELS; i++) {
      const c = channels[i];
      c.compEnv = 0.0;
      c.chorusPhase = 0.0;
      c.chorusWriteIdx = 0;
      c.chorusBuf.fill(0);
      c.tremPhase = 0.0;
      c.delayWriteIdx = 0;
      c.delayBuf.fill(0);
    }
    limiterEnv = 0.0;
    rngA = 0x243f6a88;
    rngB = 0x85a308d3;
    meters.fill(0);
  }

  return {
    backend: 'JS',
    maxBlock: MAX_BLOCK,
    inputViews,
    outputF32,
    meters,
    packBuf,
    resetState,
    setChannelMix(ch, volume, pan, mute, solo, polarityInvert) {
      const c = channels[ch];
      if (!c) return;
      c.volume = volume < 0 ? 0 : volume;
      c.pan = clamp(pan, 0.0, 1.0);
      c.mute = Boolean(mute);
      c.solo = Boolean(solo);
      c.polarityInvert = Boolean(polarityInvert);
    },
    setFxEnabled(ch, compOn, chorusOn, tremOn, delayOn) {
      const c = channels[ch];
      if (!c) return;
      c.compOn = Boolean(compOn);
      c.chorusOn = Boolean(chorusOn);
      c.tremOn = Boolean(tremOn);
      c.delayOn = Boolean(delayOn);
    },
    setCompressor(ch, threshDb, ratio, attackMs, releaseMs, makeupDb) {
      const c = channels[ch];
      if (!c) return;
      c.compThreshDb = clamp(threshDb, -40.0, 0.0);
      c.compRatio = clamp(ratio, 1.0, 20.0);
      c.compAttackMs = clamp(attackMs, 1.0, 100.0);
      c.compReleaseMs = clamp(releaseMs, 10.0, 500.0);
      c.compMakeupDb = clamp(makeupDb, 0.0, 24.0);
    },
    setChorus(ch, rate, depthMs, baseDelayMs, mix) {
      const c = channels[ch];
      if (!c) return;
      c.chorusRate = clamp(rate, 0.1, 5.0);
      c.chorusDepthMs = clamp(depthMs, 0.5, 15.0);
      c.chorusBaseDelayMs = clamp(baseDelayMs, 5.0, 35.0);
      c.chorusMix = clamp(mix, 0.0, 1.0);
    },
    setTremolo(ch, rate, depth) {
      const c = channels[ch];
      if (!c) return;
      c.tremRate = clamp(rate, 0.1, 20.0);
      c.tremDepth = clamp(depth, 0.0, 1.0);
    },
    setDelay(ch, delayMs, feedback, mix) {
      const c = channels[ch];
      if (!c) return;
      c.delayMs = clamp(delayMs, 10.0, 1000.0);
      c.delayFeedback = clamp(feedback, 0.0, 0.85);
      c.delayMix = clamp(mix, 0.0, 1.0);
    },
    setMaster(gain, limOn, ceilingDb, releaseMs) {
      masterGain = gain < 0 ? 0 : gain;
      limiterEnabled = Boolean(limOn);
      limiterCeilingDb = clamp(ceilingDb, -6.0, 0.0);
      limiterReleaseMs = clamp(releaseMs, 10.0, 500.0);
    },
    processBlock(nframes, activeMask, computeMeters) {
      const n = nframes > MAX_BLOCK ? MAX_BLOCK : nframes;
      if (n <= 0) return;

      masterLeft.fill(0, 0, n);
      masterRight.fill(0, 0, n);
      meters.fill(0);

      let anySolo = false;
      for (let i = 0; i < NUM_CHANNELS; i++) {
        if (channels[i].solo) {
          anySolo = true;
          break;
        }
      }

      for (let i = 0; i < NUM_CHANNELS; i++) {
        if (!(activeMask & (1 << i))) continue;
        const c = channels[i];
        let src = inputViews[i];
        let dst = scratchA;
        let usingA = true;

        if (c.compOn) {
          const attS = Math.max(1.0, c.compAttackMs * 0.001 * sr);
          const relS = Math.max(1.0, c.compReleaseMs * 0.001 * sr);
          const attC = Math.exp(-1.0 / attS);
          const relC = Math.exp(-1.0 / relS);
          const oneMinusAtt = 1.0 - attC;
          const oneMinusRel = 1.0 - relC;
          const threshLin = Math.pow(10.0, c.compThreshDb / 20.0);
          const invThresh = 1.0 / Math.max(threshLin, 1e-9);
          const slope = 1.0 / c.compRatio - 1.0;
          const makeupLin = Math.pow(10.0, c.compMakeupDb / 20.0);
          let env = c.compEnv;

          for (let j = 0; j < n; j++) {
            const x = src[j];
            const ax = x >= 0 ? x : -x;
            env = ax > env ? attC * env + oneMinusAtt * ax : relC * env + oneMinusRel * ax;
            let g = makeupLin;
            if (env > threshLin && slope < 0.0) {
              g = Math.pow(env * invThresh, slope) * makeupLin;
            }
            dst[j] = x * g;
          }
          c.compEnv = env;
          src = dst;
          dst = usingA ? scratchB : scratchA;
          usingA = !usingA;
        }

        if (c.chorusOn) {
          const buf = c.chorusBuf;
          const len = buf.length;
          const phaseInc = (TWO_PI * c.chorusRate) / sr;
          const msToS = sr * 0.001;
          const baseS = c.chorusBaseDelayMs * msToS;
          const depthS = c.chorusDepthMs * msToS;
          const maxD = len - 2;
          const mix = c.chorusMix;
          const dry = 1.0 - mix;
          let wIdx = c.chorusWriteIdx;
          let phase = c.chorusPhase;

          for (let j = 0; j < n; j++) {
            const x = src[j];
            buf[wIdx] = x;
            let d = baseS + depthS * Math.sin(phase);
            if (d < 1.0) d = 1.0;
            else if (d > maxD) d = maxD;

            let rPos = wIdx - d;
            if (rPos < 0.0) rPos += len;
            let idx0 = rPos | 0;
            let frac = 0.0;
            if (idx0 >= len) {
              idx0 = 0;
            } else {
              frac = rPos - idx0;
            }
            const idx1 = idx0 + 1 >= len ? 0 : idx0 + 1;
            const wet = buf[idx0] * (1.0 - frac) + buf[idx1] * frac;
            dst[j] = x * dry + wet * mix;

            phase += phaseInc;
            if (phase >= TWO_PI) phase -= TWO_PI;
            wIdx += 1;
            if (wIdx >= len) wIdx = 0;
          }
          c.chorusWriteIdx = wIdx;
          c.chorusPhase = phase;
          src = dst;
          dst = usingA ? scratchB : scratchA;
          usingA = !usingA;
        }

        if (c.tremOn) {
          const phaseInc = (TWO_PI * c.tremRate) / sr;
          let phase = c.tremPhase;
          const depth = c.tremDepth;
          if (depth <= 0.0) {
            for (let j = 0; j < n; j++) dst[j] = src[j];
            c.tremPhase = (phase + phaseInc * n) % TWO_PI;
          } else {
            const base = 1.0 - depth;
            const halfD = 0.5 * depth;
            for (let j = 0; j < n; j++) {
              dst[j] = src[j] * (base + halfD * (1.0 + Math.sin(phase)));
              phase += phaseInc;
              if (phase >= TWO_PI) phase -= TWO_PI;
            }
            c.tremPhase = phase;
          }
          src = dst;
          dst = usingA ? scratchB : scratchA;
          usingA = !usingA;
        }

        if (c.delayOn) {
          const buf = c.delayBuf;
          const len = buf.length;
          let dSamp = Math.floor(c.delayMs * sr * 0.001);
          if (dSamp < 1) dSamp = 1;
          else if (dSamp >= len) dSamp = len - 1;
          const fb = c.delayFeedback;
          const mix = c.delayMix;
          const dry = 1.0 - mix;
          let wIdx = c.delayWriteIdx;

          for (let j = 0; j < n; j++) {
            const x = src[j];
            const rIdx = wIdx >= dSamp ? wIdx - dSamp : wIdx + len - dSamp;
            const delayed = buf[rIdx];
            let fbVal = x + delayed * fb;
            if (fbVal > 1.0) fbVal = 1.0 + 0.5 * Math.tanh((fbVal - 1.0) * 2.0);
            else if (fbVal < -1.0) fbVal = -1.0 - 0.5 * Math.tanh((-fbVal - 1.0) * 2.0);
            buf[wIdx] = fbVal;
            dst[j] = x * dry + delayed * mix;
            wIdx += 1;
            if (wIdx >= len) wIdx = 0;
          }
          c.delayWriteIdx = wIdx;
          src = dst;
        }

        const isAudible = !c.mute && (!anySolo || c.solo);
        if (!isAudible || c.volume <= 0.0) continue;

        const gain = c.polarityInvert ? -c.volume : c.volume;
        const absGain = gain >= 0 ? gain : -gain;
        const angle = c.pan * HALF_PI;
        const lGain = gain * Math.cos(angle);
        const rGain = gain * Math.sin(angle);

        if (computeMeters) {
          let sumSq = 0.0;
          let pk = 0.0;
          for (let j = 0; j < n; j++) {
            const s = src[j];
            sumSq += s * s;
            const a = s >= 0 ? s : -s;
            if (a > pk) pk = a;
            masterLeft[j] += s * lGain;
            masterRight[j] += s * rGain;
          }
          meters[i] = Math.sqrt(sumSq / n) * SQRT2_VAL * absGain;
          meters[4 + i] = pk * absGain;
        } else {
          for (let j = 0; j < n; j++) {
            const s = src[j];
            masterLeft[j] += s * lGain;
            masterRight[j] += s * rGain;
          }
        }
      }

      let packGain = masterGain;
      if (limiterEnabled) {
        const relS = Math.max(1.0, limiterReleaseMs * 0.001 * sr);
        const relC = Math.exp(-1.0 / relS);
        const oneMinusRel = 1.0 - relC;
        const ceilLin = Math.pow(10.0, limiterCeilingDb / 20.0);
        let env = limiterEnv;
        for (let j = 0; j < n; j++) {
          let lv = masterLeft[j] * masterGain;
          let rv = masterRight[j] * masterGain;
          if (!Number.isFinite(lv)) lv = 0.0;
          if (!Number.isFinite(rv)) rv = 0.0;
          const al = lv >= 0 ? lv : -lv;
          const ar = rv >= 0 ? rv : -rv;
          const pk = al >= ar ? al : ar;
          env = pk > env ? pk : relC * env + oneMinusRel * pk;
          if (env > ceilLin && env > 1e-12) {
            const g = ceilLin / env;
            masterLeft[j] = lv * g;
            masterRight[j] = rv * g;
          } else {
            masterLeft[j] = lv;
            masterRight[j] = rv;
          }
        }
        limiterEnv = env;
        packGain = 1.0;
      }
      lastPackGain = packGain;

      let lSq = 0.0;
      let rSq = 0.0;
      let lPk = 0.0;
      let rPk = 0.0;
      for (let j = 0; j < n; j++) {
        let lv = masterLeft[j] * packGain;
        let rv = masterRight[j] * packGain;
        if (!Number.isFinite(lv)) lv = 0.0;
        if (!Number.isFinite(rv)) rv = 0.0;
        if (computeMeters) {
          lSq += lv * lv;
          rSq += rv * rv;
          const al = lv >= 0 ? lv : -lv;
          const ar = rv >= 0 ? rv : -rv;
          if (al > lPk) lPk = al;
          if (ar > rPk) rPk = ar;
        }
        if (lv > 1.0) lv = 1.0;
        else if (lv < -1.0) lv = -1.0;
        if (rv > 1.0) rv = 1.0;
        else if (rv < -1.0) rv = -1.0;
        outputF32[j * 2] = lv;
        outputF32[j * 2 + 1] = rv;
      }
      if (computeMeters) {
        const invN = 1.0 / n;
        meters[8] = Math.sqrt(lSq * invN) * SQRT2_VAL;
        meters[9] = Math.sqrt(rSq * invN) * SQRT2_VAL;
        meters[10] = lPk;
        meters[11] = rPk;
      }
    },
    bouncePack(nframes, bitDepth, isFloat, ditherTpdf) {
      const n = nframes > MAX_BLOCK ? MAX_BLOCK : nframes;
      if (n <= 0) return 0;

      if (isFloat) {
        for (let j = 0; j < n; j++) {
          let lv = masterLeft[j] * lastPackGain;
          let rv = masterRight[j] * lastPackGain;
          if (!Number.isFinite(lv)) lv = 0.0;
          if (!Number.isFinite(rv)) rv = 0.0;
          packView.setFloat32(j * 8, lv, true);
          packView.setFloat32(j * 8 + 4, rv, true);
        }
        return n * 8;
      }

      const bd = bitDepth === 24 || bitDepth === 32 ? bitDepth : 16;
      const useDither = Boolean(ditherTpdf) && bd < 32;
      const scale = bd === 24 ? 8388608.0 : bd === 32 ? 2147483648.0 : 32768.0;
      const qMin = bd === 24 ? -8388608 : bd === 32 ? -2147483648 : -32768;
      const qMax = bd === 24 ? 8388607 : bd === 32 ? 2147483647 : 32767;

      let off24 = 0;
      for (let j = 0; j < n; j++) {
        let lv = clamp(masterLeft[j] * lastPackGain, -1.0, 1.0);
        let rv = clamp(masterRight[j] * lastPackGain, -1.0, 1.0);
        let sl = lv * scale;
        let sr = rv * scale;
        if (useDither) {
          sl += nextUniform() - nextUniform();
          sr += nextUniform() - nextUniform();
        }
        const ql = clamp(Math.round(sl), qMin, qMax);
        const qr = clamp(Math.round(sr), qMin, qMax);

        if (bd === 16) {
          packView.setInt16(j * 4, ql, true);
          packView.setInt16(j * 4 + 2, qr, true);
        } else if (bd === 24) {
          const ul = ql < 0 ? ql + 0x1000000 : ql;
          const ur = qr < 0 ? qr + 0x1000000 : qr;
          packBuf[off24++] = ul & 0xff;
          packBuf[off24++] = (ul >> 8) & 0xff;
          packBuf[off24++] = (ul >> 16) & 0xff;
          packBuf[off24++] = ur & 0xff;
          packBuf[off24++] = (ur >> 8) & 0xff;
          packBuf[off24++] = (ur >> 16) & 0xff;
        } else {
          packView.setInt32(j * 8, ql, true);
          packView.setInt32(j * 8 + 4, qr, true);
        }
      }
      return n * 2 * (bd / 8);
    },
    isBlockSilent(nframes, threshold = 1e-4) {
      const n = nframes > MAX_BLOCK ? MAX_BLOCK : nframes;
      for (let j = 0; j < n; j++) {
        const lv = Math.abs(masterLeft[j] * lastPackGain);
        const rv = Math.abs(masterRight[j] * lastPackGain);
        if (lv >= threshold || rv >= threshold) return false;
      }
      return true;
    },
  };
}

export async function createDspEngine(sampleRate, wasmBytes = null) {
  if (wasmBytes && wasmBytes.byteLength > 0) {
    try {
      return await createWasmBackend(sampleRate, wasmBytes);
    } catch (err) {
      console.warn('[Mini-DAW] WASM init failed, falling back to JS DSP:', err);
    }
  }
  return createJsBackend(sampleRate);
}
