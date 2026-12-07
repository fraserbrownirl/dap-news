const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Headers': 'Authorization, Content-Type',
  'Access-Control-Allow-Methods': 'GET, HEAD, POST, PUT, OPTIONS',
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

function authorized(request, env) {
  return Boolean(env.PUBLISH_TOKEN) && request.headers.get('Authorization') === `Bearer ${env.PUBLISH_TOKEN}`;
}

function mediaKey(pathname) {
  const key = pathname.replace(/^\/(?:api\/)?media\//, '');
  if (!key || key.includes('..') || key.startsWith('/')) throw new Error('invalid media key');
  return key;
}

async function media(request, env, key) {
  if (request.method === 'PUT') {
    if (!authorized(request, env)) return json({ error: 'unauthorized' }, 401);
    if (!key.startsWith('editions/')) return json({ error: 'invalid prefix' }, 400);
    await env.MEDIA.put(key, request.body, {
      httpMetadata: {
        contentType: request.headers.get('Content-Type') || 'application/octet-stream',
        cacheControl: 'public, max-age=31536000, immutable',
      },
    });
    return json({ key, url: `${new URL(request.url).origin}/media/${key}` });
  }
  const object = await env.MEDIA.get(key);
  if (!object) return json({ error: 'not found' }, 404);
  const headers = new Headers(CORS);
  object.writeHttpMetadata(headers);
  headers.set('ETag', object.httpEtag);
  headers.set('Accept-Ranges', 'bytes');
  headers.set('Content-Length', object.size);
  headers.set('Cache-Control', 'public, max-age=31536000, immutable');
  return new Response(request.method === 'HEAD' ? null : object.body, { headers });
}

export class ChannelCoordinator {
  constructor(ctx) {
    this.ctx = ctx;
  }

  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === '/publish' && request.method === 'POST') {
      const body = await request.json();
      if (!body.generation || !body.channels?.en?.duration) {
        return json({ error: 'generation and channels.en.duration are required' }, 400);
      }
      const current = await this.ctx.storage.get('current');
      const pending = await this.ctx.storage.get('pending');
      if (current?.generation === body.generation || pending?.generation === body.generation) {
        return json({ ok: true, generation: body.generation, idempotent: true });
      }
      const edition = {
        generation: body.generation,
        channels: body.channels,
        default: body.default || 'en',
        started: Date.now(),
        replayCount: 0,
      };
      if (!current) {
        await this.ctx.storage.put('current', edition);
      } else {
        const duration = editionDuration(current.channels) * 1000;
        const elapsed = Math.max(0, Date.now() - current.started);
        edition.available = current.started + (Math.floor(elapsed / duration) + 1) * duration;
        await this.ctx.storage.put('pending', edition);
      }
      await this.ctx.storage.setAlarm(Date.now() + 1000);
      return json({ ok: true, generation: body.generation });
    }
    if (url.pathname === '/channel') return json(await this.snapshot());
    return json({ error: 'not found' }, 404);
  }

  async snapshot() {
    let current = await this.ctx.storage.get('current');
    let pending = await this.ctx.storage.get('pending');
    const now = Date.now();
    if (!current) {
      return { status: 'preparing', generation: 'none', position: 0, replay: false, default: 'en', channels: {} };
    }
    if (pending && now >= pending.available) {
      current = { ...pending, started: now, replayCount: 0 };
      delete current.available;
      await this.ctx.storage.delete('pending');
      await this.ctx.storage.put('current', current);
    } else {
      const duration = editionDuration(current.channels) * 1000;
      const elapsed = now - current.started;
      if (elapsed >= duration) {
        const cycles = Math.floor(elapsed / duration);
        current.started += cycles * duration;
        current.replayCount += cycles;
        await this.ctx.storage.put('current', current);
      }
    }
    await this.ctx.storage.setAlarm(now + 2000);
    return {
      status: 'live',
      generation: current.generation,
      position: Math.max(0, (now - current.started) / 1000),
      replay: current.replayCount > 0,
      default: current.default,
      channels: current.channels,
    };
  }

  async alarm() {
    await this.snapshot();
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === 'OPTIONS') return new Response(null, { headers: CORS });
    if (url.pathname === '/health') return json({ ok: true });
    if (url.pathname === '/api/channel') {
      const id = env.CHANNEL.idFromName('primary');
      return env.CHANNEL.get(id).fetch('https://coordinator/channel');
    }
    if (url.pathname === '/api/publish' && request.method === 'POST') {
      if (!authorized(request, env)) return json({ error: 'unauthorized' }, 401);
      const id = env.CHANNEL.idFromName('primary');
      return env.CHANNEL.get(id).fetch('https://coordinator/publish', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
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
