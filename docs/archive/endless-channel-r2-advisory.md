# Historical advisory: R2, HLS, and deletion

> Archived on 2026-12-07. This is reference material derived from a different project. It is not a description of the current DAP.news implementation. Current operator and recovery behavior lives in the root `README.md`.

Drawn from how Endless Channel (`~/Dev/endless-channel`, aired at meme.tg) actually runs. The useful split is small: the origin owns the playlist, R2 owns immutable segment bytes, and nothing in the app deletes an R2 object.

Alice's News already has half of the clip rule (remux to MPEG-TS, PUT, delete the local MP4). The live picture is still the other design: ffmpeg loops `output/current/bulletin.mp4` and deletes its own short segments. Those two should not be mixed.

## Two hosts, two cache lifetimes

The page and the bucket are different DNS names. `meme.tg` is the tunnel to the origin. `media.meme.tg` is the R2 custom domain. The apex is never attached to the bucket.

| What | Where | Cache |
|---|---|---|
| `playlist.m3u8`, `status.json`, `meta.json` | origin | `max-age=1`, edge TTL 1s |
| `live/seg/NNNNNN.ts` | R2 public URL, absolute in the playlist | `public, max-age=31536000, immutable`, edge TTL 1 year |
| `/api/*`, `/ops*`, `/health` | origin | bypass |

The playlist never points at the origin for media. `GET /live/seg/:name` on the origin is a stale-client safety net: in production it 302s to the R2 URL and does not read a file. Local dev, with no R2, serves the file.

hls.js needs cross-origin Range requests. Bucket CORS is GET and HEAD only, `Range` allowed, `Content-Length` and `Content-Range` exposed, origins derived from the media hostname plus localhost and any extra `SITE_ORIGIN`. Re-applying setup replaces the CORS rule wholesale.

## Playlist

One MPEG-TS per aired item, not a chopped window of a longer file. Independent items do not share timestamps, so every boundary except the first carries `#EXT-X-DISCONTINUITY`.

The live playlist is a sliding window (`LIVE_WINDOW_SEGS`, default 20). It has no `#EXT-X-ENDLIST`. `#EXT-X-TARGETDURATION` is the ceiling of the longest segment in the window. `#EXT-X-MEDIA-SEQUENCE` is a persisted counter, incremented when a segment leaves the head, and it is never allowed to decrease. The file is written to a temp path and renamed.

Leaving the window does not delete the object. The window is only what a live client is told to fetch. The object stays until lifecycle, so a late client and a rerun can still read it.

Archive and single-clip playback are a second playlist shape: `#EXT-X-PLAYLIST-TYPE:VOD`, `#EXT-X-ENDLIST`, media sequence 0, the same absolute URIs, and no row whose `expired_at` is set. That VOD shape is the closer match for a finished bulletin. The live shape is the closer match for the always-on picture.

Playback uses hls.js with `liveSyncDurationCount: 2`. The client does not skip. Native HLS is only for Safari and for browsers that have native HLS and no Media Source Extensions.

## Bytes before any reference

A segment name comes from a monotonic counter and is never reused. Immutable caching makes a reused name a permanent stale segment.

Order, which the worker and the packager both keep:

1. Remux to one `.ts` (video copy plus AAC when the bitstream allows; a full transcode is the fallback and is recorded).
2. PUT `live/seg/NAME.ts`. Three attempts, backoff 0.5s then 1s. A 4xx is final and is not retried. A 5xx or a transport error is the provider's fault.
3. HEAD the public URL, cache-busted with `?v=<now>`, until it returns 200. R2's custom domain is usually ready in about two seconds and has lagged for minutes. Listing the name before that HEAD caches a 404 at the edge, and the 404 outlives the object.
4. Only then insert the row and rewrite the playlist.

A failed PUT inserts no row. The playlist is never rewritten to a URL that has not answered HEAD. A verify timeout is retried later; it is not treated as "the bytes are gone."

A rerun does not reuse the old playlist URI. It copies `live/seg/OLD.ts` to a new `live/seg/NEW.ts` (or re-PUTs local bytes), HEADs the new URL, and only then appends. If the copy fails because the bytes exist nowhere, the source row is expired so the rerun pool stops offering it. If the HEAD fails because of propagation lag, the row stays replayable.

`Cache-Control: immutable` is for segment bytes. Database backups are uploaded as `no-store`.

## What is deleted, and by whom

Three different jobs. Only the first two belong to the process.

**Local temps, every exit path.** The provider MP4 and the remuxed `.ts` are removed in a `finally`, whether the row was inserted or the step threw. Export does the same: download the stored TS, remux with `-c copy -movflags +faststart` to a temp MP4, post, then delete both temps even when the post fails. The stored object is never that temp MP4.

**Local copies once R2 has the bytes.** A 15-minute prune deletes a local `.ts` when the row's `ts_key` is set, which is the proof the PUT landed. A file with a row and no `ts_key` is kept, because it may be the only copy. A file with no row, older than 15 minutes, is debris. With R2 unconfigured, local files are the bytes and this prune does not run.

**R2 objects.** The app does not delete them. `npm run setup:r2` writes lifecycle rules; R2 expires by prefix. `scripts/r2clean.ts` is an operator DELETE of named keys, not the steady-state path.

The database stops referencing an object one day before the lifecycle day (`ARCHIVE_RETENTION_DAYS - 1`, hourly). A URL in the channel, a reel, or a rerun therefore never outlives the object. Rows marked `keep=1` are exempt. A stray millisecond timestamp compares as newer than the cutoff, so the sweep can expire late and cannot expire early.

Anything that must outlive that window is copied, server-side, to a prefix with no expiration rule, and the row is updated only after the copy succeeds. Sponsored clips, ops-pinned clips, and the top `KEEP_TOP_N` by likes go from `live/seg/X.ts` to `keep/seg/X.ts`. Once kept, a clip is not demoted. Bumpers are not kept.

Launch media that an outside host must fetch (token image, metadata) does not live on a prefix with a lifecycle rule. Pointing pump.fun at an expiring R2 object failed in production; that media moved to IPFS and to a prefix with no rule.

Reconcile runs with the server stopped. It uploads local bytes for any row missing on R2, expires a row whose bytes exist nowhere, and deletes local segment files that have no row. Boot then prunes the local files whose rows already point at R2. Steady state: the VPS holds no long-lived media. A dead VPS is restored by downloading the newest `backups/app-*.db.gz`; boot rebuilds the window from rows whose objects are still in the bucket.

## Prefixes

Every new prefix ships with its lifecycle rule in the same change, including an explicit "this one does not expire."

| Prefix | Lifetime | Holds |
|---|---|---|
| `live/seg/` | `ARCHIVE_RETENTION_DAYS` (30) | aired MPEG-TS |
| `live/mp4/` | same 30 days | provider MP4 archive; a failed PUT here does not fail the film |
| `frames/` | same 30 days | last frames, framed pictures |
| `backups/` | 7 days | hourly gzip of the SQLite file; the app does not prune them |
| `keep/seg/` | no rule | promoted copies |
| `launches/` | no rule | coin media that must stay fetchable |

`anchors/` is written and is absent from the lifecycle document, so it never expires by omission. That is the case to avoid: a prefix is either in the expiration list or named as permanent.

## What to take for this project

Clip storage is already aimed at the same rule (`media.settle`: remux, delete the MP4, PUT, delete the local TS, and remux a temp faststart MP4 only for posting). Finish that rule rather than inventing a second one.

- HEAD the public URL before a distribution row or a post depends on it. A failed PUT must not enqueue a post. Keeping the local TS is the right recovery only while that file is still the only copy; it is not a successful publish.
- Add the lifecycle document for the `clips/` prefix, and expire the row a day earlier. Do not add a delete call on the request path.
- Keep posting on the temp-remux path. Delete those temps in a `finally`. Do not store the posting MP4.
- Give permanent objects (anything a third party must fetch after the retention window) a prefix with no expiration rule, or a copy into one. Do not put them under `clips/`.

The aired picture is the part that does not match.

`package_hls` writes a VOD master with relative names beside the bulletin. `promote_bulletin` then copies the MP4, then the HLS files, then the manifest, as three replacements. `stream_supervisor_cmd` loops that MP4 with ffmpeg `delete_segments`. That flag is safe only because those segments are a disposable encode of a file the origin still has. It is the wrong deletion policy for bytes that live only as HLS segments, and it puts segment storage on the origin, which is what the R2 split was built to avoid.

For the always-on picture, publish each edition's segments as immutable objects under a never-reused prefix, HEAD them, then atomically switch the playlist the origin serves. Keep the media sequence monotonic across editions, with a discontinuity where timestamps reset. Leave objects that a connected client can still name in the bucket; lifecycle removes them later, and the database stops naming them a day before that. The generation switch should move the playlist and `output/current/manifest.json` together. Copying the MP4, the HLS directory, and the manifest as separate replacements is how a client observes a mixed edition.

A finished edition that is only ever played as VOD can stay a VOD playlist (`PLAYLIST-TYPE:VOD`, `ENDLIST`) whose segment URIs are absolute R2 URLs. It still follows bytes-first and the same lifecycle. It does not need the sliding live window.

Multilingual alternate audio is not something Endless Channel solved. The split still holds: each rendition's segments are immutable objects, the master is the short-cached document on the origin, and a language switch must not require the origin to encode per viewer.

## Do not copy

- ffmpeg `delete_segments` as the way the archive shrinks.
- One hostname and one cache rule for the playlist and the segments.
- Reused segment names.
- An app-level delete of R2 objects on the publish path. Lifecycle is the deletion mechanism; the app's job is to stop referencing the object first.
- A URL that must remain valid (a permalink, a token metadata URL, a backup you may need past seven days) on a prefix that expires, unless a keep-copy has already landed.
