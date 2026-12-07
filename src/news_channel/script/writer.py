from __future__ import annotations

import json
import logging
import os
from typing import Any

from news_channel.models import BulletinScript, PulseStory, ScriptSegment

log = logging.getLogger(__name__)

SYSTEM = """You write spoken news bulletins for a 24/7 AI anchor channel.
Return ONLY valid JSON matching the schema. Do not copy source text verbatim.
Name the outlet/source for each story. About 30 seconds of speech per story (~70-90 words)."""

USER_TEMPLATE = """Write a ~{duration}s bulletin in {language} using these stories.

Schema:
{{
  "language": "{language}",
  "intro": "string",
  "outro": "string",
  "segments": [
    {{
      "story_id": "...",
      "headline": "short on-screen headline",
      "spoken": "2-3 factual sentences for voice",
      "caption": "one line lower-third",
      "source": "outlet name"
    }}
  ]
}}

Stories (JSON):
{stories}
"""


def _story_payload(stories: list[PulseStory]) -> str:
    rows = [
        {
            "id": s.id,
            "headline": s.headline,
            "summary": s.summary,
            "source_name": s.source_name,
            "source_url": s.source_url,
            "topics": s.topics,
        }
        for s in stories
    ]
    return json.dumps(rows, indent=2)


def _mock_script(stories: list[PulseStory], language: str) -> BulletinScript:
    segments = [
        ScriptSegment(
            story_id=s.id,
            headline=s.headline[:120],
            spoken=(
                f"{s.headline}. {s.summary or 'Reports continue to develop.'} "
                f"According to {s.source_name}."
            ),
            caption=s.headline[:80],
            source=s.source_name,
        )
        for s in stories
    ]
    return BulletinScript(
        language=language,
        intro="This is Alice's News. Here are the stories we're following this hour.",
        outro="That's the hour in brief. We'll be back at the top of the next hour.",
        segments=segments,
    )


def write_bulletin_script(
    stories: list[PulseStory],
    cfg: dict[str, Any],
    *,
    language: str = "en",
) -> BulletinScript:
    script_cfg = cfg.get("script", {})
    llm = script_cfg.get("llm", {})
    api_key = os.environ.get(str(llm.get("api_key_env", "OPENAI_API_KEY")), "")
    if not api_key or not stories:
        log.warning("Using mock bulletin script (missing API key or stories)")
        return _mock_script(stories, language)

    try:
        from openai import OpenAI
    except ImportError as exc:
        raise RuntimeError("Install LLM extras: pip install 'alices-news-channel[llm]'") from exc

    duration = int(script_cfg.get("target_duration_sec", 240))
    client = OpenAI(api_key=api_key, base_url=llm.get("base_url"))
    user = USER_TEMPLATE.format(
        duration=duration,
        language=language,
        stories=_story_payload(stories),
    )
    response = client.chat.completions.create(
        model=llm.get("model", "gpt-4o-mini"),
        temperature=float(llm.get("temperature", 0.4)),
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": user},
        ],
    )
    content = response.choices[0].message.content or "{}"
    data = json.loads(content)
    data["language"] = language
    return BulletinScript.from_json(data)