import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import { JSDOM } from 'jsdom';

const html = readFileSync(new URL('../../cloudflare/assets/index.html', import.meta.url), 'utf8');
const player = readFileSync(new URL('../../cloudflare/assets/player.js', import.meta.url), 'utf8');

function channel(generation = 'generation-1') {
  const storyEn = {
    story_id: 'story-1', headline: 'English headline', caption: 'Caption', room: 'technology',
    url: 'https://x.com/source/status/1', start: 0, end: 20,
  };
  const storyEs = { ...storyEn, headline: 'Titular español' };
  return {
    status: 'live',
    generation,
    position: 5,
    replay: true,
    default: 'en',
    editionAt: '2026-12-07T12:00:00Z',
    channels: {
      en: {
        duration: 20,
        stories: [storyEn],
        beats: [
          { id: 'story-1-b0', start: 0, end: 10, text: 'First point', audio: 'https://media.test/en.wav', image: 'https://media.test/first.png', story: storyEn },
          { id: 'story-1-b1', start: 10, end: 20, text: 'Second point', audio: 'https://media.test/en.wav', image: 'https://media.test/second.png', story: storyEn },
        ],
      },
      es: {
        duration: 30,
        stories: [storyEs],
        beats: [
          { id: 'story-1-b0', start: 0, end: 20, text: 'Primer punto', audio: 'https://media.test/es.wav', image: 'https://media.test/first.png', story: storyEs },
          { id: 'story-1-b1', start: 20, end: 30, text: 'Segundo punto', audio: 'https://media.test/es.wav', image: 'https://media.test/second.png', story: storyEs },
        ],
      },
    },
  };
}

async function settle() {
  for (let index = 0; index < 12; index += 1) await new Promise((resolve) => setImmediate(resolve));
}

async function boot() {
  const dom = new JSDOM(html, { url: 'https://channel.test/', runScripts: 'outside-only' });
  const { window } = dom;
  let data = channel();
  let failNextFetch = false;
  const requests = [];
  const timers = [];
  const mediaFailures = new Set();
  window.requestAnimationFrame = () => 0;
  window.matchMedia = () => ({ matches: false });
  window.Image = class { set src(value) { this.value = value; } };
  window.setTimeout = (callback, delay) => {
    const timer = { callback, delay };
    timers.push(timer);
    return timer;
  };
  window.clearTimeout = () => {};
  window.fetch = async (url) => {
    requests.push(url);
    if (failNextFetch) {
      failNextFetch = false;
      throw new Error('offline');
    }
    const status = String(url).includes('view=status');
    const payload = status
      ? { ...data, channels: undefined, languages: Object.keys(data.channels) }
      : data;
    return new Response(JSON.stringify(payload), { status: 200 });
  };
  window.HTMLMediaElement.prototype.load = function load() {
    const source = this.currentSrc || this.src;
    if (!source) return;
    queueMicrotask(() => {
      if (mediaFailures.has(source)) {
        this.dispatchEvent(new window.Event('error'));
        return;
      }
      Object.defineProperty(this, 'duration', { configurable: true, value: source.includes('/es.wav') ? 30 : 20 });
      this.dispatchEvent(new window.Event('loadedmetadata'));
    });
  };
  window.HTMLMediaElement.prototype.play = function play() {
    Object.defineProperty(this, 'paused', { configurable: true, writable: true, value: false });
    this.dispatchEvent(new window.Event('play'));
    return Promise.resolve();
  };
  window.HTMLMediaElement.prototype.pause = function pause() {
    Object.defineProperty(this, 'paused', { configurable: true, writable: true, value: true });
    this.dispatchEvent(new window.Event('pause'));
  };
  window.eval(player);
  await settle();
  return {
    window,
    data: () => data,
    setData: (value) => { data = value; },
    requests,
    timers,
    mediaFailures,
    fetchFailure: () => { failNextFetch = true; },
  };
}

test('entry hides replay state and polls lightweight status', async () => {
  const app = await boot();
  const { document } = app.window;
  assert.equal(document.getElementById('langLabel').textContent, 'English');
  assert.equal(document.getElementById('headline').textContent, 'English headline');
  assert.equal(document.getElementById('audio').paused, false);
  assert.equal(document.getElementById('airState'), null);
  assert.doesNotMatch(document.body.textContent, /replay/i);
  assert.equal(document.getElementById('nextUp').hidden, true);
  const source = document.getElementById('source');
  assert.equal(source.getAttribute('href'), 'https://x.com/source/status/1');
  assert.equal(source.target, '_blank');
  assert.equal(document.getElementById('byline').textContent, '@source');
  assert.equal(document.getElementById('metricVoiced').textContent, '50s');
  assert.equal(document.getElementById('metricTranslated').textContent, '25 ch');
  assert.equal(document.getElementById('metricImages').textContent, '2');
  assert.equal(document.getElementById('metricVideos').textContent, '0');
  assert.match(document.getElementById('metricSaved').textContent, /^\$0 API · ~\$/);
  assert.deepEqual(app.requests, ['/api/channel?view=status', '/api/channel?generation=generation-1']);
  const delay = app.timers.at(-1).delay;
  assert.ok(delay >= 24000 && delay <= 36000, `status poll every ~30s, got ${delay}`);

  await app.timers.at(-1).callback();
  await settle();
  assert.deepEqual(app.requests.slice(2), ['/api/channel?view=status']);
  assert.equal(document.getElementById('error').hidden, true);
});

test('language switching preserves beat fraction and shared image', async () => {
  const app = await boot();
  const { document } = app.window;
  const audio = document.getElementById('audio');
  audio.currentTime = 5;
  const image = document.getElementById('plate').src;
  document.querySelector('#langMenu [data-value="es"]').click();
  await settle();

  assert.equal(document.getElementById('langLabel').textContent, 'Español');
  assert.equal(document.getElementById('headline').textContent, 'Titular español');
  assert.equal(audio.src, 'https://media.test/es.wav');
  assert.equal(audio.currentTime, 10);
  assert.equal(audio.paused, false);
  assert.equal(document.getElementById('plate').src, image);
});

test('keyboard opens the language menu, selects a language, and returns focus', async () => {
  const app = await boot();
  const { document, KeyboardEvent } = app.window;
  const button = document.getElementById('langBtn');
  const menu = document.getElementById('langMenu');
  assert.equal(document.getElementById('room').textContent, 'Newsroom: Technology');
  button.focus();
  button.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }));
  assert.equal(menu.hidden, false);
  assert.equal(document.activeElement.id, 'lang-en');
  menu.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }));
  assert.equal(document.activeElement.id, 'lang-es');
  menu.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  await settle();

  assert.equal(document.getElementById('langLabel').textContent, 'Español');
  assert.equal(menu.hidden, true);
  assert.equal(document.activeElement, button);
});

test('failed target language restores the preceding narration and announces the error', async () => {
  const app = await boot();
  const { document } = app.window;
  const audio = document.getElementById('audio');
  audio.currentTime = 5;
  app.mediaFailures.add('https://media.test/es.wav');
  document.querySelector('#langMenu [data-value="es"]').click();
  await settle();

  assert.equal(document.getElementById('langLabel').textContent, 'English');
  assert.equal(audio.src, 'https://media.test/en.wav');
  assert.equal(audio.currentTime, 5);
  assert.equal(audio.paused, false);
  assert.match(document.getElementById('error').textContent, /Could not load Español/);
  assert.equal(document.querySelector('#lang-en').getAttribute('aria-selected'), 'true');
});

test('the header names the next scheduled newsroom and when it airs', async () => {
  const app = await boot();
  const { document } = app.window;
  app.setData({ ...app.data(), next: { room: 'planet', pulse: 'climate', in: 600 } });
  await app.timers.at(-1).callback();
  await settle();

  assert.equal(document.getElementById('nextUp').hidden, false);
  assert.equal(document.getElementById('nextUp').textContent, 'Next up Planet in 10 minutes');
  app.setData({ ...app.data(), next: null });
  await app.timers.at(-1).callback();
  await settle();
  assert.equal(document.getElementById('nextUp').hidden, true);
});

test('a generation change fetches its descriptor once', async () => {
  const app = await boot();
  const next = channel('generation-2');
  next.channels.en.stories[0].headline = 'New generation';
  next.channels.en.beats.forEach((beat) => { beat.story = next.channels.en.stories[0]; });
  app.setData(next);
  await app.timers.at(-1).callback();
  await settle();

  assert.deepEqual(app.requests.slice(2), ['/api/channel?view=status', '/api/channel?generation=generation-2']);
  assert.equal(app.window.document.getElementById('headline').textContent, 'New generation');
});

test('pause is deliberate and resume rejoins the current live position', async () => {
  const app = await boot();
  const { document } = app.window;
  const audio = document.getElementById('audio');
  document.getElementById('play').click();
  assert.equal(audio.paused, true);
  assert.equal(document.querySelector('#play use').getAttribute('href'), '#dap-play');
  assert.equal(document.getElementById('play').getAttribute('aria-label'), 'Play narration');
  const current = app.data();
  current.position = 15;
  app.setData(current);
  document.getElementById('play').click();
  await settle();

  assert.equal(audio.paused, false);
  assert.equal(audio.currentTime, 15);
});

test('temporary status failure announces reconnection with bounded backoff', async () => {
  const app = await boot();
  app.fetchFailure();
  await app.timers.at(-1).callback();
  await settle();

  assert.match(app.window.document.getElementById('error').textContent, /Reconnecting/);
  assert.equal(app.timers.at(-1).delay, 4000);
  await app.timers.at(-1).callback();
  await settle();
  assert.equal(app.window.document.getElementById('error').hidden, true);
  assert.ok(app.timers.at(-1).delay >= 24000, 'a recovered connection returns to the slow poll');
});

test('polls land just after a scheduled handoff and when the edition loops', async () => {
  const app = await boot();
  const { document } = app.window;
  app.setData({ ...app.data(), next: { room: 'planet', pulse: 'climate', in: 4 } });
  await app.timers.at(-1).callback();
  await settle();
  const delay = app.timers.at(-1).delay;
  assert.ok(delay >= 4500 && delay <= 7000, `poll after the announced handoff, got ${delay}`);

  document.getElementById('audio').dispatchEvent(new app.window.Event('ended'));
  assert.ok(app.timers.at(-1).delay <= 3000, 'the edition boundary triggers a prompt poll');

  Object.defineProperty(document, 'hidden', { configurable: true, value: true });
  document.getElementById('audio').pause();
  const before = app.requests.length;
  await app.timers.at(-1).callback();
  await settle();
  assert.equal(app.requests.length, before, 'a hidden, paused player does not poll');
});


test('deployed and loopback player files remain synchronized', () => {
  const root = new URL('../../', import.meta.url);
  for (const name of ['index.html', 'player.js', 'favicon.ico', 'apple-touch-icon.png']) {
    const deployed = readFileSync(new URL(`cloudflare/assets/${name}`, root));
    const local = readFileSync(new URL(`src/news_channel/live/player/${name}`, root));
    assert.ok(local.equals(deployed), `${name} differs between deployed and loopback players`);
  }
  assert.ok(html.length < 60000, `index.html should stay lean without unused fonts, got ${html.length}`);
  assert.doesNotMatch(html, /font-family:Narrow/);
});


test('shorter language wraps position instead of clamping to the end of the file', async () => {
  const app = await boot();
  const { document } = app.window;
  const audio = document.getElementById('audio');
  const next = channel('generation-wrap');
  next.position = 25; // Longer than English (20s) because Spanish is 30s.
  app.setData(next);
  await app.timers.at(-1).callback();
  await settle();

  assert.equal(audio.currentTime, 5);
});


test('source link and author update per chunk across post, linked page, and also posts', async () => {
  const app = await boot();
  const { document } = app.window;
  const audio = document.getElementById('audio');
  const next = channel('generation-verbatim');
  const story = next.channels.en.stories[0];
  next.channels.en.beats = [
    {
      id: 'story-1-b0', start: 0, end: 8, text: 'Post sentence.',
      audio: 'https://media.test/en.wav', image: 'https://media.test/first.png',
      author: 'Eddie Chang', url: 'https://x.com/EddieChangMD/status/100', source_kind: 'post', story,
    },
    {
      id: 'story-1-b1', start: 8, end: 15, text: 'Essay sentence.',
      audio: 'https://media.test/en.wav', image: 'https://media.test/second.png',
      author: 'eddiechangmd.substack.com', url: 'https://eddiechangmd.substack.com/p/neural-code', source_kind: 'page', story,
    },
    {
      id: 'story-1-b2', start: 15, end: 20, text: 'Also post sentence.',
      audio: 'https://media.test/en.wav', image: 'https://media.test/first.png',
      author: 'a16z', url: 'https://x.com/a16z/status/200', source_kind: 'also', story,
    },
  ];
  next.position = 1;
  app.setData(next);
  await app.timers.at(-1).callback();
  await settle();

  const source = document.getElementById('source');
  assert.equal(document.getElementById('byline').textContent, 'Eddie Chang');
  assert.equal(source.getAttribute('href'), 'https://x.com/EddieChangMD/status/100');
  assert.equal(source.querySelector('use').getAttribute('href'), '#dap-x');

  audio.currentTime = 10;
  audio.dispatchEvent(new app.window.Event('timeupdate'));
  assert.equal(document.getElementById('byline').textContent, 'eddiechangmd.substack.com');
  assert.equal(source.getAttribute('href'), 'https://eddiechangmd.substack.com/p/neural-code');
  assert.equal(source.querySelector('use').getAttribute('href'), '#dap-source');

  audio.currentTime = 17;
  audio.dispatchEvent(new app.window.Event('timeupdate'));
  assert.equal(document.getElementById('byline').textContent, 'a16z');
  assert.equal(source.getAttribute('href'), 'https://x.com/a16z/status/200');
  assert.equal(source.querySelector('use').getAttribute('href'), '#dap-x');
});


test('optional beat video loops in sync with narration, survives language switch, and falls back to still', async () => {
  const app = await boot();
  const { document } = app.window;
  const audio = document.getElementById('audio');
  const video = document.getElementById('plateVideo');
  const plate = document.getElementById('plate');

  const next = channel('generation-video');
  next.channels.en.beats[0].video = 'https://media.test/beat0.mp4';
  next.channels.es.beats[0].video = 'https://media.test/beat0.mp4';
  next.position = 2;
  app.setData(next);
  await app.timers.at(-1).callback();
  await settle();

  assert.equal(plate.src, 'https://media.test/first.png');
  assert.equal(document.getElementById('metricVideos').textContent, '1');
  assert.equal(document.getElementById('metricVideosCloud').textContent, 'vs ~$0.25 cloud');
  assert.equal(video.hidden, false);
  assert.equal(video.src, 'https://media.test/beat0.mp4');
  assert.equal(video.loop, false);
  assert.equal(video.playbackRate, 0.92);
  assert.equal(video.paused, false);

  // Pausing audio pauses the clip; resuming plays it again.
  document.getElementById('play').click();
  await settle();
  assert.equal(video.paused, true);
  document.getElementById('play').click();
  await settle();
  assert.equal(video.paused, false);

  // Once the opening glide ends, it settles on the final frame with subtle drift
  // and does not restart on pause/resume or language switch.
  video.pause();
  video.dispatchEvent(new app.window.Event('ended'));
  assert.equal(video.classList.contains('settled'), true);
  document.getElementById('play').click();
  await settle();
  assert.equal(video.classList.contains('paused'), true);
  document.getElementById('play').click();
  await settle();
  assert.equal(video.classList.contains('paused'), false);
  assert.equal(video.paused, true);

  // Language switch keeps the shared settled clip attached without restarting.
  document.querySelector('#langMenu [data-value="es"]').click();
  await settle();
  assert.equal(video.hidden, false);
  assert.equal(video.src, 'https://media.test/beat0.mp4');
  assert.equal(video.classList.contains('settled'), true);

  // Video error hides the clip and leaves the still visible.
  video.dispatchEvent(new app.window.Event('error'));
  assert.equal(video.hidden, true);
  assert.equal(video.classList.contains('settled'), false);
  assert.equal(plate.src, 'https://media.test/first.png');

  // Moving to beat 1 (no video) keeps clip hidden and swaps still (es beat 0 ends at 20s).
  audio.currentTime = 22;
  audio.dispatchEvent(new app.window.Event('timeupdate'));
  assert.equal(video.hidden, true);
  assert.equal(plate.src, 'https://media.test/second.png');
});


test('studio transition seeks for late viewers, falls back to destination still, and hands off to new narration', async () => {
  const app = await boot();
  const { document } = app.window;
  const audio = document.getElementById('audio');
  const video = document.getElementById('plateVideo');
  const plate = document.getElementById('plate');

  // Mid-transition status arrives (viewer reconnects or polls at 2.4s into 5s clip).
  const mid = {
    ...channel('generation-1'),
    transition: {
      active: true,
      from: 'desk',
      to: 'technology',
      generation: 'generation-2',
      duration: 5,
      position: 2.4,
      remaining: 2.6,
      video: 'https://media.test/desk-to-technology.mp4',
      still: 'https://media.test/tech-still.webp',
    },
    next: { generation: 'generation-2', room: 'technology', pulse: 'robotics', in: 2.6, transitionIn: 0 },
  };
  app.setData(mid);
  await app.timers.at(-1).callback();
  await settle();

  assert.equal(audio.paused, true);
  assert.equal(plate.src, 'https://media.test/tech-still.webp');
  assert.equal(video.hidden, false);
  assert.equal(video.loop, false);
  assert.equal(video.src, 'https://media.test/desk-to-technology.mp4');
  assert.equal(video.currentTime, 2.4);
  assert.equal(document.getElementById('headline').textContent, 'Moving to Technology');
  assert.ok(app.requests.includes('/api/channel?generation=generation-2'));

  // Missing clip falls back to destination still until narrationStart.
  const noClip = {
    ...mid,
    transition: { ...mid.transition, video: null },
  };
  app.setData(noClip);
  await app.timers.at(-1).callback();
  await settle();
  assert.equal(video.hidden, true);
  assert.equal(plate.src, 'https://media.test/tech-still.webp');

  // At narrationStart, transition clears and generation-2 airs.
  const next = channel('generation-2');
  next.channels.en.stories[0].headline = 'Technology live report';
  next.channels.en.headline = 'Technology live report';
  app.setData(next);
  await app.timers.at(-1).callback();
  await settle();
  assert.equal(document.getElementById('headline').textContent, 'Technology live report');
  assert.equal(audio.paused, false);
});


test('player renders native labels for expanded Supertonic languages and toggles RTL for Arabic', async () => {
  const app = await boot();
  const { document } = app.window;
  const next = channel('generation-multilang');
  next.channels.de = structuredClone(next.channels.en);
  next.channels.de.language = 'de';
  next.channels.de.headline = 'Deutsche Schlagzeile';
  next.channels.ar = structuredClone(next.channels.en);
  next.channels.ar.language = 'ar';
  next.channels.ar.headline = 'عنوان عربي';
  next.languages = Object.keys(next.channels);

  app.setData(next);
  await app.timers.at(-1).callback();
  await settle();

  assert.equal(document.querySelector('#langMenu [data-value="de"]').textContent, 'Deutsch');
  assert.equal(document.querySelector('#langMenu [data-value="ar"]').textContent, 'العربية');

  document.querySelector('#langMenu [data-value="ar"]').click();
  await settle();
  assert.equal(document.getElementById('langLabel').textContent, 'العربية');
  assert.equal(document.getElementById('headline').dir, 'rtl');
  assert.equal(document.getElementById('reader').dir, 'rtl');

  document.querySelector('#langMenu [data-value="de"]').click();
  await settle();
  assert.equal(document.getElementById('langLabel').textContent, 'Deutsch');
  assert.equal(document.getElementById('headline').dir, 'ltr');
});

test('status stats render cumulative and last-24h cloud savings headline', async () => {
  const app = await boot();
  const { document } = app.window;
  const next = channel('generation-1');
  next.stats = { editions: 12, totalSavedUsd: 482.6, last24hSavedUsd: 164.2 };
  app.setData(next);
  await app.timers.at(-1).callback();
  await settle();

  assert.equal(document.getElementById('metricSaved').textContent, '~$483 saved ($164 / 24h)');
});
