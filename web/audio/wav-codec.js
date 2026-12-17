/**
 * Universal WAV parser, linear resampler, waveform peak/RMS extractor,
 * and spec-compliant WAV writer (16/24/32-bit PCM & 32-bit IEEE Float).
 * Mirrors Mini-DAW desktop wav_io.py + dsp_accel.c decoding behavior.
 */

const WAVE_FORMAT_PCM = 1;
const WAVE_FORMAT_IEEE_FLOAT = 3;
const WAVE_FORMAT_EXTENSIBLE = 0xfffe;
const GUID_TAIL = [0x00, 0x00, 0x10, 0x00, 0x80, 0x00, 0x00, 0xaa, 0x00, 0x38, 0x9b, 0x71];

function readFourCC(view, offset) {
  return String.fromCharCode(
    view.getUint8(offset),
    view.getUint8(offset + 1),
    view.getUint8(offset + 2),
    view.getUint8(offset + 3)
  );
}

/**
 * Parse a RIFF/WAVE ArrayBuffer into mono Float32Array samples plus format metadata.
 * Supports 8/16/24/32-bit PCM, 32/64-bit IEEE Float, and WAVE_FORMAT_EXTENSIBLE.
 */
export function parseWavBuffer(arrayBuffer) {
  const bytes = new Uint8Array(arrayBuffer);
  if (bytes.byteLength < 44) {
    throw new Error('File too small to be a valid WAV');
  }
  const view = new DataView(arrayBuffer);
  if (readFourCC(view, 0) !== 'RIFF' || readFourCC(view, 8) !== 'WAVE') {
    throw new Error('Not a RIFF/WAVE file');
  }

  let offset = 12;
  let fmtParsed = false;
  let dataFound = false;
  let channels = 0;
  let sampleRate = 0;
  let bitDepth = 0;
  let sampleFormat = 'pcm';
  let dataOffset = 0;
  let dataSize = 0;

  while (offset + 8 <= bytes.byteLength) {
    const chunkId = readFourCC(view, offset);
    const chunkSize = view.getUint32(offset + 4, true);
    const chunkStart = offset + 8;

    if (chunkId === 'fmt ') {
      if (chunkSize < 16 || chunkStart + 16 > bytes.byteLength) {
        throw new Error('Invalid or truncated WAV fmt chunk');
      }
      let audioFmt = view.getUint16(chunkStart, true);
      channels = view.getUint16(chunkStart + 2, true);
      sampleRate = view.getUint32(chunkStart + 4, true);
      bitDepth = view.getUint16(chunkStart + 14, true);

      if (audioFmt === WAVE_FORMAT_EXTENSIBLE) {
        if (chunkSize < 40 || chunkStart + 40 > bytes.byteLength) {
          throw new Error('Truncated WAVE_FORMAT_EXTENSIBLE fmt chunk');
        }
        const subTag = view.getUint32(chunkStart + 24, true);
        for (let i = 0; i < 12; i++) {
          if (bytes[chunkStart + 28 + i] !== GUID_TAIL[i]) {
            throw new Error('Unsupported WAVE_FORMAT_EXTENSIBLE SubFormat GUID');
          }
        }
        audioFmt = subTag;
      }

      if (audioFmt === WAVE_FORMAT_PCM) {
        sampleFormat = 'pcm';
        if (![8, 16, 24, 32].includes(bitDepth)) {
          throw new Error(`Unsupported PCM bit depth: ${bitDepth}-bit`);
        }
      } else if (audioFmt === WAVE_FORMAT_IEEE_FLOAT) {
        sampleFormat = 'float';
        if (![32, 64].includes(bitDepth)) {
          throw new Error(`Unsupported IEEE Float bit depth: ${bitDepth}-bit`);
        }
      } else {
        throw new Error(`Unsupported WAV format tag: ${audioFmt}`);
      }

      if (channels <= 0 || channels > 64 || sampleRate < 8000 || sampleRate > 384000) {
        throw new Error(`Invalid WAV parameters (channels=${channels}, rate=${sampleRate})`);
      }
      fmtParsed = true;
    } else if (chunkId === 'data') {
      dataOffset = chunkStart;
      dataSize = Math.min(chunkSize, Math.max(0, bytes.byteLength - chunkStart));
      dataFound = true;
      if (fmtParsed) break;
    }

    const next = chunkStart + chunkSize + (chunkSize & 1);
    if (next < chunkStart || next > bytes.byteLength) break;
    offset = next;
  }

  if (!fmtParsed || !dataFound) {
    throw new Error('WAV missing required fmt or data chunk');
  }

  const sampWidth = bitDepth / 8;
  const frameBytes = channels * sampWidth;
  const nFrames = Math.floor(dataSize / frameBytes);
  if (nFrames <= 0) {
    throw new Error('WAV file contains zero audio frames');
  }
  const mono = new Float32Array(nFrames);
  const invCh = 1.0 / channels;

  if (sampleFormat === 'pcm') {
    if (bitDepth === 16) {
      const scale = (1.0 / 32768.0) * invCh;
      let pos = dataOffset;
      for (let f = 0; f < nFrames; f++) {
        let sum = 0;
        for (let c = 0; c < channels; c++) {
          sum += view.getInt16(pos, true);
          pos += 2;
        }
        mono[f] = sum * scale;
      }
    } else if (bitDepth === 24) {
      const scale = (1.0 / 8388608.0) * invCh;
      let pos = dataOffset;
      for (let f = 0; f < nFrames; f++) {
        let sum = 0;
        for (let c = 0; c < channels; c++) {
          let val = bytes[pos] | (bytes[pos + 1] << 8) | (bytes[pos + 2] << 16);
          if (val & 0x800000) val -= 0x1000000;
          sum += val;
          pos += 3;
        }
        mono[f] = sum * scale;
      }
    } else if (bitDepth === 32) {
      const scale = (1.0 / 2147483648.0) * invCh;
      let pos = dataOffset;
      for (let f = 0; f < nFrames; f++) {
        let sum = 0;
        for (let c = 0; c < channels; c++) {
          sum += view.getInt32(pos, true);
          pos += 4;
        }
        mono[f] = sum * scale;
      }
    } else {
      // 8-bit unsigned PCM
      const scale = (1.0 / 128.0) * invCh;
      let pos = dataOffset;
      for (let f = 0; f < nFrames; f++) {
        let sum = 0;
        for (let c = 0; c < channels; c++) {
          sum += bytes[pos++] - 128;
        }
        mono[f] = sum * scale;
      }
    }
  } else if (bitDepth === 32) {
    let pos = dataOffset;
    for (let f = 0; f < nFrames; f++) {
      let sum = 0;
      for (let c = 0; c < channels; c++) {
        const v = view.getFloat32(pos, true);
        if (Number.isFinite(v)) sum += v;
        pos += 4;
      }
      mono[f] = sum * invCh;
    }
  } else {
    // 64-bit IEEE float
    let pos = dataOffset;
    for (let f = 0; f < nFrames; f++) {
      let sum = 0;
      for (let c = 0; c < channels; c++) {
        const v = view.getFloat64(pos, true);
        if (Number.isFinite(v)) sum += v;
        pos += 8;
      }
      mono[f] = sum * invCh;
    }
  }

  return {
    mono,
    sampleRate,
    bitDepth,
    channels,
    sampleFormat,
    duration: nFrames / sampleRate,
  };
}

/**
 * Linear resampler matching dsp_resample_linear_f64.
 */
export function resampleMonoLinear(src, srcRate, dstRate) {
  if (!src || src.length === 0 || srcRate === dstRate) {
    return src;
  }
  const step = srcRate / dstRate;
  const outLen = Math.max(1, Math.round(src.length / step));
  const out = new Float32Array(outLen);
  const last = src.length - 1;
  let pos = 0.0;
  for (let i = 0; i < outLen; i++) {
    const i0 = Math.floor(pos);
    if (i0 >= last) {
      out[i] = src[last];
    } else {
      const frac = pos - i0;
      out[i] = src[i0] * (1.0 - frac) + src[i0 + 1] * frac;
    }
    pos += step;
  }
  return out;
}

/**
 * Extract dual-layer Peak + RMS bins for the arrange waveform view.
 */
export function extractWaveformBins(mono, numBins = 1200) {
  const n = mono ? mono.length : 0;
  const bins = Math.max(1, numBins | 0);
  const peaks = new Float32Array(bins);
  const rms = new Float32Array(bins);
  if (n === 0) return { peaks, rms };

  const step = n / bins;
  for (let b = 0; b < bins; b++) {
    const start = Math.floor(b * step);
    const end = Math.min(n, Math.max(start + 1, Math.floor((b + 1) * step)));
    let pk = 0.0;
    let sumSq = 0.0;
    for (let i = start; i < end; i++) {
      const s = mono[i];
      const a = s >= 0 ? s : -s;
      if (a > pk) pk = a;
      sumSq += s * s;
    }
    const count = end - start;
    peaks[b] = Math.min(1.0, pk);
    rms[b] = Math.min(1.0, Math.sqrt(sumSq / count));
  }
  return { peaks, rms };
}

/**
 * Build a complete RIFF/WAVE ArrayBuffer from packed audio byte chunks.
 * Writes format tag 3 + fact chunk for 32-bit IEEE float, or standard PCM header
 * for 16/24/32-bit signed integer PCM.
 */
export function assembleWavArrayBuffer(chunks, { channels = 2, sampleRate = 48000, bitDepth = 16, isFloat = false }) {
  let dataSize = 0;
  for (const c of chunks) dataSize += c.byteLength;
  const pad = dataSize & 1;
  const sampWidth = isFloat ? 4 : bitDepth / 8;
  const frameBytes = channels * sampWidth;
  const nFrames = Math.floor(dataSize / frameBytes);
  const byteRate = sampleRate * frameBytes;

  const headerSize = isFloat ? 58 : 44;
  const totalSize = headerSize + dataSize + pad;
  const outBuf = new ArrayBuffer(totalSize);
  const view = new DataView(outBuf);
  const outBytes = new Uint8Array(outBuf);

  const writeStr = (off, str) => {
    for (let i = 0; i < str.length; i++) {
      view.setUint8(off + i, str.charCodeAt(i));
    }
  };

  if (isFloat) {
    // 4 ("WAVE") + 26 (fmt 18B + hdr) + 12 (fact) + 8 (data hdr) + data + pad
    const riffSize = 4 + 26 + 12 + 8 + dataSize + pad;
    writeStr(0, 'RIFF');
    view.setUint32(4, riffSize, true);
    writeStr(8, 'WAVE');
    writeStr(12, 'fmt ');
    view.setUint32(16, 18, true);
    view.setUint16(20, WAVE_FORMAT_IEEE_FLOAT, true);
    view.setUint16(22, channels, true);
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, byteRate, true);
    view.setUint16(32, frameBytes, true);
    view.setUint16(34, 32, true);
    view.setUint16(36, 0, true);
    writeStr(38, 'fact');
    view.setUint32(42, 4, true);
    view.setUint32(46, nFrames, true);
    writeStr(50, 'data');
    view.setUint32(54, dataSize, true);
  } else {
    const riffSize = 36 + dataSize + pad;
    writeStr(0, 'RIFF');
    view.setUint32(4, riffSize, true);
    writeStr(8, 'WAVE');
    writeStr(12, 'fmt ');
    view.setUint32(16, 16, true);
    view.setUint16(20, WAVE_FORMAT_PCM, true);
    view.setUint16(22, channels, true);
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, byteRate, true);
    view.setUint16(32, frameBytes, true);
    view.setUint16(34, bitDepth, true);
    writeStr(36, 'data');
    view.setUint32(40, dataSize, true);
  }

  let writeOff = headerSize;
  for (const c of chunks) {
    outBytes.set(c, writeOff);
    writeOff += c.byteLength;
  }
  return outBuf;
}

export function formatAudioMeta(sampleRate, bitDepth, channels, sampleFormat = 'pcm') {
  const srKhz =
    sampleRate % 1000 === 0
      ? `${(sampleRate / 1000).toFixed(0)} kHz`
      : `${(sampleRate / 1000).toFixed(1)} kHz`;
  const bdStr = sampleFormat === 'float' ? `${bitDepth}-bit Float` : `${bitDepth}-bit`;
  const chStr = channels === 1 ? 'Mono' : channels === 2 ? 'Stereo' : `${channels}ch`;
  return `${srKhz} · ${bdStr} · ${chStr}`;
}
