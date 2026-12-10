#!/usr/bin/env node
/**
 * Terminal microphone & speaker client for the private DAP live interview server.
 *
 * Captures 16 kHz f32le mono PCM via ffmpeg, streams it to an authenticated
 * interview server (e.g. Vast over SSH tunnel), plays streamed Supertonic WAV
 * chunks via ffplay, and immediately kills queued playback on interrupt events.
 */

import { spawn } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { platform } from 'node:os';

function parseArgs(argv) {
  const args = {
    url: 'http://127.0.0.1:8790',
    tokenFile: null,
    micDevice: process.env.MIC_DEVICE || null,
  };
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === '--url' && argv[i + 1]) { args.url = argv[i + 1].replace(/\/$/, ''); i += 1; }
    else if (argv[i] === '--token-file' && argv[i + 1]) { args.tokenFile = argv[i + 1]; i += 1; }
    else if (argv[i] === '--mic-device' && argv[i + 1]) { args.micDevice = argv[i + 1]; i += 1; }
  }
  return args;
}

function micInputArgs(device) {
  if (platform() === 'darwin') return ['-f', 'avfoundation', '-i', device ?? ':0'];
  if (platform() === 'linux') return ['-f', 'pulse', '-i', device ?? 'default'];
  throw new Error(`Unsupported OS for CLI mic capture: ${platform()}`);
}

const args = parseArgs(process.argv.slice(2));
const token = args.tokenFile
  ? readFileSync(args.tokenFile, 'utf8').trim()
  : (process.env.INTERVIEW_TOKEN || '').trim();
if (!token) {
  console.error('Provide --token-file or INTERVIEW_TOKEN');
  process.exit(1);
}

const playbackQueue = [];
let activePlayer = null;
let minTurnId = 0;

function stopPlayback() {
  playbackQueue.length = 0;
  if (activePlayer) {
    activePlayer.kill('SIGKILL');
    activePlayer = null;
  }
}

function drainPlayback() {
  if (activePlayer || !playbackQueue.length) return;
  const item = playbackQueue.shift();
  if (item.turnId < minTurnId) return drainPlayback();
  const wav = Buffer.from(item.wavBase64, 'base64');
  const player = spawn('ffplay', ['-nodisp', '-autoexit', '-loglevel', 'error', '-i', 'pipe:0'], {
    stdio: ['pipe', 'ignore', 'ignore'],
  });
  activePlayer = player;
  player.on('close', () => {
    if (activePlayer === player) activePlayer = null;
    drainPlayback();
  });
  player.stdin.end(wav);
}

const headers = { Authorization: `Bearer ${token}` };
const health = await fetch(`${args.url}/api/health`, { headers });
if (!health.ok) {
  console.error(`Interview server rejected auth (${health.status})`);
  process.exit(1);
}
console.log('[interview-client] connected:', await health.json());

const eventsRes = await fetch(`${args.url}/api/session/events`, { headers });
const reader = eventsRes.body.getReader();
const decoder = new TextDecoder();

(async () => {
  let buf = '';
  let event = 'message';
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    const lines = buf.split('\n');
    buf = lines.pop() || '';
    for (const line of lines) {
      if (line.startsWith('event:')) event = line.slice(6).trim();
      else if (line.startsWith('data:')) {
        const data = JSON.parse(line.slice(5).trim());
        if (event === 'transcript') {
          minTurnId = data.turnId;
          console.log(`\nGuest: ${data.text}`);
        } else if (event === 'audio') {
          playbackQueue.push(data);
          drainPlayback();
        } else if (event === 'interrupt') {
          minTurnId = Math.max(minTurnId, (data.cancelledTurnId || 0) + 1);
          stopPlayback();
          console.log(`[interrupted: ${data.reason}]`);
        } else if (event === 'turn_complete') {
          console.log(`Alice: ${data.assistantReply}`);
          console.log(`  (end-of-turn -> first audio: ${data.firstAudioMs} ms)`);
        }
      }
    }
  }
})().catch((err) => console.error('[interview-client] SSE error:', err.message));

const mic = spawn('ffmpeg', [
  ...micInputArgs(args.micDevice),
  '-ar', '16000',
  '-ac', '1',
  '-sample_fmt', 'flt',
  '-f', 'f32le',
  'pipe:1',
], { stdio: ['ignore', 'pipe', 'ignore'] });

let pending = [];
let pendingBytes = 0;
const CHUNK_BYTES = 16000 * 4 * 0.2; // 200 ms of f32le 16 kHz mono

mic.stdout.on('data', (chunk) => {
  pending.push(chunk);
  pendingBytes += chunk.length;
  if (pendingBytes >= CHUNK_BYTES) {
    const body = Buffer.concat(pending);
    pending = [];
    pendingBytes = 0;
    fetch(`${args.url}/api/session/audio`, {
      method: 'POST',
      headers: { ...headers, 'Content-Type': 'application/octet-stream' },
      body,
    }).catch(() => {});
  }
});

const cleanup = () => {
  mic.kill();
  stopPlayback();
  process.exit(0);
};
process.on('SIGINT', cleanup);
process.on('SIGTERM', cleanup);
