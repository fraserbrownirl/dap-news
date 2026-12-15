from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from .pipeline import build_english_document, produce, request_json
from .types import Story
from .worker import QvacWorker, WorkerError


def default_worker_factory(worker_path: str | None, timeout: float):
    return QvacWorker(worker_path=worker_path, timeout=timeout)


def read_story(path: str) -> Story:
    story_path = Path(path)
    try:
        return Story.from_dict(json.loads(story_path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, ValueError) as err:
        raise ValueError(f"cannot read story {story_path}: {err}") from err


def write_english(story: Story, worker, timeout: float | None):
    return build_english_document(
        story,
        request_json(
            worker,
            {
                "op": "write",
                "story": {
                    "id": story.id,
                    "title": story.title,
                    "synopsis": story.synopsis,
                    "whyItMatters": story.why_it_matters,
                    "url": story.url,
                    "pulse": story.pulse,
                    "room": story.room,
                },
            },
            timeout=timeout,
        ),
    )


def run_beats(args, worker_factory=None) -> int:
    try:
        story = read_story(args.story)
    except ValueError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    started = time.monotonic()
    factory = worker_factory or default_worker_factory
    worker = factory(args.worker, args.timeout or 600.0)
    try:
        worker.start()
        english, localized = produce(story, worker, language=args.language, timeout=args.timeout)
    except (WorkerError, ValueError) as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    finally:
        worker.close()
    output_dir = Path(args.output_dir)
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        en_path = output_dir / "en.json"
        localized_path = output_dir / f"{args.language}.json"
        en_path.write_text(
            json.dumps(english.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        localized_path.write_text(
            json.dumps(localized.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError as err:
        print(f"error: cannot write output: {err}", file=sys.stderr)
        return 1
    print(f"wrote {en_path}")
    print(f"wrote {localized_path}")
    print(f"elapsed: {time.monotonic() - started:.1f}s")
    return 0


def serve_bundle(bundle, args) -> int:
    from .preview import PreviewServer

    server = PreviewServer(bundle, host=args.host, port=args.port)
    try:
        server.start()
    except OSError as err:
        print(f"error: cannot bind {args.host}:{args.port}: {err}", file=sys.stderr)
        return 1
    print(f"[preview] Alice's News preview: {server.url()}")
    print("[preview] Ctrl-C stops")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


def resolve_broadcast_mode(args) -> str:
    explicit = getattr(args, "broadcast_mode", None)
    if explicit:
        return str(explicit)
    verbatim_flag = getattr(args, "verbatim", None)
    if verbatim_flag is False:
        return "summary"
    if verbatim_flag is True:
        return "verbatim"
    return "adapt"


def run_preview(args) -> int:
    from .broadcast import MediaError
    from .preview import load_bundle
    from .producer import produce_stories

    if getattr(args, "serve_existing", False):
        try:
            bundle = load_bundle(args.assets_dir)
        except (OSError, ValueError, KeyError) as err:
            print(f"error: cannot load preview bundle: {err}", file=sys.stderr)
            return 1
        return serve_bundle(bundle, args)
    try:
        stories = [read_story(path) for path in [args.story, *args.next_story]]
        languages = (
            [value.strip() for value in args.languages.split(",") if value.strip()]
            if getattr(args, "languages", None)
            else [args.language]
        )
        bundle = produce_stories(
            stories,
            args.assets_dir,
            languages,
            worker_path=args.worker,
            media_worker_path=args.media_worker,
            timeout=args.timeout,
            broadcast_mode=resolve_broadcast_mode(args),
            fetch_remote=getattr(args, "fetch_sources", True),
            animate_beats_limit=getattr(args, "animate_beats", 0),
            anchor_desk=bool(getattr(args, "anchor_desk", True)),
        )
    except (WorkerError, MediaError, ValueError) as err:
        print(f"error: production failed: {err}", file=sys.stderr)
        return 1
    print(f"[preview] {len(stories)} stories, {len(languages)} languages")
    print(f"[preview] timeline written to {Path(args.assets_dir) / 'timeline.json'}")
    if args.no_serve:
        print(f"[preview] artifacts written to {args.assets_dir}")
        return 0
    return serve_bundle(bundle, args)


def run_air(args, config) -> int:
    from .air import AirService, ChannelState, serve_channel
    from .editions import fetch_editions, load_edition, write_source_documents
    from .interviews import (
        archive_interview_packet,
        produce_interview_edition,
        scan_interview_inbox,
    )
    from .preview import load_bundle
    from .producer import produce_stories
    from .queue import EditionQueue

    fixtures = [load_edition(path) for path in args.edition_file]
    if not fixtures and not args.live:
        print("error: supply --edition-file or --live", file=sys.stderr)
        return 1

    output = Path(args.output_dir)
    interview_inbox = (
        Path(args.interview_inbox)
        if getattr(args, "interview_inbox", None)
        else (output / "interviews" / "inbox")
    )
    interview_processed = interview_inbox.parent / "processed"

    def source():
        editions = list(fixtures)
        if args.live:
            editions.extend(fetch_editions(config))
        editions.extend(scan_interview_inbox(interview_inbox))
        if args.pulse:
            editions = [edition for edition in editions if edition.pulse == args.pulse]
        return editions
    publisher = None
    if args.publish_url:
        if not args.publish_token_file:
            print("error: --publish-token-file is required with --publish-url", file=sys.stderr)
            return 1
        from .publisher import CloudflarePublisher

        publisher = CloudflarePublisher(
            args.publish_url,
            Path(args.publish_token_file).read_text(encoding="utf-8").strip(),
        )
    languages = [value.strip() for value in args.languages.split(",") if value.strip()]
    studio_manifest = None
    if getattr(args, "studio_manifest", None):
        manifest_path = Path(args.studio_manifest)
        raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_dir = manifest_path.parent
        studio_media = {}
        for info in (raw_manifest.get("rooms") or {}).values():
            rel = info.get("still")
            if rel and not rel.startswith("http"):
                studio_media[f"media/studio/{rel}"] = str(manifest_dir / rel)
                info["still"] = f"/media/studio/{rel}"
        for item in (raw_manifest.get("transitions") or {}).values():
            for field in ("video", "still"):
                rel = item.get(field)
                if rel and not rel.startswith("http"):
                    studio_media[f"media/studio/{rel}"] = str(manifest_dir / rel)
                    item[field] = f"/media/studio/{rel}"
        raw_manifest["media"] = studio_media
        studio_manifest = raw_manifest

    queue = EditionQueue(output / "editions.sqlite")
    state = ChannelState(output / "checkpoint.json", studio_manifest=studio_manifest)
    state.restore()

    def build(edition):
        directory = output / "editions" / edition.id
        write_source_documents(edition, directory)
        if (directory / "channel.json").is_file():
            bundle = load_bundle(directory)
            bundle["artifact_path"] = str(directory)
        elif edition.raw.get("kind") == "interview":
            bundle = produce_interview_edition(
                edition,
                directory,
                languages,
                timeout=args.timeout,
                animate_beats_limit=getattr(args, "animate_beats", 0),
                speech_workers=max(1, getattr(args, "speech_workers", 1)),
                overlap_speech=bool(getattr(args, "overlap_speech", False)),
                anchor_desk=bool(getattr(args, "anchor_desk", True)),
            )
            packet_dir = edition.raw.get("packet_dir")
            if packet_dir:
                archive_interview_packet(packet_dir, interview_processed)
        else:
            max_stories = getattr(args, "max_stories_per_edition", 0)
            selected_items = (
                list(edition.items[:max_stories]) if max_stories and max_stories > 0 else list(edition.items)
            )
            prior_sources = {
                item.id: queue.prior_story_sources(edition.pulse, item.id)
                for item in selected_items
            }
            bundle = produce_stories(
                selected_items,
                directory,
                languages,
                timeout=args.timeout,
                broadcast_mode=resolve_broadcast_mode(args),
                fetch_remote=getattr(args, "fetch_sources", True),
                prior_sources=prior_sources,
                animate_beats_limit=getattr(args, "animate_beats", 0),
                animate_every=max(1, getattr(args, "animate_every", 1)),
                speech_workers=max(1, getattr(args, "speech_workers", 1)),
                speech_threads=max(1, getattr(args, "speech_threads", 4)),
                text_workers=max(1, getattr(args, "text_workers", 1)),
                overlap_speech=bool(getattr(args, "overlap_speech", False)),
                anchor_desk=bool(getattr(args, "anchor_desk", True)),
            )
            for item in selected_items:
                urls = [item.url, *item.also]
                queue.record_story_sources(edition.pulse, item.id, urls)
        bundle.update(
            {
                "editionAt": edition.edition_at.isoformat() if edition.edition_at else None,
                "pulse": edition.pulse,
                "room": edition.room,
            }
        )
        return bundle

    def publish_remote(bundle, edition):
        if publisher is None:
            return bundle
        from .publisher import PublishError

        status = publisher.channel_status()
        pending = status.get("next")
        if (
            pending
            and not pending.get("replay")
            and status.get("generation") != edition.id
            and pending.get("generation") != edition.id
        ):
            remaining = pending.get("in")
            wait = f" ({remaining:.0f}s remaining)" if isinstance(remaining, (int, float)) else ""
            raise PublishError(
                f"Cloudflare pending slot already occupied by {pending.get('pulse')}{wait}"
            )
        return publisher.publish(bundle, edition.id, edition=edition)

    service = AirService(
        queue,
        source,
        build,
        state,
        poll_interval=args.poll_interval,
        freshness_sec=args.freshness_sec,
        editions_dir=output / "editions",
        publisher=publish_remote if publisher else None,
    )
    serve_channel(service, host=args.host, port=args.port)
    return 0


def run_studio(args) -> int:
    from .studio import StudioPublisher, build_studio_pack

    output = Path(args.output)
    if not args.publish_only:
        manifest = build_studio_pack(
            output,
            rooms=args.rooms,
            version=args.version,
            fps=args.fps,
            blocks=args.blocks,
            timeout=args.timeout,
        )
        print(
            f"built studio pack {manifest['version']}: "
            f"{len(manifest['rooms'])} rooms, {len(manifest['transitions'])} transitions"
        )
    if args.publish_url:
        if not args.publish_token_file:
            print("error: --publish-token-file is required with --publish-url", file=sys.stderr)
            return 1
        token = Path(args.publish_token_file).read_text(encoding="utf-8").strip()
        remote = StudioPublisher(args.publish_url, token).publish(output, version=args.version)
        print(
            f"published studio pack {remote['version']} to {args.publish_url} "
            f"({len(remote['transitions'])} transitions)"
        )
    return 0
