import assert from 'node:assert/strict';
import test from 'node:test';
import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import {
  ASR_PROFILES,
  InterviewSession,
  extractSpokenSentences,
  isMeaningfulTranscript,
  resampleF32ToInt16Wav,
} from '../../interview/session.mjs';
import { createInterviewServer } from '../../interview/server.mjs';
import { formatMarkdownReport, runModelBenchmark } from '../../interview/benchmark.mjs';

function makeFakeRuntime({ slowTokens = false } = {}) {
  const cancelled = [];
  const audioChunksReceived = [];
  let reqSeq = 0;

  return {
    cancelled,
    audioChunksReceived,
    async loadModels({ profileKey, language }) {
      return {
        asrModelId: 'asr-1',
        llmModelId: `llm-${profileKey}`,
        ttsModelId: `tts-${language}`,
        profile: { id: profileKey },
      };
    },
    async unloadModels() {},
    async openAsrStream() {
      const queue = [];
      let resolveNext = null;
      let closed = false;
      return {
        write(buf) {
          audioChunksReceived.push(buf.byteLength);
        },
        pushTranscript(text) {
          if (resolveNext) {
            const fn = resolveNext;
            resolveNext = null;
            fn({ value: text, done: false });
          } else {
            queue.push(text);
          }
        },
        end() {
          closed = true;
          if (resolveNext) {
            const fn = resolveNext;
            resolveNext = null;
            fn({ value: undefined, done: true });
          }
        },
        [Symbol.asyncIterator]() {
          return {
            next() {
              if (queue.length) return Promise.resolve({ value: queue.shift(), done: false });
              if (closed) return Promise.resolve({ value: undefined, done: true });
              return new Promise((resolve) => { resolveNext = resolve; });
            },
          };
        },
      };
    },
    startCompletion({ history }) {
      const requestId = `llm-req-${++reqSeq}`;
      const lastUser = [...history].reverse().find((m) => m.role === 'user')?.content || '';
      const reply = lastUser.includes('customs')
        ? 'That customs delay sounds costly. Which border inspection step took the longest for your team?'
        : 'Keeping retired packs below two point four degrees is impressive. How did your adapter plate hold up under peak crane loads?';
      const words = reply.split(' ');
      return {
        requestId,
        tokenStream: (async function* () {
          for (const word of words) {
            if (slowTokens) await new Promise((r) => setTimeout(r, 8));
            if (cancelled.includes(requestId)) return;
            yield `${word} `;
          }
        })(),
      };
    },
    synthesize({ text }) {
      const requestId = `tts-req-${++reqSeq}`;
      return {
        requestId,
        buffer: Promise.resolve(new Int16Array(Math.max(480, text.length * 40))),
        sampleRate: Promise.resolve(24000),
      };
    },
    async cancelRequest(requestId) {
      cancelled.push(requestId);
    },
  };
}

test('transcript filter and sentence chunker handle silence and abbreviations cleanly', () => {
  assert.equal(isMeaningfulTranscript('[BLANK_AUDIO]'), false);
  assert.equal(isMeaningfulTranscript('[No speech detected]'), false);
  assert.equal(isMeaningfulTranscript('..'), false);
  assert.equal(isMeaningfulTranscript('Yes, we tested it.'), true);

  const parsed = extractSpokenSentences('First full sentence here. Second part still');
  assert.deepEqual(parsed.sentences, ['First full sentence here.']);
  assert.equal(parsed.remainder, 'Second part still');
});

test('InterviewSession streams sentence audio, records latency, and cancels on barge-in', async () => {
  const runtime = makeFakeRuntime({ slowTokens: true });
  const session = new InterviewSession({
    brief: 'Rotterdam 140 MWh second-life battery trial.',
    profileKey: 'qwen3.5-9b',
    runtime,
  });
  await session.start();

  const audioEvents = [];
  const interrupts = [];
  session.on('audio', (ev) => audioEvents.push(ev));
  session.on('interrupt', (ev) => interrupts.push(ev));

  const first = await session.handleGuestTurn(
    'We kept cell temperature variance under two point four degrees across all three bus fleets.',
  );
  assert.ok(first.firstAudioMs >= 0);
  assert.equal(first.interrupted, false);
  assert.ok(audioEvents.length >= 2, 'should stream sentence-by-sentence WAV chunks');
  assert.equal(Buffer.from(audioEvents[0].wavBase64, 'base64').subarray(0, 4).toString('ascii'), 'RIFF');

  // Start a slow turn and trigger RMS barge-in audio while speaking.
  const turnPromise = session.handleGuestTurn(
    'Tell me about customs paperwork delays across Belgium and Germany.',
  );
  await new Promise((resolve) => session.once('token', resolve));
  const loud = new Float32Array(1600).fill(0.5);
  const loudBuf = Buffer.from(loud.buffer);
  session.pushAudio(loudBuf);
  session.pushAudio(loudBuf);
  const interrupted = await turnPromise;

  assert.equal(interrupted.interrupted, true);
  assert.ok(interrupts.length >= 1);
  assert.ok(runtime.cancelled.length >= 1, 'should cancel in-flight QVAC request');

  await session.close();
});

test('authenticated interview server rejects missing tokens and serves turn + interrupt endpoints', async () => {
  const runtime = makeFakeRuntime();
  const session = new InterviewSession({
    brief: 'Rotterdam battery trial.',
    profileKey: 'llama-3.2-1b',
    runtime,
  });
  await session.start();

  const token = 'interview-secret-token-123';
  const server = createInterviewServer({ token, session });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  const base = `http://127.0.0.1:${port}`;

  try {
    // HTML client loads on / without leaking secrets.
    const page = await fetch(`${base}/`);
    assert.equal(page.status, 200);
    assert.match(await page.text(), /DAP Live Interview Studio/);

    // API endpoints fail closed without valid Bearer token.
    assert.equal((await fetch(`${base}/api/health`)).status, 401);
    assert.equal(
      (await fetch(`${base}/api/health`, { headers: { Authorization: 'Bearer wrong' } })).status,
      401,
    );

    const auth = { Authorization: `Bearer ${token}` };
    const health = await (await fetch(`${base}/api/health`, { headers: auth })).json();
    assert.equal(health.ok, true);
    assert.equal(health.profile, 'llama-3.2-1b');

    const turnRes = await fetch(`${base}/api/session/text`, {
      method: 'POST',
      headers: { ...auth, 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: 'Thermal balancing stayed below two point four degrees.' }),
    });
    assert.equal(turnRes.status, 200);
    const turnBody = await turnRes.json();
    assert.ok(turnBody.metrics.assistantReply.length > 10);

    const intr = await fetch(`${base}/api/session/interrupt`, { method: 'POST', headers: auth });
    assert.equal(intr.status, 200);

    const metrics = await (await fetch(`${base}/api/session/metrics`, { headers: auth })).json();
    assert.equal(metrics.turns.length, 1);
  } finally {
    server.close();
    await session.close();
  }
});

test('benchmark runner compares llama-3.2-1b and qwen3.5-9b and formats report', async () => {
  const results = [];
  for (const profileKey of ['llama-3.2-1b', 'qwen3.5-9b']) {
    results.push(
      await runModelBenchmark({
        profileKey,
        runtime: makeFakeRuntime({ slowTokens: true }),
      }),
    );
  }
  assert.equal(results.length, 2);
  assert.ok(results.every((r) => typeof r.medianFirstAudioMs === 'number'));
  assert.ok(results.every((r) => r.bargeIn.worked === true));
  const report = formatMarkdownReport(results);
  assert.match(report, /llama-3\.2-1b/);
  assert.match(report, /qwen3\.5-9b/);
});

test('InterviewSession supports QVAC TranscribePsy 25-language European ASR profile', async () => {
  assert.equal(ASR_PROFILES['transcribepsy-eu'].sdkKey, 'PARAKEET_TRANSCRIBEPSY_250M_EU_Q8_0');
  let capturedAsr = null;
  const base = makeFakeRuntime();
  const runtime = {
    ...base,
    async loadModels(opts) {
      capturedAsr = opts.asrProfileKey;
      return base.loadModels(opts);
    },
  };
  const session = new InterviewSession({
    brief: 'European tech interview.',
    profileKey: 'qwen3.5-9b',
    asrProfileKey: 'transcribepsy-eu',
    language: 'de',
    runtime,
  });
  await session.start({ openAsr: false });
  assert.equal(capturedAsr, 'transcribepsy-eu');
  await session.close();
});

test('interview server exports recorded guest + host WAVs atomically to producer inbox', async () => {
  const inboxDir = mkdtempSync(join(tmpdir(), 'dap-interview-inbox-'));
  const runtime = makeFakeRuntime();
  const session = new InterviewSession({
    brief: 'Rotterdam battery trial.',
    profileKey: 'llama-3.2-1b',
    runtime,
  });
  await session.start({ openAsr: false });

  const token = 'interview-export-token-123';
  const server = createInterviewServer({ token, session, inboxDir });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  const base = `http://127.0.0.1:${port}`;
  const auth = { Authorization: `Bearer ${token}` };

  try {
    const guestPcm = new Float32Array(4000).fill(0.2);
    const wavCheck = resampleF32ToInt16Wav(Buffer.from(guestPcm.buffer));
    assert.ok(wavCheck && wavCheck.length > 44);

    const audioRes = await fetch(`${base}/api/session/audio`, {
      method: 'POST',
      headers: { ...auth, 'Content-Type': 'application/octet-stream' },
      body: Buffer.from(guestPcm.buffer),
    });
    assert.equal(audioRes.status, 200);

    const turnRes = await fetch(`${base}/api/session/text`, {
      method: 'POST',
      headers: { ...auth, 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: 'Thermal balancing held below two degrees.' }),
    });
    assert.equal(turnRes.status, 200);

    const exportRes = await fetch(`${base}/api/session/export`, {
      method: 'POST',
      headers: { ...auth, 'Content-Type': 'application/json' },
      body: JSON.stringify({
        guestName: 'Dr. Jane Doe',
        headline: 'Rotterdam Battery Exclusive',
        room: 'technology',
      }),
    });
    assert.equal(exportRes.status, 200);
    const exported = await exportRes.json();
    assert.equal(exported.ok, true);
    assert.equal(exported.turns, 2);
    assert.ok(exported.id.startsWith('interview-'));

    const manifestPath = join(exported.path, 'interview.json');
    assert.ok(existsSync(manifestPath));
    const manifest = JSON.parse(readFileSync(manifestPath, 'utf8'));
    assert.equal(manifest.room, 'technology');
    assert.equal(manifest.turns.length, 2);
    assert.ok(existsSync(join(exported.path, manifest.turns[0].audio)));
    assert.ok(existsSync(join(exported.path, manifest.turns[1].audio)));
  } finally {
    server.close();
    await session.close();
    rmSync(inboxDir, { recursive: true, force: true });
  }
});
