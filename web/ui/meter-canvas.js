/**
 * HiDPI 60 FPS VU + Peak-Hold Canvas Meter (Mono Channel & Stereo Master L/R)
 * Mirrors Mini-DAW ChannelMeter & MeterScaleTicks:
 *  - ~300 ms VU attack/decay ballistics + peak-hold bar with 2.0 s hold & smooth fall
 *  - Smooth green -> yellow -> red gradient in Studio Dark, segmented LED in Classic Blue
 *  - Aligned dB scale ticks (0, -6, -12, -18, -24, -36, -48, -60)
 */

const MIN_DB = -60.0;
const MAX_DB = 0.0;

export function linearToDb(linear) {
  if (!linear || linear <= 1e-4) return -Infinity;
  return 20.0 * Math.log10(linear);
}

export function formatPeakDb(linear) {
  if (!linear || linear <= 1e-4) return '-∞ dB';
  const db = 20.0 * Math.log10(linear);
  if (db <= -60.0) return '-∞ dB';
  if (db >= 0.0) return db >= 0.05 ? `+${db.toFixed(1)} dB` : '0.0 dB';
  return `${db.toFixed(1)} dB`;
}

function dbToNorm(db) {
  if (!Number.isFinite(db) || db <= MIN_DB) return 0.0;
  if (db >= MAX_DB) return 1.0;
  return (db - MIN_DB) / (MAX_DB - MIN_DB);
}

export class LevelMeterCanvas {
  constructor(canvas, { stereo = false } = {}) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.stereo = stereo;
    this.nBars = stereo ? 2 : 1;

    this.vuNorm = new Float32Array(this.nBars);
    this.targetVuNorm = new Float32Array(this.nBars);
    this.peakNorm = new Float32Array(this.nBars);
    this.peakHoldUntil = new Float64Array(this.nBars);
    this._needsRender = true;
    this._barGrad = null;
    this._theme = {
      isClassic: false,
      bgWell: '#0e1924',
      borderCol: '#36536e',
      mutedCol: '#9cb8d1',
    };

    this.cssW = stereo ? 64 : 44;
    this.cssH = stereo ? 215 : 170;
    this.refreshTheme(false);
    this.resize();
  }

  refreshTheme(redraw = true) {
    const theme = document.documentElement.getAttribute('data-theme') || 'studio';
    const styles = getComputedStyle(document.documentElement);
    this._theme = {
      isClassic: theme === 'classic',
      bgWell: styles.getPropertyValue('--meter-bg').trim() || '#0e1924',
      borderCol: styles.getPropertyValue('--meter-border').trim() || '#36536e',
      mutedCol: styles.getPropertyValue('--text-muted').trim() || '#9cb8d1',
    };
    this._needsRender = true;
    if (redraw) this.render();
  }

  resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const rect = this.canvas.getBoundingClientRect();
    const w = Math.max(this.stereo ? 58 : 40, Math.floor(rect.width || this.cssW));
    const h = Math.max(150, Math.floor(rect.height || this.cssH));
    this.cssW = w;
    this.cssH = h;
    this.canvas.width = Math.floor(w * dpr);
    this.canvas.height = Math.floor(h * dpr);
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    // Prebuild Studio Dark vertical bar gradient once per resize
    const padTop = 8;
    const padBot = this.stereo ? 18 : 8;
    const barH = Math.max(40, h - padTop - padBot);
    const innerTop = padTop + 2;
    const innerH = barH - 4;
    const grad = this.ctx.createLinearGradient(0, innerTop + innerH, 0, innerTop);
    grad.addColorStop(0.0, '#1fa66a');
    grad.addColorStop(0.62, '#48d18a');
    grad.addColorStop(0.80, '#f5c542');
    grad.addColorStop(0.92, '#f27a30');
    grad.addColorStop(1.0, '#f24957');
    this._barGrad = grad;

    this._needsRender = true;
    this.render();
  }

  pushSamples(vuList, pkList, nowMs) {
    for (let i = 0; i < this.nBars; i++) {
      const vuDb = linearToDb(vuList[i] || 0);
      const pkDb = linearToDb(pkList[i] || 0);
      const nextTarget = dbToNorm(vuDb);
      if (nextTarget !== this.targetVuNorm[i]) {
        this.targetVuNorm[i] = nextTarget;
        this._needsRender = true;
      }
      const pkN = dbToNorm(pkDb);
      if (pkN >= this.peakNorm[i] && pkN > 0) {
        this.peakNorm[i] = pkN;
        this.peakHoldUntil[i] = nowMs + 1800;
        this._needsRender = true;
      }
    }
  }

  reset() {
    this.vuNorm.fill(0);
    this.targetVuNorm.fill(0);
    this.peakNorm.fill(0);
    this.peakHoldUntil.fill(0);
    this._needsRender = false;
    this.render();
  }

  tick(dtSec, nowMs) {
    let active = this._needsRender;
    for (let i = 0; i < this.nBars; i++) {
      if (this.vuNorm[i] > 0 || this.targetVuNorm[i] > 0 || this.peakNorm[i] > 0) {
        active = true;
        break;
      }
    }
    if (!active) return;

    // VU ballistics: snappy rise (~60 ms), ~300 ms fall
    const riseCoeff = 1.0 - Math.exp(-dtSec / 0.055);
    const fallCoeff = 1.0 - Math.exp(-dtSec / 0.24);
    let changed = this._needsRender;
    for (let i = 0; i < this.nBars; i++) {
      const target = this.targetVuNorm[i];
      const cur = this.vuNorm[i];
      let next = target > cur ? cur + (target - cur) * riseCoeff : cur + (target - cur) * fallCoeff;
      if (next < 0.002 && target === 0) next = 0;
      if (Math.abs(next - cur) > 1e-4 || (next === 0 && cur > 0)) {
        this.vuNorm[i] = next;
        changed = true;
      }

      if (nowMs > this.peakHoldUntil[i] && this.peakNorm[i] > 0) {
        this.peakNorm[i] = Math.max(0, this.peakNorm[i] - dtSec * 0.45);
        changed = true;
      }
    }
    this._needsRender = false;
    if (changed) {
      this.render();
    }
  }

  render() {
    const ctx = this.ctx;
    const W = this.cssW;
    const H = this.cssH;
    const { isClassic, bgWell, borderCol, mutedCol } = this._theme;

    ctx.clearRect(0, 0, W, H);

    const padTop = 8;
    const padBot = this.stereo ? 18 : 8;
    const barH = Math.max(40, H - padTop - padBot);
    const scaleW = 24;

    // dB scale ticks on the left
    const ticks = this.stereo
      ? [0, -3, -6, -9, -12, -18, -24, -30, -36, -42, -48, -54, -60]
      : [0, -6, -12, -18, -24, -36, -48, -60];

    ctx.font = '600 8.5px "SF Mono", Menlo, Monaco, monospace';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';

    for (const db of ticks) {
      const norm = dbToNorm(db);
      const y = padTop + (1.0 - norm) * barH;
      ctx.fillStyle = db >= -3 ? '#fc8181' : db >= -9 ? '#ffd166' : mutedCol;
      ctx.fillText(String(db), scaleW - 5, y);
      ctx.strokeStyle = borderCol;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(scaleW - 3, Math.round(y) + 0.5);
      ctx.lineTo(scaleW, Math.round(y) + 0.5);
      ctx.stroke();
    }

    const barAreaX = scaleW + 3;
    const barW = this.stereo ? 13 : 14;
    const barGap = 5;

    for (let b = 0; b < this.nBars; b++) {
      const bx = barAreaX + b * (barW + barGap);

      // Well background
      ctx.fillStyle = bgWell;
      ctx.fillRect(bx, padTop, barW, barH);
      ctx.strokeStyle = borderCol;
      ctx.lineWidth = 1;
      ctx.strokeRect(bx + 0.5, padTop + 0.5, barW - 1, barH - 1);

      const level = this.vuNorm[b];
      const innerX = bx + 2;
      const innerW = barW - 4;
      const innerTop = padTop + 2;
      const innerH = barH - 4;

      if (isClassic) {
        const segs = 24;
        const segGap = 1.5;
        const segH = (innerH - (segs - 1) * segGap) / segs;
        const litSegs = Math.round(level * segs);
        for (let s = 0; s < segs; s++) {
          const frac = (s + 1) / segs;
          const sy = innerTop + innerH - (s + 1) * segH - s * segGap;
          const on = s < litSegs;
          if (frac > 0.9) ctx.fillStyle = on ? '#f56565' : '#2d1c22';
          else if (frac > 0.78) ctx.fillStyle = on ? '#f6ad55' : '#2f291c';
          else if (frac > 0.68) ctx.fillStyle = on ? '#f6e05e' : '#2a2b1d';
          else ctx.fillStyle = on ? '#48d18a' : '#142926';
          ctx.fillRect(innerX, sy, innerW, segH);
        }
      } else {
        // Studio Dark smooth gradient bar (reusing cached resize-scoped gradient)
        if (level > 0.002 && this._barGrad) {
          const fillH = Math.max(1, level * innerH);
          ctx.fillStyle = this._barGrad;
          ctx.fillRect(innerX, innerTop + innerH - fillH, innerW, fillH);
        }
      }

      // Peak hold indicator line
      const pk = this.peakNorm[b];
      if (pk > 0.01) {
        const py = innerTop + innerH - pk * innerH;
        ctx.fillStyle = pk >= 0.96 ? '#ff6b78' : pk >= 0.8 ? '#ffd166' : '#a3f7cd';
        ctx.fillRect(innerX, Math.max(innerTop, py - 1), innerW, 2);
      }

      // L / R labels for Master Bus
      if (this.stereo) {
        ctx.fillStyle = mutedCol;
        ctx.font = '700 9px "SF Mono", Menlo, monospace';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'top';
        ctx.fillText(b === 0 ? 'L' : 'R', bx + barW * 0.5, padTop + barH + 4);
      }
    }
  }
}
