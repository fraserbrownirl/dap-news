from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from news_channel.distribute.records import Assignment, Budget, Channel, Clip, Hold, Post


@dataclass(slots=True)
class Plan:
    assignments: list[Assignment] = field(default_factory=list)
    reasons: dict[str, str] = field(default_factory=dict)


def load_distribution(cfg: dict) -> tuple[dict[str, Budget], list[Channel]]:
    dist = cfg.get("distribute") or {}
    budgets: dict[str, Budget] = {}
    for row in dist.get("budgets") or []:
        budget = _budget(row)
        budgets[budget.id] = budget
    channels = [_channel(row, budgets) for row in dist.get("channels") or []]
    return budgets, channels


def plan_posts(
    channels: list[Channel],
    budgets: dict[str, Budget],
    clips: list[Clip],
    posts: list[Post],
    now: datetime,
    *,
    holds: list[Hold] | None = None,
    retain_days: int = 3,
) -> Plan:
    """Give each channel the highest-engagement clips it still has room for.

    Channels do not compete for clips. A story can post once per channel.
    Channels that share a budget do compete for that budget.
    """
    ranked = sorted(clips, key=lambda clip: (clip.engagement, clip.enqueued_at), reverse=True)
    counted = [post for post in posts if post.ok]
    active_holds = list(holds or [])
    cutoff = now - timedelta(days=retain_days)
    plan = Plan()

    for channel in channels:
        target = _target_date(channel, now)
        if _held(active_holds, channel.id, target, now):
            plan.reasons[channel.id] = "server_cap"
            continue
        budget = budgets.get(channel.budget_id) if channel.budget_id else None
        room = _room(channel, budget, counted, now, target)
        if room is None:
            plan.reasons[channel.id] = "cap_unknown"
            continue
        eligible = [
            clip
            for clip in ranked
            if clip.language == channel.language
            and _fresh(clip, cutoff)
            and not _already_posted(counted, channel.id, clip.story_id)
        ]
        if room == 0 and eligible:
            plan.reasons[channel.id] = "cap_full"
            continue
        plan.reasons[channel.id] = ""
        for clip in eligible[:room]:
            plan.assignments.append(
                Assignment(
                    channel_id=channel.id,
                    platform=channel.platform,
                    clip_id=clip.id,
                    story_id=clip.story_id,
                    language=clip.language,
                    path=clip.path,
                    headline=clip.headline,
                    caption=clip.caption,
                    source_url=clip.source_url,
                    target_date=target,
                )
            )
            counted.append(
                Post(
                    clip_id=clip.id,
                    story_id=clip.story_id,
                    channel_id=channel.id,
                    budget_id=channel.budget_id,
                    posted_at=now.isoformat(),
                    target_date=target,
                    ok=True,
                )
            )
    return plan


def _budget(row: dict) -> Budget:
    kind = str(row.get("kind") or "rolling")
    if kind not in {"rolling", "calendar"}:
        raise ValueError(f"budget {row.get('id')} kind must be rolling or calendar")
    cap = int(row["cap"])
    if cap < 0:
        raise ValueError(f"budget {row.get('id')} cap is negative")
    window_sec = row.get("window_sec")
    if kind == "rolling" and (window_sec is None or int(window_sec) <= 0):
        raise ValueError(f"budget {row.get('id')} rolling window_sec must be positive")
    return Budget(
        id=str(row["id"]),
        cap=cap,
        kind=kind,
        window_sec=int(window_sec) if window_sec is not None else None,
        timezone=str(row.get("timezone") or "UTC"),
    )


def _channel(row: dict, budgets: dict[str, Budget]) -> Channel:
    meter = str(row.get("meter") or "request")
    if meter not in {"request", "target_day"}:
        raise ValueError(f"channel {row.get('id')} meter must be request or target_day")
    daily = row.get("daily_cap")
    daily_cap = None if daily is None else int(daily)
    if daily_cap is not None and daily_cap < 0:
        raise ValueError(f"channel {row.get('id')} daily_cap is negative")
    window_cap = row.get("window_cap")
    window_sec = row.get("window_sec")
    if (window_cap is None) != (window_sec is None):
        raise ValueError(f"channel {row.get('id')} window_cap and window_sec are set together")
    if window_cap is not None and int(window_cap) < 0:
        raise ValueError(f"channel {row.get('id')} window_cap is negative")
    if window_sec is not None and int(window_sec) <= 0:
        raise ValueError(f"channel {row.get('id')} window_sec must be positive")
    budget_id = str(row.get("budget") or "")
    if budget_id and budget_id not in budgets:
        raise ValueError(f"channel {row.get('id')} budget {budget_id} is not defined")
    lead = int(row.get("min_lead_days") or 0)
    if lead < 0:
        raise ValueError(f"channel {row.get('id')} min_lead_days is negative")
    return Channel(
        id=str(row["id"]),
        platform=str(row.get("platform") or ""),
        language=str(row.get("language") or ""),
        daily_cap=daily_cap,
        meter=meter,
        timezone=str(row.get("timezone") or "UTC"),
        window_sec=int(window_sec) if window_sec is not None else None,
        window_cap=int(window_cap) if window_cap is not None else None,
        min_lead_days=lead,
        poster=str(row.get("poster") or ""),
        profile=str(row.get("profile") or ""),
        budget_id=budget_id,
    )


def _held(holds: list[Hold], channel_id: str, target: str, now: datetime) -> bool:
    for hold in holds:
        if hold.channel_id != channel_id:
            continue
        if hold.until:
            try:
                if _parse_dt(hold.until) > now:
                    return True
            except ValueError:
                continue
            continue
        if hold.target_date == target:
            return True
    return False


def _target_date(channel: Channel, now: datetime) -> str:
    day = now.astimezone(timezone.utc).date() + timedelta(days=channel.min_lead_days)
    return day.isoformat()


def _fresh(clip: Clip, cutoff: datetime) -> bool:
    try:
        enqueued = _parse_dt(clip.enqueued_at)
    except ValueError:
        return False
    return enqueued >= cutoff


def _already_posted(posts: list[Post], channel_id: str, story_id: str) -> bool:
    return any(
        post.ok and post.channel_id == channel_id and post.story_id == story_id for post in posts
    )


def _room(
    channel: Channel,
    budget: Budget | None,
    posts: list[Post],
    now: datetime,
    target: str,
) -> int | None:
    limits: list[int] = []
    if channel.daily_cap is not None:
        if channel.meter == "target_day":
            used = sum(
                1
                for post in posts
                if post.ok and post.channel_id == channel.id and post.target_date == target
            )
        else:
            used = sum(
                1
                for post in posts
                if post.ok
                and post.channel_id == channel.id
                and _in_calendar(post.posted_at, now, channel.timezone)
            )
        limits.append(channel.daily_cap - used)
    if channel.window_cap is not None and channel.window_sec is not None:
        start = now - timedelta(seconds=channel.window_sec)
        used = sum(
            1
            for post in posts
            if post.ok and post.channel_id == channel.id and _parse_dt(post.posted_at) >= start
        )
        limits.append(channel.window_cap - used)
    if budget is not None:
        limits.append(budget.cap - _used_budget(posts, budget, now))
    if not limits:
        return None
    return max(0, min(limits))


def _used_budget(posts: list[Post], budget: Budget, now: datetime) -> int:
    used = 0
    for post in posts:
        if not post.ok or post.budget_id != budget.id:
            continue
        if budget.kind == "rolling":
            start = now - timedelta(seconds=budget.window_sec or 0)
            if _parse_dt(post.posted_at) >= start:
                used += 1
        elif _in_calendar(post.posted_at, now, budget.timezone):
            used += 1
    return used


def _in_calendar(value: str, now: datetime, tz_name: str) -> bool:
    zone = ZoneInfo(tz_name)
    start = now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
    return _parse_dt(value).astimezone(zone) >= start


def _parse_dt(value: str) -> datetime:
    text = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed
