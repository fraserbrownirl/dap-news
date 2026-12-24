const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Headers': 'Authorization, Content-Type, Range, X-Content-SHA256',
  'Access-Control-Allow-Methods': 'GET, HEAD, POST, PUT, OPTIONS',
  'Access-Control-Expose-Headers': 'Accept-Ranges, Content-Length, Content-Range, ETag',
};

function editionDuration(channels) {
  return Math.max(...Object.values(channels).map((timeline) => timeline.duration));
}

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', ...CORS },
  });
}

const ENCODER = new TextEncoder();
const WHEEL_TTL_MS = 24 * 60 * 60 * 1000;
const MAX_WHEEL_SIZE = 24;
const CLOUD_RATES = {
  ttsPer1kChars: 0.20,
  videoPerClip: 0.25,
  imagePerStill: 0.04,
  llmInputPer1M: 3.00,
  llmOutputPer1M: 15.0,
};

function computeEditionSavings(descriptor) {
  const channels = descriptor?.channels;
  if (!channels || typeof channels !== 'object') {
    return { savedUsd: 0, languages: 0, images: 0, videos: 0 };
  }
  const languages = Object.keys(channels);
  const source = channels[descriptor.default] ? descriptor.default : languages[0];
  const images = new Set();
  const videos = new Set();
  let voicedChars = 0;
  let sourceChars = 0;
  let translatedChars = 0;
  for (const lang of languages) {
    for (const beat of channels[lang]?.beats || []) {
      const chars = String(beat?.text || '').trim().length;
      voicedChars += chars;
      if (lang === source) sourceChars += chars;
      else translatedChars += chars;
      if (beat?.image) images.add(beat.image);
      if (beat?.video) videos.add(beat.video);
    }
  }
  const ttsCost = (voicedChars / 1000) * CLOUD_RATES.ttsPer1kChars;
  const llmOutTokens = (sourceChars + translatedChars) / 4;
  const llmInTokens = (sourceChars * 3 + translatedChars * 1.5) / 4;
  const llmCost = (llmInTokens / 1e6) * CLOUD_RATES.llmInputPer1M
    + (llmOutTokens / 1e6) * CLOUD_RATES.llmOutputPer1M;
  const imageCost = images.size * CLOUD_RATES.imagePerStill;
  const videoCost = videos.size * CLOUD_RATES.videoPerClip;
  return {
    savedUsd: Number((ttsCost + llmCost + imageCost + videoCost).toFixed(2)),
    languages: languages.length,
    images: images.size,
    videos: videos.size,
  };
}

function recordStats(stats, descriptor, now) {
  const base = stats && typeof stats === 'object'
    ? {
      editions: Number(stats.editions) || 0,
      totalSavedUsd: Number(stats.totalSavedUsd) || 0,
      recent: Array.isArray(stats.recent) ? [...stats.recent] : [],
      seen: Array.isArray(stats.seen) ? [...stats.seen] : [],
    }
    : { editions: 0, totalSavedUsd: 0, recent: [], seen: [] };
  const gen = descriptor?.generation;
  if (!gen || base.seen.includes(gen)) return base;
  const { savedUsd } = computeEditionSavings(descriptor);
  base.editions += 1;
  base.totalSavedUsd = Number((base.totalSavedUsd + savedUsd).toFixed(2));
  base.seen = [...base.seen, gen].slice(-500);
  base.recent = base.recent
    .filter((entry) => entry && entry.generation !== gen && now - entry.publishedAt <= WHEEL_TTL_MS);
  base.recent.push({ generation: gen, publishedAt: now, savedUsd });
  return base;
}

function summarizeStats(stats, now) {
  if (!stats || typeof stats !== 'object') return null;
  const recent = Array.isArray(stats.recent)
    ? stats.recent.filter((entry) => entry && now - entry.publishedAt <= WHEEL_TTL_MS)
    : [];
  const last24hSavedUsd = Number(
    recent.reduce((sum, entry) => sum + (Number(entry.savedUsd) || 0), 0).toFixed(2),
  );
  return {
    editions: Number(stats.editions) || 0,
    totalSavedUsd: Number((Number(stats.totalSavedUsd) || 0).toFixed(2)),
    last24hSavedUsd,
  };
}

function updateWheel(wheel, edition, now) {
  const list = Array.isArray(wheel) ? wheel : [];
  const pruned = list.filter((entry) => (
    entry
    && entry.generation
    && entry.generation !== edition.generation
    && (!edition.pulse || entry.pulse !== edition.pulse)
    && (!entry.publishedAt || now - entry.publishedAt <= WHEEL_TTL_MS)
  ));
  pruned.push({
    generation: edition.generation,
    pulse: edition.pulse || null,
    room: edition.room || null,
    editionAt: edition.editionAt || null,
    publishedAt: now,
  });
  return pruned.slice(-MAX_WHEEL_SIZE);
}

function pickNextWheelEntry(wheel, current, now) {
  const list = Array.isArray(wheel) ? wheel : [];
  if (list.length < 2) return null;
  const currentIdx = list.findIndex((entry) => entry?.generation === current.generation);
  const rotated = currentIdx >= 0
    ? [...list.slice(currentIdx + 1), ...list.slice(0, currentIdx)]
    : [...list];
  const others = rotated.filter((entry) => entry?.generation && entry.generation !== current.generation);
  if (!others.length) return null;
  const fresh = others.filter((entry) => !entry.publishedAt || now - entry.publishedAt <= WHEEL_TTL_MS);
  const pool = fresh.length ? fresh : others;
  const crossRoom = pool.find((entry) => entry.room && entry.room !== current.room);
  return crossRoom || pool[0];
}

function timingSafeEqualString(a, b) {
  const left = ENCODER.encode(String(a));
  const right = ENCODER.encode(String(b));
  const length = Math.max(left.length, right.length);
  let diff = left.length ^ right.length;
  for (let i = 0; i < length; i += 1) {
    diff |= (left[i] ?? 0) ^ (right[i] ?? 0);
  }
  return diff === 0;
}

function authorized(request, env) {
  if (!env?.PUBLISH_TOKEN) return false;
  const header = request.headers.get('Authorization') || '';
  return timingSafeEqualString(header, `Bearer ${env.PUBLISH_TOKEN}`);
}

function mediaKey(pathname) {
  const key = pathname.replace(/^\/(?:api\/)?media\//, '');
  if (!key || key.includes('..') || key.startsWith('/')) throw new Error('invalid media key');
  return key;
}

function studioMediaKey(pathname) {
  const rest = pathname.replace(/^\/api\/studio\/media\//, '');
  if (!rest || rest.includes('..') || rest.startsWith('/')) throw new Error('invalid studio key');
  const slash = rest.indexOf('/');
  if (slash <= 0 || slash === rest.length - 1) throw new Error('studio key requires <version>/<path>');
  const version = rest.slice(0, slash);
  if (!/^[a-zA-Z0-9._-]{1,64}$/.test(version)) throw new Error('invalid studio version');
  return { version, key: `keep/studio/${rest}` };
}

function studioManifestError(body, expectedOrigin) {
  if (!body || typeof body !== 'object') return 'invalid studio manifest';
  if (!/^[a-zA-Z0-9._-]{1,64}$/.test(body.version || '')) return 'invalid studio version';
  if (!expectedOrigin) return 'channel origin is required';
  const prefix = `/media/keep/studio/${body.version}/`;
  const checkUrl = (value, label) => {
    try {
      const url = new URL(value);
      if (url.origin !== expectedOrigin) return `${label} origin does not match channel`;
      if (!url.pathname.startsWith(prefix)) return `${label} is outside the studio version prefix`;
      return null;
    } catch {
      return `${label} must be an absolute URL`;
    }
  };
  if (body.rooms && typeof body.rooms === 'object') {
    for (const [room, info] of Object.entries(body.rooms)) {
      if (!info?.still) continue;
      const err = checkUrl(info.still, `rooms.${room}.still`);
      if (err) return err;
    }
  }
  if (!body.transitions || typeof body.transitions !== 'object') {
    return 'studio manifest requires transitions';
  }
  for (const [pair, item] of Object.entries(body.transitions)) {
    if (!item || typeof item !== 'object') return `transitions.${pair} must be an object`;
    if (!(item.duration > 0)) return `transitions.${pair} requires positive duration`;
    if (item.video) {
      const err = checkUrl(item.video, `transitions.${pair}.video`);
      if (err) return err;
    }
    if (item.still) {
      const err = checkUrl(item.still, `transitions.${pair}.still`);
      if (err) return err;
    }
    if (!item.video && !item.still) {
      return `transitions.${pair} needs video or still`;
    }
  }
  return null;
}

async function putImmutableMedia(request, env, key) {
  const url = `${new URL(request.url).origin}/media/${key}`;
  const existing = await env.MEDIA.head(key);
  if (existing) {
    const declaredSize = Number(request.headers.get('Content-Length'));
    const declaredHash = request.headers.get('X-Content-SHA256');
    const storedHash = existing.customMetadata?.sha256;
    const sameHash = storedHash && declaredHash === storedHash;
    const legacySameSize = !storedHash && existing.size === declaredSize;
    if (sameHash || legacySameSize) return json({ key, url, idempotent: true });
    return json({ error: 'immutable media already exists with different metadata' }, 409);
  }
  const sha256 = request.headers.get('X-Content-SHA256');
  await env.MEDIA.put(key, request.body, {
    httpMetadata: {
      contentType: request.headers.get('Content-Type') || 'application/octet-stream',
      cacheControl: 'public, max-age=31536000, immutable',
    },
    ...(sha256 ? { customMetadata: { sha256 } } : {}),
  });
  return json({ key, url });
}

function byteRange(header, size) {
  if (!header) return null;
  const match = /^bytes=(\d*)-(\d*)$/.exec(header.trim());
  if (!match || (!match[1] && !match[2])) return { invalid: true };
  let start;
  let end;
  if (!match[1]) {
    const suffix = Number(match[2]);
    if (!suffix) return { invalid: true };
    start = Math.max(0, size - suffix);
    end = size - 1;
  } else {
    start = Number(match[1]);
    end = match[2] ? Math.min(Number(match[2]), size - 1) : size - 1;
  }
  if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 0 || start > end || start >= size) {
    return { invalid: true };
  }
  return { start, end };
}

async function media(request, env, key) {
  if (request.method === 'PUT') {
    if (!authorized(request, env)) return json({ error: 'unauthorized' }, 401);
    if (!key.startsWith('editions/')) return json({ error: 'invalid prefix' }, 400);
    return putImmutableMedia(request, env, key);
  }
  if (!['GET', 'HEAD'].includes(request.method)) {
    return json({ error: 'method not allowed' }, 405);
  }
  if (!key.startsWith('editions/') && !key.startsWith('keep/')) {
    return json({ error: 'not found' }, 404);
  }
  const rangeHeader = request.headers.get('Range');
  let metadata;
  let range = null;
  let object = null;
  if (request.method === 'HEAD' || rangeHeader) {
    metadata = await env.MEDIA.head(key);
    if (!metadata) return json({ error: 'not found' }, 404);
    range = byteRange(rangeHeader, metadata.size);
    if (range?.invalid) {
      return new Response(null, {
        status: 416,
        headers: { ...CORS, 'Content-Range': `bytes */${metadata.size}` },
      });
    }
    if (request.method === 'GET') {
      object = await env.MEDIA.get(key, {
        ...(range ? { range: { offset: range.start, length: range.end - range.start + 1 } } : {}),
      });
      if (!object) return json({ error: 'not found' }, 404);
    }
  } else {
    object = await env.MEDIA.get(key);
    if (!object) return json({ error: 'not found' }, 404);
    metadata = object;
  }
  const source = object || metadata;
  const headers = new Headers(CORS);
  source.writeHttpMetadata(headers);
  headers.set('ETag', source.httpEtag);
  headers.set('Accept-Ranges', 'bytes');
  headers.set('Content-Length', String(range ? range.end - range.start + 1 : metadata.size));
  headers.set('Cache-Control', 'public, max-age=31536000, immutable');
  if (range) headers.set('Content-Range', `bytes ${range.start}-${range.end}/${metadata.size}`);
  return new Response(object?.body || null, { status: range ? 206 : 200, headers });
}

function publicationError(body, expectedOrigin) {
  if (!body || typeof body !== 'object') return 'invalid request body';
  if (!/^[a-zA-Z0-9-]{1,80}$/.test(body.generation || '')) return 'invalid generation';
  if (!body.channels?.en?.duration) return 'generation and channels.en.duration are required';
  if (!expectedOrigin) return 'channel origin is required';
  const prefix = `/media/editions/${body.generation}/`;
  for (const field of ['sourceNotes', 'sourceSnapshot', 'editionDocument']) {
    if (!body[field]) continue;
    try {
      const url = new URL(body[field]);
      if (url.origin !== expectedOrigin) return `${field} origin does not match channel`;
      if (!url.pathname.startsWith(prefix)) return `${field} is outside the generation prefix`;
    } catch {
      return `${field} must be an absolute URL`;
    }
  }
  for (const [language, timeline] of Object.entries(body.channels)) {
    if (!(timeline.duration > 0) || !Array.isArray(timeline.beats) || !timeline.beats.length) {
      return `${language} needs a positive duration and beats`;
    }
    for (const beat of timeline.beats) {
      for (const field of ['audio', 'image', 'video']) {
        if (field === 'video' && !beat[field]) continue;
        try {
          const url = new URL(beat[field]);
          if (url.origin !== expectedOrigin) return `${field} origin does not match channel`;
          if (!url.pathname.startsWith(prefix)) {
            return `${field} is outside the generation prefix`;
          }
        } catch {
          return `${field} must be an absolute URL`;
        }
      }
    }
  }
  return null;
}

function isEarlierTimestamp(candidate, existing) {
  if (!candidate || !existing) return false;
  const candidateMs = Date.parse(candidate);
  const existingMs = Date.parse(existing);
  if (Number.isFinite(candidateMs) && Number.isFinite(existingMs)) return candidateMs < existingMs;
  return candidate < existing;
}

function publicationIdentity(body) {
  return JSON.stringify({
    generation: body.generation,
    default: body.default || 'en',
    channels: body.channels,
    editionAt: body.editionAt || null,
    pulse: body.pulse || null,
    room: body.room || null,
    sourceNotes: body.sourceNotes || null,
  });
}

function editionFrom(body) {
  return {
    generation: body.generation,
    channels: body.channels,
    default: body.default || 'en',
    editionAt: body.editionAt || null,
    pulse: body.pulse || null,
    room: body.room || null,
    sourceNotes: body.sourceNotes || null,
    sourceSnapshot: body.sourceSnapshot || null,
    editionDocument: body.editionDocument || null,
    started: Date.now(),
    replayCount: 0,
  };
}

export class ChannelCoordinator {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.env = env;
    this.studioManifestLoaded = false;
    this.studioManifest = null;
  }

  async getStudioManifest() {
    if (!this.studioManifestLoaded) {
      this.studioManifest = await this.readJSON('keep/studio/manifest.json');
      this.studioManifestLoaded = true;
    }
    return this.studioManifest;
  }

  resolveTransition(manifest, fromRoom, toRoom) {
    const from = String(fromRoom || '').trim().toLowerCase();
    const to = String(toRoom || '').trim().toLowerCase();
    if (!manifest || !from || !to || from === to) return null;
    const entry = manifest.transitions?.[`${from}->${to}`] || null;
    const still = entry?.still || manifest.rooms?.[to]?.still || null;
    const video = entry?.video || null;
    const duration = Number(entry?.duration || manifest.defaultDuration || 0);
    if (!(duration > 0) || (!video && !still)) return null;
    return { from, to, duration, video, still };
  }

  async readJSON(key) {
    const object = await this.env.MEDIA.get(key);
    if (!object) return null;
    return JSON.parse(await object.text());
  }

  async writeJSON(key, value) {
    await this.env.MEDIA.put(key, JSON.stringify(value), {
      httpMetadata: { contentType: 'application/json', cacheControl: 'no-store' },
    });
  }

  async persistState() {
    const current = await this.ctx.storage.get('current');
    const pending = await this.ctx.storage.get('pending');
    const wheel = await this.ctx.storage.get('wheel');
    const wheelNext = await this.ctx.storage.get('wheelNext');
    const stats = await this.ctx.storage.get('stats');
    await this.writeJSON('recovery/state.json', {
      current: current || null,
      pending: pending || null,
      wheel: Array.isArray(wheel) ? wheel : [],
      wheelNext: wheelNext || null,
      stats: stats || null,
    });
  }

  async editionMediaAvailable(edition) {
    const timeline = edition?.channels?.[edition.default || 'en']
      || edition?.channels?.en
      || Object.values(edition?.channels || {})[0];
    const audioUrl = timeline?.beats?.[0]?.audio;
    if (!audioUrl) return false;
    try {
      const key = mediaKey(new URL(audioUrl).pathname);
      const head = await this.env.MEDIA.head(key);
      return Boolean(head && head.size > 0);
    } catch {
      return false;
    }
  }

  async loadEmergency() {
    let emergency = await this.ctx.storage.get('emergency');
    if (!emergency) {
      emergency = await this.readJSON('recovery/emergency.json');
      if (emergency) await this.ctx.storage.put('emergency', emergency);
    }
    return emergency || null;
  }

  async recoverState() {
    const recovered = await this.readJSON('recovery/state.json');
    if (recovered?.stats) await this.ctx.storage.put('stats', recovered.stats);
    if (recovered?.current && await this.editionMediaAvailable(recovered.current)) {
      await this.ctx.storage.put('current', recovered.current);
      if (recovered.pending) await this.ctx.storage.put('pending', recovered.pending);
      if (Array.isArray(recovered.wheel)) await this.ctx.storage.put('wheel', recovered.wheel);
      if (recovered.wheelNext) await this.ctx.storage.put('wheelNext', recovered.wheelNext);
      return recovered;
    }
    const emergency = await this.readJSON('recovery/emergency.json');
    if (emergency) {
      const current = { ...emergency, started: Date.now(), replayCount: 1 };
      await this.ctx.storage.put('emergency', emergency);
      await this.ctx.storage.put('current', current);
      await this.ctx.storage.delete('wheelNext');
      return { current, pending: null };
    }
    return null;
  }

  // Compute cumulative stats once in memory from committed R2 descriptors when
  // upgrading an existing channel without writing coordinator storage on reads.
  async loadBootstrapStats(now) {
    if (this.bootstrapStats) return this.bootstrapStats;
    if (typeof this.env?.MEDIA?.list !== 'function') return null;
    try {
      let stats = { editions: 0, totalSavedUsd: 0, recent: [], seen: [] };
      let cursor;
      let pages = 0;
      do {
        const page = await this.env.MEDIA.list({ prefix: 'descriptors/', cursor, limit: 100 });
        for (const obj of page?.objects || []) {
          if (String(obj.key || '').endsWith('-keep.json')) continue;
          const descriptor = await this.readJSON(obj.key);
          if (!descriptor?.generation || !descriptor?.channels) continue;
          const uploadedMs = obj.uploaded instanceof Date
            ? obj.uploaded.getTime()
            : (obj.uploaded ? Date.parse(obj.uploaded) : NaN);
          const ts = Number.isFinite(uploadedMs)
            ? uploadedMs
            : (Date.parse(descriptor.editionAt || '') || now);
          stats = recordStats(stats, descriptor, ts);
        }
        cursor = page?.truncated ? page.cursor : undefined;
        pages += 1;
      } while (cursor && pages < 5);
      if (stats.editions > 0) {
        this.bootstrapStats = stats;
        return stats;
      }
    } catch {
      // Never block status reads if listing descriptors fails.
    }
    return null;
  }

  async planWheelNext(current, wheel, now) {
    let workingWheel = Array.isArray(wheel) ? [...wheel] : [];
    while (workingWheel.length >= 2) {
      const candidate = pickNextWheelEntry(workingWheel, current, now);
      if (!candidate) break;
      const descriptor = await this.readJSON(`descriptors/${candidate.generation}.json`);
      if (!descriptor?.channels || !(await this.editionMediaAvailable(descriptor))) {
        workingWheel = workingWheel.filter((entry) => entry.generation !== candidate.generation);
        await this.ctx.storage.put('wheel', workingWheel);
        continue;
      }
      const duration = editionDuration(current.channels) * 1000;
      const elapsed = Math.max(0, now - current.started);
      const transitionStart = current.started + (Math.floor(elapsed / duration) + 1) * duration;
      const manifest = await this.getStudioManifest();
      const transition = this.resolveTransition(manifest, current.room, candidate.room);
      const narrationStart = transition
        ? transitionStart + Math.round(transition.duration * 1000)
        : transitionStart;
      const planned = {
        generation: candidate.generation,
        pulse: candidate.pulse,
        room: candidate.room,
        editionAt: candidate.editionAt,
        transitionStart,
        narrationStart,
        available: narrationStart,
        transition,
        replay: true,
      };
      await this.ctx.storage.put('wheelNext', planned);
      return planned;
    }
    await this.ctx.storage.delete('wheelNext');
    return null;
  }

  async copyEditionToKeep(edition, { keepGeneration = null, maxCopies = Infinity } = {}) {
    const baseGeneration = String(edition.generation || '').replace(/-keep$/, '');
    const items = new Map();
    for (const timeline of Object.values(edition.channels)) {
      for (const beat of timeline.beats) {
        for (const field of ['audio', 'image', 'video']) {
          const sourceUrl = beat[field];
          if (!sourceUrl || items.has(sourceUrl)) continue;
          const parsed = new URL(sourceUrl);
          const sourceKey = mediaKey(parsed.pathname);
          const targetKey = `keep/${baseGeneration}/${sourceKey.split('/').pop()}`;
          items.set(sourceUrl, {
            sourceUrl,
            sourceKey,
            targetKey,
            targetUrl: `${parsed.origin}/media/${targetKey}`,
            defaultContentType: 'application/octet-stream',
          });
        }
      }
    }
    for (const field of ['sourceNotes', 'sourceSnapshot', 'editionDocument']) {
      const sourceUrl = edition[field];
      if (!sourceUrl || items.has(sourceUrl)) continue;
      const parsed = new URL(sourceUrl);
      const sourceKey = mediaKey(parsed.pathname);
      const targetKey = `keep/${baseGeneration}/${sourceKey.split('/').pop()}`;
      items.set(sourceUrl, {
        sourceUrl,
        sourceKey,
        targetKey,
        targetUrl: `${parsed.origin}/media/${targetKey}`,
        defaultContentType: 'application/json',
      });
    }
    const queue = Array.from(items.values());
    const pending = [];
    for (let i = 0; i < queue.length; i += 8) {
      await Promise.all(queue.slice(i, i + 8).map(async (item) => {
        if (item.sourceKey === item.targetKey) {
          const existing = await this.env.MEDIA.head(item.targetKey);
          if (!existing) throw new Error(`emergency source missing: ${item.sourceKey}`);
          return;
        }
        const [existing, srcHead] = await Promise.all([
          this.env.MEDIA.head(item.targetKey),
          this.env.MEDIA.head(item.sourceKey),
        ]);
        if (!srcHead) throw new Error(`emergency source missing: ${item.sourceKey}`);
        if (existing && existing.size === srcHead.size) return;
        pending.push(item);
      }));
    }
    const toCopy = Number.isFinite(maxCopies) ? pending.slice(0, maxCopies) : pending;
    const batchSize = 2;
    for (let i = 0; i < toCopy.length; i += batchSize) {
      await Promise.all(toCopy.slice(i, i + batchSize).map(async (item) => {
        const source = await this.env.MEDIA.get(item.sourceKey);
        if (!source) throw new Error(`emergency source missing: ${item.sourceKey}`);
        await this.env.MEDIA.put(item.targetKey, source.body, {
          httpMetadata: {
            contentType: source.httpMetadata?.contentType || item.defaultContentType,
            cacheControl: 'public, max-age=31536000, immutable',
          },
        });
        const copied = await this.env.MEDIA.head(item.targetKey);
        if (!copied || copied.size !== source.size) {
          throw new Error(`emergency copy could not be verified: ${item.targetKey}`);
        }
      }));
    }
    const remaining = pending.length - toCopy.length;
    if (remaining > 0) {
      return {
        complete: false,
        copied: toCopy.length,
        remaining,
        total: queue.length,
        emergency: null,
      };
    }
    const emergency = {
      ...edition,
      generation: keepGeneration || edition.generation,
      channels: structuredClone(edition.channels),
    };
    for (const timeline of Object.values(emergency.channels)) {
      for (const beat of timeline.beats) {
        beat.audio = items.get(beat.audio)?.targetUrl || beat.audio;
        beat.image = items.get(beat.image)?.targetUrl || beat.image;
        if (beat.video) beat.video = items.get(beat.video)?.targetUrl || beat.video;
      }
    }
    for (const field of ['sourceNotes', 'sourceSnapshot', 'editionDocument']) {
      if (emergency[field]) emergency[field] = items.get(emergency[field])?.targetUrl || emergency[field];
    }
    delete emergency.available;
    delete emergency.transitionStart;
    delete emergency.narrationStart;
    delete emergency.transition;
    if (keepGeneration) {
      await this.writeJSON(`descriptors/${keepGeneration}.json`, emergency);
    }
    await this.writeJSON('recovery/emergency.json', emergency);
    await this.ctx.storage.put('emergency', emergency);
    return { complete: true, emergency, copied: toCopy.length, remaining: 0, total: queue.length };
  }

  async ensureEmergency(edition) {
    let emergency = await this.ctx.storage.get('emergency');
    if (!emergency) emergency = await this.readJSON('recovery/emergency.json');
    if (emergency) {
      await this.ctx.storage.put('emergency', emergency);
      return;
    }
    await this.copyEditionToKeep(edition);
  }

  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === '/studio-manifest' && request.method === 'POST') {
      if (!authorized(request, this.env)) return json({ error: 'unauthorized' }, 401);
      let manifest;
      try {
        manifest = await request.json();
      } catch {
        return json({ error: 'invalid JSON' }, 400);
      }
      this.studioManifest = manifest;
      this.studioManifestLoaded = true;
      return json({ ok: true, version: manifest?.version || null });
    }
    if (url.pathname === '/emergency/refresh' && request.method === 'POST') {
      if (!authorized(request, this.env)) return json({ error: 'unauthorized' }, 401);
      let body = {};
      try {
        const raw = await request.text();
        if (raw.trim()) body = JSON.parse(raw);
      } catch {
        return json({ error: 'invalid JSON' }, 400);
      }
      let target = null;
      if (body.generation) {
        if (!/^[a-zA-Z0-9-]{1,80}$/.test(body.generation)) {
          return json({ error: 'invalid generation' }, 400);
        }
        const descriptor = await this.readJSON(`descriptors/${body.generation}.json`);
        if (!descriptor?.channels) return json({ error: 'descriptor not found' }, 404);
        target = editionFrom(descriptor);
      } else {
        const { current } = await this.advance();
        if (!current) return json({ error: 'no current edition to promote' }, 404);
        target = current;
      }
      const base = String(target.generation).replace(/-keep$/, '').slice(0, 74);
      const keepGeneration = `${base}-keep`;
      const maxCopies = Math.max(1, Math.min(40, Number(body.batchSize) || 25));
      try {
        const result = await this.copyEditionToKeep(target, { keepGeneration, maxCopies });
        if (!result.complete) {
          return json({
            ok: true,
            complete: false,
            generation: keepGeneration,
            sourceGeneration: target.generation,
            copied: result.copied,
            remaining: result.remaining,
            total: result.total,
          });
        }
        const { emergency } = result;
        return json({
          ok: true,
          complete: true,
          generation: emergency.generation,
          sourceGeneration: target.generation,
          pulse: emergency.pulse || null,
          room: emergency.room || null,
          languages: Object.keys(emergency.channels || {}),
          copied: result.copied,
          remaining: 0,
          total: result.total,
        });
      } catch (error) {
        return json({ error: error.message || 'emergency refresh failed' }, 500);
      }
    }
    if (url.pathname === '/publish' && request.method === 'POST') {
      if (!authorized(request, this.env)) return json({ error: 'unauthorized' }, 401);
      let body;
      try {
        body = await request.json();
      } catch {
        return json({ error: 'invalid JSON' }, 400);
      }
      let expectedOrigin = request.headers.get('X-Channel-Origin');
      if (!expectedOrigin) {
        expectedOrigin = this.env.SITE_ORIGIN
          ? new URL(this.env.SITE_ORIGIN).origin
          : url.origin;
      }
      const invalid = publicationError(body, expectedOrigin);
      if (invalid) return json({ error: invalid }, 400);
      const identity = publicationIdentity(body);
      const previousDescriptor = await this.readJSON(`descriptors/${body.generation}.json`);
      if (previousDescriptor) {
        if (publicationIdentity(previousDescriptor) !== identity) {
          return json({ error: 'generation ID was already used for different content' }, 409);
        }
        if (!await this.ctx.storage.get('current')) await this.recoverState();
        return json({ ok: true, generation: body.generation, idempotent: true });
      }
      // Promote a pending edition that is already due, so it is never replaced unaired.
      const { current, pending } = await this.advance();
      for (const existing of [current, pending].filter(Boolean)) {
        if (existing.generation === body.generation) {
          if (publicationIdentity(existing) !== identity) {
            return json({ error: 'generation ID was already used for different content' }, 409);
          }
          await this.ensureEmergency(existing);
          await this.writeJSON(`descriptors/${body.generation}.json`, body);
          return json({ ok: true, generation: body.generation, idempotent: true });
        }
        if (existing.pulse === body.pulse && isEarlierTimestamp(body.editionAt, existing.editionAt)) {
          return json({ error: 'stale edition' }, 409);
        }
      }
      if (pending) {
        return json(
          { error: 'pending edition already scheduled', pending: pending.generation },
          409,
        );
      }
      const edition = editionFrom(body);
      const now = Date.now();
      await this.ensureEmergency(edition);
      await this.writeJSON(`descriptors/${body.generation}.json`, body);
      const existingWheel = await this.ctx.storage.get('wheel');
      const wheel = updateWheel(existingWheel, edition, now);
      await this.ctx.storage.put('wheel', wheel);
      const existingStats = (await this.ctx.storage.get('stats')) || (await this.loadBootstrapStats(now));
      const updatedStats = recordStats(existingStats, body, now);
      this.bootstrapStats = updatedStats;
      await this.ctx.storage.put('stats', updatedStats);
      if (!current) {
        await this.ctx.storage.put('current', edition);
        await this.ctx.storage.delete('wheelNext');
      } else {
        const duration = editionDuration(current.channels) * 1000;
        const elapsed = Math.max(0, now - current.started);
        const cycleEnd = current.started + (Math.floor(elapsed / duration) + 1) * duration;
        // Never interrupt a fresh live bulletin, but when the channel is only looping
        // an old replay (replayCount > 0), transition cleanly in 15s so fresh news airs promptly.
        const transitionStart = current.replayCount > 0
          ? Math.min(cycleEnd, now + 15_000)
          : cycleEnd;
        const manifest = await this.getStudioManifest();
        const transition = this.resolveTransition(manifest, current.room, edition.room);
        const narrationStart = transition
          ? transitionStart + Math.round(transition.duration * 1000)
          : transitionStart;
        edition.transitionStart = transitionStart;
        edition.narrationStart = narrationStart;
        edition.available = narrationStart;
        edition.transition = transition;
        await this.ctx.storage.delete('wheelNext');
        await this.ctx.storage.put('pending', edition);
        await this.scheduleHandoff(edition);
      }
      await this.persistState();
      return json({ ok: true, generation: body.generation });
    }
    if (url.pathname === '/channel') return json(await this.snapshot(url.searchParams.get('view') === 'status'));
    return json({ error: 'not found' }, 404);
  }

  // One alarm, at the moment the pending edition takes over, so the handoff
  // happens on time even with no viewers. Status reads never write storage.
  async scheduleHandoff(scheduled) {
    if (!scheduled || this.alarmAt === scheduled.available) return;
    await this.ctx.storage.setAlarm(scheduled.available);
    this.alarmAt = scheduled.available;
  }

  // Bring current/pending/wheelNext up to date: recover after eviction, promote a
  // due fresh edition or 24-hour wheel rerun, and roll current only if no wheel exists.
  async advance() {
    let current = await this.ctx.storage.get('current');
    let pending = await this.ctx.storage.get('pending');
    let wheel = await this.ctx.storage.get('wheel');
    let wheelNext = await this.ctx.storage.get('wheelNext');
    if (!current) {
      await this.recoverState();
      current = await this.ctx.storage.get('current');
      pending = await this.ctx.storage.get('pending');
      wheel = await this.ctx.storage.get('wheel');
      wheelNext = await this.ctx.storage.get('wheelNext');
    }
    const now = Date.now();
    if (!current) return { now, current: null, pending: null, wheelNext: null };
    if (!Array.isArray(wheel)) wheel = [];
    let changed = false;
    if (pending && now >= pending.available) {
      current = { ...pending, started: now, replayCount: 0 };
      delete current.available;
      delete current.transitionStart;
      delete current.narrationStart;
      delete current.transition;
      pending = null;
      await this.ctx.storage.delete('pending');
      await this.ctx.storage.put('current', current);
      wheelNext = await this.planWheelNext(current, wheel, now);
      changed = true;
    } else if (!pending && wheelNext && now >= wheelNext.available) {
      const descriptor = await this.readJSON(`descriptors/${wheelNext.generation}.json`);
      if (descriptor?.channels && await this.editionMediaAvailable(descriptor)) {
        current = { ...editionFrom(descriptor), started: now, replayCount: 1 };
        await this.ctx.storage.put('current', current);
        wheelNext = await this.planWheelNext(current, wheel, now);
        changed = true;
      } else {
        wheel = wheel.filter((entry) => entry.generation !== wheelNext.generation);
        await this.ctx.storage.put('wheel', wheel);
        wheelNext = await this.planWheelNext(current, wheel, now);
        if (!wheelNext && !(await this.editionMediaAvailable(current))) {
          const emergency = await this.loadEmergency();
          if (emergency) {
            current = { ...emergency, started: now, replayCount: 1 };
            await this.ctx.storage.put('current', current);
          }
        }
        changed = true;
      }
    } else {
      const scheduled = pending || wheelNext;
      const inTransition = Boolean(
        scheduled?.transition
        && now >= (scheduled.transitionStart ?? scheduled.available)
        && now < scheduled.available,
      );
      const duration = editionDuration(current.channels) * 1000;
      const elapsed = now - current.started;
      if (!inTransition && elapsed >= duration) {
        if (!(await this.editionMediaAvailable(current))) {
          const emergency = await this.loadEmergency();
          if (emergency) {
            current = { ...emergency, started: now, replayCount: 1 };
            wheelNext = null;
            await this.ctx.storage.delete('wheelNext');
            await this.ctx.storage.put('current', current);
            changed = true;
          }
        }
        if (!changed) {
          const cycles = Math.floor(elapsed / duration);
          current.started += cycles * duration;
          current.replayCount += cycles;
          await this.ctx.storage.put('current', current);
          if (!pending && !wheelNext && wheel.length >= 2) {
            wheelNext = await this.planWheelNext(current, wheel, now);
          }
          changed = true;
        }
      }
    }
    if (changed) await this.persistState();
    await this.scheduleHandoff(pending || wheelNext);
    return { now, current, pending: pending || null, wheelNext: pending ? null : (wheelNext || null) };
  }

  async snapshot(statusOnly = false) {
    const { now, current, pending, wheelNext } = await this.advance();
    if (!current) {
      return { status: 'preparing', generation: 'none', position: 0, replay: false, default: 'en', languages: [], channels: statusOnly ? undefined : {} };
    }
    const scheduled = pending || wheelNext;
    const isWheelNext = Boolean(!pending && wheelNext);
    const transitionStart = scheduled ? (scheduled.transitionStart ?? scheduled.available) : null;
    const narrationStart = scheduled ? (scheduled.narrationStart ?? scheduled.available) : null;
    const inTransition = Boolean(scheduled?.transition && now >= transitionStart && now < narrationStart);
    const maxPos = editionDuration(current.channels);
    const storedStats = (await this.ctx.storage.get('stats')) || (await this.loadBootstrapStats(now));
    const response = {
      status: 'live',
      generation: current.generation,
      position: inTransition ? Math.min(maxPos, Math.max(0, (now - current.started) / 1000)) : Math.max(0, (now - current.started) / 1000),
      replay: current.replayCount > 0,
      default: current.default,
      editionAt: current.editionAt,
      pulse: current.pulse,
      room: current.room,
      sourceNotes: current.sourceNotes,
      languages: Object.keys(current.channels),
      stats: summarizeStats(storedStats, now),
      // The edition scheduled to follow this one (fresh pending or 24-hour wheel rerun).
      next: scheduled
        ? {
          generation: scheduled.generation,
          room: scheduled.room,
          pulse: scheduled.pulse,
          replay: isWheelNext,
          in: Math.max(0, (narrationStart - now) / 1000),
          transitionStart,
          narrationStart,
          transitionIn: Math.max(0, (transitionStart - now) / 1000),
        }
        : null,
      transition: inTransition
        ? {
          active: true,
          from: scheduled.transition.from,
          to: scheduled.transition.to,
          generation: scheduled.generation,
          started: transitionStart,
          narrationStart,
          duration: scheduled.transition.duration,
          position: Math.max(0, (now - transitionStart) / 1000),
          remaining: Math.max(0, (narrationStart - now) / 1000),
          video: scheduled.transition.video || null,
          still: scheduled.transition.still || null,
        }
        : null,
    };
    if (!statusOnly) response.channels = current.channels;
    return response;
  }

  async alarm() {
    this.alarmAt = null;
    await this.advance();
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === 'OPTIONS') return new Response(null, { headers: CORS });
    if (url.pathname === '/health') return json({ ok: true });
    if (url.pathname === '/api/channel') {
      // A generation's descriptor is immutable once published, so viewers load
      // it from R2 with long-lived caching instead of asking the coordinator.
      const generation = url.searchParams.get('generation');
      if (generation && /^[a-zA-Z0-9-]{1,80}$/.test(generation)) {
        const stored = await env.MEDIA.get(`descriptors/${generation}.json`);
        if (stored) {
          return new Response(stored.body, {
            headers: {
              'Content-Type': 'application/json',
              'Cache-Control': 'public, max-age=31536000, immutable',
              ...CORS,
            },
          });
        }
      }
      const id = env.CHANNEL.idFromName('primary');
      return env.CHANNEL.get(id).fetch(`https://coordinator/channel${url.search}`);
    }
    if (url.pathname === '/api/publish' && request.method === 'POST') {
      if (!authorized(request, env)) return json({ error: 'unauthorized' }, 401);
      const id = env.CHANNEL.idFromName('primary');
      return env.CHANNEL.get(id).fetch('https://coordinator/publish', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: request.headers.get('Authorization') || '',
          'X-Channel-Origin': url.origin,
        },
        body: request.body,
      });
    }
    if (url.pathname === '/api/emergency/refresh' && request.method === 'POST') {
      if (!authorized(request, env)) return json({ error: 'unauthorized' }, 401);
      const id = env.CHANNEL.idFromName('primary');
      return env.CHANNEL.get(id).fetch('https://coordinator/emergency/refresh', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: request.headers.get('Authorization') || '',
        },
        body: request.body,
      });
    }
    if (url.pathname.startsWith('/api/studio/media/') && request.method === 'PUT') {
      if (!authorized(request, env)) return json({ error: 'unauthorized' }, 401);
      try {
        const { key } = studioMediaKey(url.pathname);
        return await putImmutableMedia(request, env, key);
      } catch (error) {
        return json({ error: error.message }, 400);
      }
    }
    if (url.pathname === '/api/studio/manifest' && request.method === 'PUT') {
      if (!authorized(request, env)) return json({ error: 'unauthorized' }, 401);
      let manifest;
      try {
        manifest = await request.json();
      } catch {
        return json({ error: 'invalid JSON' }, 400);
      }
      const invalid = studioManifestError(manifest, url.origin);
      if (invalid) return json({ error: invalid }, 400);
      const encoded = JSON.stringify(manifest);
      await env.MEDIA.put(`keep/studio/${manifest.version}/manifest.json`, encoded, {
        httpMetadata: {
          contentType: 'application/json',
          cacheControl: 'public, max-age=31536000, immutable',
        },
      });
      await env.MEDIA.put('keep/studio/manifest.json', encoded, {
        httpMetadata: { contentType: 'application/json', cacheControl: 'no-store' },
      });
      if (env.CHANNEL) {
        const id = env.CHANNEL.idFromName('primary');
        await env.CHANNEL.get(id).fetch('https://coordinator/studio-manifest', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            Authorization: request.headers.get('Authorization') || '',
          },
          body: encoded,
        });
      }
      return json({
        ok: true,
        version: manifest.version,
        url: `${url.origin}/media/keep/studio/${manifest.version}/manifest.json`,
      });
    }
    if (url.pathname.startsWith('/media/') || url.pathname.startsWith('/api/media/')) {
      try {
        return await media(request, env, mediaKey(url.pathname));
      } catch (error) {
        return json({ error: error.message }, 400);
      }
    }
    // Static assets are served before the Worker runs, so nothing else exists here.
    return json({ error: 'not found' }, 404);
  },
};
