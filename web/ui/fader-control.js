/**
 * Custom HiDPI DAW Console Fader + Dynamically Aligned dB Scale
 * Mirrors Mini-DAW DawFader & _FaderScaleTicks:
 *  - Range: +6.0 dB down to -60.0 dB (-∞ silence)
 *  - Nonlinear DAW taper so 0.0 dB unity sits comfortably near the upper quarter
 *  - Sculpted 3D metallic hardware cap (Studio Dark) or clean flat cap (Classic Blue)
 *  - Double-click resets to 0.0 dB Unity; mouse-wheel nudges smoothly
 */

export const MIN_FADER_DB = -60.0;
export const MAX_FADER_DB = 6.0;

export function dbToLinear(db) {
  if (db <= MIN_FADER_DB) return 0.0;
  return Math.pow(10.0, db / 20.0);
}

export function formatFaderDb(db) {
  if (db <= MIN_FADER_DB + 0.05) return '-∞ dB';
  if (Math.abs(db) < 0.05) return '0.0 dB';
  return db > 0 ? `+${db.toFixed(1)} dB` : `${db.toFixed(1)} dB`;
}

// Piece-wise studio console taper: +6..0 dB (top 18%), 0..-24 dB (middle 50%), -24..-60 dB (bottom 32%)
function dbToPos(db) {
  if (db <= MIN_FADER_DB) return 0.0;
  if (db >= MAX_FADER_DB) return 1.0;
  if (db >= 0.0) {
    return 0.82 + (db / 6.0) * 0.18;
  }
  if (db >= -24.0) {
    return 0.32 + ((db + 24.0) / 24.0) * 0.50;
  }
  return ((db + 60.0) / 36.0) * 0.32;
}

function posToDb(pos) {
  const p = Math.max(0.0, Math.min(1.0, pos));
  if (p >= 0.82) {
    return ((p - 0.82) / 0.18) * 6.0;
  }
  if (p >= 0.32) {
    return -24.0 + ((p - 0.32) / 0.50) * 24.0;
  }
  return -60.0 + (p / 0.32) * 36.0;
}

export class DawFaderCanvas {
  constructor(canvas, { initialDb = 0.0, accent = '#4da3ff', onChange }) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.db = initialDb;
    this.accent = accent;
    this.onChange = onChange || (() => {});
    this.dragging = false;
    this.cssW = 60;
    this.cssH = 170;

    this._bindEvents();
    this.resize();
  }

  resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const rect = this.canvas.getBoundingClientRect();
    const w = Math.max(56, Math.floor(rect.width || this.cssW));
    const h = Math.max(150, Math.floor(rect.height || this.cssH));
    this.cssW = w;
    this.cssH = h;
    this.canvas.width = Math.floor(w * dpr);
    this.canvas.height = Math.floor(h * dpr);
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.render();
  }

  setAccent(hexColor) {
    if (hexColor) {
      this.accent = hexColor;
      this.render();
    }
  }

  setDb(db, emit = false) {
    let clamped = Math.max(MIN_FADER_DB, Math.min(MAX_FADER_DB, db));
    // Gentle magnetic snap near 0.0 dB unity
    if (Math.abs(clamped) < 0.18) clamped = 0.0;
    this.db = clamped;
    this.render();
    if (emit) this.onChange(this.db);
  }

  _clientYToDb(clientY) {
    const rect = this.canvas.getBoundingClientRect();
    const pad = 16;
    const trackH = Math.max(20, this.cssH - pad * 2);
    const y = clientY - rect.top;
    const pos = 1.0 - (y - pad) / trackH;
    return posToDb(pos);
  }

  _bindEvents() {
    this.canvas.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      this.dragging = true;
      this.canvas.setPointerCapture(e.pointerId);
      this.setDb(this._clientYToDb(e.clientY), true);
    });

    this.canvas.addEventListener('pointermove', (e) => {
      if (!this.dragging) return;
      this.setDb(this._clientYToDb(e.clientY), true);
    });

    const stopDrag = (e) => {
      if (!this.dragging) return;
      this.dragging = false;
      try {
        this.canvas.releasePointerCapture(e.pointerId);
      } catch {
        // ignore
      }
    };
    this.canvas.addEventListener('pointerup', stopDrag);
    this.canvas.addEventListener('pointercancel', stopDrag);

    this.canvas.addEventListener('dblclick', () => {
      this.setDb(0.0, true);
    });

    this.canvas.addEventListener(
      'wheel',
      (e) => {
        e.preventDefault();
        const step = e.shiftKey ? 0.2 : 0.8;
        this.setDb(this.db + (e.deltaY < 0 ? step : -step), true);
      },
      { passive: false }
    );
  }

  render() {
    const ctx = this.ctx;
    const W = this.cssW;
    const H = this.cssH;
    const theme = document.documentElement.getAttribute('data-theme') || 'studio';
    const isClassic = theme === 'classic';

    const styles = getComputedStyle(document.documentElement);
    const mutedCol = styles.getPropertyValue('--text-muted').trim() || '#9cb8d1';
    const unityGold = styles.getPropertyValue('--unity-gold').trim() || '#ffd166';
    const wellCol = styles.getPropertyValue('--meter-bg').trim() || '#0e1924';
    const borderCol = styles.getPropertyValue('--border-subtle').trim() || '#38546e';

    ctx.clearRect(0, 0, W, H);

    const pad = 16;
    const trackH = Math.max(20, H - pad * 2);
    const slotX = 16;
    const slotW = 6;
    const tickX = 32;

    // Fader recessed slot
    ctx.fillStyle = wellCol;
    ctx.beginPath();
    ctx.roundRect(slotX - slotW / 2, pad, slotW, trackH, 3);
    ctx.fill();
    ctx.strokeStyle = borderCol;
    ctx.lineWidth = 1;
    ctx.stroke();

    // Accent fill below knob
    const norm = dbToPos(this.db);
    const knobY = pad + (1.0 - norm) * trackH;
    if (norm > 0.01) {
      ctx.fillStyle = `${this.accent}bb`;
      ctx.fillRect(slotX - 1.5, knobY, 3, pad + trackH - knobY);
    }

    // Aligned dB scale ticks to the right
    const ticks = [
      [6, '+6'],
      [0, '0'],
      [-6, '-6'],
      [-12, '-12'],
      [-18, '-18'],
      [-24, '-24'],
      [-36, '-36'],
      [-60, '-∞'],
    ];

    ctx.font = '600 8.5px "SF Mono", Menlo, Monaco, monospace';
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';

    for (const [val, label] of ticks) {
      const ty = pad + (1.0 - dbToPos(val)) * trackH;
      const isUnity = val === 0;
      ctx.strokeStyle = isUnity ? unityGold : borderCol;
      ctx.lineWidth = isUnity ? 1.5 : 1;
      ctx.beginPath();
      ctx.moveTo(tickX, Math.round(ty) + 0.5);
      ctx.lineTo(tickX + (isUnity ? 6 : 4), Math.round(ty) + 0.5);
      ctx.stroke();

      ctx.fillStyle = isUnity ? unityGold : mutedCol;
      ctx.fillText(label, tickX + 8, ty);
    }

    // Fader cap
    const capW = 24;
    const capH = 26;
    const capX = slotX - capW / 2;
    const capY = knobY - capH / 2;

    if (isClassic) {
      ctx.fillStyle = '#3f6282';
      ctx.fillRect(capX, capY, capW, capH);
      ctx.strokeStyle = '#7da6cc';
      ctx.lineWidth = 1;
      ctx.strokeRect(capX + 0.5, capY + 0.5, capW - 1, capH - 1);
      ctx.fillStyle = Math.abs(this.db) < 0.05 ? unityGold : '#f0f6fc';
      ctx.fillRect(capX + 2, knobY - 1, capW - 4, 2);
    } else {
      // Sculpted 3D metallic Studio Dark hardware fader cap
      ctx.save();
      ctx.shadowColor = 'rgba(0,0,0,0.55)';
      ctx.shadowBlur = 5;
      ctx.shadowOffsetY = 2;
      const g = ctx.createLinearGradient(0, capY, 0, capY + capH);
      g.addColorStop(0.0, '#728ea8');
      g.addColorStop(0.28, '#46617a');
      g.addColorStop(0.50, '#2a3d50');
      g.addColorStop(0.72, '#4c6985');
      g.addColorStop(1.0, '#273a4c');
      ctx.fillStyle = g;
      ctx.beginPath();
      ctx.roundRect(capX, capY, capW, capH, 3);
      ctx.fill();
      ctx.restore();

      ctx.strokeStyle = '#8db0cf';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.roundRect(capX + 0.5, capY + 0.5, capW - 1, capH - 1, 3);
      ctx.stroke();

      // Grip grooves
      ctx.strokeStyle = 'rgba(12, 22, 32, 0.55)';
      ctx.beginPath();
      ctx.moveTo(capX + 4, capY + 5.5);
      ctx.lineTo(capX + capW - 4, capY + 5.5);
      ctx.moveTo(capX + 4, capY + capH - 5.5);
      ctx.lineTo(capX + capW - 4, capY + capH - 5.5);
      ctx.stroke();

      // Center indicator stripe (gold at unity, crisp white otherwise)
      ctx.fillStyle = Math.abs(this.db) < 0.05 ? unityGold : '#f0f6fc';
      ctx.fillRect(capX + 2, knobY - 1, capW - 4, 2);
    }
  }
}
