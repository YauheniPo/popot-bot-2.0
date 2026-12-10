#!/usr/bin/env python3
"""Apply a small, version-checked reliability fix to Hermes Edge TTS.

The upstream tool treats a transient Edge ``NoAudioReceived`` response as a
final failure. This helper retries that exact exception twice and leaves every
other provider and exception unchanged. It is safe to run on every deploy.
"""

from __future__ import annotations

import os
from pathlib import Path
import stat
import sys


DEFAULT_TARGET = "/opt/hermes/tools/tts_tool.py"
MARKER = "# Local Hermes: retry transient Edge NoAudioReceived failures"
OLD = """    communicate = _edge_tts.Communicate(text, **kwargs)\n    await communicate.save(output_path)\n    return output_path\n"""
NEW = f'''    {MARKER}
    # Edge occasionally closes a valid synthesis stream without audio. A new
    # Communicate instance is required for each retry; retry no other errors.
    for attempt in range(3):
        try:
            communicate = _edge_tts.Communicate(text, **kwargs)
            await communicate.save(output_path)
            return output_path
        except Exception as exc:
            if exc.__class__.__name__ != "NoAudioReceived" or attempt == 2:
                raise
            try:
                Path(output_path).unlink(missing_ok=True)
            except OSError:
                pass
            logger.warning(
                "Edge TTS returned no audio; retrying synthesis (%d/3)",
                attempt + 2,
            )
            await asyncio.sleep(float(attempt + 1))
'''

# Newer Hermes delegates the provider implementation to a sibling module.
# Wrap only its Edge entry point in the same trusted tts_tool.py target; all
# provider configuration and the other providers still belong to upstream.
SPLIT_OLD = '''from tools.tts_tool_providers import (
    _generate_edge_tts, _generate_elevenlabs, _generate_gemini_tts, _generate_minimax_tts,
    _generate_mistral_tts, _generate_xai_tts, _resolve_minimax_tts_runtime)
'''
SPLIT_NEW = f'''from tools.tts_tool_providers import (
    _generate_edge_tts as _upstream_generate_edge_tts,
    _generate_elevenlabs, _generate_gemini_tts, _generate_minimax_tts,
    _generate_mistral_tts, _generate_xai_tts, _resolve_minimax_tts_runtime)


async def _generate_edge_tts(text, output_path, tts_config):
    {MARKER}
    for attempt in range(3):
        try:
            return await _upstream_generate_edge_tts(text, output_path, tts_config)
        except Exception as exc:
            if exc.__class__.__name__ != "NoAudioReceived" or attempt == 2:
                raise
            try:
                Path(output_path).unlink(missing_ok=True)
            except OSError:
                pass
            logger.warning("Edge TTS returned no audio; retrying synthesis (%d/3)", attempt + 2)
            await asyncio.sleep(float(attempt + 1))


'''
SYNTHESIS_OLD = SPLIT_OLD.replace("tools.tts_tool_providers", "speech.synthesis.providers")
SYNTHESIS_NEW = SPLIT_NEW.replace("tools.tts_tool_providers", "speech.synthesis.providers")
PATCHES = ((SYNTHESIS_OLD, SYNTHESIS_NEW), (SPLIT_OLD, SPLIT_NEW), (OLD, NEW))


def retire_patch(original: str, current: str) -> str:
    """Reverse only an exact managed wrapper whose original anchor is still known."""
    for old, new in PATCHES:
        if original.count(old) == 1 and current.count(new) == 1:
            return current.replace(new, old, 1)
    return current


def _trusted_roots() -> list[Path]:
    # The two roots hermes/ansible/tasks/services.yml's "find" task searches
    # for tts_tool.py: HERMES_HOME (or its ~/.hermes fallback) and the
    # Hermes user's own ~/.local. That ansible task already restricts
    # discovery to files literally named tts_tool.py under these roots; this
    # is defense in depth, not the primary narrowing.
    hermes_home = os.environ.get("HERMES_HOME", "").strip()
    home = os.environ.get("HOME", "").strip()
    home_path = Path(home).expanduser() if home else Path.home()
    return [
        (Path(hermes_home).expanduser() if hermes_home else home_path / ".hermes").resolve(),
        (home_path / ".local").resolve(),
    ]


def patch_target(target: Path) -> str:
    # Do not reopen the pathname after reading: a swapped symlink must not
    # redirect the write. Reject hardlinks so another pathname is not modified.
    descriptor = os.open(target, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "r+", encoding="utf-8") as handle:
        metadata = os.fstat(handle.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise ValueError("TTS target must be a regular file with no hardlinks")
        source = handle.read()
        if MARKER in source:
            return "Edge TTS transient retry already installed"
        for old, new in PATCHES:
            if old in source:
                break
        else:
            return "Edge TTS retry skipped: upstream implementation changed"
        handle.seek(0)
        handle.write(source.replace(old, new, 1))
        handle.truncate()
    return "installed Edge TTS transient retry"


def main() -> int:
    target_arg = sys.argv[1] if len(sys.argv) == 2 else None
    if len(sys.argv) > 2:
        print(f"Usage: {Path(sys.argv[0]).name} [PATH_TO_TTS_TOOL]", file=sys.stderr)
        return 2
    target = Path(target_arg or os.environ.get("HERMES_TTS_TOOL_PATH", DEFAULT_TARGET)).expanduser()
    if target.is_symlink():
        print("[hermes] Edge TTS retry refused: target must not be a symlink", file=sys.stderr)
        return 2
    # Resolve only the parent: preserve the leaf for O_NOFOLLOW in patch_target,
    # including a symlink substituted after the preliminary check above.
    target = target.parent.resolve() / target.name
    # Do not follow a symlink at the default path to whitelist its destination.
    expected_target = Path(DEFAULT_TARGET)
    trusted = target == expected_target or (
        target.name == expected_target.name
        and any(target.is_relative_to(root) for root in _trusted_roots())
    )
    if not trusted:
        print(
            f"[hermes] Edge TTS retry refused: {target} is not a trusted tts_tool.py location",
            file=sys.stderr,
        )
        return 2

    if not target.is_file():
        print(f"[hermes] Edge TTS retry skipped: {target} is missing", file=sys.stderr)
        return 0

    try:
        result = patch_target(target)
    except (OSError, ValueError) as error:
        print(f"[hermes] Edge TTS retry refused: {error}", file=sys.stderr)
        return 2
    print(f"[hermes] {result}")
    return 0



if __name__ == "__main__":
    raise SystemExit(main())
