/** PCM conversion and playback receipts tied to the current conversation. */
export const ORIGINAL_PLAYBACK_BUFFER = { bufferSeconds: 0.12, maxWaitMs: 120 };
export const SGLANG_PLAYBACK_BUFFER = { bufferSeconds: 1.05, maxWaitMs: 1200 };

export function resample(input, sourceRate, targetRate = 16000) {
  if (sourceRate === targetRate) return input;
  const ratio = sourceRate / targetRate,
    output = new Float32Array(Math.floor(input.length / ratio));
  for (let i = 0; i < output.length; i++) {
    const start = i * ratio,
      end = Math.min(input.length, (i + 1) * ratio);
    let total = 0;
    for (let j = Math.floor(start); j < Math.ceil(end); j++)
      total += input[j] * (Math.min(end, j + 1) - Math.max(start, j));
    output[i] = total / (end - start);
  }
  return output;
}
export function pcm16(samples) {
  const bytes = new Uint8Array(samples.length * 2),
    view = new DataView(bytes.buffer);
  samples.forEach((value, i) => {
    const v = Math.max(-1, Math.min(1, value));
    view.setInt16(i * 2, v < 0 ? v * 32768 : v * 32767, true);
  });
  return bytes;
}
export function encode(bytes) {
  let result = "";
  for (let i = 0; i < bytes.length; i += 32768)
    result += String.fromCharCode(...bytes.subarray(i, i + 32768));
  return btoa(result);
}
export function decode(value) {
  const text = atob(value),
    bytes = new Uint8Array(text.length);
  for (let i = 0; i < text.length; i++) bytes[i] = text.charCodeAt(i);
  return bytes;
}
export class AudioPlayer {
  constructor({
    ack,
    onText,
    onActivity,
    onError,
    bufferSeconds = 1.2,
    maxWaitMs = 1200,
    maxQueuedSeconds = 60,
  }) {
    if (
      !Number.isFinite(bufferSeconds) ||
      bufferSeconds < 0 ||
      !Number.isFinite(maxWaitMs) ||
      maxWaitMs < 0 ||
      !Number.isFinite(maxQueuedSeconds) ||
      maxQueuedSeconds <= bufferSeconds
    )
      throw Error("Invalid playback buffer settings");
    this.ack = ack;
    this.onText = onText;
    this.onActivity = onActivity;
    this.onError = onError;
    this.context = null;
    this.sources = new Map();
    this.cancelledUtterances = new Set();
    this.audibleSources = new Set();
    this.cursor = 0;
    this.epoch = 0;
    this.muted = false;
    this.chain = Promise.resolve();
    this.level = 0;
    this.bufferSeconds = bufferSeconds;
    this.maxWaitMs = maxWaitMs;
    this.maxQueuedSeconds = maxQueuedSeconds;
    this.pending = [];
    this.pendingSeconds = 0;
    this.bufferTimer = null;
  }
  async prime() {
    if (!this.context) {
      const Context = window.AudioContext || window.webkitAudioContext;
      this.context = new Context();
      this.gain = this.context.createGain();
      this.analyser = this.context.createAnalyser();
      this.analyser.fftSize = 256;
      this.gain.connect(this.analyser).connect(this.context.destination);
      this.samples = new Uint8Array(this.analyser.fftSize);
    }
    await this.context.resume();
  }
  setMuted(value) {
    this.muted = value;
    if (this.gain) this.gain.gain.value = value ? 0 : 1;
  }
  clear() {
    this.epoch++;
    this.cancelledUtterances.clear();
    this.cancelBufferTimer();
    this.pending = [];
    this.pendingSeconds = 0;
    for (const source of this.sources.keys()) {
      source.onended = null;
      try {
        source.stop();
        source.disconnect();
      } catch {}
    }
    this.sources.clear();
    this.audibleSources.clear();
    this.cursor = 0;
    this.level = 0;
    this.chain = Promise.resolve();
    this.onActivity(false);
  }
  cancel(utteranceIds) {
    for (const id of utteranceIds) this.cancelledUtterances.add(id);
    this.cancelBufferTimer();
    this.pending = this.pending.filter(({ message }) => !this.cancelledUtterances.has(message.utterance_id));
    this.pendingSeconds = this.pending.reduce((seconds, item) => seconds + item.buffer.duration, 0);
    if ([...this.sources.values()].some(({ message }) => this.cancelledUtterances.has(message.utterance_id))) {
      const now = this.context.currentTime;
      const remaining = [];
      for (const [source, item] of this.sources) {
        source.onended = null;
        source.stop();
        source.disconnect();
        if (!this.cancelledUtterances.has(item.message.utterance_id)) {
          const offset = item.offset + Math.max(0, now - item.start);
          if (offset < item.buffer.duration) remaining.push({ ...item, offset });
          else this.ack({ type: "playback_ack", utterance_id: item.message.utterance_id,
            chunks: item.message.chunk_seq });
        }
      }
      this.sources.clear();
      this.audibleSources.clear();
      this.cursor = remaining.length ? now + 0.02 : 0;
      for (const item of remaining) this.schedule(item);
    }
    this.drain();
    this.onActivity(this.audibleSources.size > 0);
  }
  enqueue(message) {
    const epoch = this.epoch;
    this.chain = this.chain
      .then(() => this.play(message, epoch))
      .catch((error) => {
        if (epoch === this.epoch) this.onError(error);
      });
  }
  finish(utteranceId) {
    // End markers share the decode lane, including asynchronous WAV decoding.
    // A short final answer must not wait for another chunk or another turn.
    const epoch = this.epoch;
    this.chain = this.chain
      .then(() => {
        if (
          epoch === this.epoch &&
          this.pending.some(({ message }) => message.utterance_id === utteranceId)
        )
          this.drain(true);
      })
      .catch((error) => {
        if (epoch === this.epoch) this.onError(error);
      });
  }
  async play(message, epoch) {
    if (epoch !== this.epoch || this.cancelledUtterances.has(message.utterance_id)) return;
    await this.prime();
    if (epoch !== this.epoch || this.cancelledUtterances.has(message.utterance_id)) return;
    const bytes = decode(message.data);
    let buffer;
    if (message.format === "wav") {
      buffer = await this.context.decodeAudioData(bytes.buffer.slice(0));
    } else if (message.format === "pcm_s16le") {
      const channels = message.channels,
        frames = bytes.length / (2 * channels);
      if (
        !Number.isInteger(channels) ||
        channels < 1 ||
        channels > 2 ||
        !Number.isInteger(frames) ||
        frames < 1
      )
        throw Error("Invalid audio chunk");
      buffer = this.context.createBuffer(channels, frames, message.sample_rate);
      const view = new DataView(bytes.buffer);
      for (let ch = 0; ch < channels; ch++) {
        const samples = buffer.getChannelData(ch);
        for (let i = 0; i < frames; i++)
          samples[i] = view.getInt16((i * channels + ch) * 2, true) / 32768;
      }
    } else throw Error("Unsupported audio format");
    if (epoch !== this.epoch || this.cancelledUtterances.has(message.utterance_id)) return;
    const queued = Math.max(0, this.cursor - this.context.currentTime);
    if (queued + this.pendingSeconds + buffer.duration > this.maxQueuedSeconds)
      throw Error("Playback buffer is full");
    if (message.text) this.onText(message.text, message.utterance_id);
    this.pending.push({ message, buffer, epoch });
    this.pendingSeconds += buffer.duration;
    this.drain();
  }
  cancelBufferTimer() {
    if (this.bufferTimer !== null) clearTimeout(this.bufferTimer);
    this.bufferTimer = null;
  }
  drain(force = false) {
    if (!this.pending.length) return;
    const now = this.context.currentTime;
    const continuous = this.cursor > now;
    if (!continuous && !force && this.pendingSeconds < this.bufferSeconds) {
      if (this.bufferTimer === null) {
        const epoch = this.epoch;
        this.bufferTimer = setTimeout(() => {
          this.bufferTimer = null;
          if (epoch !== this.epoch) return;
          try {
            this.drain(true);
          } catch (error) {
            this.onError(error);
          }
        }, this.maxWaitMs);
      }
      return;
    }
    this.cancelBufferTimer();
    // Only a fresh start needs lead time. All subsequent buffers share one
    // sample clock, independent of network arrival times and chunk lengths.
    if (!continuous) this.cursor = now + 0.02;
    const ready = this.pending;
    this.pending = [];
    this.pendingSeconds = 0;
    for (const item of ready) this.schedule(item);
    this.onActivity(this.audibleSources.size > 0);
  }
  schedule({ message, buffer, epoch, offset = 0 }) {
    const source = this.context.createBufferSource();
    source.buffer = buffer;
    source.connect(this.gain);
    source.onended = () => {
      this.sources.delete(source);
      this.audibleSources.delete(source);
      source.disconnect();
      if (epoch !== this.epoch) return;
      this.ack({
        type: "playback_ack",
        utterance_id: message.utterance_id,
        chunks: message.chunk_seq,
      });
      if (!this.audibleSources.size) this.onActivity(false);
    };
    this.sources.set(source, { message, buffer, epoch, offset, start: this.cursor });
    if (message.silent !== true) this.audibleSources.add(source);
    source.start(this.cursor, offset);
    this.cursor += buffer.duration - offset;
  }
  amplitude() {
    if (!this.analyser || !this.sources.size) return 0;
    this.analyser.getByteTimeDomainData(this.samples);
    let energy = 0;
    for (const value of this.samples) energy += (value - 128) ** 2;
    return Math.min(1, Math.sqrt(energy / this.samples.length) / 34);
  }
}
