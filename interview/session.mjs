/**
 * Live interview QVAC session engine (off-channel prototype).
 *
 * Pipeline: 16 kHz f32le PCM -> Whisper Tiny + Silero VAD -> warm LLM
 * (Llama 3.2 1B or Qwen3.5 9B) -> sentence-streamed Supertonic 3 TTS ->
 * 24 kHz WAV chunks with barge-in interruption and latency telemetry.
 */

import { EventEmitter } from 'node:events';

export const MIC_SAMPLE_RATE = 16000;
export const TTS_SAMPLE_RATE = 24000;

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

    let rawReply = '';
    let pendingText = '';
    let chunkSeq = 0;
    let inThink = false;

    const emitWav = (samples, sampleRate, spokenText) => {
      if (this.activeTurnId !== turnId || !samples || !samples.length) return;
      const wav = pcmToWav(samples, sampleRate || TTS_SAMPLE_RATE);
      if (metrics.firstAudioMs === null) {
        metrics.firstAudioMs = Date.now() - endOfTurnAt;
      }
      chunkSeq += 1;
      metrics.chunks = chunkSeq;
      this.emit('audio', {
        turnId,
        seq: chunkSeq,
        text: spokenText,
        sampleRate: sampleRate || TTS_SAMPLE_RATE,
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
    this.turns.push(metrics);
    this.emit('turn_complete', metrics);
    return metrics;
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
