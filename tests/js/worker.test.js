import assert from 'node:assert/strict';
import test from 'node:test';

import worker, { ChannelCoordinator } from '../../cloudflare/worker.js';

class FakeR2 {
  constructor() {
    this.objects = new Map();
  }

  seed(key, value, contentType = 'application/octet-stream') {
    const bytes = new TextEncoder().encode(value);
    this.objects.set(key, {
      bytes,
      httpMetadata: { contentType, cacheControl: 'public, max-age=31536000, immutable' },
    });
  }

  metadata(key, ranged = null) {
    const stored = this.objects.get(key);
    if (!stored) return null;
    const bytes = ranged
      ? stored.bytes.slice(ranged.offset, ranged.offset + ranged.length)
      : stored.bytes;
    const metadata = {
      size: stored.bytes.size || stored.bytes.length,
      httpEtag: `etag-${key}`,
      httpMetadata: stored.httpMetadata,
      customMetadata: stored.customMetadata || {},
      writeHttpMetadata(headers) {
        headers.set('Content-Type', stored.httpMetadata.contentType);
        headers.set('Cache-Control', stored.httpMetadata.cacheControl);
      },
    };
    return {
      ...metadata,
      body: new Response(bytes).body,
      text: async () => new TextDecoder().decode(bytes),
    };
  }

  async head(key) {
    return this.metadata(key);
  }

  async get(key, options = {}) {
    return this.metadata(key, options.range);
  }

  async put(key, body, options = {}) {
    let bytes;
    if (typeof body === 'string') bytes = new TextEncoder().encode(body);
    else if (body instanceof ArrayBuffer) bytes = new Uint8Array(body);
    else if (ArrayBuffer.isView(body)) bytes = new Uint8Array(body.buffer, body.byteOffset, body.byteLength);
    else bytes = new Uint8Array(await new Response(body).arrayBuffer());
    this.objects.set(key, {
      bytes,
      httpMetadata: options.httpMetadata || {},
      customMetadata: options.customMetadata || {},
    });
    return this.metadata(key);
  }
}

function context() {
  const values = new Map();
  return {
    values,
    storage: {
      get: async (key) => values.get(key),
      put: async (key, value) => values.set(key, value),
      delete: async (key) => values.delete(key),
      setAlarm: async () => {},
    },
  };
}

function descriptor(generation = 'edition-1', editionAt = '2026-12-07T12:00:00Z') {
  return {
    generation,
    default: 'en',
    editionAt,
    pulse: 'robotics',
    room: 'technology',
    sourceNotes: `https://channel.test/media/editions/${generation}/source-notes.json`,
    channels: {
      en: {
        duration: 2,
        beats: [{
          id: 'story-b0',
          start: 0,
          end: 2,
          audio: `https://channel.test/media/editions/${generation}/channel-en.wav`,
          image: `https://channel.test/media/editions/${generation}/story-b0.png`,
        }],
      },
    },
  };
}

function publishRequest(body) {
  return new Request('https://coordinator/publish', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

test('publication stores provenance, emergency media, and recoverable state', async () => {
  const bucket = new FakeR2();
  bucket.seed('editions/edition-1/channel-en.wav', 'audio');
  bucket.seed('editions/edition-1/story-b0.png', 'image');
  bucket.seed('editions/edition-1/source-notes.json', '{}', 'application/json');
  const ctx = context();
  const coordinator = new ChannelCoordinator(ctx, { MEDIA: bucket });
  const body = descriptor();

  const published = await coordinator.fetch(publishRequest(body));
  assert.equal(published.status, 200);
  assert.ok(bucket.objects.has('descriptors/edition-1.json'));
  assert.ok(bucket.objects.has('keep/edition-1/channel-en.wav'));
  assert.ok(bucket.objects.has('keep/edition-1/story-b0.png'));
  assert.ok(bucket.objects.has('recovery/state.json'));
  assert.ok(bucket.objects.has('recovery/emergency.json'));

  const status = await (await coordinator.fetch(new Request('https://coordinator/channel?view=status'))).json();
  assert.equal(status.generation, 'edition-1');
  assert.equal(status.editionAt, body.editionAt);
  assert.deepEqual(status.languages, ['en']);
  assert.equal(status.channels, undefined);

  const recovered = new ChannelCoordinator(context(), { MEDIA: bucket });
  const restored = await (await recovered.fetch(new Request('https://coordinator/channel'))).json();
  assert.equal(restored.generation, 'edition-1');
  assert.equal(restored.channels.en.beats[0].audio, body.channels.en.beats[0].audio);

  const duplicate = await coordinator.fetch(publishRequest(body));
  assert.equal(duplicate.status, 200);
  const changed = descriptor();
  changed.channels.en.duration = 3;
  const conflict = await coordinator.fetch(publishRequest(changed));
  assert.equal(conflict.status, 409);
});

test('media supports byte ranges and exposes range metadata', async () => {
  const bucket = new FakeR2();
  bucket.seed('editions/edition-1/channel-en.wav', '0123456789', 'audio/wav');
  const env = { MEDIA: bucket, ASSETS: { fetch: async () => new Response('asset') } };

  const response = await worker.fetch(new Request('https://channel.test/media/editions/edition-1/channel-en.wav', {
    headers: { Range: 'bytes=2-5' },
  }), env);
  assert.equal(response.status, 206);
  assert.equal(await response.text(), '2345');
  assert.equal(response.headers.get('Content-Range'), 'bytes 2-5/10');
  assert.equal(response.headers.get('Content-Length'), '4');
  assert.match(response.headers.get('Access-Control-Expose-Headers'), /Content-Range/);

  const invalid = await worker.fetch(new Request('https://channel.test/media/editions/edition-1/channel-en.wav', {
    headers: { Range: 'bytes=99-100' },
  }), env);
  assert.equal(invalid.status, 416);
  assert.equal(invalid.headers.get('Content-Range'), 'bytes */10');
});


test('coordinator reconstruction falls back to the permanent emergency edition', async () => {
  const bucket = new FakeR2();
  bucket.seed('editions/edition-1/channel-en.wav', 'audio');
  bucket.seed('editions/edition-1/story-b0.png', 'image');
  bucket.seed('editions/edition-1/source-notes.json', '{}', 'application/json');
  const coordinator = new ChannelCoordinator(context(), { MEDIA: bucket });
  await coordinator.fetch(publishRequest(descriptor()));
  await bucket.objects.delete('recovery/state.json');

  const recovered = new ChannelCoordinator(context(), { MEDIA: bucket });
  const response = await (await recovered.fetch(new Request('https://coordinator/channel'))).json();
  assert.equal(response.generation, 'edition-1');
  assert.equal(response.replay, true);
  assert.equal(response.editionAt, '2026-12-07T12:00:00Z');
  assert.equal(
    response.channels.en.beats[0].audio,
    'https://channel.test/media/keep/edition-1/channel-en.wav',
  );
  assert.equal(
    response.sourceNotes,
    'https://channel.test/media/keep/edition-1/source-notes.json',
  );
});


test('a legacy current generation is idempotent before its descriptor is backfilled', async () => {
  const bucket = new FakeR2();
  const body = descriptor('legacy-1');
  bucket.seed('editions/legacy-1/channel-en.wav', 'audio');
  bucket.seed('editions/legacy-1/story-b0.png', 'image');
  bucket.seed('editions/legacy-1/source-notes.json', '{}', 'application/json');
  const ctx = context();
  await ctx.storage.put('current', {
    ...body,
    started: Date.now(),
    replayCount: 0,
  });
  const coordinator = new ChannelCoordinator(ctx, { MEDIA: bucket });

  const response = await coordinator.fetch(publishRequest(body));
  assert.equal(response.status, 200);
  assert.equal((await response.json()).idempotent, true);
  assert.equal(ctx.values.has('pending'), false);
  assert.ok(bucket.objects.has('descriptors/legacy-1.json'));
  assert.ok(bucket.objects.has('keep/legacy-1/channel-en.wav'));
});


test('media uploads are immutable and identical retries are idempotent', async () => {
  const bucket = new FakeR2();
  const env = {
    MEDIA: bucket,
    PUBLISH_TOKEN: 'token',
    ASSETS: { fetch: async () => new Response('asset') },
  };
  const put = (body, sha256) => worker.fetch(new Request('https://channel.test/api/media/editions/edition-1/audio.wav', {
    method: 'PUT',
    headers: {
      Authorization: 'Bearer token',
      'Content-Type': 'audio/wav',
      'Content-Length': String(body.length),
      'X-Content-SHA256': sha256,
    },
    body,
  }), env);

  const initial = await put('old', 'hash-old');
  assert.equal(initial.status, 200);
  const retry = await put('old', 'hash-old');
  assert.equal(retry.status, 200);
  assert.equal((await retry.json()).idempotent, true);
  const conflict = await put('new', 'hash-new');
  assert.equal(conflict.status, 409);
  assert.equal(new TextDecoder().decode(bucket.objects.get('editions/edition-1/audio.wav').bytes), 'old');

  bucket.seed('editions/legacy/audio.wav', 'legacy');
  const legacyRetry = await worker.fetch(new Request('https://channel.test/api/media/editions/legacy/audio.wav', {
    method: 'PUT',
    headers: { Authorization: 'Bearer token', 'Content-Length': '6' },
    body: 'legacy',
  }), env);
  assert.equal(legacyRetry.status, 200);
  assert.equal((await legacyRetry.json()).idempotent, true);
});
