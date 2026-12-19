/**
 * HiDPI Canvas 4-Track Peak + RMS Waveform Arrange View
 * Matches Mini-DAW desktop WaveformTimeline:
 *  - Dynamic time ruler + vertical grid
 *  - Color-coded 4 track lanes (CH 1..4) with Peak outer fill + bright RMS inner core
 *  - Mute / Solo region dimming
 *  - Click & drag playhead scrubbing + mint-white playhead needle
 *  - Mouse-wheel horizontal zoom (1x..50x) + vertical amplitude zoom (0.5x..4.0x)
 *  - Drag-and-drop audio files onto any specific track lane
 */

export const TRACK_ACCENTS = ['#4da3ff', '#48d18a', '#f5c542', '#a375ff'];
const TRACK_FILL_RMS = ['#8ac5ff', '#80ebb4', '#ffe184', '#c9adff'];
const HEADER_W = 58;
const RULER_H = 22;

function lightenHex(hex, mix = 0.42) {
  const m = /^#([0-9a-f]{6})$/i.exec((hex || '').trim());
  if (!m) return '#8ac5ff';
  const n = parseInt(m[1], 16);
  const r = Math.min(255, Math.round(((n >> 16) & 255) + (255 - ((n >> 16) & 255)) * mix));
  const g = Math.min(255, Math.round(((n >> 8) & 255) + (255 - ((n >> 8) & 255)) * mix));
  const b = Math.min(255, Math.round((n & 255) + (255 - (n & 255)) * mix));
  return `#${((1 << 24) | (r << 16) | (g << 8) | b).toString(16).slice(1)}`;
}

export function formatTimecode(seconds) {
  const s = Math.max(0, Math.floor(seconds || 0));
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `${String(m).padStart(2, '0')}:${String(rem).padStart(2, '0')}`;
}

function formatRulerTime(seconds, stepSec) {
  const s = Math.max(0, seconds);
  const m = Math.floor(s / 60);
  const rem = s - m * 60;
  if (stepSec < 0.1) return `${String(m).padStart(2, '0')}:${rem.toFixed(2).padStart(5, '0')}`;
  if (stepSec < 1.0) return `${String(m).padStart(2, '0')}:${rem.toFixed(1).padStart(4, '0')}`;
  return formatTimecode(s);
}

function chooseRulerStep(visibleSec, plotWidth) {
  const candidates = [0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60];
  const minPx = 68;
  for (const step of candidates) {
    if ((step / Math.max(visibleSec, 0.001)) * plotWidth >= minPx) return step;
  }
  return 60;
}

export class WaveformTimeline {
  constructor(canvas, wrapEl, scrollInput, { onSeek, onDropFile, onZoomChange }) {
    this.canvas = canvas;
    this.wrapEl = wrapEl;
    this.scrollInput = scrollInput;
    this.ctx = canvas.getContext('2d');
    this.onSeek = onSeek || (() => {});
    this.onDropFile = onDropFile || (() => {});
    this.onZoomChange = onZoomChange || (() => {});

    this.tracks = [null, null, null, null];
    this.trackNames = ['CH 1', 'CH 2', 'CH 3', 'CH 4'];
    this.trackAccents = [...TRACK_ACCENTS];
    this.trackRmsColors = [...TRACK_FILL_RMS];
    this.channelFlags = [
      { mute: false, solo: false },
      { mute: false, solo: false },
      { mute: false, solo: false },
      { mute: false, solo: false },
    ];
    this.sessionDuration = 16.0;
    this.playheadSec = 0.0;
    this.hZoom = 1.0;
    this.vZoom = 1.0;
    this.viewStartSec = 0.0;
    this.hoverTrack = -1;
    this.scrubbing = false;
    this._lastSeekEmitMs = 0;
    this._pendingSeekSec = null;
    this._seekFlushTimer = null;
    this._pxPeakBuf = new Float32Array(0);
    this._pxRmsBuf = new Float32Array(0);
    this._themeColors = null;

    this.refreshTheme(false);
    this._bindEvents();
    this.resize();
    window.addEventListener('resize', () => this.resize());
  }

  setTrackName(ch, name) {
    if (ch < 0 || ch >= 4) return;
    const clean = (name || '').trim();
    const defFull = `channel ${ch + 1}`;
    this.trackNames[ch] = !clean || clean.toLowerCase() === defFull ? `CH ${ch + 1}` : clean;
    this.render();
  }

  setTrackColor(ch, hexColor) {
    if (ch < 0 || ch >= 4 || !/^#[0-9a-f]{6}$/i.test((hexColor || '').trim())) return;
    this.trackAccents[ch] = hexColor.toLowerCase();
    this.trackRmsColors[ch] = lightenHex(hexColor, 0.42);
    this.render();
  }

  refreshTheme(redraw = true) {
    const styles = getComputedStyle(document.documentElement);
    const get = (name, fallback) => styles.getPropertyValue(name).trim() || fallback;
    this._themeColors = {
      canvasBg: get('--tl-canvas-bg', '#0e1822'),
      rulerBg: get('--tl-ruler-bg', '#162534'),
      rulerBorder: get('--tl-ruler-border', '#2e4963'),
      laneEven: get('--tl-lane-even', '#0f1a25'),
      laneOdd: get('--tl-lane-odd', '#121f2d'),
      hdrBg: get('--tl-track-hdr-bg', '#192a3b'),
      hdrBorder: get('--tl-track-hdr-border', '#263d54'),
      grid: get('--tl-grid', '#172838'),
      muted: get('--text-muted', '#9cb8d1'),
      text: get('--text-primary', '#f0f6fc'),
    };
    if (redraw) this.render();
  }

  _emitSeekThrottled(sec, immediate = false) {
    const now = performance.now();
    if (immediate || now - this._lastSeekEmitMs >= 40) {
      if (this._seekFlushTimer !== null) {
        clearTimeout(this._seekFlushTimer);
        this._seekFlushTimer = null;
      }
      this._pendingSeekSec = null;
      this._lastSeekEmitMs = now;
      this.onSeek(sec);
      return;
    }
    this._pendingSeekSec = sec;
    if (this._seekFlushTimer === null) {
      const waitMs = Math.max(8, 40 - (now - this._lastSeekEmitMs));
      this._seekFlushTimer = setTimeout(() => {
        this._seekFlushTimer = null;
        if (this._pendingSeekSec !== null) {
          const target = this._pendingSeekSec;
          this._pendingSeekSec = null;
          this._lastSeekEmitMs = performance.now();
          this.onSeek(target);
        }
      }, waitMs);
    }
  }

  resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const rect = this.wrapEl.getBoundingClientRect();
    const w = Math.max(300, Math.floor(rect.width));
    const h = Math.max(160, Math.floor(rect.height));
    this.cssWidth = w;
    this.cssHeight = h;
    this.canvas.width = Math.floor(w * dpr);
    this.canvas.height = Math.floor(h * dpr);
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.render();
  }

  setTracks(trackMetaList, sessionDuration) {
    this.tracks = trackMetaList;
    this.sessionDuration = Math.max(1.0, sessionDuration || 16.0);
    this._clampView();
    this.render();
  }

  setChannelFlags(flags) {
    this.channelFlags = flags;
    this.render();
  }

  setPlayhead(sec, autoFollow = true) {
    this.playheadSec = Math.max(0, Math.min(this.sessionDuration, sec || 0));
    if (autoFollow && this.hZoom > 1.0) {
      const vis = this.visibleDuration();
      if (this.playheadSec > this.viewStartSec + vis * 0.92 || this.playheadSec < this.viewStartSec) {
        this.viewStartSec = Math.max(0, this.playheadSec - vis * 0.15);
        this._clampView();
      }
    }
    this.render();
  }

  visibleDuration() {
    return this.sessionDuration / Math.max(1.0, this.hZoom);
  }

  setHZoom(z, anchorSec = null) {
    const prevVis = this.visibleDuration();
    const nextZ = Math.max(1.0, Math.min(50.0, z));
    const anchor = anchorSec !== null ? anchorSec : this.viewStartSec + prevVis * 0.5;
    const anchorFrac = prevVis > 0 ? (anchor - this.viewStartSec) / prevVis : 0.5;
    this.hZoom = nextZ;
    const nextVis = this.visibleDuration();
    this.viewStartSec = anchor - anchorFrac * nextVis;
    this._clampView();
    this.onZoomChange({ hZoom: this.hZoom, vZoom: this.vZoom });
    this.render();
  }

  setVZoom(z) {
    this.vZoom = Math.max(0.5, Math.min(4.0, z));
    this.onZoomChange({ hZoom: this.hZoom, vZoom: this.vZoom });
    this.render();
  }

  _clampView() {
    const maxStart = Math.max(0, this.sessionDuration - this.visibleDuration());
    this.viewStartSec = Math.max(0, Math.min(maxStart, this.viewStartSec));
    if (this.scrollInput) {
      this.scrollInput.disabled = maxStart <= 0.0001;
      this.scrollInput.value = maxStart > 0 ? String(Math.round((this.viewStartSec / maxStart) * 1000)) : '0';
    }
  }

  _xToSec(clientX) {
    const rect = this.canvas.getBoundingClientRect();
    const x = clientX - rect.left;
    const plotW = Math.max(1, this.cssWidth - HEADER_W);
    const frac = Math.max(0, Math.min(1, (x - HEADER_W) / plotW));
    return this.viewStartSec + frac * this.visibleDuration();
  }

  _yToTrack(clientY) {
    const rect = this.canvas.getBoundingClientRect();
    const y = clientY - rect.top - RULER_H;
    const laneH = (this.cssHeight - RULER_H) / 4;
    if (y < 0 || laneH <= 0) return 0;
    return Math.max(0, Math.min(3, Math.floor(y / laneH)));
  }

  _bindEvents() {
    this.canvas.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      this.scrubbing = true;
      this.canvas.setPointerCapture(e.pointerId);
      const sec = this._xToSec(e.clientX);
      this.playheadSec = sec;
      this._emitSeekThrottled(sec, true);
      this.render();
    });

    this.canvas.addEventListener('pointermove', (e) => {
      if (!this.scrubbing) return;
      const sec = this._xToSec(e.clientX);
      this.playheadSec = sec;
      this._emitSeekThrottled(sec, false);
      this.render();
    });

    const endScrub = (e) => {
      if (!this.scrubbing) return;
      this.scrubbing = false;
      if (this._pendingSeekSec !== null) {
        this._emitSeekThrottled(this._pendingSeekSec, true);
      }
      try {
        this.canvas.releasePointerCapture(e.pointerId);
      } catch {
        // ignore
      }
    };
    this.canvas.addEventListener('pointerup', endScrub);
    this.canvas.addEventListener('pointercancel', endScrub);

    this.canvas.addEventListener(
      'wheel',
      (e) => {
        e.preventDefault();
        if (Math.abs(e.deltaX) > Math.abs(e.deltaY) && this.hZoom > 1.0) {
          const shift = (e.deltaX / Math.max(1, this.cssWidth - HEADER_W)) * this.visibleDuration();
          this.viewStartSec += shift;
          this._clampView();
          this.render();
        } else {
          const factor = e.deltaY < 0 ? 1.25 : 0.8;
          this.setHZoom(this.hZoom * factor, this._xToSec(e.clientX));
        }
      },
      { passive: false }
    );

    if (this.scrollInput) {
      this.scrollInput.addEventListener('input', () => {
        const maxStart = Math.max(0, this.sessionDuration - this.visibleDuration());
        this.viewStartSec = (Number(this.scrollInput.value) / 1000) * maxStart;
        this.render();
      });
    }

    // Drag & drop onto specific track lane
    this.wrapEl.addEventListener('dragover', (e) => {
      e.preventDefault();
      this.wrapEl.classList.add('drag-over');
      const tr = this._yToTrack(e.clientY);
      if (tr !== this.hoverTrack) {
        this.hoverTrack = tr;
        this.render();
      }
    });

    this.wrapEl.addEventListener('dragleave', () => {
      this.wrapEl.classList.remove('drag-over');
      this.hoverTrack = -1;
      this.render();
    });

    this.wrapEl.addEventListener('drop', (e) => {
      e.preventDefault();
      this.wrapEl.classList.remove('drag-over');
      const tr = this._yToTrack(e.clientY);
      this.hoverTrack = -1;
      this.render();
      const file = e.dataTransfer?.files?.[0];
      if (file) {
        this.onDropFile(tr, file);
      }
    });
  }

  render() {
    const ctx = this.ctx;
    const W = this.cssWidth;
    const H = this.cssHeight;
    if (!W || !H) return;

    const plotX = HEADER_W;
    const plotW = Math.max(1, W - plotX);
    const lanesH = H - RULER_H;
    const laneH = lanesH / 4;
    const visSec = this.visibleDuration();
    const startSec = this.viewStartSec;

    const tc = this._themeColors;
    const cCanvasBg = tc.canvasBg;
    const cRulerBg = tc.rulerBg;
    const cRulerBorder = tc.rulerBorder;
    const cLaneEven = tc.laneEven;
    const cLaneOdd = tc.laneOdd;
    const cHdrBg = tc.hdrBg;
    const cHdrBorder = tc.hdrBorder;
    const cGrid = tc.grid;
    const cMuted = tc.muted;
    const cText = tc.text;

    // Background
    ctx.fillStyle = cCanvasBg;
    ctx.fillRect(0, 0, W, H);

    // Top time ruler
    ctx.fillStyle = cRulerBg;
    ctx.fillRect(0, 0, W, RULER_H);
    ctx.strokeStyle = cRulerBorder;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(0, RULER_H - 0.5);
    ctx.lineTo(W, RULER_H - 0.5);
    ctx.stroke();

    // Grid & ruler ticks
    const step = chooseRulerStep(visSec, plotW);
    const firstTick = Math.ceil(startSec / step) * step;
    ctx.font = '600 10px "SF Mono", Menlo, Monaco, monospace';
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'left';

    for (let t = firstTick; t <= startSec + visSec + 1e-6; t += step) {
      const x = plotX + ((t - startSec) / visSec) * plotW;
      ctx.strokeStyle = cGrid;
      ctx.beginPath();
      ctx.moveTo(Math.round(x) + 0.5, RULER_H);
      ctx.lineTo(Math.round(x) + 0.5, H);
      ctx.stroke();

      ctx.strokeStyle = cRulerBorder;
      ctx.beginPath();
      ctx.moveTo(Math.round(x) + 0.5, RULER_H - 6);
      ctx.lineTo(Math.round(x) + 0.5, RULER_H);
      ctx.stroke();

      ctx.fillStyle = cMuted;
      ctx.fillText(formatRulerTime(t, step), x + 4, RULER_H * 0.5);
    }

    const anySolo = this.channelFlags.some((f) => f.solo);

    // 4 Track lanes
    for (let ch = 0; ch < 4; ch++) {
      const y0 = RULER_H + ch * laneH;
      const accent = this.trackAccents[ch] || TRACK_ACCENTS[ch];
      const rmsColor = this.trackRmsColors[ch] || TRACK_FILL_RMS[ch];
      const tr = this.tracks[ch];
      const flag = this.channelFlags[ch] || { mute: false, solo: false };
      const dimmed = flag.mute || (anySolo && !flag.solo);

      // Lane background
      ctx.fillStyle = ch % 2 === 0 ? cLaneEven : cLaneOdd;
      ctx.fillRect(plotX, y0, plotW, laneH);

      if (this.hoverTrack === ch) {
        ctx.fillStyle = 'rgba(77, 163, 255, 0.14)';
        ctx.fillRect(plotX, y0, plotW, laneH);
      }

      // Left track header badge
      ctx.fillStyle = cHdrBg;
      ctx.fillRect(0, y0, HEADER_W, laneH);
      ctx.fillStyle = accent;
      ctx.fillRect(0, y0, 3, laneH);

      ctx.fillStyle = dimmed ? cMuted : cText;
      ctx.font = '700 10.5px -apple-system, BlinkMacSystemFont, sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      const rawLabel = this.trackNames[ch] || `CH ${ch + 1}`;
      const displayLabel = rawLabel.length > 7 ? `${rawLabel.slice(0, 6)}…` : rawLabel;
      ctx.fillText(displayLabel, HEADER_W * 0.5 + 1, y0 + laneH * 0.5);

      // Lane divider
      ctx.strokeStyle = cHdrBorder;
      ctx.beginPath();
      ctx.moveTo(0, Math.round(y0 + laneH) - 0.5);
      ctx.lineTo(W, Math.round(y0 + laneH) - 0.5);
      ctx.stroke();

      // Centerline
      const cy = y0 + laneH * 0.55;
      ctx.strokeStyle = 'rgba(255,255,255,0.06)';
      ctx.beginPath();
      ctx.moveTo(plotX, cy);
      ctx.lineTo(W, cy);
      ctx.stroke();

      if (tr && tr.peaks && tr.duration > 0) {
        const clipStartX = plotX + ((0 - startSec) / visSec) * plotW;
        const clipEndX = plotX + ((tr.duration - startSec) / visSec) * plotW;
        const drawX0 = Math.max(plotX, clipStartX);
        const drawX1 = Math.min(W, clipEndX);

        if (drawX1 > drawX0) {
          ctx.save();
          ctx.globalAlpha = dimmed ? 0.34 : 1.0;

          // Clip container box
          ctx.fillStyle = `${accent}1a`;
          ctx.strokeStyle = `${accent}78`;
          ctx.lineWidth = 1;
          ctx.fillRect(drawX0, y0 + 2, drawX1 - drawX0, laneH - 4);
          ctx.strokeRect(drawX0 + 0.5, y0 + 2.5, drawX1 - drawX0 - 1, laneH - 5);

          // Waveform Peak + RMS dual layer (peak-preserving max across bins per pixel)
          const halfAmp = (laneH - 18) * 0.48;
          const bins = tr.peaks.length;
          const pxStart = Math.floor(drawX0);
          const pxEnd = Math.ceil(drawX1);
          const pxCount = pxEnd - pxStart + 1;
          if (this._pxPeakBuf.length < pxCount) {
            this._pxPeakBuf = new Float32Array(pxCount);
            this._pxRmsBuf = new Float32Array(pxCount);
          }
          const peakAmps = this._pxPeakBuf;
          const rmsAmps = this._pxRmsBuf;
          const invDurBins = bins / tr.duration;
          const secPerPx = visSec / plotW;
          const vZoom = this.vZoom;

          for (let i = 0; i < pxCount; i++) {
            const px = pxStart + i;
            const t0 = startSec + (px - plotX) * secPerPx;
            const t1 = t0 + secPerPx;
            let b0 = Math.floor(t0 * invDurBins);
            let b1 = Math.ceil(t1 * invDurBins);
            if (b0 < 0) b0 = 0;
            else if (b0 >= bins) b0 = bins - 1;
            if (b1 <= b0) b1 = b0 + 1;
            if (b1 > bins) b1 = bins;

            let pkMax = tr.peaks[b0];
            let rmsMax = tr.rms[b0];
            for (let b = b0 + 1; b < b1; b++) {
              if (tr.peaks[b] > pkMax) pkMax = tr.peaks[b];
              if (tr.rms[b] > rmsMax) rmsMax = tr.rms[b];
            }
            peakAmps[i] = Math.min(1.0, pkMax * vZoom) * halfAmp;
            rmsAmps[i] = Math.min(1.0, rmsMax * vZoom) * halfAmp;
          }

          // Outer Peak polygon
          ctx.fillStyle = `${accent}9e`;
          ctx.beginPath();
          for (let i = 0; i < pxCount; i++) {
            const px = pxStart + i;
            if (i === 0) ctx.moveTo(px, cy - peakAmps[i]);
            else ctx.lineTo(px, cy - peakAmps[i]);
          }
          for (let i = pxCount - 1; i >= 0; i--) {
            ctx.lineTo(pxStart + i, cy + peakAmps[i]);
          }
          ctx.closePath();
          ctx.fill();

          // Inner RMS core
          ctx.fillStyle = rmsColor;
          ctx.beginPath();
          for (let i = 0; i < pxCount; i++) {
            const px = pxStart + i;
            if (i === 0) ctx.moveTo(px, cy - rmsAmps[i]);
            else ctx.lineTo(px, cy - rmsAmps[i]);
          }
          for (let i = pxCount - 1; i >= 0; i--) {
            ctx.lineTo(pxStart + i, cy + rmsAmps[i]);
          }
          ctx.closePath();
          ctx.fill();

          // Clip title top-left
          ctx.fillStyle = cText;
          ctx.font = '700 10px -apple-system, BlinkMacSystemFont, sans-serif';
          ctx.textAlign = 'left';
          ctx.textBaseline = 'top';
          ctx.fillText(tr.name, drawX0 + 6, y0 + 4);

          ctx.restore();
        }
      } else {
        ctx.fillStyle = 'rgba(156, 184, 209, 0.35)';
        ctx.font = '500 10px -apple-system, BlinkMacSystemFont, sans-serif';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText('Drop .wav / .mp3 / .ogg here', plotX + plotW * 0.5, y0 + laneH * 0.5);
      }
    }

    // Header right border
    ctx.strokeStyle = cHdrBorder;
    ctx.beginPath();
    ctx.moveTo(HEADER_W - 0.5, 0);
    ctx.lineTo(HEADER_W - 0.5, H);
    ctx.stroke();

    // Playhead needle & triangle marker
    if (this.playheadSec >= startSec && this.playheadSec <= startSec + visSec) {
      const px = plotX + ((this.playheadSec - startSec) / visSec) * plotW;
      ctx.strokeStyle = '#d4fff0';
      ctx.lineWidth = 1.6;
      ctx.beginPath();
      ctx.moveTo(px, RULER_H - 1);
      ctx.lineTo(px, H);
      ctx.stroke();

      ctx.fillStyle = '#48d18a';
      ctx.beginPath();
      ctx.moveTo(px - 5, RULER_H - 11);
      ctx.lineTo(px + 5, RULER_H - 11);
      ctx.lineTo(px, RULER_H - 1);
      ctx.closePath();
      ctx.fill();
    }
  }
}
