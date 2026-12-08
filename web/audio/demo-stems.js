/**
 * Synthesized 4-Track Musical Demo Loop for Mini-DAW Web Demo
 * Generates an 8-bar (16.0 s @ 120 BPM) seamlessly loopable neo-soul / synth-funk groove:
 *   CH 1: Drums.wav       (Punchy kick, snare, swinging hi-hats)
 *   CH 2: Bass_Groove.wav (Warm syncopated bassline in D minor)
 *   CH 3: Rhodes.wav      (Warm electric piano chords — great with Chorus + Tremolo)
 *   CH 4: Lead_Synth.wav  (Expressive melodic phrases with rests — great with Delay)
 *
 * Pure math synthesis takes ~35 ms in JS and requires zero external audio downloads.
 */

const DEMO_SR = 44100;
const BPM = 120;
const BEAT_SEC = 60 / BPM; // 0.5 s
const SIXTEENTH_SEC = BEAT_SEC / 4; // 0.125 s
const TOTAL_BARS = 8;
const TOTAL_SEC = TOTAL_BARS * 4 * BEAT_SEC; // 16.0 s
const TOTAL_FRAMES = Math.round(TOTAL_SEC * DEMO_SR);
const TWO_PI = Math.PI * 2;

function midiToHz(midi) {
  return 440 * Math.pow(2, (midi - 69) / 12);
}

// Deterministic fast PRNG for crisp snare/hat noise
function createNoise(seed = 1337) {
  let s = seed | 0;
  return () => {
    s = (Math.imul(s, 1664525) + 1013904223) | 0;
    return ((s >>> 0) / 2147483648.0) - 1.0;
  };
}

function addKick(buf, startSec, amp = 0.85) {
  const start = Math.floor(startSec * DEMO_SR);
  const len = Math.floor(0.28 * DEMO_SR);
  let phase = 0;
  for (let i = 0; i < len && start + i < buf.length; i++) {
    const t = i / DEMO_SR;
    // Pitch sweep 155 Hz -> 46 Hz
    const freq = 46 + 109 * Math.exp(-t * 34);
    phase += (TWO_PI * freq) / DEMO_SR;
    const env = Math.exp(-t * 11.5) * Math.min(1, t / 0.002);
    const click = Math.exp(-t * 280) * Math.sin(TWO_PI * 1600 * t) * 0.28;
    const body = Math.tanh(Math.sin(phase) * 1.45);
    buf[start + i] += (body * env + click) * amp;
  }
}

function addSnare(buf, startSec, amp = 0.62, noise) {
  const start = Math.floor(startSec * DEMO_SR);
  const len = Math.floor(0.22 * DEMO_SR);
  let lp = 0;
  let hpPrev = 0;
  for (let i = 0; i < len && start + i < buf.length; i++) {
    const t = i / DEMO_SR;
    const bodyFreq = 185 + 75 * Math.exp(-t * 45);
    const body = Math.sin(TWO_PI * bodyFreq * t) * Math.exp(-t * 24) * 0.55;
    const rawN = noise();
    // Band-shaped snare wire noise
    lp += 0.42 * (rawN - lp);
    const hp = rawN - lp;
    const wire = (hp - hpPrev * 0.25) * Math.exp(-t * 17.5) * 0.72;
    hpPrev = hp;
    const attack = Math.min(1, t / 0.0012);
    buf[start + i] += (body + wire) * attack * amp;
  }
}

function addHat(buf, startSec, amp = 0.22, open = false, noise) {
  const start = Math.floor(startSec * DEMO_SR);
  const dur = open ? 0.19 : 0.055;
  const len = Math.floor(dur * DEMO_SR);
  const decay = open ? 15 : 68;
  let prev1 = 0;
  let prev2 = 0;
  for (let i = 0; i < len && start + i < buf.length; i++) {
    const t = i / DEMO_SR;
    const n = noise();
    // High-pass metallic sheen + noise
    const hp = n - 0.85 * prev1 + 0.35 * prev2;
    prev2 = prev1;
    prev1 = n;
    const metal =
      (Math.sin(TWO_PI * 5320 * t) + Math.sin(TWO_PI * 7840 * t) * 0.7) * 0.16;
    const env = Math.exp(-t * decay) * Math.min(1, t / 0.0008);
    buf[start + i] += (hp * 0.65 + metal) * env * amp;
  }
}

function generateDrums() {
  const buf = new Float32Array(TOTAL_FRAMES);
  const noise = createNoise(4207);

  for (let bar = 0; bar < TOTAL_BARS; bar++) {
    const barT = bar * 4 * BEAT_SEC;
    // Kick pattern (16th indices): 0, 6, 10, plus occasional pickup on 14
    addKick(buf, barT + 0 * SIXTEENTH_SEC, 0.86);
    addKick(buf, barT + 6 * SIXTEENTH_SEC, 0.68);
    addKick(buf, barT + 10 * SIXTEENTH_SEC, 0.82);
    if (bar % 2 === 1) {
      addKick(buf, barT + 14 * SIXTEENTH_SEC, 0.58);
    }

    // Snare on 2 & 4 + ghost notes
    addSnare(buf, barT + 4 * SIXTEENTH_SEC, 0.66, noise);
    addSnare(buf, barT + 12 * SIXTEENTH_SEC, 0.68, noise);
    addSnare(buf, barT + 7 * SIXTEENTH_SEC, 0.22, noise);
    if (bar === 3 || bar === 7) {
      addSnare(buf, barT + 14 * SIXTEENTH_SEC, 0.42, noise);
      addSnare(buf, barT + 15 * SIXTEENTH_SEC, 0.54, noise);
    } else {
      addSnare(buf, barT + 15 * SIXTEENTH_SEC, 0.18, noise);
    }

    // 8th/16th swinging hi-hats
    for (let s = 0; s < 16; s += 2) {
      const swing = (s % 4 === 2) ? 0.012 : 0;
      const accent = s % 4 === 0 ? 0.24 : 0.15;
      const isOpen = s === 14 && (bar % 2 === 0);
      addHat(buf, barT + s * SIXTEENTH_SEC + swing, accent, isOpen, noise);
    }
  }

  for (let i = 0; i < buf.length; i++) {
    buf[i] = Math.tanh(buf[i] * 0.92);
  }
  return buf;
}

function addBassNote(buf, startSec, durSec, midi, amp = 0.62) {
  const start = Math.floor(startSec * DEMO_SR);
  const len = Math.floor(durSec * DEMO_SR);
  const freq = midiToHz(midi);
  let phase = 0;
  let lp = 0;
  for (let i = 0; i < len && start + i < buf.length; i++) {
    const t = i / DEMO_SR;
    const attack = Math.min(1, t / 0.006);
    const release = Math.min(1, (durSec - t) / 0.025);
    const env = attack * Math.max(0, release) * (0.45 + 0.55 * Math.exp(-t * 4.5));
    phase += (TWO_PI * freq) / DEMO_SR;
    // Warm fundamental + punchy 2nd/3rd harmonic electric bass tone
    const raw =
      Math.sin(phase) * 0.72 +
      Math.sin(phase * 2) * (0.34 * Math.exp(-t * 6) + 0.14) +
      Math.sin(phase * 3) * (0.16 * Math.exp(-t * 10));
    const cutoff = 0.16 + 0.34 * Math.exp(-t * 12);
    lp += cutoff * (raw - lp);
    buf[start + i] += Math.tanh(lp * 1.45) * env * amp;
  }
}

function generateBass() {
  const buf = new Float32Array(TOTAL_FRAMES);
  // 4-bar progression repeated twice: Dm -> Gm -> C -> A (with octave fills)
  const prog = [
    // Bar 0: Dm
    [[0, 3, 38], [3, 3, 38], [6, 2, 41], [8, 2, 45], [10, 3, 38], [14, 2, 43]],
    // Bar 1: Gm
    [[0, 3, 43], [3, 3, 43], [6, 2, 46], [8, 2, 50], [10, 3, 43], [14, 2, 41]],
    // Bar 2: C
    [[0, 3, 36], [3, 3, 36], [6, 2, 40], [8, 2, 43], [10, 3, 48], [14, 2, 46]],
    // Bar 3: A7
    [[0, 3, 45], [3, 3, 45], [6, 2, 43], [8, 2, 41], [10, 3, 40], [13, 3, 37]],
  ];

  for (let bar = 0; bar < TOTAL_BARS; bar++) {
    const barT = bar * 4 * BEAT_SEC;
    const notes = prog[bar % 4];
    for (const [step, stepLen, midi] of notes) {
      addBassNote(buf, barT + step * SIXTEENTH_SEC, stepLen * SIXTEENTH_SEC * 0.94, midi, 0.64);
    }
  }
  return buf;
}

function addRhodesChord(buf, startSec, durSec, midis, amp = 0.52) {
  const start = Math.floor(startSec * DEMO_SR);
  const len = Math.floor(durSec * DEMO_SR);
  const freqs = midis.map(midiToHz);
  const perNote = amp / Math.sqrt(freqs.length);

  for (let nIdx = 0; nIdx < freqs.length; nIdx++) {
    const f = freqs[nIdx];
    const strumOff = Math.floor(nIdx * 0.011 * DEMO_SR);
    for (let i = 0; i < len - strumOff && start + strumOff + i < buf.length; i++) {
      const t = i / DEMO_SR;
      const rem = durSec - nIdx * 0.011 - t;
      const attack = Math.min(1, t / 0.008);
      const release = Math.min(1, Math.max(0, rem) / 0.09);
      const bodyEnv = Math.exp(-t * 1.15);
      const tineEnv = Math.exp(-t * 14.0);
      // Warm Rhodes bark + glassy tine bell (FM index decays quickly)
      const fm = Math.sin(TWO_PI * f * 7.0 * t) * 0.65 * tineEnv;
      const wave =
        Math.sin(TWO_PI * f * t + fm) * 0.78 * bodyEnv +
        Math.sin(TWO_PI * f * 2.0 * t) * 0.18 * Math.exp(-t * 2.8) +
        Math.sin(TWO_PI * f * 3.0 * t) * 0.06 * tineEnv;
      buf[start + strumOff + i] += wave * attack * release * perNote;
    }
  }
}

function generateRhodes() {
  const buf = new Float32Array(TOTAL_FRAMES);
  // Warm neo-soul 9th/7th voicings: Dm9, Gm9, C9, A7#5
  const chords = [
    [50, 57, 60, 64, 65], // Dm9
    [55, 58, 62, 65, 69], // Gm9
    [48, 55, 58, 62, 64], // C9
    [45, 55, 61, 65, 69], // A7#5
  ];

  for (let bar = 0; bar < TOTAL_BARS; bar++) {
    const barT = bar * 4 * BEAT_SEC;
    const voicing = chords[bar % 4];
    // Lush held chord + subtle syncopated restrike on beat 3.5
    addRhodesChord(buf, barT + 0.0, 2.4 * BEAT_SEC, voicing, 0.50);
    addRhodesChord(buf, barT + 2.5 * BEAT_SEC, 1.45 * BEAT_SEC, voicing, 0.42);
  }
  return buf;
}

function addLeadNote(buf, startSec, durSec, midi, amp = 0.44) {
  const start = Math.floor(startSec * DEMO_SR);
  const len = Math.floor(durSec * DEMO_SR);
  const baseFreq = midiToHz(midi);
  let phase = 0;
  let lp = 0;

  for (let i = 0; i < len && start + i < buf.length; i++) {
    const t = i / DEMO_SR;
    const attack = Math.min(1, t / 0.025);
    const release = Math.min(1, Math.max(0, durSec - t) / 0.065);
    const vibDepth = Math.min(1, t / 0.18) * 0.0045;
    const freq = baseFreq * (1 + vibDepth * Math.sin(TWO_PI * 5.2 * t));
    phase += (TWO_PI * freq) / DEMO_SR;

    // Smooth analog-lead timbre (filtered triangle + soft saw harmonics)
    const sig =
      Math.sin(phase) * 0.68 +
      Math.sin(phase * 2) * 0.24 +
      Math.sin(phase * 3) * 0.11 +
      Math.sin(phase * 5) * 0.04;
    const cut = 0.24 + 0.14 * Math.sin(TWO_PI * 1.4 * t);
    lp += cut * (sig - lp);
    const env = attack * release * (0.7 + 0.3 * Math.exp(-t * 2.5));
    buf[start + i] += lp * env * amp;
  }
}

function generateLead() {
  const buf = new Float32Array(TOTAL_FRAMES);
  // Expressive D minor pentatonic phrases with breathing gaps (showcases Delay nicely)
  const phrases = [
    // Phrase 1 (bars 0-1)
    [0.5, 0.42, 74], [1.0, 0.35, 77], [1.5, 0.65, 79], [2.25, 0.45, 77], [2.75, 0.95, 74],
    [4.5, 0.42, 72], [5.0, 0.42, 74], [5.5, 1.05, 70],
    // Phrase 2 (bars 2-3)
    [8.5, 0.38, 72], [9.0, 0.38, 74], [9.5, 0.55, 76], [10.25, 0.42, 79], [10.75, 0.95, 81],
    [12.5, 0.42, 79], [13.0, 0.42, 77], [13.5, 1.1, 76],
    // Phrase 3 (bars 4-5)
    [16.5, 0.42, 74], [17.0, 0.42, 77], [17.5, 0.55, 81], [18.25, 0.45, 79], [18.75, 0.95, 77],
    [20.5, 0.42, 74], [21.0, 0.42, 72], [21.5, 1.05, 70],
    // Phrase 4 (bars 6-7)
    [24.5, 0.38, 72], [25.0, 0.38, 76], [25.5, 0.55, 79], [26.25, 0.42, 77], [26.75, 0.95, 76],
    [28.5, 0.55, 73], [29.25, 1.4, 74],
  ];

  for (const [beatStart, beatDur, midi] of phrases) {
    addLeadNote(buf, beatStart * BEAT_SEC, beatDur * BEAT_SEC, midi, 0.46);
  }
  return buf;
}

/**
 * Generate all 4 demo stems plus default showcase mix/FX settings matching screenshot.png.
 */
export function buildDemoSession() {
  return {
    sampleRate: DEMO_SR,
    stems: [
      {
        name: 'Drums.wav',
        mono: generateDrums(),
        sampleRate: DEMO_SR,
        bitDepth: 16,
        channels: 2,
        sampleFormat: 'pcm',
        preset: {
          volumeDb: -1.5,
          pan: 0.5,
          fx: { compressor: true, chorus: false, tremolo: false, delay: false },
        },
      },
      {
        name: 'Bass_Groove.wav',
        mono: generateBass(),
        sampleRate: DEMO_SR,
        bitDepth: 16,
        channels: 1,
        sampleFormat: 'pcm',
        preset: {
          volumeDb: -2.8,
          pan: 0.48,
          fx: { compressor: true, chorus: false, tremolo: false, delay: false },
        },
      },
      {
        name: 'Rhodes.wav',
        mono: generateRhodes(),
        sampleRate: DEMO_SR,
        bitDepth: 16,
        channels: 2,
        sampleFormat: 'pcm',
        preset: {
          volumeDb: -4.2,
          pan: 0.32,
          fx: { compressor: false, chorus: true, tremolo: true, delay: false },
        },
      },
      {
        name: 'Lead_Synth.wav',
        mono: generateLead(),
        sampleRate: DEMO_SR,
        bitDepth: 16,
        channels: 1,
        sampleFormat: 'pcm',
        preset: {
          volumeDb: -0.5,
          pan: 0.62,
          fx: { compressor: true, chorus: false, tremolo: false, delay: true },
        },
      },
    ],
  };
}
