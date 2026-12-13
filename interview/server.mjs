#!/usr/bin/env node
/**
 * Private authenticated HTTP + SSE server for the DAP live interview agent.
 *
 * Off-channel prototype: never mounted on Cloudflare. Intended to run on Vast
 * (bound to 127.0.0.1 over an SSH tunnel by default) with mandatory constant-time
 * Bearer authentication.
 */

import http from 'node:http';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { ASR_PROFILES, InterviewSession, LLM_PROFILES } from './session.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const CLIENT_HTML_PATH = join(HERE, 'client.html');
const ENCODER = new TextEncoder();

export function timingSafeEqualString(a, b) {
  const left = ENCODER.encode(String(a));
  const right = ENCODER.encode(String(b));
  const length = Math.max(left.length, right.length);
  let diff = left.length ^ right.length;
  for (let i = 0; i < length; i += 1) {
    diff |= (left[i] ?? 0) ^ (right[i] ?? 0);
  }
  return diff === 0;
}

function readBody(req, limitBytes = 2 * 1024 * 1024) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    req.on('data', (chunk) => {
      total += chunk.length;
      if (total > limitBytes) {
        reject(new Error('request body too large'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', reject);
  });
}

function sendJson(res, status, data) {
  const body = Buffer.from(JSON.stringify(data), 'utf8');
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': String(body.length),
    'Cache-Control': 'no-store',
  });
  res.end(body);
}

export function createInterviewServer({
  token,
  session,
  clientHtmlPath = CLIENT_HTML_PATH,
  inboxDir = null,
}) {
  if (!token || String(token).length < 8) {
    throw new Error('interview server requires a non-empty Bearer token (>= 8 chars)');
  }
  const clients = new Set();

  const broadcast = (event, payload) => {
    const line = `event: ${event}\ndata: ${JSON.stringify(payload)}\n\n`;
    for (const res of clients) {
      res.write(line);
    }
  };

  for (const event of ['ready', 'transcript', 'token', 'audio', 'interrupt', 'turn_complete']) {
    session.on(event, (payload) => broadcast(event, payload));
  }
  session.on('error', (error) => {
    broadcast('session_error', { error: String(error?.message || error) });
  });

  const isAuthorized = (req) => {
    const header = req.headers.authorization || '';
    return timingSafeEqualString(header, `Bearer ${token}`);
  };

  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url || '/', 'http://127.0.0.1');

    if (req.method === 'GET' && (url.pathname === '/' || url.pathname === '/index.html')) {
      try {
        const html = readFileSync(clientHtmlPath);
        res.writeHead(200, {
          'Content-Type': 'text/html; charset=utf-8',
          'Cache-Control': 'no-store',
        });
        res.end(html);
      } catch (error) {
        sendJson(res, 500, { error: String(error?.message || error) });
      }
      return;
    }

    if (!isAuthorized(req)) {
      sendJson(res, 401, { error: 'unauthorized' });
      return;
    }

    if (req.method === 'GET' && url.pathname === '/api/health') {
      sendJson(res, 200, {
        ok: true,
        profile: session.profileKey,
        asrProfile: session.asrProfileKey,
        language: session.language,
        speaking: session.speaking,
        turns: session.turns.length,
      });
      return;
    }

    if (req.method === 'GET' && url.pathname === '/api/session/events') {
      res.writeHead(200, {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-store',
        Connection: 'keep-alive',
      });
      res.write(`event: connected\ndata: ${JSON.stringify({ profile: session.profileKey })}\n\n`);
      clients.add(res);
      req.on('close', () => clients.delete(res));
      return;
    }

    if (req.method === 'POST' && url.pathname === '/api/session/reset') {
      try {
        const raw = await readBody(req, 128 * 1024);
        const body = raw.length ? JSON.parse(raw.toString('utf8')) : {};
        session.reset(body.brief || session.brief);
        sendJson(res, 200, { ok: true, profile: session.profileKey });
      } catch (error) {
        sendJson(res, 400, { error: String(error?.message || error) });
      }
      return;
    }

    if (req.method === 'POST' && url.pathname === '/api/session/audio') {
      try {
        const pcm = await readBody(req, 1024 * 1024);
        session.pushAudio(pcm);
        sendJson(res, 200, { ok: true, bytes: pcm.length, speaking: session.speaking });
      } catch (error) {
        sendJson(res, 400, { error: String(error?.message || error) });
      }
      return;
    }

    if (req.method === 'POST' && url.pathname === '/api/session/text') {
      try {
        const raw = await readBody(req, 64 * 1024);
        const body = JSON.parse(raw.toString('utf8'));
        if (!body?.text || typeof body.text !== 'string') {
          sendJson(res, 400, { error: 'text is required' });
          return;
        }
        const metrics = await session.handleGuestTurn(body.text);
        sendJson(res, 200, { ok: true, metrics });
      } catch (error) {
        sendJson(res, 500, { error: String(error?.message || error) });
      }
      return;
    }

    if (req.method === 'POST' && url.pathname === '/api/session/interrupt') {
      const result = await session.interrupt('client');
      sendJson(res, 200, { ok: true, ...result });
      return;
    }

    if (req.method === 'POST' && url.pathname === '/api/session/export') {
      if (!inboxDir) {
        sendJson(res, 503, { error: 'interview inbox not configured (start server with --inbox-dir)' });
        return;
      }
      try {
        const raw = await readBody(req, 128 * 1024);
        const body = raw.length ? JSON.parse(raw.toString('utf8')) : {};
        const exported = session.exportPacket(inboxDir, {
          headline: body.headline,
          guestName: body.guestName,
          guestTitle: body.guestTitle,
          hostName: body.hostName,
          room: body.room,
          sourceUrl: body.sourceUrl,
          brief: body.brief,
        });
        sendJson(res, 200, {
          ok: true,
          id: exported.id,
          path: exported.path,
          turns: exported.turns,
        });
      } catch (error) {
        sendJson(res, 400, { error: String(error?.message || error) });
      }
      return;
    }

    if (req.method === 'GET' && url.pathname === '/api/session/metrics') {
      sendJson(res, 200, {
        profile: session.profileKey,
        turns: session.turns,
      });
      return;
    }

    sendJson(res, 404, { error: 'not found' });
  });

  return server;
}

function parseCliArgs(argv) {
  const args = {
    host: '127.0.0.1',
    port: 8790,
    model: 'llama-3.2-1b',
    asr: 'whisper-tiny',
    briefFile: null,
    brief: '',
    tokenFile: null,
    language: 'en',
    inboxDir: 'output/air-robotics-full/interviews/inbox',
  };
  for (let i = 0; i < argv.length; i += 1) {
    const flag = argv[i];
    const next = argv[i + 1];
    if (flag === '--host' && next) { args.host = next; i += 1; }
    else if (flag === '--port' && next) { args.port = Number(next); i += 1; }
    else if (flag === '--model' && next) { args.model = next; i += 1; }
    else if (flag === '--asr' && next) { args.asr = next; i += 1; }
    else if (flag === '--brief-file' && next) { args.briefFile = next; i += 1; }
    else if (flag === '--brief' && next) { args.brief = next; i += 1; }
    else if (flag === '--token-file' && next) { args.tokenFile = next; i += 1; }
    else if (flag === '--language' && next) { args.language = next; i += 1; }
    else if (flag === '--inbox-dir' && next) { args.inboxDir = next; i += 1; }
  }
  return args;
}

const isMain = process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1];
if (isMain) {
  const args = parseCliArgs(process.argv.slice(2));
  if (!LLM_PROFILES[args.model]) {
    console.error(`Unknown --model ${args.model}. Choose one of: ${Object.keys(LLM_PROFILES).join(', ')}`);
    process.exit(1);
  }
  if (!ASR_PROFILES[args.asr]) {
    console.error(`Unknown --asr ${args.asr}. Choose one of: ${Object.keys(ASR_PROFILES).join(', ')}`);
    process.exit(1);
  }
  const token = args.tokenFile
    ? readFileSync(args.tokenFile, 'utf8').trim()
    : (process.env.INTERVIEW_TOKEN || '').trim();
  if (!token || token.length < 8) {
    console.error('Set INTERVIEW_TOKEN or pass --token-file <path> (minimum 8 chars).');
    process.exit(1);
  }
  const brief = args.briefFile ? readFileSync(args.briefFile, 'utf8') : args.brief;
  const session = new InterviewSession({
    brief,
    profileKey: args.model,
    asrProfileKey: args.asr,
    language: args.language,
  });
  await session.start();
  const server = createInterviewServer({ token, session, inboxDir: args.inboxDir });
  server.listen(args.port, args.host, () => {
    console.log(`[interview] listening on http://${args.host}:${args.port} (model=${args.model})`);
  });
  const shutdown = async () => {
    server.close();
    await session.close();
    process.exit(0);
  };
  process.on('SIGINT', () => void shutdown());
  process.on('SIGTERM', () => void shutdown());
}
