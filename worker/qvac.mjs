/**
 * QVAC worker for Alice's News.
 *
 * Protocol: one JSON request per line on stdin, one JSON response per line on
 * stdout. Logs go to stderr. Every response echoes the request id.
 *
 * Ops:
 *   {"id":"r1","op":"write","story":{...}}
 *   {"id":"r1","op":"localize","headline":...,"caption":...,"beats":[...],"language":"es"}
 *
 * Responses:
 *   {"id":"r1","ok":true,"result":{"text":"<raw model text>"}}
 *   {"id":"r1","ok":false,"error":"concise error"}
 *
 * Both ops ask the local Qwen model for a single JSON object and return the
 * raw text; Python does reasoning-block stripping, JSON parsing, validation,
 * beat-ID derivation and retry.
 */
import readline from 'node:readline';
import {
  close as closeQvac,
  completion,
  getLoadedModelInfo,
  loadModel,
  unloadModel,
  QWEN3_5_9B_MULTIMODAL_Q4_K_M,
} from '@qvac/sdk';

const MODEL_ID = QWEN3_5_9B_MULTIMODAL_Q4_K_M;
const log = (msg) => process.stderr.write(`[qvac-worker] ${msg}\n`);

const WRITE_SCHEMA = {
  name: 'broadcast_story',
  schema: {
    type: 'object',
    properties: {
      headline: { type: 'string', minLength: 1 },
      caption: { type: 'string', minLength: 1 },
      sentences: {
        type: 'array',
        items: { type: 'string', minLength: 1 },
        minItems: 3,
        maxItems: 3,
      },
      beats: {
        type: 'array',
        minItems: 2,
        maxItems: 2,
        items: {
          type: 'object',
          properties: {
            sentence_start: { type: 'integer', minimum: 0 },
            sentence_end: { type: 'integer', minimum: 0 },
            visual_brief: { type: 'string', minLength: 1 },
          },
          required: ['sentence_start', 'sentence_end', 'visual_brief'],
          additionalProperties: false,
        },
      },
    },
    required: ['headline', 'caption', 'sentences', 'beats'],
    additionalProperties: false,
  },
};

const LOCALIZE_SCHEMA = {
  name: 'localized_broadcast_story',
  schema: {
    type: 'object',
    properties: {
      headline: { type: 'string', minLength: 1 },
      caption: { type: 'string', minLength: 1 },
      beats: {
        type: 'array',
        minItems: 1,
        items: {
          type: 'object',
          properties: { text: { type: 'string', minLength: 1 } },
          required: ['text'],
          additionalProperties: false,
        },
      },
    },
    required: ['headline', 'caption', 'beats'],
    additionalProperties: false,
  },
};

function respond(response) {
  process.stdout.write(`${JSON.stringify(response)}\n`);
}

let modelIdPromise;
let ownedModelId = null;
async function ensureModelLoaded() {
  if (!modelIdPromise) {
    modelIdPromise = (async () => {
      try {
        const info = await getLoadedModelInfo({ modelId: MODEL_ID });
        if (info) {
          log('model already loaded in the local runtime; reusing it');
          return MODEL_ID;
        }
      } catch {
        log('model not loaded yet; loading it');
      }
      const loadedId = await loadModel({
        modelSrc: MODEL_ID,
        modelType: 'llm',
        modelConfig: { ctxSize: 8192, flashAttention: 'on' },
      });
      ownedModelId = loadedId;
      return loadedId;
    })();
  }
  return modelIdPromise;
}

async function askModel(prompt, schema, { temperature = 0.4, predict = 2048 } = {}) {
  const modelId = await ensureModelLoaded();
  const run = completion({
    modelId,
    history: [{ role: 'user', content: prompt }],
    captureThinking: false,
    responseFormat: {
      type: 'json_schema',
      jsonSchema: { name: schema.name, schema: schema.schema },
    },
    generationParams: {
      temperature,
      topK: 40,
      topP: 0.9,
      predict,
      reasoningBudget: 0,
    },
  });
  const final = await run.final;
  const text = (final.contentText || final.raw?.fullText || '').trim();
  if (!text) throw new Error('model returned no text');
  return text;
}

function storyFields(story) {
  const required = ['id', 'title', 'synopsis'];
  for (const key of required) {
    if (typeof story?.[key] !== 'string' || !story[key].trim()) {
      throw new Error(`story.${key} is required`);
    }
  }
  return [
    `id: ${story.id}`,
    `title: ${story.title}`,
    `synopsis: ${story.synopsis}`,
    story.whyItMatters ? `whyItMatters: ${story.whyItMatters}` : null,
    story.pulse ? `pulse: ${story.pulse}` : null,
    story.room ? `room: ${story.room}` : null,
  ].filter(Boolean).join('\n');
}

function writePrompt(story, previousError) {
  const retry = previousError
    ? `\nYour previous response was invalid: ${previousError}\nRespond again with ONLY the JSON object.`
    : '';
  return `You write broadcast news copy for a local multilingual news channel.${retry}

Using ONLY the story fields below, write exactly 3 factual broadcast sentences about the story. Then group consecutive sentences into two visual beats for illustrations that change as narration advances.

Story fields:
${storyFields(story)}

Respond with ONLY one JSON object — no markdown fences, no commentary, no reasoning outside the JSON — with exactly these keys:
{
  "headline": "<short broadcast headline>",
  "caption": "<very short on-screen caption>",
  "sentences": ["<sentence 1>", "<sentence 2>"],
  "beats": [{"sentence_start": 0, "sentence_end": 1, "visual_brief": "<first editorial illustration>"}, {"sentence_start": 2, "sentence_end": 2, "visual_brief": "<second editorial illustration>"}]
}

Rules:
- Sentences must be factual and based only on the supplied fields; invent nothing.
- Beat ranges are inclusive, zero-based indices into "sentences": contiguous, ordered, covering every sentence exactly once.
- Never split a sentence across beats. Always use exactly these two ranges: sentences 0-1 for beat one and sentence 2 for beat two.
- Each visual_brief describes a different relevant editorial illustration for its beat: no lettering or text inside the image, no invented reporting.`;
}

function localizePrompt(req, previousError) {
  const retry = previousError
    ? `\nYour previous response was invalid: ${previousError}\nRespond again with ONLY the JSON object.`
    : '';
  const beats = Array.isArray(req.beats) ? req.beats : [];
  const lines = beats.map((beat, i) => `${i + 1}. "${String(beat.text ?? '').replace(/"/g, '\\"')}"`);
  return `Localize broadcast news copy into the target language "${req.language || 'es'}".${retry}

English headline: "${req.headline}"
English caption: "${req.caption}"
English beat texts (one entry per visual beat, in order):
${lines.join('\n')}

Respond with ONLY one JSON object — no markdown fences, no commentary — with exactly these keys:
{
  "headline": "<localized headline>",
  "caption": "<localized caption>",
  "beats": [{"text": "<localized text for beat 1>"}, {"text": "<localized text for beat 2>"}]
}

Rules:
- Produce exactly ${beats.length} localized beat texts, one per English beat, in the same order.
- Do not reorder, merge, split, add, or remove beats.
- Each beat text is the natural translation of that beat's sentences, joined with spaces.
- Keep proper names and product names appropriate for the target language; translate everything else.`;
}

const rl = readline.createInterface({ input: process.stdin });

rl.on('line', async (line) => {
  const trimmed = line.trim();
  if (!trimmed) return;
  let req;
  try {
    req = JSON.parse(trimmed);
  } catch {
    log('ignoring non-JSON stdin line');
    return;
  }
  const { id, op } = req;
  if (typeof id !== 'string' || !id) {
    respond({ id: id ?? '', ok: false, error: 'request id missing' });
    return;
  }
  log(`request ${id} op=${op}`);
  try {
    let prompt;
    if (op === 'write') {
      prompt = writePrompt(req.story || {}, req.previous_error);
    } else if (op === 'localize') {
      prompt = localizePrompt(req, req.previous_error);
    } else {
      throw new Error(`unknown op: ${JSON.stringify(op)}`);
    }
    const schema = op === 'write' ? WRITE_SCHEMA : LOCALIZE_SCHEMA;
    const text = await askModel(prompt, schema);
    respond({ id, ok: true, result: { text } });
    log(`request ${id} done`);
  } catch (err) {
    const message = err && err.message ? String(err.message) : String(err);
    log(`request ${id} failed: ${message}`);
    respond({ id, ok: false, error: message.slice(0, 500) });
  }
});

rl.on('close', async () => {
  log('stdin closed; closing QVAC');
  try {
    if (ownedModelId) {
      await unloadModel({ modelId: ownedModelId, clearStorage: false });
      ownedModelId = null;
    }
    await closeQvac();
  } finally {
    process.exit(0);
  }
});