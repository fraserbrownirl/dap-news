import readline from 'node:readline';
import { mkdirSync, writeFileSync } from 'node:fs';
import { dirname } from 'node:path';
import {
  close as closeQvac,
  diffusion,
  FLUX_2_KLEIN_4B_Q4_0,
  FLUX_2_KLEIN_4B_VAE,
  loadModel,
  QWEN3_4B_Q4_K_M,
  textToSpeech,
  TTS_MULTILINGUAL_SUPERTONIC3_Q8_0,
  unloadModel,
} from '@qvac/sdk';
import { createWavHeader, int16ArrayToBuffer } from '../node_modules/@qvac/sdk/dist/examples/tts/utils.js';

const log = (message) => process.stderr.write(`[qvac-media] ${message}\n`);
const respond = (response) => process.stdout.write(`${JSON.stringify(response)}\n`);

let speechModel = null;
let imageModel = null;
let speechProgress = -1;
let imageProgress = -1;

async function releaseSpeech() {
  if (!speechModel) return;
  const loaded = speechModel;
  try {
    await unloadModel({ modelId: loaded.id, clearStorage: false });
  } finally {
    speechModel = null;
  }
}

async function releaseImage() {
  if (!imageModel) return;
  const loaded = imageModel;
  try {
    await unloadModel({ modelId: loaded.id, clearStorage: false });
  } finally {
    imageModel = null;
  }
}

async function ensureSpeech(language) {
  if (speechModel?.language === language) return speechModel.id;
  await releaseSpeech();
  const id = await loadModel({
    modelSrc: TTS_MULTILINGUAL_SUPERTONIC3_Q8_0,
    modelConfig: {
      ttsEngine: 'supertonic',
      language,
      voice: 'F1',
      ttsSpeed: 1.0,
      ttsNumInferenceSteps: 5,
    },
    onProgress: (progress) => {
      const percentage = Math.floor(progress.percentage ?? 0);
      if (percentage < 100 && percentage > speechProgress) {
        speechProgress = percentage;
        log(`speech download ${percentage}%`);
      }
    },
  });
  speechModel = { id, language };
  log(`speech model loaded for ${language}: ${id}`);
  return id;
}

async function speak(request) {
  if (typeof request.text !== 'string' || !request.text.trim()) {
    throw new Error('speak requires non-empty text');
  }
  if (typeof request.output !== 'string' || !request.output.trim()) {
    throw new Error('speak requires an output path');
  }
  const language = request.language || 'en';
  const modelId = await ensureSpeech(language);
  const result = textToSpeech({
    modelId,
    text: request.text,
    inputType: 'text',
    stream: false,
  });
  const pcm = await result.buffer;
  const sampleRate = (await result.sampleRate) ?? 44100;
  if (!pcm || pcm.length === 0) throw new Error('TTS returned an empty buffer');
  const audio = int16ArrayToBuffer(pcm);
  const wav = Buffer.concat([createWavHeader(audio.length, sampleRate), audio]);
  mkdirSync(dirname(request.output), { recursive: true });
  writeFileSync(request.output, wav);
  const durationSeconds = pcm.length / sampleRate;
  log(`wrote ${request.output}: ${durationSeconds.toFixed(2)}s at ${sampleRate} Hz`);
  return {
    path: request.output,
    sampleRate,
    samples: pcm.length,
    durationSeconds,
    language,
    profile: 'supertonic3',
  };
}

async function ensureImage() {
  if (imageModel) return imageModel.id;
  const id = await loadModel({
    modelSrc: FLUX_2_KLEIN_4B_Q4_0,
    modelType: 'sdcpp-generation',
    modelConfig: {
      device: 'gpu',
      threads: 4,
      llmModelSrc: QWEN3_4B_Q4_K_M,
      vaeModelSrc: FLUX_2_KLEIN_4B_VAE,
    },
    onProgress: (progress) => {
      const percentage = Math.floor(progress.percentage ?? 0);
      if (percentage < 100 && percentage > imageProgress) {
        imageProgress = percentage;
        log(`image download ${percentage}%`);
      }
    },
  });
  imageModel = { id };
  log(`image model loaded: ${id}`);
  return id;
}

async function plate(request) {
  if (typeof request.prompt !== 'string' || !request.prompt.trim()) {
    throw new Error('plate requires a non-empty prompt');
  }
  if (typeof request.output !== 'string' || !request.output.trim()) {
    throw new Error('plate requires an output path');
  }
  const modelId = await ensureImage();
  const result = diffusion({
    modelId,
    prompt: request.prompt,
    width: request.width || 768,
    height: request.height || 768,
    steps: request.steps || 20,
    guidance: 3.5,
    cfgScale: 1,
    seed: Number.isFinite(request.seed) ? request.seed : 42,
  });
  const outputs = await result.outputs;
  if (!outputs?.length || !outputs[0]?.length) throw new Error('diffusion returned no image');
  mkdirSync(dirname(request.output), { recursive: true });
  writeFileSync(request.output, outputs[0]);
  log(`wrote ${request.output}`);
  return { path: request.output, profile: 'flux_2_klein_4b' };
}

async function dispatch(request) {
  if (request.op === 'speak') return speak(request);
  if (request.op === 'plate' || request.op === 'image') return plate(request);
  if (request.op === 'release') {
    if (request.family === 'speech') await releaseSpeech();
    else if (request.family === 'image') await releaseImage();
    else {
      await releaseSpeech();
      await releaseImage();
    }
    return { released: request.family || 'all' };
  }
  throw new Error(`unknown op: ${request.op}`);
}

const rl = readline.createInterface({ input: process.stdin });
rl.on('line', async (line) => {
  if (!line.trim()) return;
  let request;
  try {
    request = JSON.parse(line);
  } catch {
    respond({ id: null, ok: false, error: 'request is not valid JSON' });
    return;
  }
  const id = request.id;
  try {
    const result = await dispatch(request);
    respond({ id, ok: true, result });
  } catch (error) {
    const message = String(error?.message || error);
    log(`request ${id} failed: ${message}`);
    respond({ id, ok: false, error: message.slice(0, 500) });
  }
});

rl.on('close', async () => {
  try {
    await releaseSpeech();
    await releaseImage();
    await closeQvac();
  } finally {
    process.exit(0);
  }
});
