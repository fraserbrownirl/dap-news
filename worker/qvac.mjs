/**
 * QVAC worker for Alice's News.
 *
 * Protocol: one JSON request per line on stdin, one JSON response per line on
 * stdout. Logs go to stderr. Every response echoes the request id.
 *
 * Ops:
 *   {"id":"r1","op":"adapt","story":{...},"sources":[{"id":"S0",...}]}
 *   {"id":"r1","op":"chunk","source":{"author":...,"title":...,"url":...,"sentences":[...]}}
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

const ADAPT_SCHEMA = {
  name: 'broadcast_adaptation',
  schema: {
    type: 'object',
    properties: {
      skip: { type: 'boolean' },
      skip_reason: { type: 'string' },
      headline: { type: 'string' },
      caption: { type: 'string' },
      beats: {
        type: 'array',
        items: {
          type: 'object',
          properties: {
            source_entry_id: { type: 'string', minLength: 1 },
            text: { type: 'string', minLength: 1 },
            visual_brief: { type: 'string', minLength: 1 },
          },
          required: ['source_entry_id', 'text', 'visual_brief'],
          additionalProperties: false,
        },
      },
    },
    required: ['skip', 'skip_reason', 'headline', 'caption', 'beats'],
    additionalProperties: false,
  },
};

const CHUNK_SCHEMA = {
  name: 'source_chunks',
  schema: {
    type: 'object',
    properties: {
      headline: { type: 'string', minLength: 1 },
      caption: { type: 'string', minLength: 1 },
      // Unbounded visual chunks referencing verbatim source sentence indices.
      // Python slices the original sentences directly so Qwen never rewrites copy.
      chunks: {
        type: 'array',
        minItems: 1,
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
    required: ['headline', 'caption', 'chunks'],
    additionalProperties: false,
  },
};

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

function adaptPrompt(req, previousError) {
  const retry = previousError
    ? `\nYour previous response was invalid: ${previousError}\nRespond again with ONLY the JSON object.`
    : '';
  const story = req.story || {};
  const sources = Array.isArray(req.sources) ? req.sources : [];
  if (!sources.length) throw new Error('adapt requires a non-empty sources list');
  const allowSkip = req.allow_skip !== false && !req.continuation;
  const continuation = Boolean(req.continuation);

  const storyMeta = [
    story.title ? `feed_title: ${story.title}` : null,
    story.synopsis ? `feed_synopsis: ${story.synopsis}` : null,
    story.whyItMatters ? `why_it_matters: ${story.whyItMatters}` : null,
    story.pulse ? `pulse: ${story.pulse}` : null,
    story.room ? `room: ${story.room}` : null,
  ].filter(Boolean).join('\n');

  const sourceBlocks = sources.map((src) => {
    const header = [
      `[${src.id}]`,
      `kind=${src.kind || 'post'}`,
      src.author ? `author=${src.author}` : null,
      src.handle ? `handle=${src.handle}` : null,
      src.title ? `title=${src.title}` : null,
    ].filter(Boolean).join(' | ');
    return `${header}\n${String(src.text || '').trim()}`;
  }).join('\n\n---\n\n');

  const validIds = sources.map((s) => s.id).join(', ');
  const skipGuidance = allowSkip
    ? `- Promotional / non-news filter: set "skip": true, "skip_reason": "<short reason>", "headline": "", "caption": "", "beats": [] ONLY when the ENTIRE item is non-news promotional material (a paid course, workshop or hackathon sign-up ad, generic product marketing, newsletter/waitlist plug, or event schedule with no journalistic news value). If a real news story merely links to a marketing or sign-up page, do NOT skip the story — report the real news from the posts and ignore the page's FAQ, CTA, or testimonial boilerplate.`
    : `- Do NOT skip this story: set "skip": false and "skip_reason": "" and produce at least one broadcast beat.`;

  const continuationGuidance = continuation
    ? `- This is a continuation batch of additional follow-up sources for an already-introduced story. Do NOT repeat the opening lead; pick up smoothly with reactions, added details, or updates from these sources.`
    : `- Beat 0 must be a crisp, present-tense broadcast lead that tells a viewer who just tuned in what happened and why it matters right now. End the final beat on a clean takeaway or what comes next.`;

  return `You are a senior broadcast news editor adapting raw social posts and web reporting into a crisp, engaging live television script in the style of BBC News Live.${retry}

Your script will be shown on screen AND read aloud word-for-word by a news anchor while animated editorial visuals cut on every beat.

Story context:
${storyMeta}

Resolved sources in order (valid source_entry_id values: ${validIds}):
${sourceBlocks}

Respond with ONLY one JSON object — no markdown fences, no commentary, no reasoning outside the JSON — with exactly these keys:
{
  "skip": false,
  "skip_reason": "",
  "headline": "<crisp TV chyron headline>",
  "caption": "<short lower-third context line>",
  "beats": [
    {
      "source_entry_id": "${sources[0].id}",
      "text": "<2 to 3 crisp spoken BBC-style broadcast sentences>",
      "visual_brief": "<wordless cinematic scene for this beat>"
    }
  ]
}

Rules:
${skipGuidance}
${continuationGuidance}
- Real journalistic depth, NOT a 2-sentence summary: preserve every substantive fact, finding, mechanism, number, caveat, named researcher or organization, and notable reaction from the supplied sources. Scale naturally to the depth of the reporting (typically 2 to 4 beats for a brief update, 5 to 12+ beats for a deep article with reactions).
- Cut non-editorial web noise: omit FAQs, event registration instructions, testimonials, sidebar/related links, cookie or subscribe prompts, and duplicate restatements across sources.
- Write strictly for the ear:
  * Convert first-person ("we", "I", "our") and second-person ("you", "your") source copy into attributed third-person broadcast prose (e.g. "Researchers at the Broad Institute report...", "Writing on X, Phillip Isola says..."), or brief clearly attributed quotes.
  * Replace raw social handles with natural spoken names (e.g. "@phillip_isola" -> "Phillip Isola"). Never include URLs, inline link tags like "(X)", hashtags, bullet dots, or emojis.
  * Express dense symbols, currencies, and metrics cleanly for speech (e.g. "71.3 percent", "400 million dollars").
  * Add short, natural spoken transitions when moving from an opening post to a linked report or follow-up reactions (e.g. "In the full report...", "Reacting on X, ...").
- Strictly faithful: invent zero facts, names, numbers, or quotes not present in the supplied sources.
- Visual pacing: make each beat 2 to 3 crisp spoken sentences (~25 to 55 words, about 10 to 15 seconds of airtime) so visuals cut rhythmically like live television.
- Every beat must cite one exact source_entry_id from [${validIds}].
- Each visual_brief describes ONE concrete, real-world physical photograph — landscapes, weather, architecture, laboratories, vehicles, machinery, or people in action — varying framing across beats (wide shot, close-up physical detail, atmospheric moment). NEVER include any surface that carries writing or graphics: NO screens, monitors, smartphones, tablets, laptops, TVs, radar displays, dashboards, newspapers, books, documents, whiteboards, signs, billboards, storefronts, jerseys, flags with words, maps, charts, graphs, logos, or graphic overlays. Also do NOT write negative phrases like "no text" inside visual_brief — describe only the pure physical scene.`;
}

function chunkPrompt(source, previousError) {
  const retry = previousError
    ? `\nYour previous response was invalid: ${previousError}\nRespond again with ONLY the JSON object.`
    : '';
  const sentences = Array.isArray(source?.sentences) ? source.sentences : [];
  if (!sentences.length) throw new Error('source.sentences must be a non-empty list');
  const numbered = sentences.map((s, i) => `[${i}] ${String(s)}`).join('\n');
  const meta = [
    source.author ? `author: ${source.author}` : null,
    source.title ? `title: ${source.title}` : null,
    source.url ? `url: ${source.url}` : null,
  ].filter(Boolean).join('\n');
  return `You group verbatim source sentences into visual chunks for a broadcast news channel.${retry}

Do NOT rewrite, paraphrase, add, or drop sentences. Your only job is to group the numbered sentences below into contiguous visual chunks (as many chunks as the source naturally takes — there is no two-chunk limit) and write one wordless visual_brief for each chunk.

Source metadata:
${meta}

Numbered source sentences (0 to ${sentences.length - 1}):
${numbered}

Respond with ONLY one JSON object — no markdown fences, no commentary, no reasoning outside the JSON — with exactly these keys:
{
  "headline": "<short factual display headline from the source>",
  "caption": "<very short on-screen caption>",
  "chunks": [
    {"sentence_start": 0, "sentence_end": 1, "visual_brief": "<wordless scene for sentences 0..1>"},
    {"sentence_start": 2, "sentence_end": 2, "visual_brief": "<wordless scene for sentence 2>"}
  ]
}

Rules:
- Chunk ranges are inclusive, zero-based, contiguous, non-overlapping, and must cover EVERY sentence from 0 to ${sentences.length - 1} exactly once.
- Group 1 to 3 closely related sentences per chunk (roughly 10 to 15 seconds of speech per picture), using as many chunks as needed to finish the source.
- Each visual_brief describes one concrete scene a painter could illustrate: people, places, objects and actions grounded in those exact sentences.
- A visual_brief NEVER asks for written words: no headlines, titles, captions, labels, signs, banners, slogans, logos, quoted text, charts, diagrams, infographics, or split panels. Screens and documents may appear in the background only.`;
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

const LANGUAGE_NAMES = {
  en: 'English',
  es: 'Spanish',
  fr: 'French',
  de: 'German',
  it: 'Italian',
  pt: 'Portuguese',
  nl: 'Dutch',
  pl: 'Polish',
  ru: 'Russian',
  uk: 'Ukrainian',
  tr: 'Turkish',
  ar: 'Arabic',
  hi: 'Hindi',
  ja: 'Japanese',
  ko: 'Korean',
  id: 'Indonesian',
  vi: 'Vietnamese',
  el: 'Greek',
  cs: 'Czech',
  da: 'Danish',
  sv: 'Swedish',
  fi: 'Finnish',
  hu: 'Hungarian',
  ro: 'Romanian',
  bg: 'Bulgarian',
  hr: 'Croatian',
  sk: 'Slovak',
  sl: 'Slovenian',
  et: 'Estonian',
  lt: 'Lithuanian',
  lv: 'Latvian',
  zh: 'Chinese',
  sw: 'Swahili',
  he: 'Hebrew',
  no: 'Norwegian',
  ms: 'Malay',
};

function localizePrompt(req, previousError) {
  const retry = previousError
    ? `\nYour previous response was invalid: ${previousError}\nRespond again with ONLY the JSON object.`
    : '';
  const code = String(req.language || 'es').trim().toLowerCase();
  const targetName = LANGUAGE_NAMES[code] ? `${LANGUAGE_NAMES[code]} (${code})` : code;
  const beats = Array.isArray(req.beats) ? req.beats : [];
  const lines = beats.map((beat, i) => `${i + 1}. "${String(beat.text ?? '').replace(/"/g, '\\"')}"`);
  return `Localize broadcast news copy into the target language ${targetName}.${retry}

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
- Translate EVERY sentence of every beat completely and faithfully into ${targetName}. Translation is NOT a summary: do not shorten, condense, or omit details.
- Keep proper names, handles, and product names appropriate for the target language; translate everything else.`;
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
    let schema;
    if (op === 'adapt') {
      prompt = adaptPrompt(req, req.previous_error);
      schema = ADAPT_SCHEMA;
    } else if (op === 'chunk') {
      prompt = chunkPrompt(req.source || {}, req.previous_error);
      schema = CHUNK_SCHEMA;
    } else if (op === 'write') {
      prompt = writePrompt(req.story || {}, req.previous_error);
      schema = WRITE_SCHEMA;
    } else if (op === 'localize') {
      prompt = localizePrompt(req, req.previous_error);
      schema = localizeSchema(req.beats);
    } else {
      throw new Error(`unknown op: ${JSON.stringify(op)}`);
    }
    const text = await askModel(prompt, schema, { predict: op === 'adapt' ? 3072 : 2048 });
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