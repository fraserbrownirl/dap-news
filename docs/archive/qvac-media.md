# Historical QVAC media design note

> Archived on 2026-12-07. This note predates the browser-composed QVAC MVP. Its Qwen4, legacy-video, and fallback proposals are not current production instructions. Use the root `AGENTS.md`, `README.md`, and the status preface in `PRD.md`.

How Alice’s News turns a ready News Pulse edition into **voice**, **many languages**, and **graphics**, using the QVAC SDK on the machine that already prepares the bulletin.

This is a design for review. It does not change the hourly pipeline yet.

## What we are filling in

The feed already arrives as ready text. The channel already:

- writes a bulletin (`news_channel.script`)
- localizes it (`news_channel.translate`)
- speaks it (`news_channel.tts`, Kokoro → Piper → MMS → mock)
- paints a 9:16 frame: room still on top, **scrolling spoken copy** below (`news_channel.visuals.bulletin_renderer`)
- muxes one video with per-language audio + WebVTT (`news_channel.encode`)

PRD v1 keeps **English, Spanish, French** on air. This note says how QVAC covers those three, how far language coverage can grow, and how story stills / occasional avatars attach **without** a second pipeline.

Hard constraints that stay true:

- QVAC SDK is the model runtime. Cloud APIs are not required once weights and the edition are local.
- Register visuals through `config.visuals.renderer`. Do not hard-code one renderer in `run_hourly`.
- Extend `TtsBackend` and `translate_bulletin`; do not fork per-language copies of the stages.
- A failed bulletin must not replace `output/current/`.
- Lip sync is **out of v1**. It is listed only as an experiment.

Development coding model: local Qwen (the download already in progress). Confirm the exact GGUF/quant on disk before locking `script.llm.model`. Broadcast writing can share that box or move to **Qwen4-35B-A3B** (now in the QVAC registry, multimodal, Apache 2.0) once Fabric ≥ 0.36.1 is on the machine.

---

## 1. Text → voice

Keep `synthesize_bulletin` as the only caller. Add a `qvac` engine next to Kokoro/Piper/MMS. The router already picks the engine per language in `config.yaml` `tts.voices`.

### Recommended stack

| Role | QVAC engine | Why it is here |
| --- | --- | --- |
| Default English (and later cloned Alice) | **CosyVoice3** (`TTS_COSYVOICE3_LLM_COSYVOICE_Q8_0`) | Native 24 kHz (matches `tts.sample_rate`). Emotion / pace. Optional **voice clone** from a 5–15 s WAV of Alice (`referenceAudioSrc` + S3Tok + CAM++). Omit `promptText` for **cross-lingual** timbre so one Alice sample can speak Spanish/French. |
| Fast multilingual fallback | **Supertonic 3** | Baked voices, many languages, cheap enough for extra language tracks. |
| Broader language set + cloning | **Chatterbox multilingual** | ~23 languages; cloning. Japanese/Chinese need extra tokenizer files at load. |
| “Just speak this script” multilingual | **Audio8** | Language inferred from the text. 44.1 kHz (resample to 24 kHz in the backend). Core ML codec on Apple. |
| Chinese / dialect colour | CosyVoice3 `instruct.dialect` | Not needed for v1 en/es/fr. |
| CI | existing **mock** | Unchanged. |

**Do not replace Kokoro/Piper until a QVAC backend is proven on this Mac.** Order in config for v1:

1. `en`: CosyVoice3 if the QVAC worker is up, else Kokoro `af_heart`.
2. `es`: CosyVoice3 cross-lingual clone of Alice, else Kokoro `ef_dora`.
3. `fr`: CosyVoice3 clone, else Piper `fr_FR-siwis-medium`.
4. Any language with no voice: Audio8 or Chatterbox MTL, then Meta MMS-TTS.

Synthesis stays **one WAV per intro / story / outro**, concatenated, timings written as today. That is what captions, the scroller, and image hold times hang off.

ElevenLabs-class *voice* (clone + emotion) is CosyVoice3 / Audio8 / Chatterbox. That is speech only, not a talking head.

---

## 2. Languages (as far as QVAC can go)

Two different jobs. Do not use one model for both.

| Job | Model | Use |
| --- | --- | --- |
| **Broadcast rewrite** (idiomatic anchor copy, names/numbers intact, same JSON schema) | Local **Qwen** (coding GGUF now; **Qwen4-35B-A3B** when it is the default) | What `translate_bulletin` already asks for. |
| **Literal MT** for languages Qwen is weak at, or as a first pass before rewrite | **TranslatePsy** family | Small, on-device, language-tagged. |

### TranslatePsy coverage (specialist)

**EuroNano** (Marian/Bergamot in the SDK) — English ↔

German, Spanish, French, Italian, Portuguese, Finnish, Czech, Dutch, Swedish.

**AfriSLM** (0.8B / 2B / 4B GGUF) — English ↔

Afrikaans, Amharic, Hausa, Igbo, Kinyarwanda, Lingala, Luganda, Malagasy, Nyanja, Oromo, Shona, Somali, Southern Sotho, Swahili, Tswana, Wolof, Xhosa, Yoruba, Zulu.

**AfriNano / EuroNano** catalogs are also in SDK 0.26. Use them for ticker/caption MT if AfriSLM is too heavy per edition.

Qwen4 can attempt languages outside those lists. Treat that as **best-effort**, not a coverage claim. AfriSLM’s card says Asian/European pairs were in the mix to limit forgetting; that is not a v1 language list.

### Air vs catalogue

- **On the stream (v1):** keep `translate.languages` as `en`, `es`, `fr`. Each language is one audio encode + VTT. HLS already has alternate audio.
- **Website ticker:** can show more languages than we *speak*, as long as a TranslatePsy (or Qwen) pass produced `caption` / `spoken` JSON. Do not mux 30 audio tracks into the bulletin MP4.
- **Later audio languages:** add a row to `tts.voices` only when a QVAC TTS engine actually produces intelligible speech for that code. Mute or skip the track otherwise.

Suggested translator procedure (same `translate_bulletin` function, extra config):

1. If target is en/es/fr (or another Qwen-strong pair): Qwen rewrite of the bulletin JSON (current prompt).
2. Else if TranslatePsy lists the pair: MT each `spoken` / `caption` / `headline` field, then a light Qwen pass to make it sound like the room’s anchor.
3. Preserve `story_id`, room fields, and source names as the current translator already does.

---

## 3. Graphics: chunk → image → occasional avatar

The picture is still one 9:16 movie. Lower half stays the **scroller** (and room label). Upper half is what we upgrade.

Today the top half is a **static room still**. Target: per-story generated art, with the room still / Alice idle as fallback, and a generated **newsreader portrait** on some segments (desk throw, room open, or every Nth story).

### Chunking (mechanical, not editorial)

Do not invent new story boundaries. The feed edition already has items. The script already has segments. Use:

- one **image prompt** per `ScriptSegment` of `kind=story`
- optional extra stills if `spoken` is long: split on sentence boundaries already in the spoken copy, **evenly across that segment’s `StoryTiming` window**
- never split a story across rooms

Prompt writer (Qwen, JSON): `{headline, spoken, room_id, anchor}` → a short visual brief. No new facts. No on-image text (the scroller carries the news). Style locked per room colour from `config.rooms`.

### Image models (QVAC diffusion)

| Use | Model | Notes |
| --- | --- | --- |
| Default story plates | **Qwen-Image-2.1** | Best prompt following in the SDK image set. Needs diffusion GGUF + Qwen3-VL encoder + 2.1 VAE. |
| Faster / smaller plates | **FLUX.2 Klein 4B** | Now in the registry (incl. Core ML sidecars). |
| Phone-speed / fallback | **SD 2.1 / SDXS / SD-Turbo** | Already demonstrated on iPhone GPU/NPU in QVAC posts. Use if Qwen-Image misses the hourly budget. |
| Reference-consistent Alice | Qwen-Image-2.1 **edit** or **Fibo 2.0 Edit Turbo** | Edit the same Alice still rather than sampling a new face each hour. |
| Not for generation | **VisionPsy2** 490M / 850M | Understanding / QA on images, not drawing them. Optional later: check a plate for unreadable text. |

Failed image gen → keep the room still. Never fail the bulletin for a missing plate.

### Occasional newsreader

- Keep `assets/anchor/still.jpg` + `idle_loop.mp4` as the **canonical Alice**.
- When `visuals.avatar.every_n_stories` (e.g. 4) or `kind=throw` fires: generate or reuse a portrait of that room’s `anchor`, Ken Burns / idle-loop it for the segment, stills for the rest.
- Do **not** drive the mouth from audio in v1.

### Renderer

New implementation of `VisualRenderer`, e.g. `story_plates_ffmpeg`, selected by `config.visuals.renderer`. Same `VisualRequest` (script, timings, duration, output path). `bulletin_ffmpeg` stays the safe default until plates exist.

Website: reuse `script_{lang}.json` + caption VTT for the ticker. Do not build a second scroller in Python; the page reads the same files the encoder already writes.

---

## 4. Lip sync / HeyGen-class (experiment only)

QVAC has **no** dedicated lip-sync, LivePortrait, Wav2Lip, or HeyGen-style avatar API.

Closest local pieces, if we trial later:

| Need | QVAC piece | Honest limit |
| --- | --- | --- |
| Voice that sounds like Alice in many languages | CosyVoice3 / Audio8 / Chatterbox **clone** | Speech. Not a face. |
| Animate a still of Alice | **WAN 2.1 I2V** (`WAN2_1_I2V_14B_*` + CLIP vision) | Prompted motion (“speaking, subtle head move”). Not phoneme-locked. Heavy (14B). |
| Short talking clip + baked audio | **LTX-2** or **MiniMax-H3** img2vid | They can emit a video soundtrack. It will **not** be our bulletin WAV. We would still mux our TTS under it, so mouths will drift. |
| Per-story b-roll motion | WAN txt2vid / I2V | Fits `VisualRenderer` later; same “failed gen keeps last plate” rule. |

A real HeyGen-class result would need a **lip-sync renderer** behind the existing protocol (idle loop → viseme or latent sync). That is a new engine, not a catalog constant. Do not block v1 on it.

---

## How it sits in the hourly run

Unchanged order. New work is inside existing calls.

```
ingest edition → rundown/script (Qwen)
  → translate_all (Qwen + TranslatePsy by pair)
  → synthesize_bulletin per language (QVAC TTS backend)
  → VisualRenderer (plates + scroller; avatar on selected beats)
  → mux + captions → promote only if complete
```

Config additions (proposed, not applied):

```yaml
script:
  llm:
    base_url: "http://127.0.0.1:8080/v1"   # QVAC OpenAI-compatible or local Qwen
    model: "qwen4-35b-a3b"                 # confirm ID from the downloaded GGUF

translate:
  engine: qwen                             # qwen | translatepsy+qwen
  translatepsy:
    euro: TranslatePsy-EuroNano
    afri: TranslatePsy-AfriSLM-0.8B

tts:
  voices:
    en: { engine: qvac, qvac_engine: cosyvoice3, voice_ref: assets/anchor/alice_ref.wav }
    es: { engine: qvac, qvac_engine: cosyvoice3, voice_ref: assets/anchor/alice_ref.wav }
    fr: { engine: qvac, qvac_engine: cosyvoice3, voice_ref: assets/anchor/alice_ref.wav }

visuals:
  renderer: story_plates_ffmpeg            # or bulletin_ffmpeg
  image:
    engine: qwen-image-2.1                 # fallback: flux2-klein | sd21
    every_story: true
  avatar:
    every_n_stories: 4
    source: assets/anchor/still.jpg
```

---

## Build order (when we implement)

1. QVAC worker + `TtsBackend` for CosyVoice3 on English only; keep Kokoro as fallback. Gate: real WAV duration, not mock.
2. Point `script.llm` at local Qwen; drop the OpenAI key requirement for a saved edition (PRD local-production test).
3. CosyVoice3 clone for es/fr, or keep Piper/Kokoro until clone quality is airable.
4. `story_plates_ffmpeg` + Qwen-Image-2.1 (or FLUX.2 Klein) per story; room still fallback. Register via `config.visuals.renderer`.
5. TranslatePsy path for languages beyond en/es/fr, website ticker only until a TTS voice exists.
6. Optional: WAN I2V experiment on one Alice still, never on the promote path until it cannot break `output/current/`.

---

## Assumptions to confirm

- Hourly budget: one Qwen-Image plate per story is acceptable; if not, FLUX.2 Klein or SDXS, or one plate per *room visit* instead of per story.
- Alice’s reference WAV can be recorded once and stored under `assets/anchor/` (not a third-party voice).
- Website ticker reads the same `script_*.json` / VTT the stream already produces.
- V1 on-air languages stay three; extra TranslatePsy languages are off-air or text-only until signed off.
