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
      // Beats hold their own sentences, so coverage and ordering are structural:
      // Python flattens them and derives sentence ranges and beat IDs.
      beats: {
        type: 'array',
        minItems: 1,
        maxItems: 2,
        items: {
          type: 'object',
          properties: {
            sentences: {
              type: 'array',
              items: { type: 'string', minLength: 1 },
              minItems: 1,
              maxItems: 3,
            },
            visual_brief: { type: 'string', minLength: 1 },
          },
          required: ['sentences', 'visual_brief'],
          additionalProperties: false,
        },
      },
    },
    required: ['headline', 'caption', 'beats'],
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

// The grammar pins the localized beat count to the English one.
function localizeSchema(beats) {
  const count = Array.isArray(beats) && beats.length ? beats.length : 1;
  const schema = structuredClone(LOCALIZE_SCHEMA);
  Object.assign(schema.schema.properties.beats, { minItems: count, maxItems: count });
  return schema;
}

// The parent closed its end (it exited or was restarted): stop quietly.
process.stdout.on('error', (error) => {
  if (error.code === 'EPIPE') process.exit(0);
  throw error;
});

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
      const options = {
        modelSrc: MODEL_ID,
        modelType: 'llm',
        modelConfig: { ctxSize: 8192, flashAttention: 'on' },
      };
      let loadedId;
      try {
        loadedId = await loadModel(options);
      } catch (error) {
        // A load occasionally times out inside the runtime; one retry is enough.
        log(`model load failed (${error?.message || error}); retrying once`);
        await new Promise((resolve) => setTimeout(resolve, 2000));
        loadedId = await loadModel(options);
      }
      ownedModelId = loadedId;
      return loadedId;
    })();
    // Do not cache a failed load: the next request tries again.
    modelIdPromise.catch(() => { modelIdPromise = undefined; });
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

Using ONLY the story fields below, write 2 to 4 factual broadcast sentences about the story, grouped into one or two visual beats. Each beat is shown with one illustration while its sentences are read.

Story fields:
${storyFields(story)}

Respond with ONLY one JSON object — no markdown fences, no commentary, no reasoning outside the JSON — with exactly these keys:
{
  "headline": "<short broadcast headline>",
  "caption": "<very short on-screen caption>",
  "beats": [
    {"sentences": ["<sentence>", "<sentence>"], "visual_brief": "<illustration for these sentences>"},
    {"sentences": ["<sentence>"], "visual_brief": "<a different illustration>"}
  ]
}

Rules:
- Sentences must be factual and based only on the supplied fields; invent nothing.
- Write 2 to 4 sentences in total, in reading order.
- Use one beat when the story has a single visual idea; use two beats only when it has two distinct visual moments.
- Each visual_brief describes one concrete scene a painter could illustrate: people, places, objects and actions that fit the story.
- A visual_brief never asks for written words: no headlines, titles, captions, labels, signs, banners, slogans, logos, quoted text, charts, diagrams, infographics, or side-by-side comparison panels. Screens and documents may appear in the background but are never the subject.`;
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
  "beats": [${beats.map((_, i) => `{"text": "<localized text for beat ${i + 1}>"}`).join(', ')}]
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
    const schema = op === 'write' ? WRITE_SCHEMA : localizeSchema(req.beats);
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