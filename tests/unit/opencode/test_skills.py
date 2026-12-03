from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from ansina.config.settings import OpencodeSettings, Settings, TelemetrySettings
from ansina.opencode.skills import SkillsSyncResult, skills_target, sync_skills


def _settings(
    tmp_path: Path, *, enabled: bool = True, skills: Path | None = None
) -> Settings:
    opencode = OpencodeSettings(
        enabled=enabled,
        workspace_dir=tmp_path / "workspace",
        skills_dir=skills,
    )
    return Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)


def _skill(source: Path, name: str, body: str = "x") -> Path:
    folder = source / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(body, encoding="utf-8")
    return folder


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "skills-src"
    path.mkdir()
    return path


def test_target_is_the_workspace_opencode_skills_dir(tmp_path: Path) -> None:
    settings = _settings(tmp_path)

    assert (
        skills_target(settings)
        == (tmp_path / "workspace").resolve() / ".opencode" / "skills"
    )


def test_nothing_happens_when_opencode_is_disabled(
    tmp_path: Path, source: Path
) -> None:
    _skill(source, "demo")

    assert sync_skills(_settings(tmp_path, enabled=False, skills=source)) is None
    assert not (tmp_path / "workspace").exists()


def test_nothing_happens_without_a_skills_dir_even_if_the_workspace_has_skills(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    kept = skills_target(settings) / "hand-placed"
    kept.mkdir(parents=True)

    assert sync_skills(settings) is None
    assert kept.is_dir()


def test_a_skill_appears_in_the_workspace_verbatim(
    tmp_path: Path, source: Path, caplog: pytest.LogCaptureFixture
) -> None:
    folder = _skill(source, "demo", "---\nname: demo\n---\n")
    (folder / "scripts").mkdir()
    (folder / "scripts" / "run.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (folder / "scripts" / "run.sh").chmod(0o755)
    settings = _settings(tmp_path, skills=source)

    with caplog.at_level(logging.INFO):
        result = sync_skills(settings)

    target = skills_target(settings)
    assert result == SkillsSyncResult(synced=("demo",), refused=(), removed=())
    assert (target / "demo" / "SKILL.md").read_text(encoding="utf-8") == (
        "---\nname: demo\n---\n"
    )
    assert os.access(target / "demo" / "scripts" / "run.sh", os.X_OK)
    assert any(r.message == "opencode skills synced" for r in caplog.records)


def test_a_top_level_file_is_mirrored_too(tmp_path: Path, source: Path) -> None:
    (source / "README.md").write_text("hi", encoding="utf-8")
    settings = _settings(tmp_path, skills=source)

    sync_skills(settings)

    assert (skills_target(settings) / "README.md").read_text(encoding="utf-8") == "hi"


def test_removing_a_skill_at_the_source_removes_it_from_the_workspace(
    tmp_path: Path, source: Path
) -> None:
    import shutil

    _skill(source, "keep")
    _skill(source, "drop")
    (source / "stale.txt").write_text("x", encoding="utf-8")
    settings = _settings(tmp_path, skills=source)
    sync_skills(settings)
    shutil.rmtree(source / "drop")
    (source / "stale.txt").unlink()

    result = sync_skills(settings)

    target = skills_target(settings)
    assert result is not None
    assert result.removed == ("drop", "stale.txt")
    assert sorted(p.name for p in target.iterdir()) == ["keep"]


def test_a_changed_skill_replaces_the_workspace_copy_without_leftovers(
    tmp_path: Path, source: Path
) -> None:
    folder = _skill(source, "demo", "v1")
    (folder / "old.txt").write_text("old", encoding="utf-8")
    settings = _settings(tmp_path, skills=source)
    sync_skills(settings)
    (folder / "old.txt").unlink()
    (folder / "SKILL.md").write_text("v2", encoding="utf-8")

    sync_skills(settings)

    copied = skills_target(settings) / "demo"
    assert (copied / "SKILL.md").read_text(encoding="utf-8") == "v2"
    assert not (copied / "old.txt").exists()


def test_a_changed_top_level_file_is_replaced(tmp_path: Path, source: Path) -> None:
    (source / "note.txt").write_text("v1", encoding="utf-8")
    settings = _settings(tmp_path, skills=source)
    sync_skills(settings)
    (source / "note.txt").write_text("v2", encoding="utf-8")

    sync_skills(settings)

    assert (skills_target(settings) / "note.txt").read_text(encoding="utf-8") == "v2"


def test_a_symlink_to_a_file_inside_the_source_is_copied_as_content(
    tmp_path: Path, source: Path
) -> None:
    folder = _skill(source, "demo")
    (source / "shared.md").write_text("shared", encoding="utf-8")
    (folder / "shared.md").symlink_to(source / "shared.md")
    settings = _settings(tmp_path, skills=source)

    result = sync_skills(settings)

    copied = skills_target(settings) / "demo" / "shared.md"
    assert result is not None
    assert result.refused == ()
    assert not copied.is_symlink()
    assert copied.read_text(encoding="utf-8") == "shared"


def test_a_symlink_escaping_the_source_refuses_that_skill_only(
    tmp_path: Path, source: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secret = tmp_path / "outside.txt"
    secret.write_text("secret", encoding="utf-8")
    _skill(source, "good")
    bad = _skill(source, "bad")
    (bad / "leak.txt").symlink_to(secret)
    settings = _settings(tmp_path, skills=source)

    with caplog.at_level(logging.ERROR):
        result = sync_skills(settings)

    target = skills_target(settings)
    assert result is not None
    assert result.synced == ("good",)
    assert result.refused == (
        ("bad", "bad/leak.txt is a symlink that escapes the skills folder"),
    )
    assert not (target / "bad").exists()
    assert (target / "good" / "SKILL.md").is_file()
    refusal = next(r for r in caplog.records if r.message == "opencode skill refused")
    assert refusal.__dict__["skill"] == "bad"


def test_a_skill_that_later_gains_an_escaping_symlink_is_removed_from_the_workspace(
    tmp_path: Path, source: Path
) -> None:
    folder = _skill(source, "demo")
    settings = _settings(tmp_path, skills=source)
    sync_skills(settings)
    outside = tmp_path / "outside"
    outside.mkdir()
    (folder / "link").symlink_to(outside)

    result = sync_skills(settings)

    assert result is not None
    assert result.removed == ("demo",)
    assert not (skills_target(settings) / "demo").exists()


def test_a_symlink_to_a_directory_even_inside_the_source_is_refused(
    tmp_path: Path, source: Path
) -> None:
    folder = _skill(source, "demo")
    (folder / "loop").symlink_to(source)
    other = _skill(source, "other")
    (other / "alias").symlink_to(folder)
    settings = _settings(tmp_path, skills=source)

    result = sync_skills(settings)

    assert result is not None
    assert result.synced == ()
    assert [name for name, _ in result.refused] == ["demo", "other"]
    assert "symlink to something other than a file" in result.refused[0][1]


def test_a_broken_or_looping_symlink_is_refused(tmp_path: Path, source: Path) -> None:
    broken = _skill(source, "broken")
    (broken / "dangling").symlink_to(source / "missing")
    looping = _skill(source, "looping")
    (looping / "a").symlink_to(looping / "b")
    (looping / "b").symlink_to(looping / "a")
    settings = _settings(tmp_path, skills=source)

    result = sync_skills(settings)

    assert result is not None
    assert result.synced == ()
    assert all("broken or looping symlink" in why for _, why in result.refused)


def test_a_fifo_is_refused(tmp_path: Path, source: Path) -> None:
    folder = _skill(source, "demo")
    os.mkfifo(folder / "pipe")
    settings = _settings(tmp_path, skills=source)

    result = sync_skills(settings)

    assert result is not None
    assert result.refused == (("demo", "demo/pipe is not a regular file or directory"),)


def test_a_missing_source_is_logged_and_leaves_the_workspace_alone(
    tmp_path: Path, source: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import shutil

    _skill(source, "demo")
    settings = _settings(tmp_path, skills=source)
    sync_skills(settings)
    shutil.rmtree(source)

    with caplog.at_level(logging.ERROR):
        result = sync_skills(settings)

    assert result is None
    assert (skills_target(settings) / "demo" / "SKILL.md").is_file()
    assert any("not a directory" in r.message for r in caplog.records)


def test_a_symlink_planted_at_the_target_is_replaced_not_followed(
    tmp_path: Path, source: Path
) -> None:
    _skill(source, "demo")
    settings = _settings(tmp_path, skills=source)
    victim = tmp_path / "victim"
    (victim / "precious").mkdir(parents=True)
    workspace = settings.opencode.workspace_dir
    workspace.mkdir()
    (workspace / ".opencode").symlink_to(victim)

    sync_skills(settings)

    assert (victim / "precious").is_dir()
    assert not (workspace / ".opencode").is_symlink()
    assert (skills_target(settings) / "demo" / "SKILL.md").is_file()


def test_a_symlinked_skills_target_dir_is_replaced_not_followed(
    tmp_path: Path, source: Path
) -> None:
    _skill(source, "demo")
    settings = _settings(tmp_path, skills=source)
    victim = tmp_path / "victim"
    (victim / "precious").mkdir(parents=True)
    target = skills_target(settings)
    target.parent.mkdir(parents=True)
    target.symlink_to(victim)

    sync_skills(settings)

    assert (victim / "precious").is_dir()
    assert not target.is_symlink()
    assert (target / "demo" / "SKILL.md").is_file()


def test_a_planted_symlink_in_the_workspace_copy_is_unlinked_not_followed(
    tmp_path: Path, source: Path
) -> None:
    _skill(source, "demo")
    settings = _settings(tmp_path, skills=source)
    victim = tmp_path / "victim"
    (victim / "precious").mkdir(parents=True)
    target = skills_target(settings)
    target.mkdir(parents=True)
    (target / "demo").symlink_to(victim)
    (target / "extra").symlink_to(victim)

    sync_skills(settings)

    assert (victim / "precious").is_dir()
    assert not (target / "demo").is_symlink()
    assert not (target / "extra").exists()
