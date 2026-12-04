"""`[opencode] agents_md_path` passthrough: provision OpenCode's *own* AGENTS.md
into the workspace. See issue #94.

OpenCode loads `<workspace>/AGENTS.md` as project rules. It is deliberately a
different document from Ansina's own AGENTS.md: it lets the agent branch, commit,
push and open PRs on the repos it works on, while Ansina's own repo stays
human-only and is never reachable by it. The operator maintains that file **outside**
the workspace and the ansina checkout (the settings validator enforces both) and
`sync_agents_md` copies it, byte for byte, to `<workspace>/AGENTS.md` once per
Ansina start, before the supervised server first spawns (`OpencodeServer.start`),
so editing the source means restarting Ansina. The SHA-256 of what was written is
logged, so which version a run saw can be told afterwards.

There is no content logic here (and nothing Multica-specific): the file is the
operator's. Per-repo AGENTS.md files inside the clones are the agent's own business.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from pathlib import Path

from ansina.config.settings import Settings
from ansina.logging import get_logger

logger = get_logger(__name__)

_AGENTS_MD_NAME = "AGENTS.md"


def agents_md_target(settings: Settings) -> Path:
    """Where OpenCode looks for project rules: `<workspace>/AGENTS.md`."""
    return settings.opencode.workspace_dir / _AGENTS_MD_NAME


def _write_atomically(target: Path, content: bytes) -> None:
    """Replaces `target` with `content` without ever following a link at it.

    The workspace is writable by the child's tools, so a symlink (or a directory)
    planted at `AGENTS.md` must not redirect the write outside the workspace. The
    content goes to an exclusively-created temp file beside the target and is
    `os.replace`d over it, which swaps the directory entry itself — a symlink there
    is replaced, never written through.
    """
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)
    descriptor, temp_name = tempfile.mkstemp(
        dir=target.parent, prefix=".AGENTS.md.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
        os.replace(temp_name, target)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def sync_agents_md(settings: Settings) -> str | None:
    """Copy `agents_md_path` to `<workspace>/AGENTS.md`; returns the SHA-256 hex of
    the content written. `None` (and nothing touched) when `[opencode]` is off or
    `agents_md_path` is unset. If the source has vanished or cannot be read it is
    logged and the workspace is left as it is: an absent source is not an
    instruction to delete the rules the agent is working under.
    """
    opencode = settings.opencode
    source = opencode.agents_md_path
    if not opencode.enabled or source is None:
        return None
    try:
        content = source.read_bytes()
    except OSError as error:
        logger.error(
            "opencode AGENTS.md not provisioned: agents_md_path is not readable",
            extra={"agents_md_path": str(source), "error": str(error)},
        )
        return None

    target = agents_md_target(settings)
    target.parent.mkdir(parents=True, exist_ok=True)
    _write_atomically(target, content)

    digest = hashlib.sha256(content).hexdigest()
    logger.info(
        "opencode AGENTS.md provisioned",
        extra={
            "agents_md_path": str(source),
            "target": str(target),
            "sha256": digest,
            "bytes": len(content),
        },
    )
    return digest
