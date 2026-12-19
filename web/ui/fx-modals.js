/**
 * Floating FX & Master Limiter Parameter Dialogs
 * Exact parameter ranges, defaults, and labels matching:
 *   Compressor.py, Chorus.py, Tremolo.py, Delay.py, MasterLimiter.py
 */

export const FX_SPECS = {
  compressor: {
    title: 'Compressor',
    accent: '#fc8181',
    defaults: {
      thresholdDb: -18.0,
      ratio: 4.0,
      attackMs: 10.0,
      releaseMs: 100.0,
      makeupDb: 0.0,
    },
    params: [
      { key: 'thresholdDb', label: 'Threshold', min: -40, max: 0, step: 0.5, fmt: (v) => `${v.toFixed(1)} dB` },
      { key: 'ratio', label: 'Ratio', min: 1, max: 20, step: 0.2, fmt: (v) => `${v.toFixed(1)} : 1` },
      { key: 'attackMs', label: 'Attack', min: 1, max: 100, step: 1, fmt: (v) => `${v.toFixed(0)} ms` },
      { key: 'releaseMs', label: 'Release', min: 10, max: 500, step: 5, fmt: (v) => `${v.toFixed(0)} ms` },
      { key: 'makeupDb', label: 'Makeup Gain', min: 0, max: 24, step: 0.5, fmt: (v) => `+${v.toFixed(1)} dB` },
    ],
  },
  chorus: {
    title: 'Chorus',
    accent: '#6be0eb',
    defaults: {
      rate: 1.2,
      depthMs: 5.0,
      baseDelayMs: 15.0,
      mix: 0.5,
    },
    params: [
      { key: 'rate', label: 'LFO Rate', min: 0.1, max: 5.0, step: 0.05, fmt: (v) => `${v.toFixed(2)} Hz` },
      { key: 'depthMs', label: 'Mod Depth', min: 0.5, max: 15.0, step: 0.1, fmt: (v) => `${v.toFixed(1)} ms` },
      { key: 'baseDelayMs', label: 'Base Delay', min: 5.0, max: 35.0, step: 0.5, fmt: (v) => `${v.toFixed(1)} ms` },
      { key: 'mix', label: 'Dry / Wet Mix', min: 0.0, max: 1.0, step: 0.01, fmt: (v) => `${Math.round(v * 100)}%` },
    ],
  },
  tremolo: {
    title: 'Tremolo',
    accent: '#68d391',
    defaults: {
      rate: 4.0,
      depth: 0.6,
    },
    params: [
      { key: 'rate', label: 'LFO Rate', min: 0.1, max: 20.0, step: 0.1, fmt: (v) => `${v.toFixed(1)} Hz` },
      { key: 'depth', label: 'Modulation Depth', min: 0.0, max: 1.0, step: 0.01, fmt: (v) => `${Math.round(v * 100)}%` },
    ],
  },
  delay: {
    title: 'Delay',
    accent: '#63b3ed',
    defaults: {
      delayMs: 300.0,
      feedback: 0.4,
      mix: 0.4,
    },
    params: [
      { key: 'delayMs', label: 'Delay Time', min: 10, max: 1000, step: 5, fmt: (v) => `${v.toFixed(0)} ms` },
      { key: 'feedback', label: 'Feedback', min: 0.0, max: 0.85, step: 0.01, fmt: (v) => `${Math.round(v * 100)}%` },
      { key: 'mix', label: 'Dry / Wet Mix', min: 0.0, max: 1.0, step: 0.01, fmt: (v) => `${Math.round(v * 100)}%` },
    ],
  },
  limiter: {
    title: 'Master Bus Limiter',
    accent: '#48d18a',
    defaults: {
      ceilingDb: -0.3,
      releaseMs: 60.0,
    },
    params: [
      { key: 'ceilingDb', label: 'Brickwall Ceiling', min: -6.0, max: 0.0, step: 0.1, fmt: (v) => `${v.toFixed(1)} dBFS` },
      { key: 'releaseMs', label: 'Release', min: 10, max: 500, step: 5, fmt: (v) => `${v.toFixed(0)} ms` },
    ],
  },
};

export class FxModalController {
  constructor({ onParamChange }) {
    this.backdrop = document.getElementById('fxModalBackdrop');
    this.dialog = document.getElementById('fxModalDialog');
    this.titleEl = document.getElementById('fxModalTitle');
    this.bodyEl = document.getElementById('fxModalBody');
    this.btnReset = document.getElementById('fxModalReset');
    this.btnClose = document.getElementById('fxModalClose');
    this.btnDone = document.getElementById('fxModalDone');
    this.onParamChange = onParamChange;

    this.activeTarget = null; // { ch: number | 'master', fxKey: string, stateObj: object }

    this.btnClose.addEventListener('click', () => this.close());
    this.btnDone.addEventListener('click', () => this.close());
    this.backdrop.addEventListener('click', (e) => {
      if (e.target === this.backdrop) this.close();
    });

    this.btnReset.addEventListener('click', () => {
      if (!this.activeTarget) return;
      const spec = FX_SPECS[this.activeTarget.fxKey];
      const prev = { ...this.activeTarget.stateObj };
      Object.assign(this.activeTarget.stateObj, spec.defaults);
      this._renderSliders();
      this.onParamChange(this.activeTarget.ch, this.activeTarget.fxKey, this.activeTarget.stateObj, prev);
    });
  }

  open(ch, fxKey, stateObj) {
    const spec = FX_SPECS[fxKey];
    if (!spec) return;
    this.activeTarget = { ch, fxKey, stateObj };
    this.dialog.style.setProperty('--modal-accent', spec.accent);
    this.titleEl.textContent =
      ch === 'master' ? spec.title : `CH ${ch + 1} · ${spec.title}`;
    this._renderSliders();
    this.backdrop.classList.add('open');
  }

  close() {
    this.backdrop.classList.remove('open');
    this.activeTarget = null;
  }

  isOpen() {
    return this.backdrop.classList.contains('open');
  }

  syncFromState(ch, fxKey) {
    if (this.isOpen() && this.activeTarget && this.activeTarget.ch === ch && this.activeTarget.fxKey === fxKey) {
      this._renderSliders();
    }
  }

  _renderSliders() {
    const { ch, fxKey, stateObj } = this.activeTarget;
    const spec = FX_SPECS[fxKey];
    this.bodyEl.innerHTML = '';

    for (const p of spec.params) {
      const row = document.createElement('div');
      row.className = 'fx-param-row';

      const head = document.createElement('div');
      head.className = 'fx-param-head';
      const lbl = document.createElement('span');
      lbl.textContent = p.label;
      const valSpan = document.createElement('span');
      valSpan.className = 'fx-param-val mono';
      valSpan.textContent = p.fmt(stateObj[p.key]);
      head.append(lbl, valSpan);

      const slider = document.createElement('input');
      slider.type = 'range';
      slider.className = 'fx-slider';
      slider.min = String(p.min);
      slider.max = String(p.max);
      slider.step = String(p.step);
      slider.value = String(stateObj[p.key]);
      slider.title = 'Double-click to reset default';

      slider.addEventListener('input', () => {
        const prev = { ...stateObj };
        const v = Number(slider.value);
        stateObj[p.key] = v;
        valSpan.textContent = p.fmt(v);
        this.onParamChange(ch, fxKey, stateObj, prev);
      });

      slider.addEventListener('dblclick', () => {
        const prev = { ...stateObj };
        const defVal = spec.defaults[p.key];
        stateObj[p.key] = defVal;
        slider.value = String(defVal);
        valSpan.textContent = p.fmt(defVal);
        this.onParamChange(ch, fxKey, stateObj, prev);
      });

      row.append(head, slider);
      this.bodyEl.appendChild(row);
    }
  }
}
