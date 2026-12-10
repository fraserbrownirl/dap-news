# Build memo — studio transitions, live interviews, and animated news beats

Alice’s News currently builds an edition in three passes on one producer. Qwen writes and localizes, Supertonic 3 narrates, and FLUX.2 Klein illustrates each beat. Cloudflare serves the finished edition. The browser uses narration time to drive text and pictures. Generate studio footage once, answer interview turns live, and animate each selected news beat during edition preparation.

Use the rented 48 GB RTX 6000 Ada for experiments. SSH and GPU access were verified. First install the pinned QVAC SDK 0.26.0 and FFmpeg on Linux and run a real model smoke test. Stage GPU jobs one at a time, including KDP batches, and reserve the GPU for the duration of a live interview. The Mac remains the sole production publisher.

## Studio transitions

Build a one-off command that generates six empty newsroom wide shots with Klein. From each still, use ABot-World’s `worldCreateScene` and `worldStep` to steer one departure and one backward walk. Reverse the latter for arrival and finish on the exact destination still. Join the 12 source clips offline into 30 silent, ordered room-pair MP4s. Publish a versioned manifest and clips under permanent `keep/studio/` storage through a dedicated upload path. The ordinary edition uploader accepts only `editions/`.

Today `next.in` counts down to incoming narration. Extend the coordinator and loopback schedules with an explicit transition start and narration start. A late viewer seeks into the transition. A missing clip shows the destination still until the same narration deadline. Skip the slot for same-room handoffs and replays. Prove Desk → Technology and the reverse on staging, including a mid-transition reconnect, before rendering all six rooms.

## Live interview agent

Build a private interview client with microphone capture and speaker playback on the interviewer’s or guest’s laptop. Send audio through an authenticated connection to a QVAC session on Vast. Use Silero VAD for turn boundaries, streaming Whisper Tiny for transcription, and a warm LLM with the story brief and conversation history for one spoken follow-up at a time. Stream Supertonic audio back. When the guest interrupts, stop queued playback and cancel the old reply.

Run the same five-minute brief with Llama 3.2 1B and the channel’s Qwen3.5 9B, using Supertonic 3 for both. Record end-of-turn to first audible reply, whether interruptions work, and one example of a follow-up grounded in the guest’s answer. Keep the prototype off the public channel.

## Image-to-video beats

Add an optional pass after Klein unloads. Give QVAC `video({ mode: "img2vid", … })` a beat still and motion prompt. Start with Wan 2.1 I2V 14B at 832×480, 49 frames, 16 fps. Encode a silent H.264 MP4, checkpoint it atomically by content, and reuse it across languages. Keep the still as poster and fallback.

Extend the edition descriptor, publisher, Worker validation, and player with an optional clip URL. Apply the existing generation-prefix, digest, and public byte-size checks. Loop the clip to the localized beat’s narration clock. On staging, verify language switching, pause/resume, and still fallback. Measure render time and peak VRAM on representative beats before enabling a whole edition.

Start in `worker/qvac-media.mjs`, `src/news_channel/live/{producer,broadcast,publisher,air}.py`, and `cloudflare/worker.js`. Sync both player copies using the README command. Report real GPU and staging results separately from fixture tests.
