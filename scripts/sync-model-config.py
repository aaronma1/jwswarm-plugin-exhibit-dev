#!/usr/bin/env python3
"""Copy the model configuration of an installed JiuwenSwarm into a dev data root.

`just dev` runs this so the cached dev instance (`.cache/data`) talks to the same
models as the app you use day to day, without sharing the rest of its state.

Usage: sync-model-config.py SRC_DATA_ROOT DST_DATA_ROOT

Two things are carried over, and nothing else:

  config/.env         model/provider keys only (API_BASE, MODEL_NAME, OPENROUTER_API_KEY,
                      EMBED_*, AUDIO_*/VIDEO_*/VISION_* ..., see WANTED below). Ports,
                      paths, search tokens and other runtime settings stay local.
  config/config.yaml  the top-level `models:` and `endpoint_profile_overrides:` blocks,
                      spliced in as text so the dev file keeps its own template comments
                      and everything outside those blocks is untouched.

Both files are only rewritten when their content actually changes, and a missing
source is not an error: the dev instance simply keeps its template config.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

# Top-level YAML keys swapped from the source config.
YAML_SECTIONS = ("models", "endpoint_profile_overrides")

# `.env` keys that describe a model endpoint, by prefix, name or suffix.
WANTED_PREFIXES = (
    "MODEL_", "API_", "ENDPOINT_", "EMBED_", "ASR_", "TTS_", "AUDIO_",
    "VIDEO_", "VISUAL_GEN_", "IMAGE_", "VISION_", "DUPLEX_", "JOYAI_",
)
WANTED_NAMES = {
    "OPENROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
    "CUSTOM_HEADERS", "CUSTOM_HEADER",
}
WANTED_SUFFIXES = (
    "_API_BASE", "_API_KEY", "_MODEL", "_MODEL_NAME", "_PROVIDER",
    "_PROTOCOL", "_PLAN", "_VENDOR_KEY", "_ENDPOINT_PROFILE",
    "_CONTEXT_WINDOW_TOKENS",
)

ENV_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")

# Template filler from an untouched install ("your-model-name", "sk-xxxx", ...):
# copying it would replace a working default with a placeholder.
PLACEHOLDER = re.compile(r"^(?:sk-[xX]+|[xX]{4,}|your[-_].*|<.*>|)$", re.IGNORECASE)

YAML_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(\s|$)")


def wanted_env_key(key: str) -> bool:
    if key in WANTED_NAMES or key.startswith(WANTED_PREFIXES):
        return True
    if any(key.endswith(suffix) for suffix in WANTED_SUFFIXES):
        return True
    return False


def is_placeholder(value: str) -> bool:
    plain = value.strip().strip("'\"").strip()
    return bool(PLACEHOLDER.fullmatch(plain)) or "example.com" in plain.lower()


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = ENV_LINE.match(line)
        if match:
            values[match.group(1)] = match.group(2)
    return values


def merge_env(src: Path, dst: Path) -> int:
    """Overlay the source's model keys onto the dev .env, keeping its layout."""
    src_values = {k: v for k, v in read_env(src).items() if wanted_env_key(k)}
    lines = dst.read_text(encoding="utf-8").splitlines(keepends=True)
    changed = 0
    for index, line in enumerate(lines):
        match = ENV_LINE.match(line)
        if not match:
            continue
        key = match.group(1)
        if key not in src_values or not wanted_env_key(key):
            continue
        value = src_values[key]
        # An untouched install holds placeholders: keep the template default.
        if is_placeholder(value):
            continue
        newline = f"{key}={value}"
        if line.rstrip("\r\n") != newline:
            lines[index] = newline + line[len(line.rstrip("\r\n")):]
            changed += 1
    if changed:
        dst.write_text("".join(lines), encoding="utf-8")
    return changed


def section_spans(lines: list[str]) -> dict[str, tuple[int, int]]:
    """Map each top-level key to its (start, end) line range, end exclusive.

    A run of blank lines or column-0 comments after a block introduces the next
    key, so it is trimmed off the end of the preceding block.
    """
    starts = [(m.group(1), i) for i, line in enumerate(lines) if (m := YAML_KEY.match(line))]
    spans: dict[str, tuple[int, int]] = {}
    for position, (key, start) in enumerate(starts):
        end = starts[position + 1][1] if position + 1 < len(starts) else len(lines)
        while end > start + 1:
            tail = lines[end - 1]
            if tail.strip() and not tail.startswith("#"):
                break
            end -= 1
        spans.setdefault(key, (start, end))
    return spans


def merge_config(src: Path, dst: Path) -> tuple[int, int]:
    """Splice the source's model sections into the dev config.yaml."""
    src_lines = src.read_text(encoding="utf-8").splitlines(keepends=True)
    dst_lines = dst.read_text(encoding="utf-8").splitlines(keepends=True)
    src_spans = section_spans(src_lines)
    dst_spans = section_spans(dst_lines)

    edits = []
    for key in YAML_SECTIONS:
        if key not in src_spans or key not in dst_spans:
            continue
        s_start, s_end = src_spans[key]
        block = src_lines[s_start:s_end]
        # "models:" alone carries no entries; leave the dev template in place.
        if len(block) < 2:
            continue
        d_start, d_end = dst_spans[key]
        edits.append((d_start, d_end, block))

    entries = 0
    for _, _, block in edits:
        entries = max(entries, sum(1 for line in block if re.match(r"^\s*-\s+(model_id|alias):", line)))

    # Back to front so earlier line numbers stay valid.
    changed = 0
    for start, end, block in sorted(edits, key=lambda e: e[0], reverse=True):
        if dst_lines[start:end] != block:
            dst_lines[start:end] = block
            changed += 1
    if changed:
        dst.write_text("".join(dst_lines), encoding="utf-8")
    return changed, entries


def locate(root: Path) -> Path | None:
    """Return the config dir of a data root (current layout, then legacy)."""
    for candidate in (root / "config", root / "infra" / "config"):
        if (candidate / "config.yaml").exists() or (candidate / ".env").exists():
            return candidate
    return None


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: sync-model-config.py SRC_DATA_ROOT DST_DATA_ROOT", file=sys.stderr)
        return 2
    src_root, dst_root = Path(argv[1]).expanduser(), Path(argv[2]).expanduser()
    if not src_root.exists():
        print(f"models: no app data root at {src_root}, keeping the template config")
        return 0
    src, dst = locate(src_root), locate(dst_root)
    if src is None:
        print(f"models: no model config in {src_root}, keeping the template config")
        return 0
    if dst is None:
        print(f"models: {dst_root} is not initialized yet, skipped", file=sys.stderr)
        return 0
    if src.resolve() == dst.resolve():
        return 0

    env_keys = 0
    if (src / ".env").exists() and (dst / ".env").exists():
        try:
            env_keys = merge_env(src / ".env", dst / ".env")
        except OSError as exc:
            print(f"models: cannot merge {src / '.env'}: {exc}", file=sys.stderr)

    yaml_parts, models = 0, 0
    if (src / "config.yaml").exists() and (dst / "config.yaml").exists():
        try:
            yaml_parts, models = merge_config(src / "config.yaml", dst / "config.yaml")
        except OSError as exc:
            print(f"models: cannot merge {src / 'config.yaml'}: {exc}", file=sys.stderr)

    if env_keys or yaml_parts:
        detail = f"{models} model entries" if models else "no model entries"
        print(f"models: {src} -> {dst} ({detail}, {env_keys} env keys)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
