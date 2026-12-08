import readline from 'node:readline';
import { mkdirSync, renameSync, writeFileSync } from 'node:fs';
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

function createWavHeader(dataLength, sampleRate) {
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

function int16ArrayToBuffer(samples) {
  const buffer = Buffer.alloc(samples.length * 2);
  for (let i = 0; i < samples.length; i += 1) {
    const value = Math.max(-32768, Math.min(32767, Math.round(samples[i] ?? 0)));
    buffer.writeInt16LE(value, i * 2);
  }
  return buffer;
}

const log = (message) => process.stderr.write(`[qvac-media] ${message}\n`);
const respond = (response) => process.stdout.write(`${JSON.stringify(response)}\n`);
// The parent closed its end (it exited or was restarted): stop quietly.
process.stdout.on('error', (error) => {
  if (error.code === 'EPIPE') process.exit(0);
  throw error;
});

// Write via a temporary name so an interrupted run never leaves a partial file
// under the final name; the producer treats an existing file as finished.
function writeAtomically(path, bytes) {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(`${path}.part`, bytes);
  renameSync(`${path}.part`, path);
}

// A model load occasionally times out inside the runtime; one retry is enough.
async function loadOnceMore(options, family) {
  try {
    return await loadModel(options);
  } catch (error) {
    log(`${family} model load failed (${error?.message || error}); retrying once`);
    await new Promise((resolve) => setTimeout(resolve, 2000));
    return loadModel(options);
  }
}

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

async function ensureSpeech(language, sampleRate) {
  if (speechModel?.language === language && speechModel.sampleRate === sampleRate) return speechModel.id;
  await releaseSpeech();
  const id = await loadOnceMore({
    modelSrc: TTS_MULTILINGUAL_SUPERTONIC3_Q8_0,
    modelConfig: {
      ttsEngine: 'supertonic',
      language,
      voice: 'F1',
      ttsSpeed: 1.0,
      ttsNumInferenceSteps: 5,
      // Speech carries nothing audible above 12 kHz; 24 kHz halves the files.
      ...(sampleRate ? { outputSampleRate: sampleRate } : {}),
    },
    onProgress: (progress) => {
      const percentage = Math.floor(progress.percentage ?? 0);
      if (percentage < 100 && percentage > speechProgress) {
        speechProgress = percentage;
        log(`speech download ${percentage}%`);
      }
    },
  }, 'speech');
  speechModel = { id, language, sampleRate };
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
  const sampleRate = Number.isInteger(request.sampleRate) ? request.sampleRate : undefined;
  const modelId = await ensureSpeech(language, sampleRate);
  const result = textToSpeech({
    modelId,
    text: request.text,
    inputType: 'text',
    stream: false,
  });
  const pcm = await result.buffer;
  const producedRate = (await result.sampleRate) ?? sampleRate ?? 44100;
  if (!pcm || pcm.length === 0) throw new Error('TTS returned an empty buffer');
  const audio = int16ArrayToBuffer(pcm);
  const wav = Buffer.concat([createWavHeader(audio.length, producedRate), audio]);
  writeAtomically(request.output, wav);
  const durationSeconds = pcm.length / producedRate;
  log(`wrote ${request.output}: ${durationSeconds.toFixed(2)}s at ${producedRate} Hz`);
  return {
    path: request.output,
    sampleRate: producedRate,
    samples: pcm.length,
    durationSeconds,
    language,
    profile: 'supertonic3',
  };
}

async function ensureImage() {
  if (imageModel) return imageModel.id;
  const id = await loadOnceMore({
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
  }, 'image');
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
    steps: request.steps || 4,
    guidance: 3.5,
    cfgScale: 1,
    seed: Number.isFinite(request.seed) ? request.seed : 42,
  });
  const outputs = await result.outputs;
  if (!outputs?.length || !outputs[0]?.length) throw new Error('diffusion returned no image');
  writeAtomically(request.output, outputs[0]);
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
