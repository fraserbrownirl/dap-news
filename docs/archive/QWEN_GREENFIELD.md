# Historical assignment — standalone Qwen greenfield slice

> Archived on 2026-12-07. This is a record of an earlier assignment, not current agent instructions. Qwen4 is excluded from the production profile and the channel now deploys to Cloudflare. Start with `AGENTS.md` and `README.md` in the repository root.

Build this assignment in the **current project directory**. It is considered empty when it contains no application code; an `opencode.json` containing only the QVAC provider configuration is expected and should remain. Do not change workspaces, create a different project directory, modify another checkout, provision a remote server, configure cloud services, or deploy anything.

You are testing whether a local Qwen coding agent can create a clean first slice of a local-QVAC product. Use the available file and terminal tools and actually run the resulting code.

## Product direction

Alice’s News will eventually be an always-available multilingual news channel. The browser will combine:

- real scrolling HTML news text;
- synchronized local-model narration;
- editorial illustrations that change when the narration reaches a new point.

The primary product will not be video. Local QVAC models will prepare editions before air, and viewers will receive prepared assets. This assignment implements only the first text-model slice.

## Goal of this assignment

Create a new Python and Node project that accepts one saved News Pulse story and uses the real local Qwen model through QVAC to produce:

1. canonical English broadcast copy;
2. ordered visual beats and illustration briefs;
3. a Spanish localization with the same story and beat IDs.

The result must be runnable locally and tested. Stop after this slice. Do not add speech, images, HLS, browser playback, databases, continuous polling, African languages, or deployment.

## Local QVAC environment

The Mac already has a working QVAC installation. An adjacent experiment successfully loaded `QWEN4_35B_A3B_MULTIMODAL_Q4_K_M` through `@qvac/sdk` 0.26.0 and completed a streamed completion.

For reference only, you may read:

- `/Users/fraserbrown/dev/qwen4-local/smoke.js`
- `/Users/fraserbrown/dev/qwen4-local/package.json`
- `/Users/fraserbrown/dev/qwen4-local/package-lock.json`

Do not modify files in that directory. Inspect the installed SDK’s actual types and examples when needed. Use real SDK exports and responses; do not invent an API.

The model driving this coding-agent session is not automatically an API available to the application. Implement a separate application worker using the QVAC SDK. If the local runtime supports sharing an already loaded model, verify that mechanism from installed documentation or types rather than assuming an HTTP endpoint.

## Required project setup

Use:

- Python 3.11 or newer;
- a Python `src/` package with a `news-channel` console command;
- pytest for tests;
- Node for the QVAC worker;
- a project-local `package.json` and lockfile pinning `@qvac/sdk` to exactly `0.26.0`;
- a worker entry point at `worker/qvac.mjs`.

Keep the initial dependency set small. No web framework, cloud SDK, OpenAI client, or database is needed.

## Worker protocol

Use one JSON request per line on stdin and one JSON response per line on stdout. Logs go to stderr. Every response echoes the request ID.

Implement only:

- `write`
- `localize`

Example request envelope:

```json
{"id":"r1","op":"write","story":{"id":"robotics-04","title":"Humanoid robot enters warehouse trials","synopsis":"A robotics company has begun a warehouse trial.","whyItMatters":"The trial tests whether robots can sustain commercial work.","url":"https://example.test/original","pulse":"robotics","room":"technology"}}
```

A successful `write` response has this application payload:

```json
{
  "id": "r1",
  "ok": true,
  "result": {
    "story_id": "robotics-04",
    "headline": "Humanoid robot enters warehouse trials",
    "caption": "Warehouse robot trial",
    "sentences": [
      "A robotics company has begun testing its humanoid robot in a commercial warehouse.",
      "The trial will examine whether it can sustain ordinary package-handling work."
    ],
    "beats": [
      {
        "sentence_start": 0,
        "sentence_end": 1,
        "visual_brief": "Editorial illustration of a humanoid robot handling packages in a warehouse, no lettering"
      }
    ]
  }
}
```

Return failures as:

```json
{"id":"r1","ok":false,"error":"concise error"}
```

### `write`

Accept one normalized story containing:

- stable `id`;
- `title`;
- `synopsis`;
- optional `whyItMatters`;
- original `url`;
- `pulse`;
- `room`.

Use the local Qwen model to write two or three factual broadcast sentences based only on the supplied fields. Return a short headline and caption.

Group consecutive sentences into visual beats. A short story can use one beat. Each visual brief describes a relevant editorial illustration without lettering or invented reporting.

Do not ask Qwen to generate beat IDs. Python derives IDs from the story ID and zero-based beat position, for example `robotics-04-b0`.

Beat ranges are inclusive and zero-based. They must be contiguous, ordered, and cover every sentence exactly once. Never split a sentence.

### `localize`

Accept the canonical English story and target language `es`. Return:

- localized headline;
- localized caption;
- ordered localized text for each beat.

Python attaches the existing deterministic beat IDs. Localization must not reorder, add, remove, merge, or split beats.

Strip one leading completed Qwen reasoning block before parsing JSON. Retry malformed or structurally invalid model output once with a concise validation error. A second failure is an error response.

Do not add fact checking, semantic scoring, back-translation, human review, or any other quality-control subsystem.

## Python worker client

Implement a small worker client that:

- starts the Node worker;
- sends requests with unique IDs;
- correlates responses by ID;
- keeps stderr separate from protocol stdout;
- enforces configurable deadlines;
- validates response structure and complete beat coverage;
- terminates and cleans up the child process on success, error, and timeout.

Use explicit Python types for the canonical story, visual beat, and localized story. Do not couple this new slice to an imaginary legacy video model.

## Saved-story command

Provide a command equivalent to:

```bash
news-channel beats --story fixtures/story.json --language es --output-dir output/beats
```

It must:

1. read one local source story;
2. call the real local QVAC worker;
3. derive deterministic beat IDs;
4. write `en.json` and `es.json` into the output directory;
5. preserve story ID, source URL, beat order, and beat IDs in both files;
6. print output paths and elapsed wall time;
7. return nonzero on any failure;
8. never silently replace a failed real model call with mock output.

Include one representative saved story fixture. Document the exact setup, test, and real-model commands in the project README.

## Tests

Use fake worker responses or a fake transport so pytest does not load model weights.

Cover:

- one short story with one beat;
- multiple sentences with contiguous beat coverage;
- deterministic beat IDs shared by English and Spanish;
- stripping a leading completed reasoning block;
- malformed JSON followed by one successful retry;
- missing or duplicated sentence coverage;
- response-ID mismatch;
- worker timeout and process cleanup;
- CLI failure returning nonzero;
- a successful CLI fixture path producing both localized documents.

The successful CLI fixture test may replace only the worker transport. The separately documented real-model command must use actual QVAC inference.

## Completion requirements

Before stopping:

1. run the complete pytest suite;
2. run the real saved-story command using local Qwen4;
3. confirm both JSON documents exist and have identical ordered beat IDs;
4. report the files created, exact commands run, test results, real-model wall time, and any genuine blocker.

If the local model is unavailable, finish the fixture-tested implementation and report the exact real-model error. Do not fabricate a successful model run and do not switch to a cloud API.
