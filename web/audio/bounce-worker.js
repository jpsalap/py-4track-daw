/**
 * Offline Bounce Web Worker
 * Runs the identical WASM (or Float64 JS fallback) DSP chain faster-than-realtime,
 * appends delay/chorus tail ring-out, applies optional 1-LSB TPDF dither, and
 * returns a complete RIFF/WAVE ArrayBuffer (16/24/32-bit PCM or 32-bit IEEE Float).
 */

import { createDspEngine } from './dsp-engine.js';
import { assembleWavArrayBuffer } from './wav-codec.js';

const BLOCK_SIZE = 4096;

self.onmessage = async (ev) => {
  const {
    wasmBytes,
    sampleRate,
    tracks, // Array(4) of Float32Array | null
    channels, // Array(4) of mix + FX state
    master, // { gain, limiterEnabled, ceilingDb, releaseMs }
    format, // { bitDepth: 16|24|32, isFloat: boolean, ditherTpdf: boolean }
  } = ev.data;

  try {
    const t0 = performance.now();
    const engine = await createDspEngine(sampleRate, wasmBytes || null);

    let maxFrames = 0;
    for (let i = 0; i < 4; i++) {
      const tr = tracks[i];
      if (tr && tr.length > maxFrames) maxFrames = tr.length;
    }
    if (maxFrames === 0) {
      self.postMessage({ type: 'error', message: 'No audio loaded to bounce.' });
      return;
    }

    // Apply snapshot to fresh offline engine
    let hasTailFx = false;
    const anySolo = channels.some((c) => c.solo);
    let maxTailCycleMs = 0;
    for (let i = 0; i < 4; i++) {
      const c = channels[i];
      engine.setChannelMix(i, c.volume, c.pan, c.mute, c.solo, c.polarityInvert);
      engine.setFxEnabled(i, c.fx.compressor.enabled, c.fx.chorus.enabled, c.fx.tremolo.enabled, c.fx.delay.enabled);
      engine.setCompressor(
        i,
        c.fx.compressor.thresholdDb,
        c.fx.compressor.ratio,
        c.fx.compressor.attackMs,
        c.fx.compressor.releaseMs,
        c.fx.compressor.makeupDb
      );
      engine.setChorus(
        i,
        c.fx.chorus.rate,
        c.fx.chorus.depthMs,
        c.fx.chorus.baseDelayMs,
        c.fx.chorus.mix
      );
      engine.setTremolo(i, c.fx.tremolo.rate, c.fx.tremolo.depth);
      engine.setDelay(i, c.fx.delay.delayMs, c.fx.delay.feedback, c.fx.delay.mix);

      const isAudible = !c.mute && (!anySolo || c.solo) && c.volume > 0 && master.gain > 0;
      if (tracks[i] && isAudible) {
        if (c.fx.delay.enabled && c.fx.delay.mix > 0) {
          hasTailFx = true;
          if (c.fx.delay.delayMs > maxTailCycleMs) maxTailCycleMs = c.fx.delay.delayMs;
        }
        if (c.fx.chorus.enabled && c.fx.chorus.mix > 0) {
          hasTailFx = true;
          const chorusMs = c.fx.chorus.baseDelayMs + c.fx.chorus.depthMs;
          if (chorusMs > maxTailCycleMs) maxTailCycleMs = chorusMs;
        }
      }
    }
    engine.setMaster(master.gain, master.limiterEnabled, master.ceilingDb, master.releaseMs);

    const chunks = [];
    let pos = 0;
    let totalFramesWritten = 0;
    let lastProgressReport = 0;

    while (pos < maxFrames) {
      const n = Math.min(BLOCK_SIZE, maxFrames - pos);
      let activeMask = 0;
      for (let i = 0; i < 4; i++) {
        const tr = tracks[i];
        if (!tr) continue;
        const dst = engine.inputViews[i];
        if (pos < tr.length) {
          activeMask |= 1 << i;
          const avail = Math.min(n, tr.length - pos);
          for (let j = 0; j < avail; j++) {
            dst[j] = tr[pos + j];
          }
          if (avail < n) dst.fill(0, avail, n);
        } else if (channels[i].fx.delay.enabled || channels[i].fx.chorus.enabled) {
          activeMask |= 1 << i;
          dst.fill(0, 0, n);
        }
      }

      engine.processBlock(n, activeMask, false);
      const byteLen = engine.bouncePack(n, format.bitDepth, format.isFloat, format.ditherTpdf);
      const copy = new Uint8Array(byteLen);
      copy.set(engine.packBuf.subarray(0, byteLen));
      chunks.push(copy);

      pos += n;
      totalFramesWritten += n;

      const frac = Math.min(0.95, pos / maxFrames);
      if (frac - lastProgressReport >= 0.04) {
        lastProgressReport = frac;
        self.postMessage({ type: 'progress', fraction: frac, label: `Rendering ${Math.round(frac * 100)}%…` });
      }
    }

    // Ring out delay/chorus tail up to 15 seconds until a full uninterrupted delay cycle is silent
    if (hasTailFx && maxTailCycleMs > 0) {
      const maxTailFrames = Math.floor(sampleRate * 15.0);
      const silenceCycleFrames = Math.ceil((maxTailCycleMs * sampleRate) / 1000.0) + BLOCK_SIZE;
      let tailFrames = 0;
      let consecutiveSilentFrames = 0;
      while (tailFrames < maxTailFrames) {
        let activeMask = 0;
        for (let i = 0; i < 4; i++) {
          if (tracks[i] && (channels[i].fx.delay.enabled || channels[i].fx.chorus.enabled)) {
            activeMask |= 1 << i;
            engine.inputViews[i].fill(0, 0, BLOCK_SIZE);
          }
        }
        engine.processBlock(BLOCK_SIZE, activeMask, false);
        const byteLen = engine.bouncePack(BLOCK_SIZE, format.bitDepth, format.isFloat, format.ditherTpdf);
        const copy = new Uint8Array(byteLen);
        copy.set(engine.packBuf.subarray(0, byteLen));
        chunks.push(copy);
        tailFrames += BLOCK_SIZE;
        totalFramesWritten += BLOCK_SIZE;

        if (engine.isBlockSilent(BLOCK_SIZE, 1.2e-4)) {
          consecutiveSilentFrames += BLOCK_SIZE;
          if (consecutiveSilentFrames >= silenceCycleFrames) break;
        } else {
          consecutiveSilentFrames = 0;
        }
      }
    }

    self.postMessage({ type: 'progress', fraction: 0.98, label: 'Packing WAV…' });
    const wavBuffer = assembleWavArrayBuffer(chunks, {
      channels: 2,
      sampleRate,
      bitDepth: format.bitDepth,
      isFloat: format.isFloat,
    });

    const elapsedMs = performance.now() - t0;
    self.postMessage(
      {
        type: 'done',
        wavBuffer,
        elapsedMs,
        durationSec: totalFramesWritten / sampleRate,
        backend: engine.backend,
      },
      [wavBuffer]
    );
  } catch (err) {
    self.postMessage({ type: 'error', message: err && err.message ? err.message : String(err) });
  }
};
