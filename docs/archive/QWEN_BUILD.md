# Historical assignment — Qwen local milestone 1

> Archived on 2026-12-07. This is a record of an earlier assignment, not current agent instructions. Qwen4 is excluded from the production profile and the channel now deploys to Cloudflare. Start with `AGENTS.md` and `README.md` in the repository root.

You are the coding agent for this repository. Work locally in the current checkout using the available file and terminal tools. Do not provision a server, configure Cloudflare, use cloud AI APIs, or deploy anything.

Read these files before editing:

- `AGENTS.md`
- `PRD.md`
- `pyproject.toml`
- `config.yaml`
- the existing modules and tests relevant to your changes

The PRD describes the complete product. This assignment is deliberately limited to the first local text-model slice. Do not implement the whole PRD.

## Existing local environment

The Mac has Node and a local QVAC setup. An adjacent installation has successfully loaded `QWEN4_35B_A3B_MULTIMODAL_Q4_K_M` through `@qvac/sdk` 0.26.0 and completed a streamed completion.

The relevant SDK usage is available in:

- `/Users/fraserbrown/dev/qwen4-local/smoke.js`
- `/Users/fraserbrown/dev/qwen4-local/package.json`
- `/Users/fraserbrown/dev/qwen4-local/package-lock.json`

Inspect those files and the installed SDK examples/types as needed. Do not modify that adjacent project. Copy the required dependency and integration patterns into this project rather than importing code through an absolute path.

The local coding-agent model is not automatically an application API. Implement the application’s QVAC worker explicitly using the pinned SDK. Avoid loading a second model unnecessarily if the installed QVAC runtime already provides a supported shared-model mechanism; verify this from the local SDK rather than inventing an endpoint.

## Goal

Produce a working local path that accepts one saved News Pulse story and uses the real local Qwen model to return:

1. canonical English broadcast copy;
2. ordered visual beats with visual briefs;
3. a Spanish localization retaining exactly the same story and beat IDs.

This milestone tests the core text and visual-chunking contract. Speech, generated images, HLS, browser playback, continuous scheduling, African languages, and deployment come later.

## Required implementation

### 1. Pin the Node dependency

Add a project-local `package.json` and lockfile pinning `@qvac/sdk` to exactly `0.26.0`.

Add the intended worker at `worker/qvac.mjs`. Use the installed SDK’s actual exports and examples. Do not fabricate SDK methods or response fields.

### 2. Implement the line-protocol worker

Use one JSON request per line on stdin and one JSON response per line on stdout. Write logs to stderr. Every response echoes the request ID.

Implement these operations:

- `write`
- `localize`

Other PRD operations are outside this milestone.

`write` accepts one normalized story containing its stable ID, title, synopsis, why-it-matters text, source URL, pulse, and room. Return exactly:

```json
{
  "story_id": "story-id",
  "headline": "short headline",
  "caption": "short lower-panel caption",
  "sentences": ["sentence one", "sentence two"],
  "beats": [
    {
      "sentence_start": 0,
      "sentence_end": 1,
      "visual_brief": "Editorial illustration related to those sentences, no lettering"
    }
  ]
}
```

Do not require the model to invent a beat ID. Python will derive deterministic IDs from the story ID and zero-based beat position.

Beat ranges are inclusive, zero-based, contiguous, ordered, and cover every sentence exactly once. Group related sentences; do not split a sentence. Use one beat for a short story.

The writer receives only the saved source item. Do not add another retrieval or fact-checking system.

`localize` accepts the canonical English story, its ordered beats, and target language. Return the localized headline, caption, and ordered beat text using the same deterministic beat IDs. Do not allow localization to reorder, add, remove, or merge beats.

Strip one leading completed Qwen reasoning block before parsing JSON. Retry malformed or schema-invalid output once using the same input and a concise validation error. A second failure returns an error response.

### 3. Add the Python adapter and canonical models

Add Python types for the canonical story, visual beat, and localized story that match the new PRD. Do not force these beat-level types into the legacy `ScriptSegment` merely to reuse the old video pipeline.

Add a small Python worker client that:

- starts the configured Node worker;
- sends requests and correlates response IDs;
- enforces configurable deadlines;
- handles stderr without mixing it into protocol JSON;
- validates response structure and beat coverage;
- terminates and cleans up the worker correctly.

Keep this adapter independent of the legacy hourly renderer.

### 4. Add one saved-story command

Add a narrowly scoped command such as:

```bash
news-channel beats --edition-file tests/fixtures/qvac_story.json --language es
```

It must:

- read one saved source item from a local JSON file;
- call the real configured QVAC worker;
- write the canonical English and localized JSON to a caller-selectable output directory;
- print the output paths and measured model wall time;
- return nonzero on failure;
- never call OpenAI or silently substitute mock model output.

Do not consume queues, promote files, enqueue distribution, or contact Cloudflare.

The exact CLI name may differ only if there is a compelling existing-convention reason. Document the working command in `README.md` without rewriting unrelated legacy instructions.

### 5. Add focused tests

The project already uses pytest. Add tests using a fake worker or saved protocol responses for:

- one short story producing one beat;
- multiple sentences with contiguous beat coverage;
- deterministic beat IDs shared by English and Spanish;
- a leading completed reasoning block;
- malformed JSON followed by one successful retry;
- missing or duplicated sentence coverage;
- response-ID mismatch;
- worker timeout and cleanup;
- CLI failure returning nonzero.

Do not make CI download weights or require a running local model.

## Constraints

- Preserve unrelated existing behavior and public legacy commands.
- Do not modify the old audio fanout or try to fix its known baseline failure.
- Do not add human review, speech verification, model judging, back-translation, semantic scoring, or image-quality control.
- Do not add a web framework, database, cloud SDK, or deployment dependency in this milestone.
- Match the repository’s existing Python style and tooling.
- Keep credentials out of source and output artifacts.
- Update comments and documentation that describe behavior you change.

## Baseline and verification

Before your edits, this checkout’s suite produced **39 passes and one failure** in:

```text
tests/test_audio_fanout.py::test_a_listener_who_does_not_read_does_not_stall_the_others
```

This is a pre-existing legacy failure and is not part of your assignment.

When finished:

1. run the new focused tests;
2. run the complete pytest suite and distinguish any pre-existing failure from new failures;
3. run the real saved-story command with local Qwen4;
4. inspect the produced English and Spanish JSON for structural consistency;
5. report changed files, exact commands, test results, model wall time, and any genuine blocker.

Stop after this milestone. Do not continue into speech, image generation, browser playback, scheduling, or deployment.
