import { recall, remember } from './save';

/** Sounds made in code. Silent until the first key or tap, as browsers require. */
export class Sound {
  muted = recall('muted', false);
  private context?: AudioContext;
  private out?: GainNode;

  constructor() {
    const wake = () => {
      if (!this.context) {
        this.context = new AudioContext();
        this.out = this.context.createGain();
        this.out.gain.value = this.muted ? 0 : 0.5;
        this.out.connect(this.context.destination);
      }
      void this.context.resume();
    };
    for (const event of ['pointerdown', 'keydown']) window.addEventListener(event, wake);
  }

  mute(on = !this.muted) {
    this.muted = on;
    remember('muted', on);
    if (this.context) this.out?.gain.setTargetAtTime(on ? 0 : 0.5, this.context.currentTime, 0.02);
  }

  /** A note that slides from one pitch to another. */
  tone(from: number, to = from, seconds = 0.15, loud = 0.3, shape: OscillatorType = 'triangle', wait = 0) {
    if (!this.context) return;
    const at = this.context.currentTime + wait;
    const note = this.context.createOscillator();
    note.type = shape;
    note.frequency.setValueAtTime(from, at);
    note.frequency.exponentialRampToValueAtTime(Math.max(1, to), at + seconds);
    note.connect(this.fade(at, seconds, loud));
    note.start(at);
    note.stop(at + seconds);
  }

  /** Filtered noise: impacts, wind, rain, steps. */
  noise(seconds = 0.2, loud = 0.3, pitch = 1200, wait = 0) {
    if (!this.context) return;
    const at = this.context.currentTime + wait;
    const buffer = this.context.createBuffer(1, Math.ceil(this.context.sampleRate * seconds), this.context.sampleRate);
    const data = buffer.getChannelData(0);
    for (let i = 0; i < data.length; i++) data[i] = Math.random() * 2 - 1;
    const source = this.context.createBufferSource();
    source.buffer = buffer;
    const filter = this.context.createBiquadFilter();
    filter.type = 'lowpass';
    filter.frequency.value = pitch;
    source.connect(filter).connect(this.fade(at, seconds, loud));
    source.start(at);
  }

  private fade(at: number, seconds: number, loud: number) {
    const gain = this.context!.createGain();
    gain.gain.setValueAtTime(0.0001, at);
    gain.gain.exponentialRampToValueAtTime(Math.max(0.0002, loud), at + Math.min(0.01, seconds / 4));
    gain.gain.exponentialRampToValueAtTime(0.0001, at + seconds);
    gain.connect(this.out!);
    return gain;
  }
}
