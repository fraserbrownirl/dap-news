from __future__ import annotations

import argparse
import logging
import sys

from news_channel.config import load_config, project_paths
from news_channel.distribute.drain import drain, exit_code, format_report
from news_channel.pipeline import run_hourly
from news_channel.stream.fanout import serve_current


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def main(argv: list[str] | None = None, worker_factory=None) -> int:
    parser = argparse.ArgumentParser(description="Local-QVAC continuous news channel")
    parser.add_argument("-c", "--config", default="config.yaml")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run one hourly bulletin pipeline")
    run_p.add_argument("--dry-run", action="store_true", help="Build without promoting live slot")
    run_p.add_argument("--no-promote", action="store_true")

    sub.add_parser("stream", help="Fan the current bulletin out as one shared audio mount")

    dist_p = sub.add_parser(
        "distribute",
        help="Post queued clips through Upload-Post, up to each channel's cap",
    )
    dist_p.add_argument("--dry-run", action="store_true", help="Show the plan without posting")

    ingest_p = sub.add_parser("ingest", help="Fetch and print ranked story headlines")
    ingest_p.add_argument("--limit", type=int, default=8)

    beats_p = sub.add_parser("beats", help="Build localized visual beats from one saved story")
    beats_p.add_argument("--story", required=True)
    beats_p.add_argument("--language", default="es")
    beats_p.add_argument("--output-dir", required=True)
    beats_p.add_argument("--timeout", type=float, default=None)
    beats_p.add_argument("--worker", default=None)

    preview_p = sub.add_parser("preview", help="Build and serve a local QVAC story preview")
    preview_p.add_argument("--story", required=True)
    preview_p.add_argument("--next-story", action="append", default=[])
    preview_p.add_argument("--assets-dir", default="output/preview")
    preview_p.add_argument("--language", default="en")
    preview_p.add_argument("--languages", default=None)
    preview_p.add_argument("--timeout", type=float, default=None)
    preview_p.add_argument("--host", default="127.0.0.1")
    preview_p.add_argument("--port", type=int, default=0)
    preview_p.add_argument("--no-serve", action="store_true")
    preview_p.add_argument("--serve-existing", action="store_true")
    preview_p.add_argument("--worker", default=None)
    preview_p.add_argument("--media-worker", default=None)
    preview_p.add_argument(
        "--broadcast-mode",
        choices=("adapt", "verbatim", "summary"),
        default=None,
        help="Script mode: 'adapt' (BBC Live spoken broadcast, default), 'verbatim', or 'summary'",
    )
    preview_p.add_argument(
        "--verbatim",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Legacy flag: --verbatim forces verbatim chunking; --no-verbatim forces summary",
    )
    preview_p.add_argument(
        "--fetch-sources",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Fetch full X posts and linked pages in adapt/verbatim modes",
    )
    preview_p.add_argument(
        "--animate-beats",
        type=int,
        default=0,
        help="Animate up to N generated beat stills with QVAC Wan 2.1 I2V (0 disables)",
    )
    preview_p.add_argument(
        "--anchor-desk",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Render the room presenter at the studio desk on the visit's opening beat",
    )

    air_p = sub.add_parser("air", help="Run the nonstop local QVAC news channel")
    air_p.add_argument("--edition-file", action="append", default=[])
    air_p.add_argument("--live", action="store_true")
    air_p.add_argument("--pulse", default=None)
    air_p.add_argument("--output-dir", default="output/air")
    air_p.add_argument("--languages", default="en,es,fr")
    air_p.add_argument("--poll-interval", type=float, default=300)
    air_p.add_argument("--freshness-sec", type=int, default=7200)
    air_p.add_argument("--timeout", type=float, default=None)
    air_p.add_argument("--host", default="127.0.0.1")
    air_p.add_argument("--port", type=int, default=8765)
    air_p.add_argument("--publish-url", default=None)
    air_p.add_argument("--publish-token-file", default=None)
    air_p.add_argument(
        "--broadcast-mode",
        choices=("adapt", "verbatim", "summary"),
        default=None,
        help="Script mode: 'adapt' (BBC Live spoken broadcast, default), 'verbatim', or 'summary'",
    )
    air_p.add_argument(
        "--verbatim",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Legacy flag: --verbatim forces verbatim chunking; --no-verbatim forces summary",
    )
    air_p.add_argument(
        "--fetch-sources",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Fetch full X posts and linked pages in adapt/verbatim modes",
    )
    air_p.add_argument(
        "--animate-beats",
        type=int,
        default=0,
        help="Animate up to N generated beat stills per edition (-1 animates every beat)",
    )
    air_p.add_argument(
        "--animate-every",
        type=int,
        default=1,
        help="Animate every Nth beat per story when --animate-beats is active (e.g. 2 = ~50% mixed video/stills)",
    )
    air_p.add_argument(
        "--speech-workers",
        type=int,
        default=1,
        help="Concurrent Supertonic 3 speech workers across languages (default: 1)",
    )
    air_p.add_argument(
        "--speech-threads",
        type=int,
        default=0,
        help="CPU thread cap per Supertonic 3 speech worker (0: engine default, or 4 with several workers)",
    )
    air_p.add_argument(
        "--text-workers",
        type=int,
        default=1,
        help="Concurrent Qwen3.5 9B workers for parallel localization across languages (default: 1)",
    )
    air_p.add_argument(
        "--overlap-speech",
        action="store_true",
        help="Run Supertonic 3 speech concurrently with GPU images/video (for dedicated-GPU hosts)",
    )
    air_p.add_argument(
        "--anchor-desk",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Render the room presenter at the studio desk on the visit's opening beat",
    )
    air_p.add_argument(
        "--interview-inbox",
        default=None,
        help="Inbox directory scanned for exported interview packets (default: <output-dir>/interviews/inbox)",
    )
    air_p.add_argument(
        "--max-stories-per-edition",
        type=int,
        default=0,
        help="Optional cap on stories per newsroom visit (0 keeps every story in source order)",
    )
    air_p.add_argument(
        "--studio-manifest",
        default=None,
        help="Optional local studio transition manifest.json for loopback channel handoffs",
    )

    studio_p = sub.add_parser(
        "studio",
        help="Generate and optionally publish studio transition clips (Klein + ABot-World)",
    )
    studio_p.add_argument(
        "--rooms",
        default="all",
        help="Comma-separated room slugs (e.g. desk,technology) or 'all' (6 rooms, 30 pairs)",
    )
    studio_p.add_argument("--output", default="output/studio", help="Output pack directory")
    studio_p.add_argument("--version", default=None, help="Explicit pack version identifier")
    studio_p.add_argument("--blocks", type=int, default=3, help="ABot-World step blocks per walk")
    studio_p.add_argument("--fps", type=int, default=16, help="Output frame rate")
    studio_p.add_argument("--timeout", type=float, default=600.0, help="Worker deadline per step")
    studio_p.add_argument(
        "--publish-only",
        action="store_true",
        help="Skip generation and publish an existing manifest.json in --output",
    )
    studio_p.add_argument(
        "--publish-url",
        default=None,
        help="Optional Cloudflare channel URL to upload the studio pack under keep/studio/",
    )
    studio_p.add_argument(
        "--publish-token-file",
        default=None,
        help="Mode-0600 file containing the Cloudflare PUBLISH_TOKEN",
    )

    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    cfg = load_config(args.config)

    if args.command == "run":
        res = run_hourly(
            args.config,
            dry_run=args.dry_run,
            promote=not args.no_promote,
        )
        if not res.get("ok"):
            print(res.get("error", "run failed"), file=sys.stderr)
            return 1
        queued = res.get("clips_enqueued") or 0
        suffix = f" clips_queued={queued}" if queued else ""
        print(f"ok bulletin={res['bulletin_id']} duration={res.get('duration_sec'):.1f}s{suffix}")
        return 0

    if args.command == "beats":
        from news_channel.live.cli import run_beats

        return run_beats(args, worker_factory=worker_factory)

    if args.command == "preview":
        from news_channel.live.cli import run_preview

        return run_preview(args)

    if args.command == "air":
        from news_channel.live.cli import run_air

        return run_air(args, cfg)

    if args.command == "studio":
        from news_channel.live.cli import run_studio

        return run_studio(args)

    if args.command == "distribute":
        result = drain(cfg, dry_run=args.dry_run)
        print(format_report(result, headlines=args.dry_run))
        return 0 if args.dry_run else exit_code(result)

    if args.command == "stream":
        paths = project_paths(cfg)
        bulletin = paths["current"] / "bulletin.mp4"
        if not bulletin.is_file():
            print(f"No current bulletin at {bulletin}", file=sys.stderr)
            return 1
        try:
            serve_current(cfg, paths["current"])
        except RuntimeError as exc:
            print(exc, file=sys.stderr)
            return 1
        return 0

    if args.command == "ingest":
        from news_channel.ingest.news_pulse import fetch_ranked_stories
        from news_channel.ingest.seen_store import SeenStore

        paths = project_paths(cfg)
        seen = SeenStore(paths["seen"])
        stories = fetch_ranked_stories(cfg, seen)[: args.limit]
        for i, s in enumerate(stories, 1):
            print(f"{i}. [{','.join(s.topics)}] {s.headline} ({s.source_name})")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
