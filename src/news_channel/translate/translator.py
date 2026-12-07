from __future__ import annotations

import json
import logging
import os
from typing import Any

from news_channel.models import BulletinScript

log = logging.getLogger(__name__)


def _mock_translate(script: BulletinScript, target: str) -> BulletinScript:
    data = script.to_json()
    data["language"] = target
    for seg in data["segments"]:
        seg["spoken"] = f"[{target}] {seg['spoken']}"
        seg["caption"] = f"[{target}] {seg['caption']}"
    data["intro"] = f"[{target}] {data['intro']}"
    data["outro"] = f"[{target}] {data['outro']}"
    return BulletinScript.from_json(data)


def translate_bulletin(
    script: BulletinScript,
    target_language: str,
    cfg: dict[str, Any],
) -> BulletinScript:
    if script.language == target_language:
        return script

    script_cfg = cfg.get("script", {})
    llm = script_cfg.get("llm", {})
    api_key = os.environ.get(str(llm.get("api_key_env", "OPENAI_API_KEY")), "")
    if not api_key:
        log.warning("Mock translate %s -> %s", script.language, target_language)
        return _mock_translate(script, target_language)

    try:
        from openai import OpenAI
    except ImportError as exc:
        raise RuntimeError("Install LLM extras: pip install 'alices-news-channel[llm]'") from exc

    client = OpenAI(api_key=api_key, base_url=llm.get("base_url"))
    payload = script.to_json()
    prompt = f"""Rewrite this bulletin as natural {target_language} speech for broadcast.
Not a literal translation — idiomatic anchor copy. Keep JSON schema identical.
Set language to {target_language!r}.

{json.dumps(payload, ensure_ascii=False)}
"""
    response = client.chat.completions.create(
        model=llm.get("model", "gpt-4o-mini"),
        temperature=float(llm.get("temperature", 0.4)),
        response_format={"type": "json_object"},
        messages=[
            {
                "role": "system",
                "content": "You localize TV news scripts. Output JSON only.",
            },
            {"role": "user", "content": prompt},
        ],
    )
    data = json.loads(response.choices[0].message.content or "{}")
    data["language"] = target_language
    translated = BulletinScript.from_json(data)
    by_id = {seg.story_id: seg for seg in script.segments}
    for seg in translated.segments:
        src = by_id.get(seg.story_id)
        if src is None:
            continue
        seg.room_id = src.room_id
        seg.room_name = src.room_name
        seg.anchor = src.anchor
        seg.kind = src.kind
    return translated


def translate_all(
    primary: BulletinScript,
    cfg: dict[str, Any],
) -> dict[str, BulletinScript]:
    languages = cfg.get("translate", {}).get("languages") or [{"code": "en", "primary": True}]
    scripts: dict[str, BulletinScript] = {}
    for entry in languages:
        code = str(entry.get("code", "en"))
        if entry.get("primary"):
            scripts[code] = primary
        else:
            scripts[code] = translate_bulletin(primary, code, cfg)
    return scripts