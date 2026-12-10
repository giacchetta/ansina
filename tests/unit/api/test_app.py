from __future__ import annotations

import re
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.cors import CORSMiddleware

from ansina.api.app import create_app
from ansina.api.auth import BearerAuthMiddleware
from ansina.api.middleware import RequestIdMiddleware
from ansina.auth.clock import iso, utc_now
from ansina.auth.encryption import EncryptionKeyMissingError
from ansina.auth.models import RoleSlug
from ansina.auth.oidc_login import OidcLoginService
from ansina.auth.repositories import (
    CredentialRepository,
    ExternalIdentityRepository,
    ResourceRepository,
    RoleAssignmentRepository,
    RolePermissionRepository,
    RoleRepository,
    UserRepository,
)
from ansina.brain.events import BrainDone
from ansina.brain.provider import BrainProvider, BrainRequest
from ansina.brain.selection import BrainUnavailableError
from ansina.config import Settings, load_settings
from ansina.errors import StorageError
from ansina.heart.runtime import BaseHeartRuntime, HeartRuntime, HeartUnavailableError
from ansina.heart.tick.decision import TickDecision
from ansina.heart.tick.loop import TickController, TickLoop
from ansina.storage import Database


class _FakeHeartRuntime(BaseHeartRuntime):
    """Stands in for `MlxHeartRuntime` so app-lifecycle tests never need MLX or a
    real model — mirrors `tests/unit/heart/test_runtime.py`'s fake.
    """

    def __init__(self) -> None:
        super().__init__(context_tokens=8192, max_output_tokens=512)
        self.load_calls = 0
        self.unload_calls = 0

    def _load_backend(self) -> None:
        self.load_calls += 1

    def _generate(self, prompt: str, max_tokens: int) -> str:
        return "generated"

    def _token_count(self, text: str) -> int:
        return len(text)

    def _unload_backend(self) -> None:
        self.unload_calls += 1


class _FakeBrainProvider:
    """Stands in for `OpenAICompatibleBrainProvider` so app-lifecycle tests never
    open a socket. These `create_app`-level tests only care about construction and
    `aclose()` — `[heart.tick] escalate_to_brain` defaults `False`, so `stream()` is
    never actually invoked by anything these tests exercise; see
    `tests/unit/heart/tick/test_brain_escalation_handler.py` and
    `tests/unit/heart/tick/test_loop.py` for coverage of issue #64's real caller.
    """

    def __init__(self) -> None:
        self.close_calls = 0

    def stream(self, request: BrainRequest) -> AsyncGenerator[BrainDone]:
        async def _gen() -> AsyncGenerator[BrainDone]:
            yield BrainDone()

        return _gen()

    async def aclose(self) -> None:
        self.close_calls += 1


class _StubTickLoop:
    """A minimal `TickController` double for tests that only care about what
    `tick_loop_factory` was called with, not what the returned loop does. Every
    field is a fixed dummy — nothing here exercises any of them.
    """

    paused = False
    pause_reason: str | None = None
    ticks_run = 0
    last_decision: TickDecision | None = None
    last_tick_at: str | None = None
    last_duration_seconds: float | None = None
    # Issue #61 widened `TickController` with these three.
    failures_total = 0
    consecutive_failures = 0
    consecutive_overruns = 0
    # Issue #68 widened `TickController` with these three.
    idle_total = 0
    act_total = 0
    escalate_total = 0

    def pause(self, *, reason: str | None = None) -> None:
        pass

    def resume(self) -> None:
        pass

    def is_healthy(self) -> bool:
        return True

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass


def test_app_state_carries_settings(app: FastAPI) -> None:
    assert isinstance(app.state.settings, Settings)


def test_app_state_carries_database(app: FastAPI) -> None:
    assert isinstance(app.state.db, Database)


def test_heart_disabled_by_default_no_state_no_readiness_key(app: FastAPI) -> None:
    assert app.state.heart is None
    assert app.state.tick_loop is None

    with TestClient(app) as client:
        checks = client.get("/readyz").json()["checks"]
        assert "heart" not in checks
        assert "heart_tick" not in checks


def test_heart_enabled_builds_loads_and_registers_readiness(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__ENABLED", "true")
    settings = load_settings()
    fake_heart = _FakeHeartRuntime()

    app = create_app(settings, heart_factory=lambda _settings: fake_heart)

    assert app.state.heart is fake_heart
    assert fake_heart.load_calls == 0  # not loaded until the lifespan runs
    assert isinstance(app.state.tick_loop, TickLoop)  # issue #11: on by default

    with TestClient(app) as client:
        assert fake_heart.load_calls == 1
        checks = client.get("/readyz").json()["checks"]
        assert checks["heart"] is True
        assert checks["heart_tick"] is True
        assert app.state.tick_loop.is_healthy()

    assert fake_heart.unload_calls == 1
    assert not app.state.tick_loop.is_healthy()  # stopped before heart.unload()


def test_heart_factory_not_called_when_disabled(clean_env: None, tmp_cwd: Path) -> None:
    def _factory(_settings: Settings) -> BaseHeartRuntime:
        pytest.fail("heart_factory must not be called when heart.enabled is False")

    create_app(load_settings(), heart_factory=_factory)


def test_heart_unavailable_error_propagates_from_create_app(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__ENABLED", "true")
    settings = load_settings()

    def _factory(_settings: Settings) -> BaseHeartRuntime:
        raise HeartUnavailableError("no viable adapter")

    with pytest.raises(HeartUnavailableError):
        create_app(settings, heart_factory=_factory)


def test_tick_loop_factory_not_called_when_heart_disabled(
    clean_env: None, tmp_cwd: Path
) -> None:
    def _factory(
        _settings: Settings,
        _heart: HeartRuntime,
        *,
        db: object,
        readiness: object,
        brain: object,
        opencode: object,
    ) -> TickController:
        pytest.fail("tick_loop_factory must not be called when heart.enabled is False")

    app = create_app(load_settings(), tick_loop_factory=_factory)

    assert app.state.tick_loop is None


def test_tick_loop_factory_not_called_when_tick_disabled(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__ENABLED", "true")
    monkeypatch.setenv("ANSINA_HEART__TICK__ENABLED", "false")

    def _factory(
        _settings: Settings,
        _heart: HeartRuntime,
        *,
        db: object,
        readiness: object,
        brain: object,
        opencode: object,
    ) -> TickController:
        pytest.fail(
            "tick_loop_factory must not be called when heart.tick.enabled is False"
        )

    app = create_app(
        load_settings(),
        heart_factory=lambda _settings: _FakeHeartRuntime(),
        tick_loop_factory=_factory,
    )

    assert app.state.tick_loop is None

    with TestClient(app) as client:
        assert "heart_tick" not in client.get("/readyz").json()["checks"]


def test_tick_loop_started_after_heart_loads_and_stopped_before_heart_unloads(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__ENABLED", "true")
    settings = load_settings()
    events: list[str] = []

    class _OrderedHeart(_FakeHeartRuntime):
        def _load_backend(self) -> None:
            events.append("heart_load")
            super()._load_backend()

        def _unload_backend(self) -> None:
            events.append("heart_unload")
            super()._unload_backend()

    class _RecordingTickLoop:
        paused = False
        pause_reason: str | None = None
        ticks_run = 0
        last_decision: TickDecision | None = None
        last_tick_at: str | None = None
        last_duration_seconds: float | None = None
        failures_total = 0
        consecutive_failures = 0
        consecutive_overruns = 0
        idle_total = 0
        act_total = 0
        escalate_total = 0

        def pause(self, *, reason: str | None = None) -> None:
            pass

        def resume(self) -> None:
            pass

        def is_healthy(self) -> bool:
            return True

        async def start(self) -> None:
            events.append("tick_start")

        async def stop(self) -> None:
            events.append("tick_stop")

    app = create_app(
        settings,
        heart_factory=lambda _settings: _OrderedHeart(),
        tick_loop_factory=lambda _settings, _heart, **_kwargs: _RecordingTickLoop(),
    )

    with TestClient(app):
        pass

    assert events == ["heart_load", "tick_start", "tick_stop", "heart_unload"]


def test_tick_loop_factory_receives_the_apps_own_db_and_readiness(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #54 widens `tick_loop_factory` to `(settings, heart, *, db, readiness)` —
    `db`/`readiness` must be the very `Database`/`Readiness` instances `create_app`
    itself built, not placeholders, since `build_tick_loop`'s `DaemonStateSource` reads
    live state through them.
    """
    monkeypatch.setenv("ANSINA_HEART__ENABLED", "true")
    settings = load_settings()
    received: dict[str, object] = {}

    def _factory(
        _settings: Settings,
        _heart: HeartRuntime,
        *,
        db: object,
        readiness: object,
        brain: object,
        opencode: object,
    ) -> TickController:
        received["db"] = db
        received["readiness"] = readiness
        return _StubTickLoop()

    app = create_app(
        settings,
        heart_factory=lambda _settings: _FakeHeartRuntime(),
        tick_loop_factory=_factory,
    )

    assert received["db"] is app.state.db
    assert received["readiness"] is app.state.readiness


def test_tick_loop_factory_receives_the_apps_own_brain(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #64 widens `tick_loop_factory` with `brain` — `build_tick_loop` needs it
    in hand to compose a `BrainEscalationHandler` when `escalate_to_brain` is `True`.
    `create_app` now builds `brain` before `tick_loop` so it has something real to
    pass through, including when the Brain itself is also enabled.
    """
    monkeypatch.setenv("ANSINA_HEART__ENABLED", "true")
    monkeypatch.setenv("ANSINA_BRAIN__ENABLED", "true")
    settings = load_settings()
    fake_brain = _FakeBrainProvider()
    received: dict[str, object] = {}

    def _factory(
        _settings: Settings,
        _heart: HeartRuntime,
        *,
        db: object,
        readiness: object,
        brain: object,
        opencode: object,
    ) -> TickController:
        received["brain"] = brain
        return _StubTickLoop()

    app = create_app(
        settings,
        heart_factory=lambda _settings: _FakeHeartRuntime(),
        brain_factory=lambda _settings: fake_brain,
        tick_loop_factory=_factory,
    )

    assert received["brain"] is fake_brain
    assert app.state.brain is fake_brain


def test_tick_loop_factory_receives_none_brain_when_brain_disabled(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__ENABLED", "true")
    settings = load_settings()
    received: dict[str, object] = {}

    def _factory(
        _settings: Settings,
        _heart: HeartRuntime,
        *,
        db: object,
        readiness: object,
        brain: object,
        opencode: object,
    ) -> TickController:
        received["brain"] = brain
        return _StubTickLoop()

    create_app(
        settings,
        heart_factory=lambda _settings: _FakeHeartRuntime(),
        tick_loop_factory=_factory,
    )

    assert received["brain"] is None


def test_brain_disabled_by_default_no_state_no_readiness_key(app: FastAPI) -> None:
    assert app.state.brain is None

    with TestClient(app) as client:
        checks = client.get("/readyz").json()["checks"]
        assert "brain" not in checks


def test_brain_enabled_builds_and_closes_on_shutdown(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_BRAIN__ENABLED", "true")
    settings = load_settings()
    fake_brain = _FakeBrainProvider()

    app = create_app(settings, brain_factory=lambda _settings: fake_brain)

    assert app.state.brain is fake_brain
    assert fake_brain.close_calls == 0  # not closed until the lifespan shuts down

    with TestClient(app):
        assert fake_brain.close_calls == 0

    assert fake_brain.close_calls == 1


def test_brain_factory_not_called_when_disabled(clean_env: None, tmp_cwd: Path) -> None:
    def _factory(_settings: Settings) -> BrainProvider:
        pytest.fail("brain_factory must not be called when brain.enabled is False")

    app = create_app(load_settings(), brain_factory=_factory)

    assert app.state.brain is None


def test_brain_unavailable_error_propagates_from_create_app(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_BRAIN__ENABLED", "true")
    settings = load_settings()

    def _factory(_settings: Settings) -> BrainProvider:
        raise BrainUnavailableError("no api_key configured")

    with pytest.raises(BrainUnavailableError):
        create_app(settings, brain_factory=_factory)


def test_brain_enabled_independent_of_heart(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Brain has no dependency on the Heart being enabled — issue #12 vs #10/#11
    are independent config surfaces."""
    monkeypatch.setenv("ANSINA_BRAIN__ENABLED", "true")
    settings = load_settings()

    app = create_app(settings, brain_factory=lambda _settings: _FakeBrainProvider())

    assert app.state.heart is None
    assert app.state.brain is not None


class _StubTelemetrySampler:
    """A minimal `TelemetrySamplerLifecycle` double — only `is_healthy`/`start`/
    `stop` matter to `create_app`'s own lifespan ordering.
    """

    def __init__(self) -> None:
        self._started = False
        self._stopped = False

    def is_healthy(self) -> bool:
        return self._started and not self._stopped

    async def start(self) -> None:
        self._started = True

    async def stop(self) -> None:
        self._stopped = True


def test_telemetry_disabled_by_default_no_state(app: FastAPI) -> None:
    assert app.state.telemetry is None


def test_telemetry_factory_not_called_when_disabled(
    clean_env: None, tmp_cwd: Path
) -> None:
    def _factory(_settings: Settings, /, *, tick: object) -> _StubTelemetrySampler:
        pytest.fail(
            "telemetry_factory must not be called when telemetry.enabled is False"
        )

    app = create_app(load_settings(), telemetry_factory=_factory)

    assert app.state.telemetry is None


def test_telemetry_factory_called_independently_of_heart_being_disabled(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #61: telemetry sampling is gated by `telemetry.enabled` alone — an
    operator may want RSS/uptime telemetry on a daemon with the Heart disabled.
    """
    monkeypatch.setenv("ANSINA_TELEMETRY__ENABLED", "true")
    settings = load_settings()
    received: dict[str, object] = {}

    def _factory(_settings: Settings, /, *, tick: object) -> _StubTelemetrySampler:
        received["tick"] = tick
        return _StubTelemetrySampler()

    app = create_app(settings, telemetry_factory=_factory)

    assert app.state.heart is None
    assert received["tick"] is None
    assert app.state.telemetry is not None


def test_telemetry_factory_receives_the_real_tick_loop_when_heart_is_enabled(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__ENABLED", "true")
    monkeypatch.setenv("ANSINA_TELEMETRY__ENABLED", "true")
    settings = load_settings()
    received: dict[str, object] = {}

    def _tick_factory(
        _settings: Settings,
        _heart: HeartRuntime,
        *,
        db: object,
        readiness: object,
        brain: object,
        opencode: object,
    ) -> TickController:
        return _StubTickLoop()

    def _telemetry_factory(
        _settings: Settings, /, *, tick: object
    ) -> _StubTelemetrySampler:
        received["tick"] = tick
        return _StubTelemetrySampler()

    create_app(
        settings,
        heart_factory=lambda _settings: _FakeHeartRuntime(),
        tick_loop_factory=_tick_factory,
        telemetry_factory=_telemetry_factory,
    )

    assert isinstance(received["tick"], _StubTickLoop)


def test_telemetry_started_after_heart_and_stopped_before_it(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__ENABLED", "true")
    monkeypatch.setenv("ANSINA_TELEMETRY__ENABLED", "true")
    settings = load_settings()
    events: list[str] = []

    class _OrderedHeart(_FakeHeartRuntime):
        def _load_backend(self) -> None:
            events.append("heart_load")
            super()._load_backend()

        def _unload_backend(self) -> None:
            events.append("heart_unload")
            super()._unload_backend()

    class _RecordingTelemetrySampler:
        def is_healthy(self) -> bool:
            return True

        async def start(self) -> None:
            events.append("telemetry_start")

        async def stop(self) -> None:
            events.append("telemetry_stop")

    app = create_app(
        settings,
        heart_factory=lambda _settings: _OrderedHeart(),
        tick_loop_factory=lambda _settings, _heart, **_kwargs: _StubTickLoop(),
        telemetry_factory=lambda _settings, /, **_kwargs: _RecordingTelemetrySampler(),
    )

    with TestClient(app):
        pass

    assert events == [
        "heart_load",
        "telemetry_start",
        "telemetry_stop",
        "heart_unload",
    ]


def test_oidc_disabled_by_default_no_state(app: FastAPI) -> None:
    assert app.state.oidc is None


def test_oidc_factory_builds_a_service_when_enabled(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`oidc_factory` receives `(db, settings)`, not just `settings` like `heart_
    factory`/`brain_factory` — see `create_app`'s own docstring for why.
    """
    monkeypatch.setenv("ANSINA_SECURITY__OIDC__ENABLED", "true")
    monkeypatch.setenv("ANSINA_SECURITY__OIDC__ISSUER", "https://idp.example.com")
    monkeypatch.setenv("ANSINA_SECURITY__OIDC__CLIENT_ID", "ansina")
    monkeypatch.setenv("ANSINA_SECURITY__OIDC__CLIENT_SECRET", "a-test-secret")
    monkeypatch.setenv(
        "ANSINA_SECURITY__OIDC__REDIRECT_URI", "https://ansina.example.com/callback"
    )
    settings = load_settings()
    received: list[tuple[Database, Settings]] = []

    class _FakeClient:
        def get_json(self, url: str) -> dict[str, object]:  # pragma: no cover
            raise AssertionError("never called by this test")

        def post_form(
            self, url: str, form: object, *, auth: object
        ) -> dict[str, object]:  # pragma: no cover
            raise AssertionError("never called by this test")

    def _factory(db: Database, oidc_settings: Settings) -> OidcLoginService:
        received.append((db, oidc_settings))
        return OidcLoginService(db, oidc_settings.security.oidc, client=_FakeClient())

    app = create_app(settings, oidc_factory=_factory)

    assert isinstance(app.state.oidc, OidcLoginService)
    assert received == [(app.state.db, settings)]


def test_oidc_factory_not_called_manually_but_build_returns_none_when_disabled(
    clean_env: None, tmp_cwd: Path
) -> None:
    """The default `oidc_factory` (`build_oidc_login_service`) is always *called* —
    unlike `heart_factory`/`brain_factory`, which `create_app` itself skips calling
    when disabled — but it returns `None` internally, so `app.state.oidc` still ends
    up `None` with no network probe and no boot-time failure mode.
    """
    app = create_app(load_settings())

    assert app.state.oidc is None


def test_oidc_route_reachable_with_no_bearer_token_when_enabled(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deliberate `PUBLIC_PATHS` widening (issue #43), proven end to end through
    `create_app`'s real middleware stack rather than just asserting membership in the
    `PUBLIC_PATHS` set — auth is enforced, and the OIDC routes are still reachable.
    """
    monkeypatch.setenv("ANSINA_SECURITY__ADMIN_USERNAME", "configured-admin")
    monkeypatch.setenv(
        "ANSINA_SECURITY__API_TOKEN", "unit-test-token-0123456789abcdefgh"
    )
    settings = load_settings()
    assert settings.security.enabled is True

    app = create_app(settings)

    with TestClient(app) as client:
        response = client.post("/auth/oidc/login")

    # 503 (disabled), never 401 — proves the request passed BearerAuthMiddleware with
    # no token at all rather than being rejected for lacking one.
    assert response.status_code == 503
    assert response.json()["code"] == "ansina.auth.oidc_disabled"


def test_lifespan_migrates_and_closes_the_database(app: FastAPI) -> None:
    with TestClient(app):
        # Inside the lifespan: migrated and usable.
        rows = (
            app.state.db.connection()
            .execute("SELECT version FROM schema_version")
            .fetchall()
        )
        assert [row[0] for row in rows] == [
            1,
            2,
            3,
            4,
            5,
            6,
            7,
            8,
            9,
            10,
            11,
            12,
            13,
            14,
            15,
            16,
            17,
            18,
        ]

    # Outside the `with` block, lifespan shutdown has run — the database is closed.
    with pytest.raises(StorageError, match="after close"):
        app.state.db.connection()


def test_lifespan_refuses_to_boot_with_an_orphaned_totp_credential(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #41 AC: boot fails loudly (the `HeartUnavailableError` pattern) if a
    `totp` credential row exists and `[security.encryption] key` isn't configured —
    e.g. an operator removed the key after some users had already enrolled.
    """
    monkeypatch.setenv("ANSINA_SECURITY__ENABLED", "false")
    monkeypatch.setenv(
        "ANSINA_SECURITY__ENCRYPTION__KEY",
        "inl1_UnlPfMEYIPwFZnl46Nx2GXZmHoHdT-OC4I9nYA",
    )
    first_boot = create_app(load_settings())
    with TestClient(first_boot):
        user = UserRepository(first_boot.state.db).create("alice")
        CredentialRepository(first_boot.state.db).create_totp_secret(
            user.id, "v1:nonce:ciphertext"
        )

    monkeypatch.delenv("ANSINA_SECURITY__ENCRYPTION__KEY")
    second_boot = create_app(load_settings())

    with (
        pytest.raises(EncryptionKeyMissingError, match="ANSINA_SECURITY__ENCRYPTION"),
        TestClient(second_boot),
    ):
        pass


def test_lifespan_seeds_builtin_roles_and_resources(app: FastAPI) -> None:
    """Issue #24: `sync_resources`/`reconcile_builtin_roles` run on every boot,
    independent of `security.enabled` (the `app` fixture has it disabled).
    """
    with TestClient(app):
        roles = RoleRepository(app.state.db)
        slugs = {r.slug for r in roles.list_all()}
        assert slugs == {slug.value for slug in RoleSlug}
        assert all(r.builtin for r in roles.list_all())


def test_lifespan_never_grants_a_builtin_role_a_verb_its_resource_does_not_serve(
    app: FastAPI,
) -> None:
    """Issue #47 AC, against the real route catalog: `system.version` only ever
    answers GET, so no builtin role should end up with e.g. `system.version:DELETE`.
    """
    with TestClient(app):
        roles = RoleRepository(app.state.db)
        permissions = RolePermissionRepository(app.state.db)
        resources_by_name = {
            r.name: r for r in ResourceRepository(app.state.db).list_all()
        }

        for role in roles.list_all():
            if not role.builtin:
                continue
            for grant in permissions.list_for_role(role.id):
                assert grant.verb in resources_by_name[grant.resource].verbs


def test_lifespan_with_auth_disabled_creates_no_bootstrap_admin(app: FastAPI) -> None:
    """`app` (`ANSINA_SECURITY__ENABLED=false`) — dev mode needs no credential."""
    with TestClient(app):
        assert UserRepository(app.state.db).list_all() == []


def test_lifespan_with_auth_enabled_and_no_override_auto_generates_bootstrap_admin(
    clean_env: None, tmp_cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The production-default path (`security.enabled` at its `True` default, no
    `ANSINA_SECURITY__API_TOKEN` configured): Ansina generates its own bootstrap
    token, prints it once, and that token authenticates a real request through the
    fully-wired app — not just `ansina.auth.bootstrap` in isolation
    (`tests/unit/auth/test_bootstrap.py` covers that).
    """
    app = create_app(load_settings())
    with TestClient(app) as client:
        users = UserRepository(app.state.db).list_all()
        assert len(users) == 1

        output = capsys.readouterr().out
        match = re.search(r"^   (\S+)$", output, re.MULTILINE)
        assert match is not None, f"bootstrap token banner not found:\n{output}"
        token = match.group(1)

        response = client.get("/version", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200


def test_lifespan_with_admin_username_and_api_token_creates_both_admins(
    authed_app: FastAPI, authed_token: str, authed_admin_username: str
) -> None:
    """Issue #28: `authed_app` sets both `ANSINA_SECURITY__ADMIN_USERNAME` and
    `ANSINA_SECURITY__API_TOKEN` — two admins exist after boot, not one: the
    always-auto-generated bootstrap identity, and the configured admin `authed_token`
    itself authenticates as. The two are unrelated identities with unrelated
    credentials.
    """
    with TestClient(authed_app):
        db = authed_app.state.db
        users = UserRepository(db).list_all()
        assert len(users) == 2

        identities = ExternalIdentityRepository(db)
        bootstrap_identity = identities.get_by_provider_subject(
            "local-bootstrap", "bootstrap-admin"
        )
        assert bootstrap_identity is not None

        configured_admin = UserRepository(db).get_by_username(authed_admin_username)
        assert configured_admin is not None
        assert configured_admin.id != bootstrap_identity.user_id

        for user_id in (bootstrap_identity.user_id, configured_admin.id):
            roles = RoleAssignmentRepository(db).roles_for_user(user_id)
            assert [r.slug for r in roles] == [RoleSlug.ADMIN.value]

        found = CredentialRepository(db).find_user_by_api_token(
            authed_token, now=iso(utc_now())
        )
        assert found is not None
        assert found.id == configured_admin.id


# --- issue #51: CORS ----------------------------------------------------------


def test_cors_disabled_by_default_leaves_middleware_stack_unchanged(
    app: FastAPI,
) -> None:
    """`enabled = false` (the default) adds no middleware at all — the daemon +
    `ansina-tui` deployment is byte-for-byte unchanged (issue #51 AC).
    `user_middleware[0]` is outermost (Starlette's `add_middleware` inserts at the
    front of the list — see `api/app.py`'s own ordering comment).
    """
    # `Middleware.cls` is typed as the structural `_MiddlewareFactory` protocol, which
    # declares no `__name__` — `getattr` mirrors Starlette's own `Middleware.__repr__`
    # for the identical reason.
    assert [getattr(m.cls, "__name__", None) for m in app.user_middleware] == [
        RequestIdMiddleware.__name__,
        BearerAuthMiddleware.__name__,
    ]


def test_cors_enabled_registers_outermost(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__ENABLED", "false")
    monkeypatch.setenv("ANSINA_SECURITY__CORS__ENABLED", "true")
    monkeypatch.setenv(
        "ANSINA_SECURITY__CORS__ALLOWED_ORIGINS", '["https://dash.example"]'
    )

    app = create_app(load_settings())

    assert [getattr(m.cls, "__name__", None) for m in app.user_middleware] == [
        CORSMiddleware.__name__,
        RequestIdMiddleware.__name__,
        BearerAuthMiddleware.__name__,
    ]


@pytest.fixture
def cors_app(
    clean_env: None,
    tmp_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    authed_token: str,
    authed_admin_username: str,
) -> FastAPI:
    """Auth enforced (the configured admin, issue #28) *and* CORS enabled against
    `https://dash.example` — the combination issue #51's own ACs need: a real
    non-public route to preflight against, plus CORS actually wired.
    """
    monkeypatch.setenv("ANSINA_SECURITY__ADMIN_USERNAME", authed_admin_username)
    monkeypatch.setenv("ANSINA_SECURITY__API_TOKEN", authed_token)
    monkeypatch.setenv("ANSINA_SECURITY__CORS__ENABLED", "true")
    monkeypatch.setenv(
        "ANSINA_SECURITY__CORS__ALLOWED_ORIGINS", '["https://dash.example"]'
    )
    return create_app(load_settings())


def test_cors_preflight_on_a_public_route_never_reaches_bearer_auth(
    cors_app: FastAPI,
) -> None:
    """AC: a preflight `OPTIONS /auth/login` from an allowed origin returns 200
    with the expected headers, and never reaches `BearerAuthMiddleware` (no 401).
    """
    with TestClient(cors_app) as client:
        response = client.options(
            "/auth/login",
            headers={
                "Origin": "https://dash.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://dash.example"
    allow_methods = response.headers["access-control-allow-methods"]
    assert "POST" in allow_methods
    allow_headers = response.headers["access-control-allow-headers"].lower()
    assert "authorization" in allow_headers
    assert "x-sudo-token" in allow_headers


def test_cors_preflight_on_a_protected_route_never_401s(cors_app: FastAPI) -> None:
    """The stronger ordering proof: `/auth/login` is itself in `PUBLIC_PATHS`, so a
    preflight there could never have 401'd regardless of middleware order and
    proves nothing on its own. A preflight against a *non-public*, auth-gated route
    (`/auth/me`) with no bearer token must still answer 200, not 401 — proof CORS
    genuinely runs outermost, ahead of `BearerAuthMiddleware`.
    """
    with TestClient(cors_app) as client:
        response = client.options(
            "/auth/me",
            headers={
                "Origin": "https://dash.example",
                "Access-Control-Request-Method": "GET",
            },
        )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://dash.example"


def test_cors_disallowed_origin_gets_no_allow_origin_header(
    cors_app: FastAPI,
) -> None:
    with TestClient(cors_app) as client:
        response = client.options(
            "/auth/me",
            headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "GET",
            },
        )

    assert "access-control-allow-origin" not in response.headers


def test_cors_real_request_exposes_request_id_and_retry_after(
    cors_app: FastAPI, authed_token: str
) -> None:
    """A real (non-preflight) request from an allowed origin carries
    `Access-Control-Expose-Headers` naming `X-Request-ID`/`Retry-After` (AC), and
    still gets a real `X-Request-ID` echoed — proof the request also flows through
    `RequestIdMiddleware`, inside CORS in the stack.
    """
    with TestClient(cors_app) as client:
        response = client.get(
            "/version",
            headers={
                "Origin": "https://dash.example",
                "Authorization": f"Bearer {authed_token}",
            },
        )

    assert response.status_code == 200
    expose = response.headers["access-control-expose-headers"]
    assert "X-Request-ID" in expose
    assert "Retry-After" in expose
    assert "x-request-id" in response.headers


# --- issue #88: the supervised `opencode serve` --------------------------------


class _StubOpencodeService:
    def __init__(self, events: list[str]) -> None:
        self._events = events

    def is_healthy(self) -> bool:
        return True

    def pause_intake(self) -> None:
        self._events.append("pause_intake")

    async def stop(self) -> None:
        self._events.append("opencode_stop")


class _StubOpencodeServer:
    def __init__(self, events: list[str], *, healthy: bool = True) -> None:
        self._events = events
        self._healthy = healthy

    def is_healthy(self) -> bool:
        return self._healthy

    async def start(self) -> None:
        self._events.append("server_start")

    async def stop(self) -> None:
        self._events.append("server_stop")


def _opencode_settings(tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("ANSINA_OPENCODE__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__WORKSPACE_DIR", str(tmp_cwd / "workspace"))
    monkeypatch.setenv("ANSINA_TELEMETRY__ENABLED", "true")
    monkeypatch.setenv("ANSINA_TELEMETRY__SPOOL_DIR", str(tmp_cwd / "spool"))
    return load_settings()


def test_opencode_server_is_none_by_default(app: FastAPI) -> None:
    assert app.state.opencode_server is None


def test_opencode_server_factory_is_not_called_when_the_run_service_is_none(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed preflight (`opencode_factory` -> `None`) means no server either."""
    settings = _opencode_settings(tmp_cwd, monkeypatch)
    called: list[Settings] = []

    def _server_factory(s: Settings, /, **_kwargs: object) -> None:
        called.append(s)

    app = create_app(
        settings,
        opencode_factory=lambda _settings, *, db: None,
        opencode_server_factory=_server_factory,
    )

    assert called == []
    assert app.state.opencode_server is None


def test_a_refused_opencode_server_pauses_the_run_services_intake(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #107: the server is built with the run service's `pause_intake` as its
    refusal callback, and with the daemon's own database for its process record.
    """
    settings = _opencode_settings(tmp_cwd, monkeypatch)
    events: list[str] = []
    seen: dict[str, object] = {}

    def _server_factory(s: Settings, /, *, db: object, on_refused: object) -> object:
        seen["db"] = db
        seen["on_refused"] = on_refused
        return _StubOpencodeServer(events)

    app = create_app(
        settings,
        opencode_factory=lambda _settings, *, db: _StubOpencodeService(events),  # type: ignore[arg-type]
        opencode_server_factory=_server_factory,  # type: ignore[arg-type]
    )

    assert seen["db"] is not None
    assert callable(seen["on_refused"])
    seen["on_refused"]()
    assert events == ["pause_intake"]
    assert app.state.opencode_server is not None


def test_opencode_server_starts_registers_readiness_and_stops_after_the_run_service(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _opencode_settings(tmp_cwd, monkeypatch)
    events: list[str] = []
    server = _StubOpencodeServer(events)

    app = create_app(
        settings,
        opencode_factory=lambda _settings, *, db: _StubOpencodeService(events),  # type: ignore[arg-type]
        opencode_server_factory=lambda _settings, **_kw: server,  # type: ignore[arg-type]
    )

    with TestClient(app) as client:
        assert app.state.opencode_server is server
        body = client.get("/readyz").json()
        assert body["checks"]["opencode_server"] is True
        assert events == ["server_start"]

    # The run service stops first (issue #107): a cancelled HTTP run interrupts its
    # session on the server, which must still be up to receive that.
    assert events == ["server_start", "opencode_stop", "server_stop"]


def test_readyz_is_not_ready_while_the_opencode_server_is_unhealthy(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _opencode_settings(tmp_cwd, monkeypatch)
    events: list[str] = []

    app = create_app(
        settings,
        opencode_factory=lambda _settings, *, db: _StubOpencodeService(events),  # type: ignore[arg-type]
        opencode_server_factory=lambda _settings, **_kw: _StubOpencodeServer(  # type: ignore[arg-type]
            events, healthy=False
        ),
    )

    with TestClient(app) as client:
        response = client.get("/readyz")

    assert response.status_code == 503
    assert response.json()["checks"]["opencode_server"] is False


# --- issue #101: the end-of-day closer ----------------------------------------


class _StubDayCloser:
    def __init__(self, events: list[str]) -> None:
        self._events = events

    async def start(self) -> None:
        self._events.append("closer_start")

    async def stop(self) -> None:
        self._events.append("closer_stop")


def test_the_day_closer_is_built_for_the_run_service_and_ordered_around_it(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Started once the server is up (its handoff talks to it), stopped before the
    run service so a handoff in flight is abandoned, not recorded as a failed day.
    """
    settings = _opencode_settings(tmp_cwd, monkeypatch)
    events: list[str] = []
    service = _StubOpencodeService(events)
    seen: dict[str, object] = {}

    def _closer_factory(s: Settings, /, *, db: object, target: object) -> object:
        seen["db"], seen["target"] = db, target
        return _StubDayCloser(events)

    app = create_app(
        settings,
        opencode_factory=lambda _settings, *, db: service,  # type: ignore[arg-type]
        opencode_server_factory=lambda _settings, **_kw: _StubOpencodeServer(events),  # type: ignore[arg-type]
        day_closer_factory=_closer_factory,  # type: ignore[arg-type]
    )

    assert seen["target"] is service
    assert seen["db"] is app.state.db
    with TestClient(app):
        assert events == ["server_start", "closer_start"]

    assert events == [
        "server_start",
        "closer_start",
        "closer_stop",
        "opencode_stop",
        "server_stop",
    ]


def test_the_day_closer_factory_is_not_called_without_a_run_service(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _opencode_settings(tmp_cwd, monkeypatch)
    called: list[object] = []

    create_app(
        settings,
        opencode_factory=lambda _settings, *, db: None,
        day_closer_factory=lambda *args, **kwargs: called.append(args),
    )

    assert called == []


def test_the_default_day_closer_is_none_when_the_agenda_is_off(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _opencode_settings(tmp_cwd, monkeypatch)
    events: list[str] = []

    with TestClient(
        create_app(
            settings,
            opencode_factory=lambda _settings, *, db: _StubOpencodeService(events),  # type: ignore[arg-type]
            opencode_server_factory=lambda _settings, **_kw: _StubOpencodeServer(  # type: ignore[arg-type]
                events
            ),
        )
    ):
        pass

    assert "closer_start" not in events
