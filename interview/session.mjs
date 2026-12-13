/**
 * Live interview QVAC session engine (off-channel prototype).
 *
 * Pipeline: 16 kHz f32le PCM -> Whisper Tiny + Silero VAD -> warm LLM
 * (Llama 3.2 1B or Qwen3.5 9B) -> sentence-streamed Supertonic 3 TTS ->
 * 24 kHz WAV chunks with barge-in interruption and latency telemetry.
 */

import { EventEmitter } from 'node:events';
import { createHash } from 'node:crypto';
import { mkdirSync, renameSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

export const MIC_SAMPLE_RATE = 16000;
export const TTS_SAMPLE_RATE = 24000;
const MAX_PENDING_GUEST_PCM_BYTES = MIC_SAMPLE_RATE * 4 * 60; // 60s of 16 kHz f32le
const VALID_ROOMS = new Set(['desk', 'world', 'technology', 'markets', 'security', 'planet']);

export const ASR_PROFILES = {
  'whisper-tiny': {
    id: 'whisper-tiny',
    label: 'Whisper Tiny + Silero VAD',
    sdkKey: 'WHISPER_TINY',
    useVad: true,
  },
  'transcribepsy-eu': {
    id: 'transcribepsy-eu',
    label: 'QVAC TranscribePsy 250M EU (25 European languages)',
    sdkKey: 'PARAKEET_TRANSCRIBEPSY_250M_EU_Q8_0',
    useVad: true,
  },
};

export const LLM_PROFILES = {
  'llama-3.2-1b': {
    id: 'llama-3.2-1b',
    label: 'Llama 3.2 1B',
    sdkKey: 'LLAMA_3_2_1B_INST_Q4_0',
    ctxSize: 4096,
    think: false,
  },
  'qwen3.5-9b': {
    id: 'qwen3.5-9b',
    label: 'Qwen3.5 9B',
    sdkKey: 'QWEN3_5_9B_MULTIMODAL_Q4_K_M',
    ctxSize: 8192,
    think: false,
  },
};

export const DEFAULT_VAD_PARAMS = {
  threshold: 0.6,
  minSpeechDurationMs: 300,
  minSilenceDurationMs: 700,
  maxSpeechDurationS: 20.0,
  speechPadMs: 200,
};

export function createWavHeader(dataLength, sampleRate) {
  const header = Buffer.alloc(44);
  header.write('RIFF', 0);
  header.writeUInt32LE(36 + dataLength, 4);
  header.write('WAVE', 8);
  header.write('fmt ', 12);
  header.writeUInt32LE(16, 16);
  header.writeUInt16LE(1, 20);
  header.writeUInt16LE(1, 22);
  header.writeUInt32LE(sampleRate, 24);
  header.writeUInt32LE(sampleRate * 2, 28);
  header.writeUInt16LE(2, 32);
  header.writeUInt16LE(16, 34);
  header.write('data', 36);
  header.writeUInt32LE(dataLength, 40);
  return header;
}

export function int16ArrayToBuffer(samples) {
  const buffer = Buffer.alloc(samples.length * 2);
  for (let i = 0; i < samples.length; i += 1) {
    const value = Math.max(-32768, Math.min(32767, Math.round(samples[i] ?? 0)));
    buffer.writeInt16LE(value, i * 2);
  }
  return buffer;
}

export function pcmToWav(samples, sampleRate = TTS_SAMPLE_RATE) {
  const pcm = int16ArrayToBuffer(samples);
  return Buffer.concat([createWavHeader(pcm.length, sampleRate), pcm]);
}

export function resampleF32ToInt16Wav(
  f32Buffer,
  srcRate = MIC_SAMPLE_RATE,
  dstRate = TTS_SAMPLE_RATE,
) {
  const srcCount = Math.floor((f32Buffer?.byteLength || 0) / 4);
  if (srcCount === 0) return null;
  const view = new Float32Array(f32Buffer.buffer, f32Buffer.byteOffset, srcCount);
  const dstCount = Math.max(1, Math.round((srcCount * dstRate) / srcRate));
  const out = Buffer.alloc(dstCount * 2);
  const ratio = srcCount / dstCount;
  for (let i = 0; i < dstCount; i += 1) {
    const pos = i * ratio;
    const idx = Math.min(srcCount - 1, Math.floor(pos));
    const next = Math.min(srcCount - 1, idx + 1);
    const frac = pos - idx;
    const sample = view[idx] + (view[next] - view[idx]) * frac;
    const clamped = Math.max(-1, Math.min(1, sample));
    out.writeInt16LE(Math.round(clamped * 32767), i * 2);
  }
  return Buffer.concat([createWavHeader(out.length, dstRate), out]);
}

export function isMeaningfulTranscript(text) {
  const trimmed = String(text || '').trim();
  if (!trimmed) return false;
  if (trimmed.includes('[No speech detected]')) return false;
  if (/^\[[^\]]+\]$/.test(trimmed)) return false;
  const letters = trimmed.replace(/[^\p{L}\p{N}]/gu, '');
  return letters.length >= 3;
}

export function extractSpokenSentences(buffer) {
  const sentences = [];
  let rest = buffer;
  const regex = /^([\s\S]*?[.!?](?:["”’)\]]+)?)(?:\s+|$)/;
  while (true) {
    const match = regex.exec(rest);
    if (!match) break;
    const candidate = match[1].trim();
    if (candidate.length < 12) {
      // Avoid tiny fragments like "Dr." or "U.S."
      break;
    }
    sentences.push(candidate);
    rest = rest.slice(match[0].length);
  }
  return { sentences, remainder: rest };
}

export function stripReasoning(text) {
  return String(text || '')
    .replace(/<think>[\s\S]*?<\/think>/gi, '')
    .replace(/[*_`#>-]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

export function computeRms(f32Buffer) {
  const count = Math.floor(f32Buffer.byteLength / 4);
  if (count === 0) return 0;
  const view = new Float32Array(f32Buffer.buffer, f32Buffer.byteOffset, count);
  let sum = 0;
  for (let i = 0; i < count; i += 1) sum += view[i] * view[i];
  return Math.sqrt(sum / count);
}

export function buildInterviewerSystemPrompt(brief) {
  return [
    'You are Alice, a live broadcast news interviewer speaking directly to a guest.',
    'Keep every turn concise: one or two crisp spoken sentences, ending with a single specific follow-up question.',
    'Always ground your follow-up directly in a concrete detail from what the guest just said and the story brief.',
    'Never use markdown, bullet lists, stage directions, or quotation wrappers — your words are spoken aloud immediately.',
    '',
    'Story brief:',
    String(brief || 'General live newsroom interview.').trim(),
  ].join('\n');
}

export async function createQvacRuntime() {
  const sdk = await import('@qvac/sdk');
  return {
    async loadModels({
      profileKey,
      asrProfileKey = 'whisper-tiny',
      language = 'en',
      vadParams = DEFAULT_VAD_PARAMS,
    }) {
      const profile = LLM_PROFILES[profileKey];
      if (!profile) throw new Error(`unknown LLM profile: ${profileKey}`);
      const asrProfile = ASR_PROFILES[asrProfileKey];
      if (!asrProfile) throw new Error(`unknown ASR profile: ${asrProfileKey}`);
      const asrModelId = await sdk.loadModel({
        modelSrc: sdk[asrProfile.sdkKey],
        modelConfig: {
          ...(asrProfile.useVad ? { vadModelSrc: sdk.VAD_SILERO_5_1_2, vadParams } : {}),
          audioFormat: 'f32le',
          strategy: 'greedy',
          threads: 4,
          language,
          noTimestamps: true,
          suppressBlank: true,
          suppressNst: true,
          temperature: 0.0,
        },
      });
      const isQwen = profile.id.startsWith('qwen');
      const llmModelId = await sdk.loadModel({
        modelSrc: sdk[profile.sdkKey],
        ...(isQwen ? { modelType: 'llm' } : {}),
        modelConfig: {
          ctxSize: profile.ctxSize,
          ...(isQwen ? { flashAttention: 'on' } : {}),
        },
      });
      const ttsModelId = await sdk.loadModel({
        modelSrc: sdk.TTS_MULTILINGUAL_SUPERTONIC3_Q8_0,
        modelConfig: {
          ttsEngine: 'supertonic',
          language,
          voice: 'F1',
          ttsSpeed: 1.05,
          ttsNumInferenceSteps: 5,
          outputSampleRate: TTS_SAMPLE_RATE,
        },
      });
      return { asrModelId, llmModelId, ttsModelId, profile };
    },
    async unloadModels({ asrModelId, llmModelId, ttsModelId }) {
      if (ttsModelId) await sdk.unloadModel({ modelId: ttsModelId, clearStorage: false }).catch(() => {});
      if (llmModelId) await sdk.unloadModel({ modelId: llmModelId, clearStorage: false }).catch(() => {});
      if (asrModelId) await sdk.unloadModel({ modelId: asrModelId, clearStorage: false }).catch(() => {});
    },
    async openAsrStream(asrModelId) {
      return sdk.transcribeStream({ modelId: asrModelId });
    },
    startCompletion({ modelId, history, profile }) {
      const isQwen = profile?.id?.startsWith('qwen');
      return sdk.completion({
        modelId,
        history,
        stream: true,
        ...(isQwen ? { captureThinking: false } : {}),
        generationParams: {
          temperature: 0.5,
          topK: 40,
          topP: 0.9,
          predict: 120,
          ...(isQwen ? { reasoningBudget: 0 } : {}),
        },
      });
    },
    synthesize({ modelId, text }) {
      return sdk.textToSpeech({
        modelId,
        text,
        inputType: 'text',
        stream: false,
      });
    },
    async cancelRequest(requestId) {
      if (!requestId || typeof sdk.cancel !== 'function') return;
      await sdk.cancel({ requestId }).catch(() => {});
    },
    async close() {
      if (typeof sdk.close === 'function') await sdk.close().catch(() => {});
    },
  };
}

export class InterviewSession extends EventEmitter {
  constructor({
    brief,
    profileKey = 'llama-3.2-1b',
    asrProfileKey = 'whisper-tiny',
    language = 'en',
    bargeInRmsThreshold = 0.08,
    runtime = null,
  } = {}) {
    super();
    if (!LLM_PROFILES[profileKey]) {
      throw new Error(`unknown profile: ${profileKey} (valid: ${Object.keys(LLM_PROFILES).join(', ')})`);
    }
    if (!ASR_PROFILES[asrProfileKey]) {
      throw new Error(`unknown ASR profile: ${asrProfileKey} (valid: ${Object.keys(ASR_PROFILES).join(', ')})`);
    }
    this.brief = brief || '';
    this.profileKey = profileKey;
    this.asrProfileKey = asrProfileKey;
    this.language = language;
    this.bargeInRmsThreshold = bargeInRmsThreshold;
    this.runtime = runtime;
    this.models = null;
    this.asrStream = null;
    this.history = [{ role: 'system', content: buildInterviewerSystemPrompt(this.brief) }];
    this.turnCounter = 0;
    this.activeTurnId = 0;
    this.activeLlmRequestId = null;
    this.activeTtsRequestId = null;
    this.activeTtsStream = null;
    this.speaking = false;
    this.bargeInFrames = 0;
    this.turns = [];
    this.recordedTurns = [];
    this._pendingGuestPcm = [];
    this._pendingGuestPcmBytes = 0;
    this.closed = false;
    this._asrLoop = null;
  }

  async start({ openAsr = true } = {}) {
    if (!this.runtime) this.runtime = await createQvacRuntime();
    this.models = await this.runtime.loadModels({
      profileKey: this.profileKey,
      asrProfileKey: this.asrProfileKey,
      language: this.language,
    });
    if (openAsr && this.runtime.openAsrStream) {
      this.asrStream = await this.runtime.openAsrStream(this.models.asrModelId);
      this._asrLoop = this._consumeAsr(this.asrStream);
    }
    this.emit('ready', { profile: this.profileKey, language: this.language });
  }

  reset(brief) {
    this.interrupt('reset');
    this.brief = brief || '';
    this.history = [{ role: 'system', content: buildInterviewerSystemPrompt(this.brief) }];
    this.turns = [];
    this.recordedTurns = [];
    this._pendingGuestPcm = [];
    this._pendingGuestPcmBytes = 0;
  }

  async _consumeAsr(stream) {
    try {
      for await (const raw of stream) {
        if (this.closed) break;
        if (!isMeaningfulTranscript(raw)) continue;
        const transcript = String(raw).trim();
        // If a previous reply is still running when a new guest utterance lands,
        // cancel it first so the guest always has the floor.
        if (this.speaking) await this.interrupt('guest_utterance');
        await this.handleGuestTurn(transcript);
      }
    } catch (error) {
      if (!this.closed) this.emit('error', error);
    }
  }

  pushAudio(pcmF32Buffer) {
    if (this.closed || !pcmF32Buffer?.byteLength) return;
    const copy = Buffer.from(pcmF32Buffer);
    this._pendingGuestPcm.push(copy);
    this._pendingGuestPcmBytes += copy.byteLength;
    while (this._pendingGuestPcmBytes > MAX_PENDING_GUEST_PCM_BYTES && this._pendingGuestPcm.length > 1) {
      const dropped = this._pendingGuestPcm.shift();
      this._pendingGuestPcmBytes -= dropped.byteLength;
    }
    if (this.speaking) {
      const rms = computeRms(pcmF32Buffer);
      if (rms >= this.bargeInRmsThreshold) {
        this.bargeInFrames += 1;
        if (this.bargeInFrames >= 2) {
          this.bargeInFrames = 0;
          void this.interrupt('barge_in_rms');
        }
      } else {
        this.bargeInFrames = 0;
      }
    }
    if (this.asrStream && typeof this.asrStream.write === 'function') {
      this.asrStream.write(pcmF32Buffer);
    }
  }

  async interrupt(reason = 'client') {
    const cancelledTurnId = this.activeTurnId;
    const wasSpeaking = this.speaking;
    this.activeTurnId += 1;
    this.speaking = false;
    const llmId = this.activeLlmRequestId;
    const ttsId = this.activeTtsRequestId;
    const ttsStream = this.activeTtsStream;
    this.activeLlmRequestId = null;
    this.activeTtsRequestId = null;
    this.activeTtsStream = null;
    if (ttsStream && typeof ttsStream.end === 'function') {
      try { ttsStream.end(); } catch {}
    }
    if (llmId && this.runtime?.cancelRequest) await this.runtime.cancelRequest(llmId);
    if (ttsId && this.runtime?.cancelRequest) await this.runtime.cancelRequest(ttsId);
    if (wasSpeaking || reason === 'client') {
      this.emit('interrupt', { cancelledTurnId, reason, at: Date.now() });
    }
    return { cancelledTurnId, wasSpeaking, reason };
  }

  async handleGuestTurn(guestTranscript) {
    const cleaned = String(guestTranscript || '').trim();
    if (!cleaned) return null;
    const endOfTurnAt = Date.now();
    this.turnCounter += 1;
    this.activeTurnId += 1;
    const turnId = this.activeTurnId;
    this.speaking = true;
    this.bargeInFrames = 0;

    this.history.push({ role: 'user', content: cleaned });
    this.emit('transcript', { turnId, text: cleaned, at: endOfTurnAt });

    const metrics = {
      turnId,
      profile: this.profileKey,
      guestTranscript: cleaned,
      assistantReply: '',
      endOfTurnAt,
      firstTokenMs: null,
      firstAudioMs: null,
      totalMs: null,
      chunks: 0,
      interrupted: false,
    };

    const guestPcm = this._pendingGuestPcmBytes
      ? Buffer.concat(this._pendingGuestPcm)
      : null;
    this._pendingGuestPcm = [];
    this._pendingGuestPcmBytes = 0;
    const guestWav = guestPcm ? resampleF32ToInt16Wav(guestPcm, MIC_SAMPLE_RATE, TTS_SAMPLE_RATE) : null;

    let rawReply = '';
    let pendingText = '';
    let chunkSeq = 0;
    let inThink = false;
    const hostPcmChunks = [];
    let hostSampleRate = TTS_SAMPLE_RATE;

    const emitWav = (samples, sampleRate, spokenText) => {
      if (this.activeTurnId !== turnId || !samples || !samples.length) return;
      const rate = sampleRate || TTS_SAMPLE_RATE;
      hostSampleRate = rate;
      const pcm = int16ArrayToBuffer(samples);
      hostPcmChunks.push(pcm);
      const wav = Buffer.concat([createWavHeader(pcm.length, rate), pcm]);
      if (metrics.firstAudioMs === null) {
        metrics.firstAudioMs = Date.now() - endOfTurnAt;
      }
      chunkSeq += 1;
      metrics.chunks = chunkSeq;
      this.emit('audio', {
        turnId,
        seq: chunkSeq,
        text: spokenText,
        sampleRate: rate,
        wavBase64: wav.toString('base64'),
        bytes: wav.length,
        latencyMs: Date.now() - endOfTurnAt,
      });
    };

    const speakChunk = async (sentence) => {
      const spoken = stripReasoning(sentence);
      if (!spoken || this.activeTurnId !== turnId) return;
      const tts = this.runtime.synthesize({
        modelId: this.models.ttsModelId,
        text: spoken,
      });
      this.activeTtsRequestId = tts.requestId || null;
      const samples = await tts.buffer;
      const sampleRate = (await tts.sampleRate) || TTS_SAMPLE_RATE;
      this.activeTtsRequestId = null;
      emitWav(samples, sampleRate, spoken);
    };

    let ttsStream = null;
    let drainTts = null;
    if (this.runtime.openTtsStream) {
      ttsStream = await this.runtime.openTtsStream(this.models.ttsModelId);
      this.activeTtsStream = ttsStream;
      drainTts = (async () => {
        try {
          for await (const frame of ttsStream) {
            if (this.activeTurnId !== turnId) break;
            if (frame?.buffer?.length) {
              emitWav(frame.buffer, frame.sampleRate || TTS_SAMPLE_RATE, frame.sentenceChunk || '');
            }
          }
        } catch (err) {
          if (this.activeTurnId === turnId) throw err;
        }
      })();
    }

    const queuedSentences = [];
    try {
      const completion = this.runtime.startCompletion({
        modelId: this.models.llmModelId,
        history: this.history,
        profile: this.models.profile,
      });
      this.activeLlmRequestId = completion.requestId || null;

      for await (const token of completion.tokenStream) {
        if (this.activeTurnId !== turnId) {
          metrics.interrupted = true;
          break;
        }
        const piece = String(token || '');
        if (metrics.firstTokenMs === null && piece.trim()) {
          metrics.firstTokenMs = Date.now() - endOfTurnAt;
        }
        rawReply += piece;
        if (piece.includes('<think>')) inThink = true;
        if (!inThink) {
          this.emit('token', { turnId, token: piece });
          pendingText += piece;
          const { sentences, remainder } = extractSpokenSentences(pendingText);
          pendingText = remainder;
          queuedSentences.push(...sentences);
        }
        if (piece.includes('</think>')) {
          inThink = false;
          const after = piece.split('</think>').pop() || '';
          pendingText += after;
        }
      }
      this.activeLlmRequestId = null;

      if (pendingText.trim()) queuedSentences.push(pendingText.trim());
      // Speak each sentence after completion.tokenStream closes so the QVAC
      // sidecar never interleaves an open LLM stream with a unary TTS call.
      for (const sentence of queuedSentences) {
        if (this.activeTurnId !== turnId) {
          metrics.interrupted = true;
          break;
        }
        await speakChunk(sentence);
      }
    } catch (error) {
      if (this.activeTurnId !== turnId) {
        metrics.interrupted = true;
      } else {
        this.emit('error', error);
        throw error;
      }
    } finally {
      this.activeLlmRequestId = null;
      this.activeTtsRequestId = null;
      this.activeTtsStream = null;
      if (this.activeTurnId === turnId) this.speaking = false;
      else metrics.interrupted = true;
    }

    const finalReply = stripReasoning(rawReply);
    metrics.assistantReply = finalReply;
    metrics.totalMs = Date.now() - endOfTurnAt;
    if (finalReply) {
      this.history.push({ role: 'assistant', content: finalReply });
    }
    const hostPcm = hostPcmChunks.length ? Buffer.concat(hostPcmChunks) : null;
    const hostWav = hostPcm ? Buffer.concat([createWavHeader(hostPcm.length, hostSampleRate), hostPcm]) : null;
    this.recordedTurns.push({
      turnId,
      guestTranscript: cleaned,
      guestWav,
      assistantReply: finalReply,
      hostWav,
      at: endOfTurnAt,
    });
    this.turns.push(metrics);
    this.emit('turn_complete', metrics);
    return metrics;
  }

  exportPacket(inboxDir, {
    headline = '',
    guestName = 'Guest',
    guestTitle = '',
    hostName = 'Alice',
    room = 'desk',
    sourceUrl = 'https://dap.news',
    brief = '',
  } = {}) {
    if (!inboxDir) throw new Error('inboxDir is required to export an interview');
    if (!this.recordedTurns.length) {
      throw new Error('no completed interview turns to export');
    }
    const cleanRoom = VALID_ROOMS.has(String(room || '').toLowerCase())
      ? String(room).toLowerCase()
      : 'desk';
    const cleanGuest = String(guestName || 'Guest').trim() || 'Guest';
    const cleanHost = String(hostName || 'Alice').trim() || 'Alice';
    const cleanHeadline = String(headline || '').trim() || `Live interview with ${cleanGuest}`;
    const createdAt = new Date().toISOString();
    const digest = createHash('sha256')
      .update(`${createdAt}\n${cleanHeadline}\n${this.recordedTurns.length}`)
      .digest('hex')
      .slice(0, 12);
    const id = `interview-${digest}`;

    mkdirSync(inboxDir, { recursive: true });
    const stageDir = join(inboxDir, `.tmp-${id}`);
    const finalDir = join(inboxDir, id);
    mkdirSync(stageDir, { recursive: true });

    const turns = [];
    let seq = 0;
    for (const item of this.recordedTurns) {
      if (item.guestTranscript) {
        const entry = {
          speaker: 'guest',
          name: cleanGuest,
          text: item.guestTranscript,
        };
        if (item.guestWav?.length) {
          const filename = `turn-${String(seq).padStart(2, '0')}-guest.wav`;
          writeFileSync(join(stageDir, filename), item.guestWav);
          entry.audio = filename;
        }
        turns.push(entry);
        seq += 1;
      }
      if (item.assistantReply) {
        const entry = {
          speaker: 'host',
          name: cleanHost,
          text: item.assistantReply,
        };
        if (item.hostWav?.length) {
          const filename = `turn-${String(seq).padStart(2, '0')}-host.wav`;
          writeFileSync(join(stageDir, filename), item.hostWav);
          entry.audio = filename;
        }
        turns.push(entry);
        seq += 1;
      }
    }

    const packet = {
      id,
      createdAt,
      room: cleanRoom,
      headline: cleanHeadline,
      caption: guestTitle ? `${cleanGuest}, ${guestTitle}` : `Interview with ${cleanGuest}`,
      guestName: cleanGuest,
      guestTitle: String(guestTitle || '').trim(),
      hostName: cleanHost,
      sourceUrl: String(sourceUrl || 'https://dap.news').trim() || 'https://dap.news',
      brief: String(brief || this.brief || '').trim(),
      turns,
    };
    writeFileSync(join(stageDir, 'interview.json'), `${JSON.stringify(packet, null, 2)}\n`, 'utf8');
    renameSync(stageDir, finalDir);
    return { id, path: finalDir, turns: turns.length, packet };
  }

  async close() {
    if (this.closed) return;
    this.closed = true;
    await this.interrupt('close');
    if (this.asrStream && typeof this.asrStream.end === 'function') {
      try { this.asrStream.end(); } catch {}
    }
    if (this.models && this.runtime?.unloadModels) {
      await this.runtime.unloadModels(this.models);
      this.models = null;
    }
  }
}
