"""Consistent studio newsreader personas for opening beats of newsroom visits.

Each of the six DAP.news rooms has a signature presenter seated in a wide,
three-quarter television newsroom desk framing that matches the room's
architectural palette from ``studio.py``. Only the opening beat of a newsroom
visit uses the desk shot; every subsequent beat cuts to full-screen animated
editorial visuals generated from the story beats.
"""

from __future__ import annotations

ROOM_ANCHORS: dict[str, dict[str, str]] = {
    "desk": {
        "name": "Alice",
        "presenter": (
            "a composed female broadcast news anchor in her thirties with shoulder-length "
            "dark hair and a tailored navy blazer"
        ),
        "studio": (
            "a warm walnut broadcast newsroom desk with brushed steel trim and glass studio "
            "corridors glowing softly in tungsten and slate blue architectural lighting"
        ),
    },
    "world": {
        "name": "World Desk Presenter",
        "presenter": (
            "a poised international affairs anchor in his forties with silver-flecked hair "
            "and a dark charcoal tailored suit"
        ),
        "studio": (
            "a quiet timber international affairs desk surrounded by tall frosted glass walls, "
            "warm limestone columns, and soft amber architectural light panels"
        ),
    },
    "technology": {
        "name": "Technology Desk Presenter",
        "presenter": (
            "an attentive technology correspondent in her thirties wearing a structured slate "
            "jacket over a dark knit top"
        ),
        "studio": (
            "a sleek brushed aluminum broadcast desk framed by dark teal acoustic slat walls, "
            "glass partitions, and cool cyan daylight studio lighting"
        ),
    },
    "markets": {
        "name": "Markets Desk Presenter",
        "presenter": (
            "a seasoned financial broadcast presenter in his forties wearing a crisp dark "
            "blazer and open-collar shirt"
        ),
        "studio": (
            "a curved dark oak financial newsroom console with warm brass desk lamps and tall "
            "glass windows overlooking a twilight city skyline"
        ),
    },
    "security": {
        "name": "Security Desk Presenter",
        "presenter": (
            "an authoritative defense and cybersecurity correspondent in her forties wearing a "
            "structured charcoal jacket"
        ),
        "studio": (
            "a matte steel briefing desk set against charcoal concrete walls with a subtle "
            "warm crimson corridor light strip and calm dramatic broadcast lighting"
        ),
    },
    "planet": {
        "name": "Planet Desk Presenter",
        "presenter": (
            "a warm science and climate anchor in his thirties wearing an olive-slate tailored "
            "jacket over a clean light shirt"
        ),
        "studio": (
            "a pale cedar acoustic-rib studio desk beside a sunlit botanical glass atrium with "
            "deep forest green architectural accents and natural skylight"
        ),
    },
}


def anchor_desk_prompt(room: str | None, story_visual_brief: str) -> str:
    """Build a wide, three-quarter live TV studio desk prompt for a visit's opening beat."""
    slug = (room or "desk").strip().lower()
    spec = ROOM_ANCHORS.get(slug, ROOM_ANCHORS["desk"])
    backdrop = " ".join(str(story_visual_brief or "").split()).strip().rstrip(".")
    backdrop_clause = (
        f" Behind the desk, a large seamless recessed studio screen displays a softly lit, "
        f"wordless visual scene of {backdrop}."
        if backdrop
        else ""
    )
    return (
        f"Wide three-quarter live television broadcast studio photograph of {spec['presenter']} "
        f"seated naturally at {spec['studio']}, angled slightly toward the studio camera in a "
        f"calm BBC News editorial framing.{backdrop_clause} "
        "Cinematic 35mm documentary broadcast lighting, natural depth of field, medium-wide shot "
        "(never a tight face close-up). No text, no headlines, no lower-thirds, no logos, no "
        "tickers, no captions, no maps, no overlays, no letters anywhere in the frame."
    )


def anchor_motion_prompt(room: str | None) -> str:
    """Gentle broadcast dolly/pan motion brief for the opening studio desk beat."""
    slug = (room or "desk").strip().lower()
    spec = ROOM_ANCHORS.get(slug, ROOM_ANCHORS["desk"])
    return (
        f"Slow, steady television studio camera glide across {spec['studio']} with the presenter "
        "seated calmly at the desk, subtle ambient light shift, smooth broadcast framing, "
        "no sudden movement, no text or overlays."
    )
