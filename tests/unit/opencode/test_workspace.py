from __future__ import annotations

import logging
from pathlib import Path

import pytest

from ansina.config.settings import OpencodeSettings, Settings, TelemetrySettings
from ansina.opencode import workspace as workspace_module
from ansina.opencode.workspace import (
    ensure_workspace,
    isolated_home,
    provision_workspace,
)


def _settings(
    tmp_path: Path, *, enabled: bool = True, isolate_home: bool = True
) -> Settings:
    """Both `telemetry`/`opencode` are passed as complete, already-constructed
    model instances — the same `Settings(telemetry=..., dev=...)` shape
    `tests/unit/dev/test_vector.py` already establishes for this category of
    module. Passing a fully-built nested model (not a plain dict) insulates it
    from this host's own real `ansina.toml`/`ANSINA_*` env vars entirely, with
    no need for the `clean_env`/`tmp_cwd` fixtures `tests/unit/config/
    test_settings.py` uses to test `load_settings()`'s layering itself — a
    different concern this module never exercises.
    """
    opencode = OpencodeSettings(
        enabled=enabled,
        workspace_dir=tmp_path / "workspace",
        isolate_home=isolate_home,
    )
    return Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)


def test_ensure_workspace_returns_none_and_creates_nothing_when_disabled(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, enabled=False)

    result = ensure_workspace(settings)

    assert result is None
    assert not (tmp_path / "workspace").exists()


def test_ensure_workspace_creates_the_workspace_and_isolated_home(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, enabled=True, isolate_home=True)

    result = ensure_workspace(settings)

    assert result == (tmp_path / "workspace").resolve()
    assert result.is_dir()
    assert isolated_home(settings).is_dir()
    assert isolated_home(settings) == (tmp_path / "workspace").resolve() / ".home"


def test_ensure_workspace_skips_isolated_home_when_disabled(tmp_path: Path) -> None:
    settings = _settings(tmp_path, enabled=True, isolate_home=False)

    result = ensure_workspace(settings)

    assert result is not None
    assert result.is_dir()
    assert not isolated_home(settings).exists()


def test_ensure_workspace_is_idempotent(tmp_path: Path) -> None:
    settings = _settings(tmp_path, enabled=True, isolate_home=True)

    first = ensure_workspace(settings)
    second = ensure_workspace(settings)

    assert first == second
    assert first is not None
    assert first.is_dir()


def test_provision_workspace_runs_both_passthroughs(tmp_path: Path) -> None:
    source = tmp_path / "rules.md"
    source.write_text("rules", encoding="utf-8")
    skills = tmp_path / "skills-src"
    (skills / "demo").mkdir(parents=True)
    (skills / "demo" / "SKILL.md").write_text("skill", encoding="utf-8")
    opencode = OpencodeSettings(
        enabled=True,
        workspace_dir=tmp_path / "workspace",
        agents_md_path=source,
        skills_dir=skills,
    )
    settings = Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)

    provision_workspace(settings)

    workspace = tmp_path / "workspace"
    assert (workspace / "AGENTS.md").read_text(encoding="utf-8") == "rules"
    assert (workspace / ".opencode" / "skills" / "demo" / "SKILL.md").is_file()


def test_provision_workspace_one_failure_does_not_stop_the_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    source = tmp_path / "rules.md"
    source.write_text("rules", encoding="utf-8")
    opencode = OpencodeSettings(
        enabled=True, workspace_dir=tmp_path / "workspace", agents_md_path=source
    )
    settings = Settings(telemetry=TelemetrySettings(enabled=True), opencode=opencode)

    def boom(_settings: Settings) -> None:
        raise RuntimeError("skills exploded")

    monkeypatch.setattr(workspace_module, "sync_skills", boom)
    with caplog.at_level(logging.ERROR):
        provision_workspace(settings)

    assert (tmp_path / "workspace" / "AGENTS.md").read_text(encoding="utf-8") == "rules"
    assert any("skills provisioning failed" in r.message for r in caplog.records)
