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
  const alarms = [];
  return {
    values,
    storage: {
      get: async (key) => values.get(key),
      put: async (key, value) => values.set(key, value),
      delete: async (key) => values.delete(key),
      setAlarm: async (at) => { alarms.push(at); },
    },
    alarms,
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

const TEST_TOKEN = 'test-token';
const TEST_ORIGIN = 'https://channel.test';

function coordinatorEnv(bucket) {
  return { MEDIA: bucket, PUBLISH_TOKEN: TEST_TOKEN, SITE_ORIGIN: TEST_ORIGIN };
}

function publishRequest(body, { token = TEST_TOKEN, origin = TEST_ORIGIN } = {}) {
  const headers = { 'Content-Type': 'application/json' };
  if (token) headers.Authorization = `Bearer ${token}`;
  if (origin) headers['X-Channel-Origin'] = origin;
  return new Request('https://coordinator/publish', {
    method: 'POST',
    headers,
    body: JSON.stringify(body),
  });
}

test('publication stores provenance, emergency media, and recoverable state', async () => {
  const bucket = new FakeR2();
  bucket.seed('editions/edition-1/channel-en.wav', 'audio');
  bucket.seed('editions/edition-1/story-b0.png', 'image');
  bucket.seed('editions/edition-1/source-notes.json', '{}', 'application/json');
  const ctx = context();
  const coordinator = new ChannelCoordinator(ctx, coordinatorEnv(bucket));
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
  assert.equal(status.next, null);

  bucket.seed('editions/edition-2/channel-en.wav', 'audio');
  bucket.seed('editions/edition-2/story-b0.png', 'image');
  bucket.seed('editions/edition-2/source-notes.json', '{}', 'application/json');
  const following = { ...descriptor('edition-2', '2026-12-07T13:00:00Z'), pulse: 'climate', room: 'planet' };
  assert.equal((await coordinator.fetch(publishRequest(following))).status, 200);
  const scheduled = await (await coordinator.fetch(new Request('https://coordinator/channel?view=status'))).json();
  assert.equal(scheduled.generation, 'edition-1');
  assert.equal(scheduled.next.room, 'planet');
  assert.equal(scheduled.next.pulse, 'climate');
  assert.ok(scheduled.next.in > 0 && scheduled.next.in <= 2);

  const recovered = new ChannelCoordinator(context(), coordinatorEnv(bucket));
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

function seedEdition(bucket, generation) {
  bucket.seed(`editions/${generation}/channel-en.wav`, 'audio');
  bucket.seed(`editions/${generation}/story-b0.png`, 'image');
  bucket.seed(`editions/${generation}/source-notes.json`, '{}', 'application/json');
}

test('status reads never write; one alarm hands off to the pending edition', async () => {
  const bucket = new FakeR2();
  seedEdition(bucket, 'edition-1');
  seedEdition(bucket, 'edition-2');
  seedEdition(bucket, 'edition-3');
  const ctx = context();
  const coordinator = new ChannelCoordinator(ctx, coordinatorEnv(bucket));
  await coordinator.fetch(publishRequest(descriptor()));
  for (let i = 0; i < 5; i += 1) await coordinator.fetch(new Request('https://coordinator/channel?view=status'));
  assert.deepEqual(ctx.alarms, [], 'polling must not schedule alarms');

  await coordinator.fetch(publishRequest({ ...descriptor('edition-2', '2026-12-07T13:00:00Z'), pulse: 'climate' }));
  const pending = ctx.values.get('pending');
  assert.deepEqual(ctx.alarms, [pending.available]);
  for (let i = 0; i < 5; i += 1) await coordinator.fetch(new Request('https://coordinator/channel?view=status'));
  assert.equal(ctx.alarms.length, 1, 'an armed handoff is not re-armed by polling');

  // The handoff is due but nobody has polled: a new publication must not replace it unaired.
  pending.available = Date.now() - 1;
  ctx.values.set('pending', pending);
  await coordinator.fetch(publishRequest({ ...descriptor('edition-3', '2026-12-07T14:00:00Z'), pulse: 'world' }));
  assert.equal(ctx.values.get('current').generation, 'edition-2');
  assert.equal(ctx.values.get('pending').generation, 'edition-3');

  ctx.values.get('pending').available = Date.now() - 1;
  await coordinator.alarm();
  assert.equal(ctx.values.get('current').generation, 'edition-3');
  assert.equal(ctx.values.get('pending'), undefined);
});

test('a published descriptor is served from R2 with immutable caching', async () => {
  const bucket = new FakeR2();
  seedEdition(bucket, 'edition-1');
  const env = {
    MEDIA: bucket,
    CHANNEL: { idFromName: () => 'primary', get: () => { throw new Error('coordinator must not be asked'); } },
  };
  await new ChannelCoordinator(context(), coordinatorEnv(bucket)).fetch(publishRequest(descriptor()));
  const response = await worker.fetch(new Request('https://channel.test/api/channel?generation=edition-1'), env);
  assert.equal(response.status, 200);
  assert.match(response.headers.get('Cache-Control'), /immutable/);
  assert.deepEqual((await response.json()).channels, descriptor().channels);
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
  const coordinator = new ChannelCoordinator(context(), coordinatorEnv(bucket));
  await coordinator.fetch(publishRequest(descriptor()));
  await bucket.objects.delete('recovery/state.json');

  const recovered = new ChannelCoordinator(context(), coordinatorEnv(bucket));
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
  const coordinator = new ChannelCoordinator(ctx, coordinatorEnv(bucket));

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


test('unpromoted pending edition is never silently overwritten and status exposes its generation', async () => {
  const bucket = new FakeR2();
  seedEdition(bucket, 'edition-1');
  seedEdition(bucket, 'edition-2');
  seedEdition(bucket, 'edition-3');
  const ctx = context();
  const coordinator = new ChannelCoordinator(ctx, coordinatorEnv(bucket));
  assert.equal((await coordinator.fetch(publishRequest(descriptor('edition-1')))).status, 200);
  assert.equal(
    (await coordinator.fetch(publishRequest({ ...descriptor('edition-2', '2026-12-07T13:00:00Z'), pulse: 'climate' }))).status,
    200,
  );
  const status = await (await coordinator.fetch(new Request('https://coordinator/channel?view=status'))).json();
  assert.equal(status.next.generation, 'edition-2');

  // While edition-2 is still unpromoted, edition-3 must be rejected rather than silently overwriting it.
  const conflict = await coordinator.fetch(
    publishRequest({ ...descriptor('edition-3', '2026-12-07T14:00:00Z'), pulse: 'world' }),
  );
  assert.equal(conflict.status, 409);
  assert.equal(ctx.values.get('pending').generation, 'edition-2');
});


test('stale timestamp check compares instants across Z and +00:00 and rejects bad payloads', async () => {
  const bucket = new FakeR2();
  seedEdition(bucket, 'edition-1');
  seedEdition(bucket, 'edition-2');
  const coordinator = new ChannelCoordinator(context(), coordinatorEnv(bucket));
  assert.equal((await coordinator.fetch(publishRequest(descriptor('edition-1', '2026-12-08T06:25:00Z')))).status, 200);

  // Same instant with +00:00 must NOT be treated as earlier than Z.
  const sameInstant = { ...descriptor('edition-2', '2026-12-08T06:25:00+00:00') };
  assert.equal((await coordinator.fetch(publishRequest(sameInstant))).status, 200);

  const malformed = await coordinator.fetch(new Request('https://coordinator/publish', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${TEST_TOKEN}`,
      'X-Channel-Origin': TEST_ORIGIN,
    },
    body: '{bad',
  }));
  assert.equal(malformed.status, 400);

  const badProvenance = { ...descriptor('edition-3'), sourceNotes: 'https://channel.test/media/recovery/state.json' };
  assert.equal((await coordinator.fetch(publishRequest(badProvenance))).status, 400);
});


test('publication rejects cross-origin media URLs and unauthenticated coordinator calls', async () => {
  const bucket = new FakeR2();
  seedEdition(bucket, 'edition-1');
  const coordinator = new ChannelCoordinator(context(), coordinatorEnv(bucket));

  // Direct DO call without Bearer token must fail closed (401).
  const unauth = await coordinator.fetch(publishRequest(descriptor('edition-1'), { token: null }));
  assert.equal(unauth.status, 401);

  // Cross-origin beat media URL must be rejected (400) even with valid pathname prefix.
  const crossOriginBeat = descriptor('edition-1');
  crossOriginBeat.channels.en.beats[0].audio = 'https://evil.test/media/editions/edition-1/channel-en.wav';
  const badBeat = await coordinator.fetch(publishRequest(crossOriginBeat));
  assert.equal(badBeat.status, 400);
  assert.match((await badBeat.json()).error, /origin/);

  // Cross-origin provenance URL must also be rejected (400).
  const crossOriginNotes = {
    ...descriptor('edition-1'),
    sourceNotes: 'https://evil.test/media/editions/edition-1/source-notes.json',
  };
  const badNotes = await coordinator.fetch(publishRequest(crossOriginNotes));
  assert.equal(badNotes.status, 400);

  // Outer Worker overwrites any client-supplied X-Channel-Origin with its own deployment origin.
  const env = {
    MEDIA: bucket,
    PUBLISH_TOKEN: TEST_TOKEN,
    SITE_ORIGIN: TEST_ORIGIN,
    CHANNEL: {
      idFromName: () => 'primary',
      get: () => ({
        fetch: (input, init) => coordinator.fetch(new Request(input, { duplex: 'half', ...init })),
      }),
    },
  };
  const forged = await worker.fetch(new Request('https://channel.test/api/publish', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${TEST_TOKEN}`,
      'X-Channel-Origin': 'https://evil.test',
    },
    body: JSON.stringify(crossOriginBeat),
  }), env);
  assert.equal(forged.status, 400);
});


test('public media serves editions/keep with single GET and hides internal prefixes', async () => {
  const bucket = new FakeR2();
  bucket.seed('editions/edition-1/image.webp', 'webp-bytes', 'image/webp');
  bucket.seed('recovery/state.json', '{"secret":false}', 'application/json');
  let heads = 0;
  const origHead = bucket.head.bind(bucket);
  bucket.head = async (key) => { heads += 1; return origHead(key); };
  const env = { MEDIA: bucket, ASSETS: { fetch: async () => new Response('asset') } };

  const ok = await worker.fetch(new Request('https://channel.test/media/editions/edition-1/image.webp'), env);
  assert.equal(ok.status, 200);
  assert.equal(await ok.text(), 'webp-bytes');
  assert.equal(heads, 0, 'non-range GET must not issue an extra R2 head()');

  const hidden = await worker.fetch(new Request('https://channel.test/media/recovery/state.json'), env);
  assert.equal(hidden.status, 404);
});


test('optional beat.video is origin-bound, prefix-checked, and preserved in emergency copy', async () => {
  const bucket = new FakeR2();
  seedEdition(bucket, 'edition-v1');
  bucket.seed('editions/edition-v1/beat-0.mp4', 'mp4-bytes', 'video/mp4');
  const coordinator = new ChannelCoordinator(context(), coordinatorEnv(bucket));

  // Cross-origin beat.video is rejected.
  const crossOrigin = descriptor('edition-v1');
  crossOrigin.channels.en.beats[0].video = 'https://evil.test/media/editions/edition-v1/beat-0.mp4';
  assert.equal((await coordinator.fetch(publishRequest(crossOrigin))).status, 400);

  // Wrong-generation beat.video is rejected.
  const wrongGen = descriptor('edition-v1');
  wrongGen.channels.en.beats[0].video = 'https://channel.test/media/editions/other/beat-0.mp4';
  assert.equal((await coordinator.fetch(publishRequest(wrongGen))).status, 400);

  // Valid in-generation beat.video is accepted and copied into permanent emergency storage.
  const valid = descriptor('edition-v1');
  valid.channels.en.beats[0].video = 'https://channel.test/media/editions/edition-v1/beat-0.mp4';
  assert.equal((await coordinator.fetch(publishRequest(valid))).status, 200);
  const emergency = JSON.parse(new TextDecoder().decode(bucket.objects.get('recovery/emergency.json').bytes));
  assert.equal(
    emergency.channels.en.beats[0].video,
    'https://channel.test/media/keep/edition-v1/beat-0.mp4',
  );
  assert.ok(bucket.objects.has('keep/edition-v1/beat-0.mp4'));
});


test('studio upload routes stay separate from editions/ and coordinator schedules cross-room transitions', async () => {
  const bucket = new FakeR2();
  const ctx = context();
  const coordinator = new ChannelCoordinator(ctx, coordinatorEnv(bucket));
  const env = {
    MEDIA: bucket,
    PUBLISH_TOKEN: TEST_TOKEN,
    SITE_ORIGIN: TEST_ORIGIN,
    CHANNEL: {
      idFromName: () => 'primary',
      get: () => ({
        fetch: (input, init) => coordinator.fetch(new Request(input, { duplex: 'half', ...init })),
      }),
    },
  };

  // Ordinary edition uploader still rejects keep/studio/ keys.
  const wrongRoute = await worker.fetch(new Request('https://channel.test/api/media/keep/studio/v1/a.mp4', {
    method: 'PUT',
    headers: { Authorization: `Bearer ${TEST_TOKEN}`, 'Content-Length': '3' },
    body: 'mp4',
  }), env);
  assert.equal(wrongRoute.status, 400);

  // Dedicated studio media upload writes immutably under keep/studio/<version>/.
  const up = await worker.fetch(new Request('https://channel.test/api/studio/media/v1/pairs/desk-to-technology.mp4', {
    method: 'PUT',
    headers: {
      Authorization: `Bearer ${TEST_TOKEN}`,
      'Content-Type': 'video/mp4',
      'Content-Length': '4',
      'X-Content-SHA256': 'sha-mp4',
    },
    body: 'mp4!',
  }), env);
  assert.equal(up.status, 200);
  assert.equal((await up.json()).url, 'https://channel.test/media/keep/studio/v1/pairs/desk-to-technology.mp4');

  // Manifest rejects cross-origin URLs.
  const badManifest = await worker.fetch(new Request('https://channel.test/api/studio/manifest', {
    method: 'PUT',
    headers: { Authorization: `Bearer ${TEST_TOKEN}`, 'Content-Type': 'application/json' },
    body: JSON.stringify({
      version: 'v1',
      transitions: {
        'desk->technology': {
          from: 'desk',
          to: 'technology',
          duration: 5,
          video: 'https://evil.test/media/keep/studio/v1/pairs/desk-to-technology.mp4',
        },
      },
    }),
  }), env);
  assert.equal(badManifest.status, 400);

  // Valid manifest publishes and notifies coordinator.
  const goodManifest = {
    version: 'v1',
    defaultDuration: 4,
    rooms: {
      desk: { still: 'https://channel.test/media/keep/studio/v1/stills/desk.webp' },
      technology: { still: 'https://channel.test/media/keep/studio/v1/stills/technology.webp' },
    },
    transitions: {
      'desk->technology': {
        from: 'desk',
        to: 'technology',
        duration: 5,
        video: 'https://channel.test/media/keep/studio/v1/pairs/desk-to-technology.mp4',
        still: 'https://channel.test/media/keep/studio/v1/stills/technology.webp',
      },
    },
  };
  const okManifest = await worker.fetch(new Request('https://channel.test/api/studio/manifest', {
    method: 'PUT',
    headers: { Authorization: `Bearer ${TEST_TOKEN}`, 'Content-Type': 'application/json' },
    body: JSON.stringify(goodManifest),
  }), env);
  assert.equal(okManifest.status, 200);

  // Schedule desk -> technology handoff and verify transition slot timing.
  seedEdition(bucket, 'desk-1');
  seedEdition(bucket, 'tech-1');
  const origNow = Date.now;
  let fakeNow = 1_700_000_000_000;
  Date.now = () => fakeNow;
  try {
    const desk = { ...descriptor('desk-1'), room: 'desk', pulse: 'top-20' };
    desk.channels.en.duration = 10;
    assert.equal((await coordinator.fetch(publishRequest(desk))).status, 200);

    fakeNow += 3000;
    const tech = { ...descriptor('tech-1'), room: 'technology', pulse: 'robotics' };
    tech.channels.en.duration = 10;
    assert.equal((await coordinator.fetch(publishRequest(tech))).status, 200);

    // Mid-transition (at +12s: transition is [10s, 15s]).
    fakeNow = 1_700_000_000_000 + 12000;
    const mid = await (await coordinator.fetch(new Request('https://coordinator/channel?view=status'))).json();
    assert.equal(mid.generation, 'desk-1');
    assert.equal(mid.replay, false);
    assert.equal(mid.transition.active, true);
    assert.equal(mid.transition.position, 2);
    assert.equal(mid.transition.remaining, 3);
    assert.equal(mid.next.in, 3);
    assert.equal(mid.next.transitionIn, 0);

    // At narrationStart (+15s), tech-1 airs cleanly.
    fakeNow = 1_700_000_000_000 + 15000;
    const after = await (await coordinator.fetch(new Request('https://coordinator/channel?view=status'))).json();
    assert.equal(after.generation, 'tech-1');
    assert.equal(after.transition, null);
    assert.equal(after.replay, false);
  } finally {
    Date.now = origNow;
  }
});

test('publishing fresh news during an old replay hands off in 15s instead of waiting for full loop', async () => {
  const bucket = new FakeR2();
  seedEdition(bucket, 'old-replay');
  seedEdition(bucket, 'fresh-news');
  const ctx = context();
  const coordinator = new ChannelCoordinator(ctx, coordinatorEnv(bucket));

  const origNow = Date.now;
  let fakeNow = 1_700_000_000_000;
  Date.now = () => fakeNow;
  try {
    const oldEd = { ...descriptor('old-replay', '2026-12-11T05:00:00Z'), room: 'technology', pulse: 'ai' };
    oldEd.channels.en.duration = 3600; // 1-hour legacy edition
    assert.equal((await coordinator.fetch(publishRequest(oldEd))).status, 200);

    // Advance into replay cycle 1 (5 minutes into second loop -> 55 min left in loop).
    fakeNow += 3900 * 1000;
    const fresh = { ...descriptor('fresh-news', '2026-12-13T07:00:00Z'), room: 'world', pulse: 'world' };
    fresh.channels.en.duration = 600;
    assert.equal((await coordinator.fetch(publishRequest(fresh))).status, 200);

    const status = await (await coordinator.fetch(new Request('https://coordinator/channel?view=status'))).json();
    assert.equal(status.replay, true);
    assert.equal(status.next.generation, 'fresh-news');
    // Scheduled 15 seconds from publish, NOT 3300 seconds!
    assert.ok(status.next.in <= 15.5, `expected <=15.5s, got ${status.next.in}`);

    // 16s later, fresh-news is live.
    fakeNow += 16 * 1000;
    const live = await (await coordinator.fetch(new Request('https://coordinator/channel?view=status'))).json();
    assert.equal(live.generation, 'fresh-news');
    assert.equal(live.replay, false);
  } finally {
    Date.now = origNow;
  }
});

test('rolling 24-hour newsroom wheel rotates across aired editions and yields to fresh news', async () => {
  const bucket = new FakeR2();
  seedEdition(bucket, 'desk-a');
  seedEdition(bucket, 'markets-b');
  seedEdition(bucket, 'world-c');
  const ctx = context();
  const coordinator = new ChannelCoordinator(ctx, coordinatorEnv(bucket));

  const origNow = Date.now;
  let fakeNow = 1_700_000_000_000;
  Date.now = () => fakeNow;
  try {
    const edA = { ...descriptor('desk-a', '2026-12-13T05:00:00Z'), room: 'desk', pulse: 'top-20' };
    edA.channels.en.duration = 60;
    assert.equal((await coordinator.fetch(publishRequest(edA))).status, 200);

    const edB = { ...descriptor('markets-b', '2026-12-13T05:10:00Z'), room: 'markets', pulse: 'investor' };
    edB.channels.en.duration = 60;
    assert.equal((await coordinator.fetch(publishRequest(edB))).status, 200);

    // Promote markets-b at +60s; wheel automatically schedules desk-a (replay: true) next!
    fakeNow += 60 * 1000;
    await coordinator.alarm();
    const afterB = await (await coordinator.fetch(new Request('https://coordinator/channel?view=status'))).json();
    assert.equal(afterB.generation, 'markets-b');
    assert.equal(afterB.replay, false);
    assert.equal(afterB.next.generation, 'desk-a');
    assert.equal(afterB.next.room, 'desk');
    assert.equal(afterB.next.replay, true);

    // When markets-b finishes at +120s, wheel rotates automatically to desk-a (replay: true)
    // instead of looping markets-b forever!
    fakeNow += 60 * 1000;
    await coordinator.alarm();
    const onWheel = await (await coordinator.fetch(new Request('https://coordinator/channel?view=status'))).json();
    assert.equal(onWheel.generation, 'desk-a');
    assert.equal(onWheel.replay, true);
    assert.equal(onWheel.next.generation, 'markets-b');
    assert.equal(onWheel.next.replay, true);

    // Fresh world-c arrives while desk-a is on the wheel -> preempts wheelNext cleanly in 15s!
    const edC = { ...descriptor('world-c', '2026-12-13T06:00:00Z'), room: 'world', pulse: 'world-news' };
    edC.channels.en.duration = 60;
    assert.equal((await coordinator.fetch(publishRequest(edC))).status, 200);
    const preempted = await (await coordinator.fetch(new Request('https://coordinator/channel?view=status'))).json();
    assert.equal(preempted.next.generation, 'world-c');
    assert.equal(preempted.next.replay, false);
    assert.ok(preempted.next.in <= 15.5);

    fakeNow += 16 * 1000;
    await coordinator.alarm();
    const liveC = await (await coordinator.fetch(new Request('https://coordinator/channel?view=status'))).json();
    assert.equal(liveC.generation, 'world-c');
    assert.equal(liveC.replay, false);
    assert.equal(liveC.stats.editions, 3);
    assert.ok(liveC.stats.totalSavedUsd > 0);
    assert.equal(liveC.stats.last24hSavedUsd, liveC.stats.totalSavedUsd);
  } finally {
    Date.now = origNow;
  }
});

test('emergency refresh promotes a fresh keep copy and 30-day expiry fails over cleanly', async () => {
  const bucket = new FakeR2();
  seedEdition(bucket, 'old-1');
  seedEdition(bucket, 'fresh-2');
  bucket.seed('editions/fresh-2/beat-0.mp4', 'video-bytes', 'video/mp4');
  const ctx = context();
  const coordinator = new ChannelCoordinator(ctx, coordinatorEnv(bucket));
  const outerEnv = {
    MEDIA: bucket,
    PUBLISH_TOKEN: TEST_TOKEN,
    SITE_ORIGIN: 'https://channel.test',
    CHANNEL: {
      idFromName: () => 'primary',
      get: () => ({ fetch: (url, init) => coordinator.fetch(new Request(url, init?.body ? { ...init, duplex: 'half' } : init)) }),
    },
  };

  const origNow = Date.now;
  let fakeNow = 1_700_000_000_000;
  Date.now = () => fakeNow;
  try {
    const ed1 = { ...descriptor('old-1', '2026-12-08T05:00:00Z'), room: 'desk', pulse: 'top-20' };
    ed1.channels.en.duration = 60;
    assert.equal((await coordinator.fetch(publishRequest(ed1))).status, 200);

    const ed2 = { ...descriptor('fresh-2', '2026-12-14T05:00:00Z'), room: 'technology', pulse: 'ai-community' };
    ed2.channels.en.duration = 60;
    ed2.channels.en.beats[0].video = 'https://channel.test/media/editions/fresh-2/beat-0.mp4';
    assert.equal((await coordinator.fetch(publishRequest(ed2))).status, 200);
    fakeNow += 60 * 1000;
    await coordinator.alarm();

    // Unauthenticated refresh is rejected.
    const unauth = await worker.fetch(new Request('https://channel.test/api/emergency/refresh', { method: 'POST' }), outerEnv);
    assert.equal(unauth.status, 401);

    // Authenticated refresh promotes fresh-2 into permanent keep/ in resumable batches.
    const refreshPart = await worker.fetch(new Request('https://channel.test/api/emergency/refresh', {
      method: 'POST',
      headers: { Authorization: `Bearer ${TEST_TOKEN}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ generation: 'fresh-2', batchSize: 2 }),
    }), outerEnv);
    assert.equal(refreshPart.status, 200);
    const part = await refreshPart.json();
    assert.equal(part.complete, false);
    assert.equal(part.copied, 2);
    assert.equal(part.remaining, 2);

    const refresh = await worker.fetch(new Request('https://channel.test/api/emergency/refresh', {
      method: 'POST',
      headers: { Authorization: `Bearer ${TEST_TOKEN}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ generation: 'fresh-2', batchSize: 2 }),
    }), outerEnv);
    assert.equal(refresh.status, 200);
    const refreshed = await refresh.json();
    assert.equal(refreshed.complete, true);
    assert.equal(refreshed.generation, 'fresh-2-keep');
    assert.equal(refreshed.sourceGeneration, 'fresh-2');

    // Simulate 30-day R2 lifecycle expiry deleting all ordinary editions/ objects while descriptors/ & keep/ remain.
    for (const key of Array.from(bucket.objects.keys())) {
      if (key.startsWith('editions/')) bucket.objects.delete(key);
    }

    // When current finishes its cycle and all editions/ media are expired, coordinator fails over to fresh-2-keep.
    fakeNow += 60 * 1000;
    await coordinator.alarm();
    const afterExpiry = await (await coordinator.fetch(new Request('https://coordinator/channel?view=status'))).json();
    assert.equal(afterExpiry.generation, 'fresh-2-keep');
    assert.equal(afterExpiry.replay, true);
    assert.equal(afterExpiry.next, null);
    assert.equal(afterExpiry.stats.editions, 2);

    // Viewers fetching /api/channel?generation=fresh-2-keep get permanent /media/keep/ URLs from R2.
    const descResp = await worker.fetch(new Request('https://channel.test/api/channel?generation=fresh-2-keep'), outerEnv);
    assert.equal(descResp.status, 200);
    const desc = await descResp.json();
    assert.equal(desc.channels.en.beats[0].audio, 'https://channel.test/media/keep/fresh-2/channel-en.wav');
    assert.equal(desc.channels.en.beats[0].video, 'https://channel.test/media/keep/fresh-2/beat-0.mp4');

    // Cold recovery when state.json points to an expired edition also falls back to fresh-2-keep and preserves stats.
    const state = JSON.parse(await (await bucket.get('recovery/state.json')).text());
    state.current = { ...ed2, started: fakeNow, replayCount: 1 };
    bucket.seed('recovery/state.json', JSON.stringify(state), 'application/json');
    const cold = new ChannelCoordinator(context(), coordinatorEnv(bucket));
    const coldStatus = await (await cold.fetch(new Request('https://coordinator/channel?view=status'))).json();
    assert.equal(coldStatus.generation, 'fresh-2-keep');
    assert.equal(coldStatus.stats.editions, 2);
  } finally {
    Date.now = origNow;
  }
});


test('unknown paths return 404 without an assets binding', async () => {
  for (const path of ['/api/status', '/wp-login.php']) {
    const response = await worker.fetch(new Request(`https://channel.test${path}`), { MEDIA: new FakeR2() });
    assert.equal(response.status, 404);
  }
});
