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
    await this.writeJSON('recovery/state.json', { current: current || null, pending: pending || null });
  }

  async recoverState() {
    const recovered = await this.readJSON('recovery/state.json');
    if (recovered?.current) {
      await this.ctx.storage.put('current', recovered.current);
      if (recovered.pending) await this.ctx.storage.put('pending', recovered.pending);
      return recovered;
    }
    const emergency = await this.readJSON('recovery/emergency.json');
    if (emergency) {
      const current = { ...emergency, started: Date.now(), replayCount: 1 };
      await this.ctx.storage.put('current', current);
      return { current, pending: null };
    }
    return null;
  }

  async ensureEmergency(edition) {
    let emergency = await this.ctx.storage.get('emergency');
    if (!emergency) emergency = await this.readJSON('recovery/emergency.json');
    if (emergency) {
      await this.ctx.storage.put('emergency', emergency);
      return;
    }
    const replacements = new Map();
    for (const timeline of Object.values(edition.channels)) {
      for (const beat of timeline.beats) {
        for (const field of ['audio', 'image', 'video']) {
          const sourceUrl = beat[field];
          if (!sourceUrl || replacements.has(sourceUrl)) continue;
          const sourceKey = mediaKey(new URL(sourceUrl).pathname);
          const source = await this.env.MEDIA.get(sourceKey);
          if (!source) throw new Error(`emergency source missing: ${sourceKey}`);
          const targetKey = `keep/${edition.generation}/${sourceKey.split('/').pop()}`;
          await this.env.MEDIA.put(targetKey, source.body, {
            httpMetadata: {
              contentType: source.httpMetadata?.contentType || 'application/octet-stream',
              cacheControl: 'public, max-age=31536000, immutable',
            },
          });
          const copied = await this.env.MEDIA.head(targetKey);
          if (!copied || copied.size !== source.size) {
            throw new Error(`emergency copy could not be verified: ${targetKey}`);
          }
          replacements.set(sourceUrl, `${new URL(sourceUrl).origin}/media/${targetKey}`);
        }
      }
    }
    for (const field of ['sourceNotes', 'sourceSnapshot', 'editionDocument']) {
      const sourceUrl = edition[field];
      if (!sourceUrl) continue;
      const sourceKey = mediaKey(new URL(sourceUrl).pathname);
      const source = await this.env.MEDIA.get(sourceKey);
      if (!source) throw new Error(`emergency source missing: ${sourceKey}`);
      const targetKey = `keep/${edition.generation}/${sourceKey.split('/').pop()}`;
      await this.env.MEDIA.put(targetKey, source.body, {
        httpMetadata: {
          contentType: source.httpMetadata?.contentType || 'application/json',
          cacheControl: 'public, max-age=31536000, immutable',
        },
      });
      const copied = await this.env.MEDIA.head(targetKey);
      if (!copied || copied.size !== source.size) {
        throw new Error(`emergency copy could not be verified: ${targetKey}`);
      }
      replacements.set(sourceUrl, `${new URL(sourceUrl).origin}/media/${targetKey}`);
    }
    emergency = { ...edition, channels: structuredClone(edition.channels) };
    for (const timeline of Object.values(emergency.channels)) {
      for (const beat of timeline.beats) {
        beat.audio = replacements.get(beat.audio);
        beat.image = replacements.get(beat.image);
        if (beat.video) beat.video = replacements.get(beat.video);
      }
    }
    for (const field of ['sourceNotes', 'sourceSnapshot', 'editionDocument']) {
      if (emergency[field]) emergency[field] = replacements.get(emergency[field]);
    }
    delete emergency.available;
    await this.writeJSON('recovery/emergency.json', emergency);
    await this.ctx.storage.put('emergency', emergency);
  }

  async fetch(request) {
    const url = new URL(request.url);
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
      await this.ensureEmergency(edition);
      await this.writeJSON(`descriptors/${body.generation}.json`, body);
      if (!current) {
        await this.ctx.storage.put('current', edition);
      } else {
        const duration = editionDuration(current.channels) * 1000;
        const elapsed = Math.max(0, Date.now() - current.started);
        edition.available = current.started + (Math.floor(elapsed / duration) + 1) * duration;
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
  async scheduleHandoff(pending) {
    if (!pending || this.alarmAt === pending.available) return;
    await this.ctx.storage.setAlarm(pending.available);
    this.alarmAt = pending.available;
  }

  // Bring current/pending up to date: recover after eviction, promote a due
  // pending edition, and roll the current edition into its next replay cycle.
  async advance() {
    let current = await this.ctx.storage.get('current');
    let pending = await this.ctx.storage.get('pending');
    if (!current) {
      await this.recoverState();
      current = await this.ctx.storage.get('current');
      pending = await this.ctx.storage.get('pending');
    }
    const now = Date.now();
    if (!current) return { now, current: null, pending: null };
    let changed = false;
    if (pending && now >= pending.available) {
      current = { ...pending, started: now, replayCount: 0 };
      delete current.available;
      pending = null;
      await this.ctx.storage.delete('pending');
      await this.ctx.storage.put('current', current);
      changed = true;
    } else {
      const duration = editionDuration(current.channels) * 1000;
      const elapsed = now - current.started;
      if (elapsed >= duration) {
        const cycles = Math.floor(elapsed / duration);
        current.started += cycles * duration;
        current.replayCount += cycles;
        await this.ctx.storage.put('current', current);
        changed = true;
      }
    }
    if (changed) await this.persistState();
    await this.scheduleHandoff(pending);
    return { now, current, pending: pending || null };
  }

  async snapshot(statusOnly = false) {
    const { now, current, pending } = await this.advance();
    if (!current) {
      return { status: 'preparing', generation: 'none', position: 0, replay: false, default: 'en', languages: [], channels: statusOnly ? undefined : {} };
    }
    const response = {
      status: 'live',
      generation: current.generation,
      position: Math.max(0, (now - current.started) / 1000),
      replay: current.replayCount > 0,
      default: current.default,
      editionAt: current.editionAt,
      pulse: current.pulse,
      room: current.room,
      sourceNotes: current.sourceNotes,
      languages: Object.keys(current.channels),
      // The edition scheduled to follow this one, if one is ready; `in` is seconds until it airs.
      next: pending
        ? {
          generation: pending.generation,
          room: pending.room,
          pulse: pending.pulse,
          in: Math.max(0, (pending.available - now) / 1000),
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
    if (url.pathname.startsWith('/media/') || url.pathname.startsWith('/api/media/')) {
      try {
        return await media(request, env, mediaKey(url.pathname));
      } catch (error) {
        return json({ error: error.message }, 400);
      }
    }
    return env.ASSETS.fetch(request);
  },
};
