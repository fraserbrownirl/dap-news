from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml

_ENV_PATTERN = re.compile(r"\$\{([^}:]+)(?::-([^}]*))?\}")


def _expand_env(value: str) -> str:
    def repl(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        return os.environ.get(name, default if default is not None else "")

    return _ENV_PATTERN.sub(repl, value)


def _expand_tree(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _expand_tree(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_expand_tree(v) for v in node]
    if isinstance(node, str):
        return _expand_env(node)
    return node


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    cfg_path = Path(path or os.environ.get("NEWS_CHANNEL_CONFIG", "config.yaml"))
    if not cfg_path.is_file():
        raise FileNotFoundError(f"Config not found: {cfg_path}")
    with cfg_path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return _expand_tree(data)


def project_paths(cfg: dict[str, Any], root: Path | None = None) -> dict[str, Path]:
    base = root or Path.cwd()
    paths = cfg.get("paths", {})
    return {
        "work": base / paths.get("work_dir", "output/work"),
        "bulletins": base / paths.get("bulletins_dir", "output/bulletins"),
        "logs": base / paths.get("logs_dir", "output/logs"),
        "current": base / cfg.get("stream", {}).get("bulletin_current_dir", "output/current"),
        "hls": base / cfg.get("stream", {}).get("output_dir", "output/hls"),
        "clips": base / cfg.get("clips", {}).get("output_dir", "output/clips"),
        "seen": base / cfg.get("ingest", {}).get("seen_store_path", "data/seen_stories.json"),
    }


def ensure_dirs(*dirs: Path) -> None:
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)