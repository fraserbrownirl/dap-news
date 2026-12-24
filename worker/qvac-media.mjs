import readline from 'node:readline';
import { mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { dirname } from 'node:path';
import {
  ABOT_WORLD_0_5B_LF_TAEHV_VAE,
  ABOT_WORLD_0_5B_LF_WAN_VAE,
  ABOT_WORLD_0_5B_Q8_0,
  CLIP_VISION_H,
  close as closeQvac,
  diffusion,
  FLUX_2_KLEIN_4B_Q4_0,
  FLUX_2_KLEIN_4B_VAE,
  GEMMA_3_12B_Q4_K_XL,
  loadModel,
  LTX_2_3_22B_DISTILLED_EMBEDDINGS_CONNECTORS,
  LTX_2_3_22B_Q5_K_M,
  LTX_2_3_AUDIO_VAE,
  LTX_2_3_VIDEO_VAE,
  QWEN3_4B_Q4_K_M,
  textToSpeech,
  TTS_MULTILINGUAL_SUPERTONIC3_Q8_0,
  UMT5_XXL_ENC_Q8_0,
  unloadModel,
  video,
  WAN2_1_I2V_14B_480P_Q4_K_M,
  WAN_2_1_COMFYUI_REPACKAGED_VAE,
  worldCreateScene,
  worldStep,
} from '@qvac/sdk';

const HF = 'https://huggingface.co';
const FLUX_3_KLEIN_Q8_0 = `${HF}/leejet/flux-3-image-klein-GGUF/resolve/1c2ad2f9b9247ccca6506a23bdb033fdb0873321/flux3-image-klein-Q8_0.gguf`;
const QWEN3_VL_4B_Q4_K_M = `${HF}/Qwen/Qwen3-VL-4B-Instruct-GGUF/resolve/1cd86afb9a95c410a6038ab3b40d8b578c892266/Qwen3VL-4B-Instruct-Q4_K_M.gguf`;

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
let videoModel = null;
let worldModel = null;
let speechProgress = -1;
let imageProgress = -1;
let videoProgress = -1;
let worldProgress = -1;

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

async function releaseVideo() {
  if (!videoModel) return;
  const loaded = videoModel;
  try {
    await unloadModel({ modelId: loaded.id, clearStorage: false });
  } finally {
    videoModel = null;
  }
}

async function releaseWorld() {
  if (!worldModel) return;
  const loaded = worldModel;
  try {
    await unloadModel({ modelId: loaded.id, clearStorage: false });
  } finally {
    worldModel = null;
  }
}

// Supertonic defaults to every host CPU core, which starves CPU-quota containers.
// QVAC_SPEECH_DEVICE=gpu offloads it, QVAC_SPEECH_THREADS caps its CPU threads,
// and QVAC_SPEECH_STEPS overrides the inference steps.
function speechPlacement() {
  const threads = Number.parseInt(process.env.QVAC_SPEECH_THREADS || '', 10);
  const onGpu = process.env.QVAC_SPEECH_DEVICE === 'gpu';
  const steps = Number.parseInt(process.env.QVAC_SPEECH_STEPS || '', 10);
  return {
    // At 5 steps CUDA speech is measurably less intelligible than CPU speech;
    // 16 closes the gap and costs about 0.3 s per beat.
    ttsNumInferenceSteps: steps > 0 ? steps : (onGpu ? 16 : 5),
    ...(onGpu ? { useGpu: true } : {}),
    ...(threads > 0 ? { threads } : {}),
  };
}

async function logSpeechBackend(result) {
  if (!speechModel || speechModel.backendLogged) return;
  speechModel.backendLogged = true;
  const wantsGpu = process.env.QVAC_SPEECH_DEVICE === 'gpu';
  try {
    const stats = await result.stats;
    if (stats?.backendDevice === undefined) return;
    const onGpu = stats.backendDevice === 1;
    log(`speech backend: ${onGpu ? 'gpu' : 'cpu'} (id ${stats.backendId})`);
    if (wantsGpu && !onGpu) log('WARNING: GPU speech was requested but fell back to CPU');
  } catch {
    // Diagnostics only; never fail narration.
  }
}

async function ensureSpeech(language, sampleRate, voice = 'F1') {
  if (
    speechModel?.language === language
    && speechModel.sampleRate === sampleRate
    && speechModel.voice === voice
  ) {
    return speechModel.id;
  }
  await releaseSpeech();
  const id = await loadOnceMore({
    modelSrc: TTS_MULTILINGUAL_SUPERTONIC3_Q8_0,
    modelConfig: {
      ttsEngine: 'supertonic',
      language,
      voice,
      ttsSpeed: 1.0,
      ...speechPlacement(),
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
  speechModel = { id, language, sampleRate, voice };
  log(`speech model loaded for ${language} (${voice}): ${id}`);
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
  const voice = typeof request.voice === 'string' && request.voice.trim() ? request.voice.trim() : 'F1';
  const sampleRate = Number.isInteger(request.sampleRate) ? request.sampleRate : undefined;
  const modelId = await ensureSpeech(language, sampleRate, voice);
  const result = textToSpeech({
    modelId,
    text: request.text,
    inputType: 'text',
    stream: false,
  });
  const pcm = await result.buffer;
  const producedRate = (await result.sampleRate) ?? sampleRate ?? 44100;
  if (!pcm || pcm.length === 0) throw new Error('TTS returned an empty buffer');
  await logSpeechBackend(result);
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

async function ensureImage(engine = process.env.QVAC_IMAGE_ENGINE || 'flux2') {
  if (imageModel?.engine === engine) return imageModel.id;
  await releaseImage();
  const isFlux3 = engine === 'flux3';
  const id = await loadOnceMore(
    isFlux3
      ? {
          modelSrc: process.env.QVAC_FLUX3_MODEL || FLUX_3_KLEIN_Q8_0,
          modelType: 'sdcpp-generation',
          modelConfig: {
            device: 'gpu',
            threads: 4,
            llmModelSrc: process.env.QVAC_FLUX3_LLM || QWEN3_VL_4B_Q4_K_M,
            vaeModelSrc: FLUX_2_KLEIN_4B_VAE,
            flashAttention: true,
          },
          onProgress: (progress) => {
            const percentage = Math.floor(progress.percentage ?? 0);
            if (percentage < 100 && percentage > imageProgress) {
              imageProgress = percentage;
              log(`image (flux3) download ${percentage}%`);
            }
          },
        }
      : {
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
        },
    'image',
  );
  imageModel = { id, engine };
  log(`image model loaded (${engine}): ${id}`);
  return id;
}

async function plate(request) {
  if (typeof request.prompt !== 'string' || !request.prompt.trim()) {
    throw new Error('plate requires a non-empty prompt');
  }
  if (typeof request.output !== 'string' || !request.output.trim()) {
    throw new Error('plate requires an output path');
  }
  const engine = request.engine || process.env.QVAC_IMAGE_ENGINE || 'flux2';
  const isFlux3 = engine === 'flux3';
  const modelId = await ensureImage(engine);
  const options = {
    modelId,
    prompt: request.prompt,
    width: request.width || (isFlux3 ? 1024 : 768),
    height: request.height || (isFlux3 ? 1024 : 768),
    steps: request.steps || (isFlux3 ? 16 : 4),
    cfgScale: 1,
    seed: Number.isFinite(request.seed) ? request.seed : 42,
    ...(isFlux3 ? { samplingMethod: 'euler' } : { guidance: 3.5 }),
  };
  const result = diffusion(options);
  const outputs = await result.outputs;
  if (!outputs?.length || !outputs[0]?.length) throw new Error('diffusion returned no image');
  writeAtomically(request.output, outputs[0]);
  log(`wrote ${request.output} (${engine})`);
  return { path: request.output, profile: isFlux3 ? 'flux_3_klein' : 'flux_2_klein_4b' };
}

async function ensureVideo(engine = 'wan') {
  if (videoModel?.engine === engine) return videoModel.id;
  await releaseSpeech();
  await releaseImage();
  await releaseWorld();
  await releaseVideo();
  const offload = process.env.QVAC_VIDEO_OFFLOAD === '1';
  const isLtx = engine === 'ltx';
  const id = await loadOnceMore(
    isLtx
      ? {
          modelSrc: process.env.QVAC_LTX_MODEL || LTX_2_3_22B_Q5_K_M,
          modelType: 'sdcpp-generation',
          modelConfig: {
            mode: 'video',
            device: 'gpu',
            threads: 4,
            llmModelSrc: process.env.QVAC_LTX_LLM || GEMMA_3_12B_Q4_K_XL,
            vaeModelSrc: LTX_2_3_VIDEO_VAE,
            audioVaeModelSrc: LTX_2_3_AUDIO_VAE,
            embeddingsConnectorsModelSrc: LTX_2_3_22B_DISTILLED_EMBEDDINGS_CONNECTORS,
            diffusionFlashAttention: true,
            offloadToCpu: offload,
            vaeTiling: true,
          },
          onProgress: (progress) => {
            const percentage = Math.floor(progress.percentage ?? 0);
            if (percentage < 100 && percentage > videoProgress) {
              videoProgress = percentage;
              log(`video (ltx) download ${percentage}%`);
            }
          },
        }
      : {
          modelSrc: WAN2_1_I2V_14B_480P_Q4_K_M,
          modelType: 'sdcpp-generation',
          modelConfig: {
            mode: 'video',
            device: 'gpu',
            threads: 4,
            t5XxlModelSrc: UMT5_XXL_ENC_Q8_0,
            vaeModelSrc: WAN_2_1_COMFYUI_REPACKAGED_VAE,
            clipVisionModelSrc: CLIP_VISION_H,
            diffusionFlashAttention: true,
            offloadToCpu: offload,
            ...(offload ? { paramsBackend: 'vae=cpu' } : {}),
            vaeTiling: true,
          },
          onProgress: (progress) => {
            const percentage = Math.floor(progress.percentage ?? 0);
            if (percentage < 100 && percentage > videoProgress) {
              videoProgress = percentage;
              log(`video download ${percentage}%`);
            }
          },
        },
    'video',
  );
  videoModel = { id, engine };
  log(`video model loaded (${engine}): ${id}`);
  return id;
}

async function animate(request) {
  if (typeof request.image !== 'string' || !request.image.trim()) {
    throw new Error('animate requires an init image path');
  }
  if (typeof request.prompt !== 'string' || !request.prompt.trim()) {
    throw new Error('animate requires a non-empty prompt');
  }
  if (typeof request.output !== 'string' || !request.output.trim()) {
    throw new Error('animate requires an output path');
  }
  const engine = request.engine || process.env.QVAC_VIDEO_ENGINE || 'wan';
  if (engine === 'world') {
    const framesDir = `${request.output}.frames`;
    const tape = Array.isArray(request.tape) && request.tape.length ? request.tape : [['W'], ['W'], []];
    const walked = await worldWalk({
      image: request.image,
      prompt: `| cinematic | ${request.prompt}`,
      outputDir: framesDir,
      tape,
      width: request.width || 832,
      height: request.height || 480,
      seed: request.seed,
    });
    return {
      path: framesDir,
      framesDir,
      frames: walked.frames,
      fps: request.fps || 16,
      profile: 'abot_world_0_5b',
    };
  }
  const isLtx = engine === 'ltx';
  const modelId = await ensureVideo(engine);
  const initImage = new Uint8Array(readFileSync(request.image));
  const frames = Number.isInteger(request.frames) ? request.frames : (isLtx ? 145 : 49);
  const fps = Number.isInteger(request.fps) ? request.fps : (isLtx ? 24 : 16);
  const width = Number.isInteger(request.width) ? request.width : (isLtx ? 512 : 832);
  const height = Number.isInteger(request.height) ? request.height : (isLtx ? 512 : 480);
  const steps = Number.isInteger(request.steps) ? request.steps : (isLtx ? 8 : 20);
  const run = video({
    modelId,
    mode: 'img2vid',
    prompt: request.prompt,
    initImage,
    negativePrompt: 'blurry, distorted, low quality, jittery, text, captions, watermark, static, frozen',
    width,
    height,
    videoFrames: frames,
    fps,
    steps,
    strength: 0.85,
    ...(isLtx
      ? { cfgScale: 1.0, temporalTiling: true }
      : { flowShift: 3.0, cfgScale: 6.0, vaeTiling: true }),
    seed: Number.isFinite(request.seed) ? request.seed : 42,
  });
  if (run.progressStream) {
    for await (const { step, totalSteps } of run.progressStream) {
      log(`video (${engine}) step ${step}/${totalSteps}`);
    }
  }
  const outputs = await run.outputs;
  if (!outputs?.length || !outputs[0]?.length) throw new Error('video returned no output');
  writeAtomically(request.output, outputs[0]);
  log(`wrote ${request.output} (${engine})`);
  return {
    path: request.output,
    frames,
    fps,
    profile: isLtx ? 'ltx_2_3_22b' : 'wan_2_1_i2v_14b',
  };
}

async function ensureWorld(seed = 42) {
  if (worldModel) return worldModel.id;
  await releaseSpeech();
  await releaseImage();
  await releaseVideo();
  const id = await loadOnceMore({
    modelSrc: ABOT_WORLD_0_5B_Q8_0,
    modelType: 'sdcpp-generation',
    modelConfig: {
      mode: 'world',
      // Do not swap these two VAEs: taehv decodes streamed blocks; wan vae encodes the first frame.
      taehvModelSrc: ABOT_WORLD_0_5B_LF_TAEHV_VAE,
      t5XxlModelSrc: UMT5_XXL_ENC_Q8_0,
      vaeModelSrc: ABOT_WORLD_0_5B_LF_WAN_VAE,
      world: {
        seed: Number.isFinite(seed) ? seed : 42,
        kvCache: true,
        frameJpegQuality: 85,
      },
    },
    onProgress: (progress) => {
      const percentage = Math.floor(progress.percentage ?? 0);
      if (percentage < 100 && percentage > worldProgress) {
        worldProgress = percentage;
        log(`world download ${percentage}%`);
      }
    },
  }, 'world');
  worldModel = { id };
  log(`world model loaded: ${id}`);
  return id;
}

async function worldWalk(request) {
  if (typeof request.image !== 'string' || !request.image.trim()) {
    throw new Error('world_walk requires a first-frame image path');
  }
  if (typeof request.prompt !== 'string' || !request.prompt.trim()) {
    throw new Error('world_walk requires a non-empty prompt');
  }
  if (typeof request.outputDir !== 'string' || !request.outputDir.trim()) {
    throw new Error('world_walk requires an outputDir path');
  }
  const width = Number.isInteger(request.width) ? request.width : 832;
  const height = Number.isInteger(request.height) ? request.height : 480;
  const seed = Number.isFinite(request.seed) ? request.seed : 42;
  const tape = Array.isArray(request.tape) && request.tape.length ? request.tape : [['W'], ['W', 'L'], ['W']];
  const modelId = await ensureWorld(seed);
  mkdirSync(request.outputDir, { recursive: true });
  const creation = worldCreateScene({
    modelId,
    prompt: request.prompt,
    image: new Uint8Array(readFileSync(request.image)),
    width,
    height,
    returnPack: false,
  });
  await creation.stats;
  let frameNumber = 0;
  for (const keys of tape) {
    const step = worldStep({ modelId, keys });
    for await (const frame of step.frameStream) {
      const name = `frame-${String(frameNumber).padStart(4, '0')}.jpg`;
      writeAtomically(`${request.outputDir}/${name}`, frame);
      frameNumber += 1;
    }
    await step.stats;
  }
  if (frameNumber === 0) throw new Error('world_walk produced zero frames');
  log(`wrote ${frameNumber} world frames to ${request.outputDir}`);
  return {
    path: request.outputDir,
    outputDir: request.outputDir,
    frames: frameNumber,
    width,
    height,
    profile: 'abot_world_0_5b',
  };
}

async function dispatch(request) {
  if (request.op === 'speak') return speak(request);
  if (request.op === 'plate' || request.op === 'image') return plate(request);
  if (request.op === 'animate' || request.op === 'video') return animate(request);
  if (request.op === 'world_walk') return worldWalk(request);
  if (request.op === 'release') {
    if (request.family === 'speech') await releaseSpeech();
    else if (request.family === 'image') await releaseImage();
    else if (request.family === 'video') {
      await releaseVideo();
      await releaseWorld();
    } else if (request.family === 'world') await releaseWorld();
    else {
      await releaseSpeech();
      await releaseImage();
      await releaseVideo();
      await releaseWorld();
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
    await releaseVideo();
    await releaseWorld();
    await closeQvac();
  } finally {
    process.exit(0);
  }
});
