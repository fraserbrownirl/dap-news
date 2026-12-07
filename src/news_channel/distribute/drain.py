from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from news_channel.distribute.plan import Plan, load_distribution, plan_posts
from news_channel.distribute.posters import (
    DAILY_CAP,
    MONTHLY_LIMIT,
    PosterError,
    RecordingPoster,
    UploadPostPoster,
)
from news_channel.distribute.records import Assignment, Budget, Channel, Post, SubmitJob
from news_channel.distribute.store import ClipQueue, Ledger

log = logging.getLogger(__name__)

CREDENTIAL = {"missing_api_key", "missing_profile", "unknown_poster"}
SERVER_HOLD = {DAILY_CAP, MONTHLY_LIMIT}


@dataclass(slots=True)
class ChannelOutcome:
    channel_id: str
    assigned: int
    posted: int
    failed: int
    reason: str
    cap: str


@dataclass(slots=True)
class DrainResult:
    outcomes: list[ChannelOutcome] = field(default_factory=list)
    assignments: list[Assignment] = field(default_factory=list)
    posted: int = 0
    failed: int = 0
    credential_errors: list[str] = field(default_factory=list)


def drain(
    cfg: dict,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    posters: dict | None = None,
) -> DrainResult:
    now = now or datetime.now(timezone.utc)
    dist = cfg.get("distribute") or {}
    retain = int(dist.get("retain_days", 3))
    queue = ClipQueue(Path(dist.get("queue_path", "data/distribute_queue.json")))
    ledger = Ledger(Path(dist.get("ledger_path", "data/distribute_ledger.json")))
    queue.prune(now, retain)
    budgets, channels = load_distribution(cfg)
    plan = plan_posts(
        channels,
        budgets,
        queue.all(),
        ledger.posts,
        now,
        holds=ledger.holds,
        retain_days=retain,
    )
    registry = posters if posters is not None else build_registry(cfg)
    return _execute(cfg, channels, budgets, plan, ledger, registry, now, dry_run=dry_run)


def build_registry(cfg: dict) -> dict:
    dist = cfg.get("distribute") or {}
    block = dist.get("upload_post") or {}
    key_env = str(block.get("api_key_env") or "UPLOAD_POST_API_KEY")
    base = str(block.get("api_base") or "https://api.upload-post.com")
    return {
        "record": RecordingPoster(),
        "upload_post": UploadPostPoster(
            api_key=os.environ.get(key_env, ""),
            profile=str(block.get("profile") or ""),
            base_url=base,
        ),
    }


def format_report(result: DrainResult, *, headlines: bool = False) -> str:
    lines: list[str] = []
    for outcome in result.outcomes:
        reason = f" {outcome.reason}" if outcome.reason else ""
        cap = f" {outcome.cap}" if outcome.cap else ""
        lines.append(
            f"{outcome.channel_id}{cap} assigned={outcome.assigned} "
            f"posted={outcome.posted} failed={outcome.failed}{reason}"
        )
        if headlines:
            for assignment in result.assignments:
                if assignment.channel_id == outcome.channel_id:
                    lines.append(f"  {assignment.headline}")
    return "\n".join(lines)


def exit_code(result: DrainResult) -> int:
    if result.failed or result.credential_errors:
        return 1
    return 0


def _execute(
    cfg: dict,
    channels: list[Channel],
    budgets: dict[str, Budget],
    plan: Plan,
    ledger: Ledger,
    posters: dict,
    now: datetime,
    *,
    dry_run: bool,
) -> DrainResult:
    by_channel: dict[str, list[Assignment]] = {}
    for assignment in plan.assignments:
        by_channel.setdefault(assignment.channel_id, []).append(assignment)
    result = DrainResult(assignments=list(plan.assignments))
    default_profile = str(((cfg.get("distribute") or {}).get("upload_post") or {}).get("profile") or "")

    for channel in channels:
        assigned = by_channel.get(channel.id, [])
        reason = plan.reasons.get(channel.id, "")
        if reason in {"cap_unknown", "server_cap"}:
            result.outcomes.append(_outcome(channel, budgets, assigned, 0, 0, reason))
            continue
        block = _block_reason(channel, posters)
        if block:
            if block in CREDENTIAL:
                result.credential_errors.append(f"{channel.id}:{block}")
            result.outcomes.append(_outcome(channel, budgets, assigned, 0, 0, block))
            continue
        if not channel.poster:
            idle = "poster_off" if assigned else reason
            result.outcomes.append(_outcome(channel, budgets, assigned, 0, 0, idle))
            continue
        if dry_run:
            result.outcomes.append(_outcome(channel, budgets, assigned, 0, 0, reason))
            continue
        posted, failed, stopped = _submit_channel(
            channel, assigned, ledger, posters[channel.poster], default_profile, now
        )
        result.posted += posted
        result.failed += failed
        result.outcomes.append(
            _outcome(channel, budgets, assigned, posted, failed, stopped or reason)
        )
    return result


def _clip_available(location: str) -> bool:
    if location.startswith(("http://", "https://")):
        return True
    return Path(location).is_file()


def _submit_channel(
    channel: Channel,
    assigned: list[Assignment],
    ledger: Ledger,
    poster,
    default_profile: str,
    now: datetime,
) -> tuple[int, int, str]:
    posted = 0
    failed = 0
    profile = channel.profile or default_profile
    for assignment in assigned:
        if not _clip_available(assignment.path):
            failed += 1
            ledger.append(_post(assignment, channel, now, ok=False, error="missing_file"))
            continue
        job = SubmitJob(
            channel_id=channel.id,
            platform=channel.platform,
            clip_id=assignment.clip_id,
            story_id=assignment.story_id,
            headline=assignment.headline,
            caption=assignment.caption,
            source_url=assignment.source_url,
            target_date=assignment.target_date,
            path=assignment.path,
            profile=profile,
        )
        try:
            receipt = poster.submit(job)
        except PosterError as exc:
            failed += 1
            ledger.append(_post(assignment, channel, now, ok=False, error=exc.code))
            log.error("Post failed %s %s: %s", channel.id, assignment.clip_id, exc.code)
            if exc.code in SERVER_HOLD:
                until = (now + timedelta(hours=24)).isoformat()
                ledger.hold(channel.id, assignment.target_date, exc.code, until=until)
                return posted, failed, "server_cap"
            return posted, failed, "submit_error"
        ledger.append(_post(assignment, channel, now, ok=True, receipt=receipt.external_id))
        posted += 1
    return posted, failed, ""


def _post(
    assignment: Assignment,
    channel: Channel,
    now: datetime,
    *,
    ok: bool,
    error: str = "",
    receipt: str = "",
) -> Post:
    return Post(
        clip_id=assignment.clip_id,
        story_id=assignment.story_id,
        channel_id=channel.id,
        budget_id=channel.budget_id,
        posted_at=now.isoformat(),
        target_date=assignment.target_date,
        ok=ok,
        receipt=receipt,
        error=error,
    )


def _block_reason(channel: Channel, posters: dict) -> str:
    if not channel.poster:
        return ""
    poster = posters.get(channel.poster)
    if poster is None:
        return "unknown_poster"
    ready = getattr(poster, "block_reason", None)
    if ready is None:
        return ""
    return ready(channel, {}) or ""


def _outcome(
    channel: Channel,
    budgets: dict[str, Budget],
    assigned: list[Assignment],
    posted: int,
    failed: int,
    reason: str,
) -> ChannelOutcome:
    return ChannelOutcome(
        channel_id=channel.id,
        assigned=len(assigned),
        posted=posted,
        failed=failed,
        reason=reason,
        cap=_cap_label(channel, budgets),
    )


def _cap_label(channel: Channel, budgets: dict[str, Budget]) -> str:
    parts: list[str] = []
    if channel.daily_cap is not None:
        parts.append(f"daily={channel.daily_cap}")
    if channel.window_cap is not None:
        parts.append(f"window={channel.window_cap}/{channel.window_sec}s")
    budget = budgets.get(channel.budget_id)
    if budget is not None:
        parts.append(f"budget={budget.id}:{budget.cap}")
    return " ".join(parts)
