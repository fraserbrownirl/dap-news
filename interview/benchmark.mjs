#!/usr/bin/env node
/**
 * Live interview benchmark comparing Llama 3.2 1B and Qwen3.5 9B with Supertonic 3
 * on the same five-minute story brief, including barge-in interruption testing.
 *
 * Keeps all output off the public channel (writes JSON + Markdown under output/).
 */

import { mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { InterviewSession } from './session.mjs';

export const SAMPLE_FIVE_MINUTE_BRIEF = `
Story Brief — Autonomous Grid-Scale Battery Storage Trial (5-minute live interview)
Location: Port of Rotterdam industrial microgrid, Netherlands.
Summary: HarborGrid Energy completed a 90-day live trial connecting 140 MWh of second-life
electric bus batteries to port cranes and shore-power berths. During two winter wind-lull
events, the pack supplied 62% of peak pier load for nine hours without firing the backup
diesel turbines. The engineering lead reported that battery thermal balancing held cell
variance under 2.4 degrees Celsius, while customs paperwork for importing retired packs
from three neighboring EU fleets added four months to deployment. Next quarter, the port
authority decides whether to expand the array to 600 MWh across four container terminals.
Interview goal: explore technical bottlenecks, second-life cell degradation, grid safety,
and what has to happen before the 600 MWh expansion vote.
`.trim();

export const BENCHMARK_GUEST_TURNS = [
  'The biggest surprise in our ninety-day Rotterdam trial was actually not the inverters, it was keeping retired bus packs from three different manufacturers thermally balanced below two point four degrees.',
  'Each fleet used slightly different coolant manifolds, so our technicians had to build a modular adapter plate that added about eighteen thousand euros per container before we could certify fire safety.',
  'For the six hundred megawatt-hour port authority vote next quarter, the real bottleneck is cross-border customs classification for used lithium packs rather than cell supply.',
];

export async function runModelBenchmark({
  profileKey,
  brief = SAMPLE_FIVE_MINUTE_BRIEF,
  guestTurns = BENCHMARK_GUEST_TURNS,
  runtime = null,
}) {
  const session = new InterviewSession({ brief, profileKey, runtime });
  await session.start({ openAsr: false });
  try {
    const turnResults = [];
    for (const turn of guestTurns) {
      const result = await session.handleGuestTurn(turn);
      turnResults.push(result);
    }

    // Explicit barge-in interruption check: start a turn, interrupt after first token/audio,
    // verify the active turn cancels cleanly and a new turn succeeds immediately afterward.
    let interruptEvents = 0;
    session.on('interrupt', () => { interruptEvents += 1; });
    const interruptPromise = session.handleGuestTurn(
      'Walk me through every single customs form we had to file across Belgium, Germany, and the Netherlands in full detail.',
    );
    let interruptedCleanly = false;
    await new Promise((resolve) => {
      const onFirstSignal = async () => {
        const res = await session.interrupt('benchmark_barge_in');
        interruptedCleanly = Boolean(res.wasSpeaking);
        resolve();
      };
      session.once('token', onFirstSignal);
      setTimeout(onFirstSignal, 4000);
    });
    const interruptedTurn = await interruptPromise;
    const recoveryTurn = await session.handleGuestTurn(
      'Sorry to cut in — what is the one rule change Brussels could pass tomorrow?',
    );

    const latencies = turnResults.map((t) => t.firstAudioMs).filter((n) => typeof n === 'number');
    latencies.sort((a, b) => a - b);
    const medianFirstAudioMs = latencies.length ? latencies[Math.floor(latencies.length / 2)] : null;

    return {
      profile: profileKey,
      medianFirstAudioMs,
      turns: turnResults,
      bargeIn: {
        worked: interruptedCleanly && (interruptedTurn?.interrupted || interruptEvents > 0),
        interruptEvents,
        recoveryReply: recoveryTurn?.assistantReply || '',
        recoveryFirstAudioMs: recoveryTurn?.firstAudioMs ?? null,
      },
      groundedExample: {
        guest: turnResults[0]?.guestTranscript || '',
        followUp: turnResults[0]?.assistantReply || '',
      },
    };
  } finally {
    await session.close();
  }
}

export function formatMarkdownReport(results) {
  const lines = [
    '# Live Interview Benchmark — Llama 3.2 1B vs Qwen3.5 9B (Supertonic 3)',
    '',
    '| Model | Median end-of-turn → first audio (ms) | Barge-in interruption | Recovery first audio (ms) |',
    '| --- | ---: | --- | ---: |',
  ];
  for (const r of results) {
    lines.push(
      `| ${r.profile} | ${r.medianFirstAudioMs ?? 'n/a'} | ${r.bargeIn.worked ? 'PASS' : 'FAIL'} | ${r.bargeIn.recoveryFirstAudioMs ?? 'n/a'} |`,
    );
  }
  lines.push('');
  for (const r of results) {
    lines.push(`## ${r.profile}`);
    lines.push(`- **Guest:** ${r.groundedExample.guest}`);
    lines.push(`- **Grounded follow-up:** ${r.groundedExample.followUp}`);
    lines.push(`- **Post-interrupt recovery:** ${r.bargeIn.recoveryReply}`);
    lines.push('');
  }
  return lines.join('\n');
}

const isMain = process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1];
if (isMain) {
  const outDir = process.argv[2] || 'output/interview-benchmark';
  mkdirSync(outDir, { recursive: true });
  const results = [];
  for (const profileKey of ['llama-3.2-1b', 'qwen3.5-9b']) {
    console.log(`\n=== Benchmarking ${profileKey} ===`);
    const res = await runModelBenchmark({ profileKey });
    console.log(
      `  median end-of-turn -> first audio: ${res.medianFirstAudioMs} ms | barge-in: ${res.bargeIn.worked}`,
    );
    console.log(`  example follow-up: ${res.groundedExample.followUp}`);
    results.push(res);
  }
  writeFileSync(join(outDir, 'benchmark.json'), `${JSON.stringify(results, null, 2)}\n`);
  const md = formatMarkdownReport(results);
  writeFileSync(join(outDir, 'benchmark.md'), md);
  console.log(`\nWrote ${join(outDir, 'benchmark.md')}`);
  process.exit(0);
}
