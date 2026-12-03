"""`[opencode] skills_dir` passthrough: mirror an operator-owned folder of OpenCode
skills into the workspace. See issue #91.

The isolated `HOME` (`ansina.opencode.env`) deliberately hides the operator's own
`~/.config/opencode`, so a skill installed there never reaches an Ansina-started
run. Instead the operator keeps skills in a folder **outside** the workspace and the
ansina checkout (the settings validator enforces both) and `sync_skills` copies it,
verbatim and one-way, into `<workspace>/.opencode/skills/` — a skill removed at the
source is removed in the workspace. There is no skill-specific (or Multica-specific)
logic: a skill's own commands get what they need from the child's environment
(`inherit_env_names`, the bash profile), not from here.

Symlinks are the one thing not copied verbatim. A symlink to a regular file *inside*
the source is copied as that file's content; anything else — a link that escapes the
source, a link to a directory (which could loop), a broken or looping link, a FIFO or
socket — gets the **whole skill** refused (not synced, and removed from the workspace
if an earlier start put it there), so the child never reads outside the folder the
operator named. The other skills still sync.

Runs once per Ansina start, before the supervised server first spawns
(`OpencodeServer.start`), so changing a skill means restarting Ansina.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from ansina.config.settings import Settings
from ansina.logging import get_logger

logger = get_logger(__name__)

_OPENCODE_DIR_NAME = ".opencode"
_SKILLS_DIR_NAME = "skills"


def skills_target(settings: Settings) -> Path:
    """Where OpenCode looks for project skills: `<workspace>/.opencode/skills`."""
    return settings.opencode.workspace_dir / _OPENCODE_DIR_NAME / _SKILLS_DIR_NAME


@dataclass(frozen=True, slots=True)
class SkillsSyncResult:
    """What one sync did, by top-level entry name (one per skill folder)."""

    synced: tuple[str, ...]
    refused: tuple[tuple[str, str], ...]  # (name, reason)
    removed: tuple[str, ...]


def _paths_under(entry: Path) -> Iterator[Path]:
    """`entry`, then (when it is a real directory) everything below it. Never
    descends into a symlinked directory — it is yielded, and judged, as a link.
    """
    yield entry
    if entry.is_dir() and not entry.is_symlink():
        for dirpath, dirnames, filenames in os.walk(entry):
            for name in (*dirnames, *filenames):
                yield Path(dirpath) / name


def _problem_with(path: Path, source: Path) -> str | None:
    name = path.relative_to(source)
    if path.is_symlink():
        try:
            target = path.resolve(strict=True)
        except OSError, RuntimeError:
            return f"{name} is a broken or looping symlink"
        if not target.is_relative_to(source):
            return f"{name} is a symlink that escapes the skills folder"
        if not target.is_file():
            return f"{name} is a symlink to something other than a file"
        return None
    if not (path.is_file() or path.is_dir()):
        return f"{name} is not a regular file or directory"
    return None


def _first_problem(entry: Path, source: Path) -> str | None:
    for path in _paths_under(entry):
        problem = _problem_with(path, source)
        if problem is not None:
            return problem
    return None


def _remove(path: Path) -> None:
    """Removes a file, a symlink (never followed), or a directory tree."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _ensure_target(target: Path) -> None:
    """Creates `target`, replacing a symlink at either `.opencode` or `skills` first:
    the workspace is writable by the child's tools, and a planted link there would
    otherwise redirect the removal and copy below outside the workspace.
    """
    for directory in (target.parent, target):
        if directory.is_symlink():
            directory.unlink()
    target.mkdir(parents=True, exist_ok=True)


def sync_skills(settings: Settings) -> SkillsSyncResult | None:
    """Mirror `skills_dir` into the workspace. `None` (and nothing touched) when
    `[opencode]` is off or `skills_dir` is unset. If the source has vanished (an
    unmounted volume, a deleted folder) it is logged and the workspace is left as it
    is: an absent source is not an instruction to delete every skill.
    """
    opencode = settings.opencode
    if not opencode.enabled or opencode.skills_dir is None:
        return None
    source = opencode.skills_dir
    if not source.is_dir():
        logger.error(
            "opencode skills not synced: skills_dir is not a directory",
            extra={"skills_dir": str(source)},
        )
        return None

    target = skills_target(settings)
    _ensure_target(target)

    synced: list[str] = []
    refused: list[tuple[str, str]] = []
    for entry in sorted(source.iterdir()):
        problem = _first_problem(entry, source)
        if problem is None:
            synced.append(entry.name)
        else:
            refused.append((entry.name, problem))
            logger.error(
                "opencode skill refused",
                extra={"skill": entry.name, "reason": problem},
            )

    removed = sorted(
        stale.name for stale in target.iterdir() if stale.name not in synced
    )
    for name in removed:
        _remove(target / name)
    for name in synced:
        destination = target / name
        if destination.exists() or destination.is_symlink():
            _remove(destination)
        entry = source / name
        if entry.is_dir() and not entry.is_symlink():
            shutil.copytree(entry, destination, symlinks=False)
        else:
            shutil.copy2(entry, destination)

    logger.info(
        "opencode skills synced",
        extra={
            "synced": len(synced),
            "refused": len(refused),
            "removed": len(removed),
        },
    )
    return SkillsSyncResult(
        synced=tuple(synced), refused=tuple(refused), removed=tuple(removed)
    )
