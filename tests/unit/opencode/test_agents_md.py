from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path

import pytest

from ansina.config.settings import OpencodeSettings, Settings, TelemetrySettings
from ansina.opencode.agents_md import agents_md_target, sync_agents_md


def _settings(
    tmp_path: Path, *, enabled: bool = True, source: Path | None = None
) -> Settings:
    opencode = OpencodeSettings(
        enabled=enabled,
        workspace_dir=tmp_path / "workspace",
        agents_md_path=source,
    )
    return Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "rules" / "opencode-agents.md"
    path.parent.mkdir()
    path.write_bytes(b"# Rules\n\nBranch, commit, push.\n")
    return path


def test_target_is_the_workspace_agents_md(tmp_path: Path) -> None:
    assert (
        agents_md_target(_settings(tmp_path))
        == (tmp_path / "workspace").resolve() / "AGENTS.md"
    )


def test_nothing_happens_when_opencode_is_disabled(
    tmp_path: Path, source: Path
) -> None:
    assert sync_agents_md(_settings(tmp_path, enabled=False, source=source)) is None
    assert not (tmp_path / "workspace").exists()


def test_nothing_happens_without_a_path_even_if_the_workspace_has_a_file(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    target = agents_md_target(settings)
    target.parent.mkdir(parents=True)
    target.write_text("hand placed", encoding="utf-8")

    assert sync_agents_md(settings) is None
    assert target.read_text(encoding="utf-8") == "hand placed"


def test_the_file_is_copied_verbatim_and_its_hash_is_logged(
    tmp_path: Path, source: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _settings(tmp_path, source=source)
    content = source.read_bytes()

    with caplog.at_level(logging.INFO):
        digest = sync_agents_md(settings)

    assert agents_md_target(settings).read_bytes() == content
    assert digest == hashlib.sha256(content).hexdigest()
    logged = [
        r for r in caplog.records if r.message == "opencode AGENTS.md provisioned"
    ]
    assert len(logged) == 1
    assert logged[0].sha256 == digest  # type: ignore[attr-defined]
    assert logged[0].bytes == len(content)  # type: ignore[attr-defined]


def test_non_utf8_bytes_are_copied_untouched(tmp_path: Path, source: Path) -> None:
    source.write_bytes(b"\xff\xfe binary \x00 tail")
    settings = _settings(tmp_path, source=source)

    sync_agents_md(settings)

    assert agents_md_target(settings).read_bytes() == b"\xff\xfe binary \x00 tail"


def test_editing_the_source_and_syncing_again_updates_the_file_and_the_hash(
    tmp_path: Path, source: Path
) -> None:
    settings = _settings(tmp_path, source=source)
    first = sync_agents_md(settings)

    source.write_text("# Rules v2\n", encoding="utf-8")
    second = sync_agents_md(settings)

    assert agents_md_target(settings).read_text(encoding="utf-8") == "# Rules v2\n"
    assert second == hashlib.sha256(b"# Rules v2\n").hexdigest()
    assert first != second


def test_a_planted_symlink_at_the_target_is_replaced_not_written_through(
    tmp_path: Path, source: Path
) -> None:
    settings = _settings(tmp_path, source=source)
    target = agents_md_target(settings)
    target.parent.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched", encoding="utf-8")
    target.symlink_to(outside)

    sync_agents_md(settings)

    assert not target.is_symlink()
    assert target.read_bytes() == source.read_bytes()
    assert outside.read_text(encoding="utf-8") == "untouched"


def test_a_directory_planted_at_the_target_is_replaced(
    tmp_path: Path, source: Path
) -> None:
    settings = _settings(tmp_path, source=source)
    target = agents_md_target(settings)
    (target / "nested").mkdir(parents=True)

    sync_agents_md(settings)

    assert target.is_file()
    assert target.read_bytes() == source.read_bytes()


def test_no_temp_file_is_left_behind(tmp_path: Path, source: Path) -> None:
    settings = _settings(tmp_path, source=source)

    sync_agents_md(settings)

    assert [p.name for p in agents_md_target(settings).parent.iterdir()] == [
        "AGENTS.md"
    ]


def test_a_vanished_source_is_logged_and_the_workspace_is_left_alone(
    tmp_path: Path, source: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _settings(tmp_path, source=source)
    sync_agents_md(settings)
    source.unlink()

    with caplog.at_level(logging.ERROR):
        result = sync_agents_md(settings)

    assert result is None
    assert (
        agents_md_target(settings).read_bytes() == b"# Rules\n\nBranch, commit, push.\n"
    )
    assert any("not provisioned" in r.message for r in caplog.records)


def test_a_failed_write_cleans_up_its_temp_file_and_raises(
    tmp_path: Path, source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, source=source)

    def boom(_src: object, _dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)

    with pytest.raises(OSError, match="disk full"):
        sync_agents_md(settings)

    assert list((tmp_path / "workspace").iterdir()) == []
