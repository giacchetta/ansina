from datetime import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from ansina.config import ConfigError, load_settings
from ansina.config.settings import (
    AGENDA_NO_SUMMARY_NOTE,
    CorsSettings,
    EncryptionSettings,
    FaultInjectionSettings,
    OidcSettings,
    OpencodeAgendaSettings,
    OpencodePermissionSettings,
    OpencodeSettings,
    SecuritySettings,
    ServerSettings,
    _token_entropy_bits_per_char,
    _unwrap_model,
)

# A value that clears `EncryptionSettings`'s shape bar: url-safe base64 decoding to
# exactly 32 raw bytes — the same shape `secrets.token_urlsafe(32)` produces (this
# literal value is itself the output of that call, fixed here for a deterministic
# test rather than regenerated per run).
_STRONG_ENCRYPTION_KEY = "inl1_UnlPfMEYIPwFZnl46Nx2GXZmHoHdT-OC4I9nYA"


def test_defaults_only(clean_env: None, tmp_cwd: Path) -> None:
    """No file, no env -> every documented default."""
    settings = load_settings()

    assert settings.server.host == "127.0.0.1"
    assert settings.server.port == 8000
    assert settings.logging.level == "INFO"
    assert settings.database.path == tmp_cwd / "ansina.db"
    assert settings.security.enabled is True
    assert settings.security.api_token is None
    assert settings.security.bootstrap_admin_enabled is True
    assert settings.security.password.time_cost == 3
    assert settings.security.password.memory_cost_kib == 65536
    assert settings.security.password.parallelism == 4
    assert settings.security.password.min_length == 12
    assert settings.security.password.max_length == 1024
    assert settings.security.password.reject_common is True
    assert settings.security.sudo.ttl_seconds == 600.0
    assert settings.security.sudo.max_failed_attempts == 5
    assert settings.security.sudo.attempt_window_seconds == 300.0
    assert settings.security.sudo.lockout_seconds == 900.0
    assert settings.security.login.max_failed_attempts_per_username == 5
    assert settings.security.login.max_failed_attempts_per_ip == 20
    assert settings.security.login.attempt_window_seconds == 900.0
    assert settings.security.login.lockout_seconds == 900.0
    assert settings.security.login.token_ttl_seconds == 3600.0
    assert settings.security.encryption.key is None
    assert settings.heart.enabled is False
    assert settings.heart.runtime == "auto"
    assert settings.heart.model_path is None
    assert settings.heart.model_repo == "mlx-community/gemma-4-e2b-it-4bit"
    assert settings.heart.cache_dir == Path.home() / ".cache" / "ansina" / "models"
    assert settings.heart.context_tokens == 8192
    assert settings.heart.max_output_tokens == 512
    assert settings.heart.apply_chat_template is True
    assert settings.heart.tick.enabled is True
    assert settings.heart.tick.interval_seconds == 30.0
    assert settings.heart.tick.jitter_seconds == 3.0
    assert settings.heart.tick.escalate_to_brain is False
    assert settings.heart.tick.agenda_start is False
    assert settings.heart.tick.fault_injection.enabled is False
    assert settings.heart.tick.fault_injection.schedule_path is None
    assert settings.heart.journal.max_entries == 2000
    assert settings.heart.journal.retention_days == 14
    assert settings.heart.journal.recent_entries == 5
    assert settings.brain.enabled is False
    assert settings.brain.base_url == "https://api.openai.com/v1"
    assert settings.brain.model == "gpt-4o-mini"
    assert settings.brain.api_key is None
    assert settings.brain.timeout_seconds == 60.0
    assert settings.brain.max_output_tokens == 2048
    assert settings.brain.max_retries == 3
    assert settings.brain.retry_initial_backoff_seconds == 1.0
    assert settings.brain.retry_max_backoff_seconds == 30.0
    assert settings.brain.price_per_1m_input_tokens is None
    assert settings.brain.price_per_1m_output_tokens is None
    assert settings.telemetry.s3.enabled is False
    assert settings.telemetry.s3.bucket == ""
    assert settings.telemetry.s3.endpoint_url == ""
    assert settings.telemetry.s3.region == "auto"
    assert settings.telemetry.s3.key_prefix == ""
    assert settings.telemetry.s3.access_key_id is None
    assert settings.telemetry.s3.secret_access_key is None


def test_toml_overrides_defaults(clean_env: None, tmp_cwd: Path) -> None:
    (tmp_cwd / "ansina.toml").write_text("[server]\nport = 8100\n", encoding="utf-8")

    settings = load_settings()

    assert settings.server.port == 8100
    assert settings.server.host == "127.0.0.1"  # untouched key keeps its default


def test_env_overrides_toml(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_cwd / "ansina.toml").write_text("[server]\nport = 8100\n", encoding="utf-8")
    monkeypatch.setenv("ANSINA_SERVER__PORT", "9000")

    settings = load_settings()

    assert settings.server.port == 9000


def test_explicit_config_file_beats_env_var_beats_default_path(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_cwd / "ansina.toml").write_text("[server]\nport = 1111\n", encoding="utf-8")

    env_pointed = tmp_cwd / "env-pointed.toml"
    env_pointed.write_text("[server]\nport = 2222\n", encoding="utf-8")
    monkeypatch.setenv("ANSINA_CONFIG_FILE", str(env_pointed))

    # ANSINA_CONFIG_FILE beats the default ./ansina.toml.
    assert load_settings().server.port == 2222

    explicit = tmp_cwd / "explicit.toml"
    explicit.write_text("[server]\nport = 3333\n", encoding="utf-8")

    # An explicit argument beats ANSINA_CONFIG_FILE.
    assert load_settings(config_file=explicit).server.port == 3333


def test_multiple_invalid_fields_report_together(
    clean_env: None, tmp_cwd: Path
) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        '[server]\nport = "eighty"\n\n[logging]\nlevel = "LOUD"\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "2 problems" in message
    assert "server.port" in message
    assert "logging.level" in message


def test_unknown_toml_key_rejected(clean_env: None, tmp_cwd: Path) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        "[server]\nnot_a_real_field = 1\n", encoding="utf-8"
    )

    with pytest.raises(ConfigError):
        load_settings()


def test_malformed_toml_raises_config_error(clean_env: None, tmp_cwd: Path) -> None:
    (tmp_cwd / "ansina.toml").write_text("this is not [valid toml", encoding="utf-8")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "invalid TOML" in str(exc_info.value)


def test_secret_in_toml_file_rejected(clean_env: None, tmp_cwd: Path) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        '[security]\napi_token = "leaked-token"\n', encoding="utf-8"
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "ANSINA_SECURITY__API_TOKEN" in message
    assert "leaked-token" not in message


# A value that clears `SecuritySettings`'s strength bar (>=32 chars, base64url
# charset, >=2.5 bits/char of its own character-distribution entropy) — see
# `config/settings.py`'s `_TOKEN_MIN_LENGTH`/`_TOKEN_CHARSET`/
# `_TOKEN_MIN_ENTROPY_BITS_PER_CHAR`.
_STRONG_TOKEN = "s3cr3t-value-0123456789-abcdefgh"
# Issue #28: `api_token` provisions the *configured admin* and requires
# `admin_username` alongside it — every test below that wants `api_token` to load
# successfully must set this too.
_ADMIN_USERNAME = "configured-admin"


def test_secret_via_env_loads_and_never_appears_in_text(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__ADMIN_USERNAME", _ADMIN_USERNAME)
    monkeypatch.setenv("ANSINA_SECURITY__API_TOKEN", _STRONG_TOKEN)

    settings = load_settings()

    assert settings.security.api_token is not None
    assert settings.security.api_token.get_secret_value() == _STRONG_TOKEN
    assert _STRONG_TOKEN not in repr(settings)
    assert _STRONG_TOKEN not in str(settings)


def test_secret_not_leaked_in_error_report_for_sibling_failure(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__ADMIN_USERNAME", _ADMIN_USERNAME)
    monkeypatch.setenv("ANSINA_SECURITY__API_TOKEN", _STRONG_TOKEN)
    toml_path = tmp_cwd / "ansina.toml"
    toml_path.write_text('[server]\nport = "eighty"\n', encoding="utf-8")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert _STRONG_TOKEN not in str(exc_info.value)


def test_short_api_token_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__API_TOKEN", "too-short")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "security.api_token" in message
    assert "too-short" not in message


def test_bad_charset_api_token_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long, high-entropy value is still rejected if it isn't URL-safe-base64-shaped
    — e.g. a copy-pasted human phrase with spaces/punctuation."""
    monkeypatch.setenv(
        "ANSINA_SECURITY__API_TOKEN", "Hello, World! this has punctuation & spaces 42"
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "security.api_token" in message
    assert "letters, digits" in message


def test_low_entropy_api_token_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Long enough (32 chars) and charset-clean, but a 2-character repeating
    pattern — rejected on entropy, not length or charset."""
    monkeypatch.setenv("ANSINA_SECURITY__API_TOKEN", "ab" * 16)

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "security.api_token" in message
    assert "too predictable" in message


# --- issue #28: admin_username/api_token pairing and the reserved name ------------


def test_admin_username_reserved_name_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__ADMIN_USERNAME", "bootstrap-admin")
    monkeypatch.setenv("ANSINA_SECURITY__API_TOKEN", _STRONG_TOKEN)

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "reserved" in str(exc_info.value)


def test_api_token_without_admin_username_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__API_TOKEN", _STRONG_TOKEN)

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "admin_username" in message
    assert "api_token" in message


def test_admin_username_without_api_token_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__ADMIN_USERNAME", _ADMIN_USERNAME)

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "admin_username" in message
    assert "api_token" in message


def test_admin_username_and_api_token_together_load_fine(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__ADMIN_USERNAME", _ADMIN_USERNAME)
    monkeypatch.setenv("ANSINA_SECURITY__API_TOKEN", _STRONG_TOKEN)

    settings = load_settings()

    assert settings.security.admin_username == _ADMIN_USERNAME


def test_neither_admin_username_nor_api_token_loads_fine(
    clean_env: None, tmp_cwd: Path
) -> None:
    settings = load_settings()

    assert settings.security.admin_username is None
    assert settings.security.api_token is None


def test_token_entropy_of_empty_string_is_zero() -> None:
    """Guards `_validate_token_strength` against a division by zero — unreachable via
    `load_settings()` today (the `min_length` constraint rejects an empty token before
    the entropy check ever runs), but this is a general-purpose helper, not a
    single-call-site inline detail, so it must behave sanely called directly too.
    """
    assert _token_entropy_bits_per_char("") == 0.0


def test_security_settings_accepts_an_explicit_none_token() -> None:
    """`_validate_token_strength`'s `value is None` branch — not reachable via
    `load_settings()` (an *absent* env var means "use the default," which pydantic
    never routes through this validator; only an *explicitly provided* value is), but
    `SecuritySettings` can still be constructed directly with `api_token=None`.
    """
    settings = SecuritySettings(api_token=None)

    assert settings.api_token is None


def test_strong_api_token_accepted(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__ADMIN_USERNAME", _ADMIN_USERNAME)
    monkeypatch.setenv("ANSINA_SECURITY__API_TOKEN", _STRONG_TOKEN)

    settings = load_settings()

    assert settings.security.api_token is not None
    assert settings.security.api_token.get_secret_value() == _STRONG_TOKEN


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "127.0.0.53"])
def test_loopback_hosts_with_auth_disabled_boot_fine(
    host: str, clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_refuse_unsafe_bind`'s check short-circuits on `security.enabled` — `
    _is_loopback` is only ever reached when auth is disabled, so this is the path
    that actually exercises every loopback spelling (not
    `test_loopback_hosts_without_token_load` above, which runs with the `True`
    default and never reaches it at all).
    """
    monkeypatch.setenv("ANSINA_SECURITY__ENABLED", "false")
    monkeypatch.setenv("ANSINA_SERVER__HOST", host)

    settings = load_settings()

    assert settings.security.enabled is False
    assert settings.server.host == host


def test_non_loopback_bind_with_auth_disabled_refuses_to_start(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__ENABLED", "false")
    monkeypatch.setenv("ANSINA_SERVER__HOST", "0.0.0.0")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "server.host" in message
    assert "ANSINA_SECURITY__ENABLED" in message


@pytest.mark.parametrize("host", ["0.0.0.0", "", "::", "not-an-ip-or-localhost"])
def test_non_loopback_hosts_boot_fine_with_default_settings(
    host: str, clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unlike the pre-#24 model, `api_token` being unset no longer means "no auth" —
    Ansina generates its own bootstrap token (`ansina.auth.bootstrap`) — so a
    non-loopback bind with `security.enabled` left at its `True` default and no
    explicit override is safe and must not be refused.
    """
    monkeypatch.setenv("ANSINA_SERVER__HOST", host)

    settings = load_settings()

    assert settings.security.enabled is True
    assert settings.security.api_token is None


def test_non_loopback_bind_with_token_loads(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SERVER__HOST", "0.0.0.0")
    monkeypatch.setenv("ANSINA_SECURITY__ADMIN_USERNAME", _ADMIN_USERNAME)
    monkeypatch.setenv("ANSINA_SECURITY__API_TOKEN", _STRONG_TOKEN)

    settings = load_settings()

    assert settings.server.host == "0.0.0.0"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "127.0.0.53"])
def test_loopback_hosts_without_token_load(
    host: str, clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SERVER__HOST", host)

    settings = load_settings()

    assert settings.server.host == host


@pytest.mark.parametrize("host", ["0.0.0.0", "", "::", "not-an-ip-or-localhost"])
def test_non_loopback_hosts_with_auth_disabled_refuse_to_start(
    host: str, clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__ENABLED", "false")
    monkeypatch.setenv("ANSINA_SERVER__HOST", host)

    with pytest.raises(ConfigError):
        load_settings()


def test_top_level_section_type_error_reports_top_level_key(
    clean_env: None, tmp_cwd: Path
) -> None:
    """A bad top-level section (not just a bad leaf field) still reads back cleanly."""
    (tmp_cwd / "ansina.toml").write_text('server = "not-a-table"\n', encoding="utf-8")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert 'top-level key "server"' in str(exc_info.value)


def test_settings_is_frozen(clean_env: None, tmp_cwd: Path) -> None:
    settings = load_settings()

    with pytest.raises(ValidationError, match="frozen"):
        settings.server = settings.server


def test_database_path_expands_user_home(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_DATABASE__PATH", "~/ansina-data/ansina.db")

    settings = load_settings()

    assert settings.database.path == Path.home() / "ansina-data" / "ansina.db"


def test_database_path_resolves_relative_to_cwd(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_DATABASE__PATH", "nested/ansina.db")

    settings = load_settings()

    assert settings.database.path == tmp_cwd / "nested" / "ansina.db"


def test_database_path_absolute_is_unchanged(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    absolute = tmp_cwd / "elsewhere" / "ansina.db"
    monkeypatch.setenv("ANSINA_DATABASE__PATH", str(absolute))

    settings = load_settings()

    assert settings.database.path == absolute


def test_heart_context_tokens_above_ceiling_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """8192 is the blueprint's hard ceiling (issue #10) — config must reject more."""
    monkeypatch.setenv("ANSINA_HEART__CONTEXT_TOKENS", "8193")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "heart.context_tokens" in str(exc_info.value)


def test_heart_model_path_expands_user_home(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__MODEL_PATH", "~/models/heart")

    settings = load_settings()

    assert settings.heart.model_path == Path.home() / "models" / "heart"


def test_heart_cache_dir_resolves_relative_to_cwd(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__CACHE_DIR", "nested/heart-cache")

    settings = load_settings()

    assert settings.heart.cache_dir == tmp_cwd / "nested" / "heart-cache"


def test_heart_enabled_via_env(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__ENABLED", "true")

    settings = load_settings()

    assert settings.heart.enabled is True


def test_heart_runtime_rejects_unknown_value(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only `"auto"`/`"mlx"` are valid — `"llama_cpp"` isn't a member yet (issue #10
    deferred that adapter to a follow-up issue), so it must be rejected, not silently
    accepted as a no-op.
    """
    monkeypatch.setenv("ANSINA_HEART__RUNTIME", "llama_cpp")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "heart.runtime" in str(exc_info.value)


def test_brain_settings_via_env(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_BRAIN__ENABLED", "true")
    monkeypatch.setenv("ANSINA_BRAIN__BASE_URL", "https://openrouter.example/v1")
    monkeypatch.setenv("ANSINA_BRAIN__MODEL", "some-model")
    monkeypatch.setenv("ANSINA_BRAIN__API_KEY", "s3cr3t-brain-key-0123")
    monkeypatch.setenv("ANSINA_BRAIN__MAX_RETRIES", "5")

    settings = load_settings()

    assert settings.brain.enabled is True
    assert settings.brain.base_url == "https://openrouter.example/v1"
    assert settings.brain.model == "some-model"
    assert settings.brain.api_key is not None
    assert settings.brain.api_key.get_secret_value() == "s3cr3t-brain-key-0123"
    assert settings.brain.max_retries == 5
    assert "s3cr3t-brain-key-0123" not in repr(settings)


def test_brain_api_key_in_toml_file_rejected(clean_env: None, tmp_cwd: Path) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        '[brain]\napi_key = "leaked-brain-key"\n', encoding="utf-8"
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "ANSINA_BRAIN__API_KEY" in message
    assert "leaked-brain-key" not in message


def test_brain_max_retries_rejects_negative(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_BRAIN__MAX_RETRIES", "-1")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "brain.max_retries" in str(exc_info.value)


def test_tick_settings_via_env(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__TICK__ENABLED", "false")
    monkeypatch.setenv("ANSINA_HEART__TICK__INTERVAL_SECONDS", "10")
    monkeypatch.setenv("ANSINA_HEART__TICK__JITTER_SECONDS", "0")

    settings = load_settings()

    assert settings.heart.tick.enabled is False
    assert settings.heart.tick.interval_seconds == 10.0
    assert settings.heart.tick.jitter_seconds == 0.0


def test_tick_settings_via_toml(clean_env: None, tmp_cwd: Path) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        "[heart.tick]\ninterval_seconds = 5.0\n", encoding="utf-8"
    )

    settings = load_settings()

    assert settings.heart.tick.interval_seconds == 5.0
    assert settings.heart.tick.jitter_seconds == 3.0  # untouched key keeps its default


def test_tick_progress_signal_thresholds_default_and_load_from_toml(
    clean_env: None, tmp_cwd: Path
) -> None:
    defaults = load_settings().heart.tick
    assert defaults.opencode_stuck_loop_repeats == 5
    assert defaults.opencode_tool_failure_repeats == 3
    assert defaults.opencode_tool_failure_window_seconds == 120.0
    assert defaults.opencode_run_soft_limit_seconds == 600.0

    (tmp_cwd / "ansina.toml").write_text(
        "[heart.tick]\nopencode_stuck_loop_repeats = 8\n"
        "opencode_tool_failure_repeats = 4\n"
        "opencode_tool_failure_window_seconds = 30.0\n"
        "opencode_run_soft_limit_seconds = 90.0\n",
        encoding="utf-8",
    )
    tick = load_settings().heart.tick

    assert tick.opencode_stuck_loop_repeats == 8
    assert tick.opencode_tool_failure_repeats == 4
    assert tick.opencode_tool_failure_window_seconds == 30.0
    assert tick.opencode_run_soft_limit_seconds == 90.0


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("OPENCODE_STUCK_LOOP_REPEATS", "1"),
        ("OPENCODE_TOOL_FAILURE_REPEATS", "1"),
        ("OPENCODE_TOOL_FAILURE_WINDOW_SECONDS", "0"),
        ("OPENCODE_RUN_SOFT_LIMIT_SECONDS", "0"),
    ],
)
def test_tick_progress_signal_thresholds_reject_values_that_never_make_sense(
    clean_env: None,
    tmp_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    value: str,
) -> None:
    """One call is not a loop and one failure is not "repeated"; a zero window or
    limit would fire on every run."""
    monkeypatch.setenv(f"ANSINA_HEART__TICK__{key}", value)

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert f"heart.tick.{key.lower()}" in str(exc_info.value)


def test_tick_interval_seconds_must_be_positive(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__TICK__INTERVAL_SECONDS", "0")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "heart.tick.interval_seconds" in str(exc_info.value)


def test_tick_jitter_seconds_rejects_negative(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__TICK__JITTER_SECONDS", "-1")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "heart.tick.jitter_seconds" in str(exc_info.value)


def test_journal_settings_via_env(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__JOURNAL__MAX_ENTRIES", "500")
    monkeypatch.setenv("ANSINA_HEART__JOURNAL__RETENTION_DAYS", "7")
    monkeypatch.setenv("ANSINA_HEART__JOURNAL__RECENT_ENTRIES", "3")

    settings = load_settings()

    assert settings.heart.journal.max_entries == 500
    assert settings.heart.journal.retention_days == 7
    assert settings.heart.journal.recent_entries == 3


def test_journal_settings_via_toml(clean_env: None, tmp_cwd: Path) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        "[heart.journal]\nmax_entries = 100\n", encoding="utf-8"
    )

    settings = load_settings()

    assert settings.heart.journal.max_entries == 100
    assert settings.heart.journal.retention_days == 14  # untouched, keeps its default


def test_journal_max_entries_must_be_positive(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__JOURNAL__MAX_ENTRIES", "0")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "heart.journal.max_entries" in str(exc_info.value)


def test_journal_retention_days_must_be_positive(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__JOURNAL__RETENTION_DAYS", "0")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "heart.journal.retention_days" in str(exc_info.value)


def test_journal_recent_entries_rejects_negative(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__JOURNAL__RECENT_ENTRIES", "-1")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "heart.journal.recent_entries" in str(exc_info.value)


def test_unwrap_model_returns_none_for_a_non_model_annotation() -> None:
    """`int` contains no nested `BaseModel` anywhere in its args — the recursive walk
    bottoms out and reports "nothing found" rather than a model.
    """
    assert _unwrap_model(int) is None


def test_unwrap_model_finds_a_model_nested_inside_a_union() -> None:
    """None of Ansina's own fields wrap a `BaseModel` in a `Union` (only `SecretStr`
    fields do that, via `SecretStr | None`), so nothing in `load_settings` exercises
    `_unwrap_model`'s recursive branch — this drives it directly with `X | None`.
    """
    assert _unwrap_model(ServerSettings | None) is ServerSettings


def test_env_var_with_unparseable_value_for_nested_model_raises_config_error(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Setting the *whole-section* env var (not a `__`-nested leaf) to a non-JSON
    value makes pydantic-settings itself raise `SettingsError` while parsing the env
    source — a different failure mode than a `ValidationError` on a leaf field, and
    `load_settings` must wrap it in the same `ConfigError` report either way.
    """
    monkeypatch.setenv("ANSINA_SERVER", "not-json")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "server" in str(exc_info.value)


# --- issue #41: [security.encryption] key -------------------------------------------


def test_encryption_key_accepts_a_valid_32_byte_value(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__ENCRYPTION__KEY", _STRONG_ENCRYPTION_KEY)

    settings = load_settings()

    assert settings.security.encryption.key is not None
    assert settings.security.encryption.key.get_secret_value() == (
        _STRONG_ENCRYPTION_KEY
    )


def test_encryption_key_not_configured_by_default(
    clean_env: None, tmp_cwd: Path
) -> None:
    settings = load_settings()

    assert settings.security.encryption.key is None


def test_encryption_key_wrong_length_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """16 raw bytes (AES-128-sized), not the 32 AES-256 requires."""
    monkeypatch.setenv("ANSINA_SECURITY__ENCRYPTION__KEY", "a" * 22)

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "security.encryption.key" in message
    assert "32" in message


def test_encryption_key_not_base64_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "ANSINA_SECURITY__ENCRYPTION__KEY", "not valid base64! has spaces"
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "security.encryption.key" in message
    assert "url-safe base64" in message


def test_encryption_key_in_toml_file_rejected(clean_env: None, tmp_cwd: Path) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        f'[security.encryption]\nkey = "{_STRONG_ENCRYPTION_KEY}"\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "ANSINA_SECURITY__ENCRYPTION__KEY" in message
    assert _STRONG_ENCRYPTION_KEY not in message


def test_encryption_settings_accepts_an_explicit_none_key() -> None:
    """`_validate_key_shape`'s `value is None` branch — not reachable via
    `load_settings()` (an *absent* env var means "use the default"), but
    `EncryptionSettings` can still be constructed directly with `key=None`.
    """
    settings = EncryptionSettings(key=None)

    assert settings.key is None


# --- issue #48: [security.password]'s min_length/max_length/reject_common -----------


def test_password_min_length_is_configurable(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__PASSWORD__MIN_LENGTH", "16")

    settings = load_settings()

    assert settings.security.password.min_length == 16


def test_password_min_length_below_the_floor_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`min_length` is configurable down, but never below NIST SP 800-63B's own
    stated minimum for a user-chosen secret (`ge=8`) — issue #48.
    """
    monkeypatch.setenv("ANSINA_SECURITY__PASSWORD__MIN_LENGTH", "6")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "security.password.min_length" in str(exc_info.value)


def test_password_max_length_below_min_length_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A config where no password could ever be accepted must fail at boot, not
    surface as every password-setting request mysteriously refusing everything.
    """
    monkeypatch.setenv("ANSINA_SECURITY__PASSWORD__MIN_LENGTH", "20")
    monkeypatch.setenv("ANSINA_SECURITY__PASSWORD__MAX_LENGTH", "10")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "security.password.max_length" in message
    assert "security.password.min_length" in message


def test_password_reject_common_is_configurable(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__PASSWORD__REJECT_COMMON", "false")

    settings = load_settings()

    assert settings.security.password.reject_common is False


# --- issue #43: [security.oidc] -----------------------------------------------------

_OIDC_ENV = {
    "ANSINA_SECURITY__OIDC__ENABLED": "true",
    "ANSINA_SECURITY__OIDC__ISSUER": "https://idp.example.com",
    "ANSINA_SECURITY__OIDC__CLIENT_ID": "ansina",
    "ANSINA_SECURITY__OIDC__CLIENT_SECRET": "a-strong-test-secret-value",
    "ANSINA_SECURITY__OIDC__REDIRECT_URI": "https://ansina.example.com/auth/oidc/callback",
}


def test_oidc_disabled_by_default(clean_env: None, tmp_cwd: Path) -> None:
    settings = load_settings()

    assert settings.security.oidc.enabled is False
    assert settings.security.oidc.issuer == ""
    assert settings.security.oidc.scopes == ("openid", "profile", "email")
    assert settings.security.oidc.token_ttl_seconds == 3600.0
    assert settings.security.oidc.state_ttl_seconds == 600.0
    assert settings.security.oidc.http_timeout_seconds == 10.0


def test_oidc_enabled_with_every_field_loads_fine(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in _OIDC_ENV.items():
        monkeypatch.setenv(key, value)

    settings = load_settings()

    assert settings.security.oidc.enabled is True
    assert settings.security.oidc.issuer == "https://idp.example.com"
    assert settings.security.oidc.client_id == "ansina"
    assert settings.security.oidc.client_secret is not None
    assert (
        settings.security.oidc.client_secret.get_secret_value()
        == "a-strong-test-secret-value"
    )
    assert (
        settings.security.oidc.redirect_uri
        == "https://ansina.example.com/auth/oidc/callback"
    )


@pytest.mark.parametrize(
    "missing_key",
    ["ANSINA_SECURITY__OIDC__ISSUER", "ANSINA_SECURITY__OIDC__CLIENT_ID"],
)
def test_oidc_enabled_without_a_required_field_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch, missing_key: str
) -> None:
    for key, value in _OIDC_ENV.items():
        if key != missing_key:
            monkeypatch.setenv(key, value)

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "security.oidc" in str(exc_info.value)


def test_oidc_enabled_without_a_redirect_uri_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in _OIDC_ENV.items():
        if key != "ANSINA_SECURITY__OIDC__REDIRECT_URI":
            monkeypatch.setenv(key, value)

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "security.oidc.redirect_uri" in str(exc_info.value)


def test_oidc_enabled_without_a_client_secret_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in _OIDC_ENV.items():
        if key != "ANSINA_SECURITY__OIDC__CLIENT_SECRET":
            monkeypatch.setenv(key, value)

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "security.oidc.client_secret" in str(exc_info.value)


def test_oidc_client_secret_in_toml_file_rejected(
    clean_env: None, tmp_cwd: Path
) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        '[security.oidc]\nclient_secret = "should-not-be-here"\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "ANSINA_SECURITY__OIDC__CLIENT_SECRET" in message
    assert "should-not-be-here" not in message


def test_oidc_issuer_trailing_slash_is_stripped(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key, value in _OIDC_ENV.items():
        monkeypatch.setenv(
            key, value + "/" if key == "ANSINA_SECURITY__OIDC__ISSUER" else value
        )

    settings = load_settings()

    assert settings.security.oidc.issuer == "https://idp.example.com"


def test_oidc_settings_disabled_accepts_a_none_client_secret_directly() -> None:
    """`_validate_enabled_requires_credentials`'s early return for `enabled=False` —
    `OidcSettings` can be constructed directly with every field left at its default.
    """
    settings = OidcSettings()

    assert settings.enabled is False
    assert settings.client_secret is None


# --- issue #51: [security.cors] --------------------------------------------------


def test_cors_disabled_by_default(clean_env: None, tmp_cwd: Path) -> None:
    settings = load_settings()

    assert settings.security.cors.enabled is False
    assert settings.security.cors.allowed_origins == ()
    assert settings.security.cors.max_age_seconds == 600


def test_cors_enabled_with_origins_loads_fine(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__CORS__ENABLED", "true")
    monkeypatch.setenv(
        "ANSINA_SECURITY__CORS__ALLOWED_ORIGINS",
        '["https://dash.example", "https://other.example"]',
    )

    settings = load_settings()

    assert settings.security.cors.enabled is True
    assert settings.security.cors.allowed_origins == (
        "https://dash.example",
        "https://other.example",
    )


def test_cors_allowed_origins_trailing_slash_is_stripped(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same copy-paste footgun `OidcSettings._strip_trailing_slash` already
    normalizes for `issuer` — a browser's own `Origin` header never carries a
    trailing slash, so a configured value that still had one would otherwise
    silently match nothing.
    """
    monkeypatch.setenv("ANSINA_SECURITY__CORS__ENABLED", "true")
    monkeypatch.setenv(
        "ANSINA_SECURITY__CORS__ALLOWED_ORIGINS", '["https://dash.example/"]'
    )

    settings = load_settings()

    assert settings.security.cors.allowed_origins == ("https://dash.example",)


def test_cors_wildcard_origin_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__CORS__ALLOWED_ORIGINS", '["*"]')

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "security.cors.allowed_origins" in str(exc_info.value)


def test_cors_wildcard_origin_rejected_even_when_disabled(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "*" is refused outright — regardless of `enabled` — per the issue's own AC."""
    monkeypatch.setenv("ANSINA_SECURITY__CORS__ENABLED", "false")
    monkeypatch.setenv(
        "ANSINA_SECURITY__CORS__ALLOWED_ORIGINS", '["https://dash.example", "*"]'
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "security.cors.allowed_origins" in str(exc_info.value)


def test_cors_enabled_with_empty_origins_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SECURITY__CORS__ENABLED", "true")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "security.cors.allowed_origins" in str(exc_info.value)
    assert "ANSINA_SECURITY__CORS__ALLOWED_ORIGINS" in str(exc_info.value)


def test_cors_settings_disabled_accepts_empty_origins_directly() -> None:
    """`_validate_enabled_requires_origins`'s early return for `enabled=False` —
    `CorsSettings` can be constructed directly with every field left at its default.
    """
    settings = CorsSettings()

    assert settings.enabled is False
    assert settings.allowed_origins == ()


# --- issue #59: [telemetry.s3] --------------------------------------------------


def test_telemetry_s3_secret_in_toml_file_rejected(
    clean_env: None, tmp_cwd: Path
) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        '[telemetry.s3]\naccess_key_id = "leaked-key-id"\n', encoding="utf-8"
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "ANSINA_TELEMETRY__S3__ACCESS_KEY_ID" in message
    assert "leaked-key-id" not in message


def test_telemetry_s3_secret_access_key_in_toml_file_rejected(
    clean_env: None, tmp_cwd: Path
) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        '[telemetry.s3]\nsecret_access_key = "leaked-secret"\n', encoding="utf-8"
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "ANSINA_TELEMETRY__S3__SECRET_ACCESS_KEY" in message
    assert "leaked-secret" not in message


def test_telemetry_s3_env_vars_round_trip(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_TELEMETRY__S3__ENABLED", "true")
    monkeypatch.setenv("ANSINA_TELEMETRY__S3__BUCKET", "ansina-heart-corpus")
    monkeypatch.setenv(
        "ANSINA_TELEMETRY__S3__ENDPOINT_URL",
        "https://abc123.r2.cloudflarestorage.com",
    )
    monkeypatch.setenv("ANSINA_TELEMETRY__S3__REGION", "auto")
    monkeypatch.setenv("ANSINA_TELEMETRY__S3__KEY_PREFIX", "prod")
    monkeypatch.setenv("ANSINA_TELEMETRY__S3__ACCESS_KEY_ID", "AKIAEXAMPLE")
    monkeypatch.setenv("ANSINA_TELEMETRY__S3__SECRET_ACCESS_KEY", "s3cr3t-value")

    settings = load_settings()

    s3 = settings.telemetry.s3
    assert s3.enabled is True
    assert s3.bucket == "ansina-heart-corpus"
    assert s3.endpoint_url == "https://abc123.r2.cloudflarestorage.com"
    assert s3.region == "auto"
    assert s3.key_prefix == "prod"
    assert s3.access_key_id is not None
    assert s3.access_key_id.get_secret_value() == "AKIAEXAMPLE"
    assert s3.secret_access_key is not None
    assert s3.secret_access_key.get_secret_value() == "s3cr3t-value"
    assert "s3cr3t-value" not in repr(settings)
    assert "s3cr3t-value" not in str(settings)


def test_telemetry_s3_enabled_with_no_bucket_still_loads(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #59 AC: a missing/invalid `[telemetry.s3]` config must degrade to a
    *logged upload failure*, never a boot-time `ConfigError` — unlike
    `OidcSettings`/`CorsSettings`, `S3Settings` has no `enabled=True`-requires-X
    `model_validator`. `heart.eval.storage.build_report_storage` is what validates
    coherence instead, at upload time.
    """
    monkeypatch.setenv("ANSINA_TELEMETRY__S3__ENABLED", "true")

    settings = load_settings()

    assert settings.telemetry.s3.enabled is True
    assert settings.telemetry.s3.bucket == ""


def test_telemetry_producer_defaults(clean_env: None, tmp_cwd: Path) -> None:
    """Issue #61's new top-level `[telemetry]` keys — `enabled = false` is the
    default, matching `[heart]`/`[security.oidc]`/`[security.cors]`'s own
    "off means nothing happens" shape.
    """
    settings = load_settings()

    telemetry = settings.telemetry
    assert telemetry.enabled is False
    assert telemetry.host_id == ""
    assert telemetry.spool_dir.is_absolute()
    assert telemetry.spool_dir.name == "telemetry"
    assert telemetry.sample_interval_seconds == 60.0
    assert telemetry.max_file_bytes == 1_048_576
    assert telemetry.max_spool_bytes == 104_857_600
    assert telemetry.retention_hours == 168


def test_telemetry_spool_dir_expands_and_resolves_like_database_path(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_TELEMETRY__SPOOL_DIR", "~/my-telemetry")

    settings = load_settings()

    assert settings.telemetry.spool_dir.is_absolute()
    assert "~" not in str(settings.telemetry.spool_dir)
    assert settings.telemetry.spool_dir == Path("~/my-telemetry").expanduser()


def test_telemetry_producer_env_vars_round_trip(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_TELEMETRY__ENABLED", "true")
    monkeypatch.setenv("ANSINA_TELEMETRY__HOST_ID", "mac-mini-m4")
    monkeypatch.setenv("ANSINA_TELEMETRY__SPOOL_DIR", str(tmp_cwd / "spool"))
    monkeypatch.setenv("ANSINA_TELEMETRY__SAMPLE_INTERVAL_SECONDS", "15")
    monkeypatch.setenv("ANSINA_TELEMETRY__MAX_FILE_BYTES", "2000")
    monkeypatch.setenv("ANSINA_TELEMETRY__MAX_SPOOL_BYTES", "20000")
    monkeypatch.setenv("ANSINA_TELEMETRY__RETENTION_HOURS", "72")

    settings = load_settings()

    telemetry = settings.telemetry
    assert telemetry.enabled is True
    assert telemetry.host_id == "mac-mini-m4"
    assert telemetry.spool_dir == (tmp_cwd / "spool").resolve()
    assert telemetry.sample_interval_seconds == 15.0
    assert telemetry.max_file_bytes == 2000
    assert telemetry.max_spool_bytes == 20000
    assert telemetry.retention_hours == 72


def test_telemetry_max_file_bytes_exceeding_max_spool_bytes_is_refused(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_TELEMETRY__MAX_FILE_BYTES", "2000")
    monkeypatch.setenv("ANSINA_TELEMETRY__MAX_SPOOL_BYTES", "1000")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "telemetry.max_file_bytes" in message
    assert "telemetry.max_spool_bytes" in message


def test_telemetry_max_file_bytes_equal_to_max_spool_bytes_is_accepted(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_TELEMETRY__MAX_FILE_BYTES", "1000")
    monkeypatch.setenv("ANSINA_TELEMETRY__MAX_SPOOL_BYTES", "1000")

    settings = load_settings()

    assert settings.telemetry.max_file_bytes == 1000
    assert settings.telemetry.max_spool_bytes == 1000


def test_dev_mode_defaults(clean_env: None, tmp_cwd: Path) -> None:
    """Issue #62's new top-level `[dev]` keys — `enabled = false` is the default,
    matching `[heart]`/`[telemetry]`'s own "off means nothing happens" shape.
    """
    settings = load_settings()

    dev = settings.dev
    assert dev.enabled is False
    assert dev.vector_binary == "vector"
    assert dev.vector_config.is_absolute()
    assert dev.vector_config.name == "vector.toml"
    assert dev.liveness_delay_seconds == 1.0
    assert dev.shutdown_timeout_seconds == 5.0
    assert dev.validate_timeout_seconds == 30.0


def test_dev_mode_vector_config_expands_and_resolves_like_database_path(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_DEV__VECTOR_CONFIG", "~/my-vector.toml")

    settings = load_settings()

    assert settings.dev.vector_config.is_absolute()
    assert "~" not in str(settings.dev.vector_config)
    assert settings.dev.vector_config == Path("~/my-vector.toml").expanduser()


def test_dev_mode_env_vars_round_trip(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_DEV__ENABLED", "true")
    monkeypatch.setenv("ANSINA_DEV__VECTOR_BINARY", "/opt/vector/bin/vector")
    monkeypatch.setenv("ANSINA_DEV__VECTOR_CONFIG", str(tmp_cwd / "vector.toml"))
    monkeypatch.setenv("ANSINA_DEV__LIVENESS_DELAY_SECONDS", "2.5")
    monkeypatch.setenv("ANSINA_DEV__SHUTDOWN_TIMEOUT_SECONDS", "10")
    monkeypatch.setenv("ANSINA_DEV__VALIDATE_TIMEOUT_SECONDS", "45")

    settings = load_settings()

    dev = settings.dev
    assert dev.enabled is True
    assert dev.vector_binary == "/opt/vector/bin/vector"
    assert dev.vector_config == (tmp_cwd / "vector.toml").resolve()
    assert dev.liveness_delay_seconds == 2.5
    assert dev.shutdown_timeout_seconds == 10.0
    assert dev.validate_timeout_seconds == 45.0


def test_load_settings_overrides_sets_only_the_given_field(
    clean_env: None, tmp_cwd: Path
) -> None:
    """`overrides` (issue #62, `__main__.py --dev`'s own seam) must behave like a
    highest-priority config *source*, not a second, parallel mechanism — every
    other field keeps resolving from its own default/env/file the normal way.
    """
    settings = load_settings(overrides={"dev": {"enabled": True}})

    assert settings.dev.enabled is True
    assert settings.security.enabled is True  # untouched by the override
    assert settings.server.host == "127.0.0.1"


def test_load_settings_overrides_defaults_to_none(
    clean_env: None, tmp_cwd: Path
) -> None:
    settings = load_settings()

    assert settings.dev.enabled is False


def test_load_settings_overrides_still_respects_env_for_other_fields(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_SERVER__PORT", "9999")

    settings = load_settings(overrides={"dev": {"enabled": True}})

    assert settings.dev.enabled is True
    assert settings.server.port == 9999


# --- issue #72: [heart.tick.fault_injection] ----------------------------------------


def test_fault_injection_disabled_by_default(clean_env: None, tmp_cwd: Path) -> None:
    settings = load_settings()

    assert settings.heart.tick.fault_injection.enabled is False
    assert settings.heart.tick.fault_injection.schedule_path is None


def test_fault_injection_enabled_with_schedule_path_loads_fine(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__TICK__FAULT_INJECTION__ENABLED", "true")
    monkeypatch.setenv(
        "ANSINA_HEART__TICK__FAULT_INJECTION__SCHEDULE_PATH", "fault-schedule.json"
    )

    settings = load_settings()

    assert settings.heart.tick.fault_injection.enabled is True
    assert settings.heart.tick.fault_injection.schedule_path == (
        tmp_cwd / "fault-schedule.json"
    )


def test_fault_injection_enabled_without_schedule_path_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__TICK__FAULT_INJECTION__ENABLED", "true")

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "heart.tick.fault_injection.schedule_path" in str(exc_info.value)


def test_fault_injection_schedule_path_expands_and_resolves_like_database_path(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_HEART__TICK__FAULT_INJECTION__ENABLED", "true")
    monkeypatch.setenv(
        "ANSINA_HEART__TICK__FAULT_INJECTION__SCHEDULE_PATH", "~/schedules/x.json"
    )

    settings = load_settings()

    schedule_path = settings.heart.tick.fault_injection.schedule_path
    assert schedule_path is not None
    assert schedule_path.is_absolute()
    assert "~" not in str(schedule_path)
    assert schedule_path == Path("~/schedules/x.json").expanduser()


def test_fault_injection_settings_disabled_accepts_a_none_schedule_path_directly() -> (
    None
):
    """`_validate_enabled_requires_schedule`'s early return for `enabled=False` —
    `FaultInjectionSettings` can be constructed directly with every field left at
    its default.
    """
    settings = FaultInjectionSettings()

    assert settings.enabled is False
    assert settings.schedule_path is None


def test_fault_injection_schedule_path_validator_passes_through_an_explicit_none() -> (
    None
):
    """`_resolve_schedule_path`'s own `value is None` branch — exercised only when
    `None` is an *explicit* value to validate, not merely the unvalidated default.
    """
    settings = FaultInjectionSettings(schedule_path=None)

    assert settings.schedule_path is None


# --- issue #74: [opencode] / [opencode.permission] ------------------------------


def test_opencode_defaults(clean_env: None, tmp_cwd: Path) -> None:
    """`enabled = false` is the default, matching `[heart]`/`[telemetry]`/`[dev]`'s
    own "off means nothing happens" shape.
    """
    settings = load_settings()

    opencode = settings.opencode
    assert opencode.enabled is False
    assert opencode.binary == "opencode"
    assert opencode.required_version_prefix == ""
    assert opencode.workspace_dir.is_absolute()
    assert opencode.isolate_home is True
    assert opencode.provider_api_key_env == ""
    assert opencode.provider_api_key is None
    assert opencode.provider_base_url == ""
    assert opencode.inherit_env_names == ()
    assert opencode.preflight_timeout_seconds == 30.0
    assert opencode.run_timeout_seconds == 900.0
    assert opencode.shutdown_timeout_seconds == 10.0
    assert opencode.max_concurrent_runs == 1
    assert opencode.queue_max_depth == 10
    assert opencode.max_prompt_chars == 100_000
    assert opencode.max_event_bytes == 65_536
    assert opencode.max_run_output_bytes == 10_485_760
    assert opencode.model == ""
    assert opencode.agent == ""
    assert opencode.auto_approve is True
    assert opencode.server_port == 4096
    assert opencode.server_startup_timeout_seconds == 30.0

    permission = opencode.permission
    assert permission.default == "deny"
    assert permission.read == "allow"
    assert permission.edit == "workspace"
    assert permission.bash == "allowlist"
    assert permission.bash_allowlist == (
        "git status*",
        "git diff*",
        "git log*",
        "ls*",
        "cat*",
        "rg*",
    )
    assert permission.bash_denylist == (
        "rm *",
        "sudo *",
        "curl *",
        "wget *",
        "ssh *",
        "git push*",
    )
    assert permission.bash_deny == ()
    assert permission.webfetch == "deny"
    assert permission.websearch == "deny"
    assert permission.external_directory == "deny"
    assert permission.additional == {}


def test_opencode_workspace_dir_expands_user_home(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_OPENCODE__WORKSPACE_DIR", "~/opencode-workspace")

    settings = load_settings()

    assert settings.opencode.workspace_dir == Path.home() / "opencode-workspace"


def test_opencode_workspace_dir_resolves_relative_to_cwd(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_OPENCODE__WORKSPACE_DIR", "nested/opencode-workspace")

    settings = load_settings()

    assert settings.opencode.workspace_dir == tmp_cwd / "nested" / "opencode-workspace"


def test_opencode_env_vars_round_trip(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_TELEMETRY__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__BINARY", "/opt/opencode/bin/opencode")
    monkeypatch.setenv("ANSINA_OPENCODE__REQUIRED_VERSION_PREFIX", "1.")
    monkeypatch.setenv(
        "ANSINA_OPENCODE__WORKSPACE_DIR", str(tmp_cwd / "opencode-workspace")
    )
    monkeypatch.setenv("ANSINA_OPENCODE__ISOLATE_HOME", "false")
    monkeypatch.setenv("ANSINA_OPENCODE__PROVIDER_API_KEY_ENV", "ANTHROPIC_API_KEY")
    monkeypatch.setenv("ANSINA_OPENCODE__PROVIDER_API_KEY", "sk-real-key-0123456789")
    monkeypatch.setenv(
        "ANSINA_OPENCODE__PROVIDER_BASE_URL", "https://litellm.example.com/v1"
    )
    monkeypatch.setenv(
        "ANSINA_OPENCODE__INHERIT_ENV_NAMES", '["CUSTOM_PROXY", "HTTP_PROXY"]'
    )
    monkeypatch.setenv("ANSINA_OPENCODE__PREFLIGHT_TIMEOUT_SECONDS", "45")
    monkeypatch.setenv("ANSINA_OPENCODE__RUN_TIMEOUT_SECONDS", "120")
    monkeypatch.setenv("ANSINA_OPENCODE__SHUTDOWN_TIMEOUT_SECONDS", "3")
    monkeypatch.setenv("ANSINA_OPENCODE__MAX_CONCURRENT_RUNS", "2")
    monkeypatch.setenv("ANSINA_OPENCODE__QUEUE_MAX_DEPTH", "4")
    monkeypatch.setenv("ANSINA_OPENCODE__MAX_PROMPT_CHARS", "500")
    monkeypatch.setenv("ANSINA_OPENCODE__MAX_EVENT_BYTES", "1024")
    monkeypatch.setenv("ANSINA_OPENCODE__MAX_RUN_OUTPUT_BYTES", "2048")
    monkeypatch.setenv("ANSINA_OPENCODE__MODEL", "anthropic/claude")
    monkeypatch.setenv("ANSINA_OPENCODE__AGENT", "build")
    monkeypatch.setenv("ANSINA_OPENCODE__AUTO_APPROVE", "false")

    settings = load_settings()

    opencode = settings.opencode
    assert opencode.enabled is True
    assert opencode.binary == "/opt/opencode/bin/opencode"
    assert opencode.required_version_prefix == "1."
    assert opencode.workspace_dir == (tmp_cwd / "opencode-workspace").resolve()
    assert opencode.isolate_home is False
    assert opencode.provider_api_key_env == "ANTHROPIC_API_KEY"
    assert opencode.provider_api_key is not None
    assert opencode.provider_api_key.get_secret_value() == "sk-real-key-0123456789"
    assert opencode.provider_base_url == "https://litellm.example.com/v1"
    assert opencode.inherit_env_names == ("CUSTOM_PROXY", "HTTP_PROXY")
    assert opencode.preflight_timeout_seconds == 45.0
    assert opencode.run_timeout_seconds == 120.0
    assert opencode.shutdown_timeout_seconds == 3.0
    assert opencode.max_concurrent_runs == 2
    assert opencode.queue_max_depth == 4
    assert opencode.max_prompt_chars == 500
    assert opencode.max_event_bytes == 1024
    assert opencode.max_run_output_bytes == 2048
    assert opencode.model == "anthropic/claude"
    assert opencode.agent == "build"
    assert opencode.auto_approve is False


def test_opencode_permission_env_vars_round_trip(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_OPENCODE__PERMISSION__DEFAULT", "allow")
    monkeypatch.setenv("ANSINA_OPENCODE__PERMISSION__READ", "deny")
    monkeypatch.setenv("ANSINA_OPENCODE__PERMISSION__EDIT", "deny")
    monkeypatch.setenv("ANSINA_OPENCODE__PERMISSION__BASH", "allow")
    monkeypatch.setenv(
        "ANSINA_OPENCODE__PERMISSION__BASH_ALLOWLIST", '["git *", "ls*"]'
    )
    monkeypatch.setenv("ANSINA_OPENCODE__PERMISSION__BASH_DENYLIST", '["rm *"]')
    monkeypatch.setenv("ANSINA_OPENCODE__PERMISSION__WEBFETCH", "allow")
    monkeypatch.setenv("ANSINA_OPENCODE__PERMISSION__WEBSEARCH", "allow")
    monkeypatch.setenv("ANSINA_OPENCODE__PERMISSION__EXTERNAL_DIRECTORY", "allow")
    monkeypatch.setenv(
        "ANSINA_OPENCODE__PERMISSION__ADDITIONAL", '{"glob": "allow", "grep": "deny"}'
    )

    settings = load_settings()

    permission = settings.opencode.permission
    assert permission.default == "allow"
    assert permission.read == "deny"
    assert permission.edit == "deny"
    assert permission.bash == "allow"
    assert permission.bash_allowlist == ("git *", "ls*")
    assert permission.bash_denylist == ("rm *",)
    assert permission.webfetch == "allow"
    assert permission.websearch == "allow"
    assert permission.external_directory == "allow"
    assert permission.additional == {"glob": "allow", "grep": "deny"}


def test_opencode_bash_denylist_mode_and_bash_deny_load_from_env(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_OPENCODE__PERMISSION__BASH", "denylist")
    monkeypatch.setenv("ANSINA_OPENCODE__PERMISSION__BASH_DENY", '["npm publish*"]')

    permission = load_settings().opencode.permission

    assert permission.bash == "denylist"
    assert permission.bash_deny == ("npm publish*",)


@pytest.mark.parametrize("key", ["bash", "shell"])
def test_opencode_bash_denylist_refuses_additional_naming_bash(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.setenv("ANSINA_OPENCODE__PERMISSION__BASH", "denylist")
    monkeypatch.setenv(
        "ANSINA_OPENCODE__PERMISSION__ADDITIONAL", f'{{"{key}": "allow"}}'
    )

    with pytest.raises(ConfigError, match="mandatory deny floor"):
        load_settings()


def test_opencode_additional_may_name_bash_outside_denylist_mode(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_OPENCODE__PERMISSION__ADDITIONAL", '{"bash": "deny"}')

    assert load_settings().opencode.permission.additional == {"bash": "deny"}


def test_opencode_provider_api_key_in_toml_file_rejected(
    clean_env: None, tmp_cwd: Path
) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        '[opencode]\nprovider_api_key = "sk-leaked-in-toml"\n', encoding="utf-8"
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "opencode.provider_api_key" in str(exc_info.value)
    assert "sk-leaked-in-toml" not in str(exc_info.value)


@pytest.mark.parametrize(
    "unsafe_name",
    [
        "ANSINA_SECURITY__API_TOKEN",
        "ansina_brain__api_key",  # case-insensitive ANSINA_ prefix
        "AWS_SECRET_ACCESS_KEY",
        "aws_access_key_id",  # case-insensitive AWS_ prefix
        "STRIPE_API_KEY",
        "MY_APP_SECRET",
        "GITHUB_TOKEN",
    ],
)
def test_opencode_inherit_env_names_rejects_an_unsafe_name(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch, unsafe_name: str
) -> None:
    monkeypatch.setenv("ANSINA_OPENCODE__INHERIT_ENV_NAMES", f'["{unsafe_name}"]')

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "opencode.inherit_env_names" in str(exc_info.value)


def test_opencode_inherit_env_names_accepts_a_safe_name(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_OPENCODE__INHERIT_ENV_NAMES", '["CUSTOM_PROXY"]')

    settings = load_settings()

    assert settings.opencode.inherit_env_names == ("CUSTOM_PROXY",)


def test_opencode_secret_env_names_defaults_to_empty(
    clean_env: None, tmp_cwd: Path
) -> None:
    assert load_settings().opencode.secret_env_names == ()


def test_opencode_secret_env_names_accepts_token_shaped_names(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "ANSINA_OPENCODE__SECRET_ENV_NAMES", '["MULTICA_TOKEN", "GITHUB_TOKEN"]'
    )

    settings = load_settings()

    assert settings.opencode.secret_env_names == ("MULTICA_TOKEN", "GITHUB_TOKEN")


@pytest.mark.parametrize(
    "ansina_name", ["ANSINA_SECURITY__API_TOKEN", "ansina_brain__api_key"]
)
def test_opencode_secret_env_names_rejects_an_ansina_name(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch, ansina_name: str
) -> None:
    monkeypatch.setenv("ANSINA_OPENCODE__SECRET_ENV_NAMES", f'["{ansina_name}"]')

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "opencode.secret_env_names" in str(exc_info.value)


def test_opencode_a_name_in_both_env_lists_is_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_OPENCODE__INHERIT_ENV_NAMES", '["CUSTOM_PROXY"]')
    monkeypatch.setenv("ANSINA_OPENCODE__SECRET_ENV_NAMES", '["CUSTOM_PROXY"]')

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "CUSTOM_PROXY" in message
    assert "inherit_env_names" in message


def test_opencode_workspace_inside_an_ansina_checkout_is_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A synthetic checkout, not the real one this code runs from — isolates
    `_validate_workspace_outside_ansina_checkout`'s first probe (walking *up*
    from `workspace_dir` itself) from its second.
    """
    fake_checkout = tmp_cwd / "fake-ansina"
    fake_checkout.mkdir()
    (fake_checkout / "pyproject.toml").write_text(
        '[project]\nname = "ansina"\n', encoding="utf-8"
    )
    monkeypatch.setenv("ANSINA_TELEMETRY__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__ENABLED", "true")
    monkeypatch.setenv(
        "ANSINA_OPENCODE__WORKSPACE_DIR", str(fake_checkout / "nested" / "workspace")
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "opencode.workspace_dir" in str(exc_info.value)
    assert "is, or is inside, an ansina checkout" in str(exc_info.value)


def test_opencode_workspace_containing_this_running_checkout_is_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolates the second probe (does *this running code's own* checkout sit
    inside `workspace_dir`?) by pointing `workspace_dir` at the real
    checkout's own parent directory — found the same way the implementation
    itself finds it (`_repo_root_named`, walking up from `settings.py`'s own
    file), never a hardcoded path, so this test is host-independent.
    """
    import ansina.config.settings as settings_module

    checkout_root = settings_module._repo_root_named(
        Path(settings_module.__file__).resolve(), "ansina"
    )
    assert checkout_root is not None, "this test must run from a real ansina checkout"
    monkeypatch.setenv("ANSINA_TELEMETRY__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__WORKSPACE_DIR", str(checkout_root.parent))

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "opencode.workspace_dir" in str(exc_info.value)
    assert "contains this running ansina checkout" in str(exc_info.value)


def test_opencode_workspace_check_ignores_a_malformed_pyproject_toml(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed/unparseable `pyproject.toml` sitting above `workspace_dir`
    must never crash the check (`_project_name_at`'s own `except` branch) —
    it's treated as a non-match, same as any file that doesn't name this
    project at all.
    """
    unrelated = tmp_cwd / "unrelated-project"
    unrelated.mkdir()
    (unrelated / "pyproject.toml").write_text("not valid toml [[[", encoding="utf-8")
    monkeypatch.setenv("ANSINA_TELEMETRY__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__WORKSPACE_DIR", str(unrelated / "workspace"))

    settings = load_settings()

    assert settings.opencode.workspace_dir == unrelated / "workspace"


def test_opencode_workspace_check_ignores_a_pyproject_toml_with_no_project_table(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unrelated = tmp_cwd / "no-project-table"
    unrelated.mkdir()
    (unrelated / "pyproject.toml").write_text(
        "[tool.something]\nkey = 1\n", encoding="utf-8"
    )
    monkeypatch.setenv("ANSINA_TELEMETRY__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__WORKSPACE_DIR", str(unrelated / "workspace"))

    settings = load_settings()

    assert settings.opencode.workspace_dir == unrelated / "workspace"


def test_opencode_workspace_check_ignores_a_pyproject_toml_naming_another_project(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unrelated = tmp_cwd / "other-project"
    unrelated.mkdir()
    (unrelated / "pyproject.toml").write_text(
        '[project]\nname = "some-other-project"\n', encoding="utf-8"
    )
    monkeypatch.setenv("ANSINA_TELEMETRY__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__WORKSPACE_DIR", str(unrelated / "workspace"))

    settings = load_settings()

    assert settings.opencode.workspace_dir == unrelated / "workspace"


def test_opencode_workspace_check_is_skipped_when_disabled(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`opencode.enabled = false` (the default) must never fail to load just
    because `workspace_dir` happens to sit inside an unrelated checkout on
    this machine — the check is gated on `enabled`, not unconditional.
    """
    fake_checkout = tmp_cwd / "fake-ansina"
    fake_checkout.mkdir()
    (fake_checkout / "pyproject.toml").write_text(
        '[project]\nname = "ansina"\n', encoding="utf-8"
    )
    monkeypatch.setenv(
        "ANSINA_OPENCODE__WORKSPACE_DIR", str(fake_checkout / "workspace")
    )

    settings = load_settings()

    assert settings.opencode.enabled is False
    assert settings.opencode.workspace_dir == fake_checkout / "workspace"


def _enable_opencode(
    tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch, **env: str
) -> None:
    monkeypatch.setenv("ANSINA_TELEMETRY__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__WORKSPACE_DIR", str(tmp_cwd / "workspace"))
    for name, value in env.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize("raw", [None, ""])
def test_opencode_skills_dir_unset_or_empty_means_none(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch, raw: str | None
) -> None:
    _enable_opencode(tmp_cwd, monkeypatch)
    if raw is not None:
        monkeypatch.setenv("ANSINA_OPENCODE__SKILLS_DIR", raw)

    assert load_settings().opencode.skills_dir is None


def test_opencode_skills_dir_expands_user_home_and_resolves(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_cwd / "home"
    (home / "ansina-skills").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    _enable_opencode(
        tmp_cwd, monkeypatch, ANSINA_OPENCODE__SKILLS_DIR="~/ansina-skills"
    )

    assert load_settings().opencode.skills_dir == (home / "ansina-skills").resolve()


def test_opencode_skills_dir_accepts_a_path_object(tmp_cwd: Path) -> None:
    (tmp_cwd / "skills").mkdir()

    settings = OpencodeSettings(skills_dir=tmp_cwd / "skills")

    assert settings.skills_dir == (tmp_cwd / "skills").resolve()


def test_opencode_skills_dir_rejects_a_non_path_value() -> None:
    with pytest.raises(ValueError, match="must be a path"):
        OpencodeSettings(skills_dir=5)  # type: ignore[arg-type]


def test_opencode_skills_dir_that_is_not_a_directory_is_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_opencode(
        tmp_cwd, monkeypatch, ANSINA_OPENCODE__SKILLS_DIR=str(tmp_cwd / "missing")
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "opencode.skills_dir" in str(exc_info.value)
    assert "is not a directory" in str(exc_info.value)


@pytest.mark.parametrize(
    "relative", ["workspace", "workspace/skills", "."], ids=["is", "inside", "contains"]
)
def test_opencode_skills_dir_overlapping_the_workspace_is_rejected(
    clean_env: None,
    tmp_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    relative: str,
) -> None:
    (tmp_cwd / "workspace" / "skills").mkdir(parents=True)
    _enable_opencode(
        tmp_cwd,
        monkeypatch,
        ANSINA_OPENCODE__SKILLS_DIR=str(tmp_cwd / relative),
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "opencode.skills_dir" in str(exc_info.value)
    assert "overlaps opencode.workspace_dir" in str(exc_info.value)


def test_opencode_skills_dir_inside_an_ansina_checkout_is_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_checkout = tmp_cwd / "fake-ansina"
    (fake_checkout / "skills").mkdir(parents=True)
    (fake_checkout / "pyproject.toml").write_text(
        '[project]\nname = "ansina"\n', encoding="utf-8"
    )
    _enable_opencode(
        tmp_cwd,
        monkeypatch,
        ANSINA_OPENCODE__SKILLS_DIR=str(fake_checkout / "skills"),
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "opencode.skills_dir" in str(exc_info.value)
    assert "is, or is inside, an ansina checkout" in str(exc_info.value)


def test_opencode_skills_dir_containing_this_running_checkout_is_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ansina.config.settings as settings_module

    checkout_root = settings_module._repo_root_named(
        Path(settings_module.__file__).resolve(), "ansina"
    )
    assert checkout_root is not None, "this test must run from a real ansina checkout"
    _enable_opencode(
        tmp_cwd,
        monkeypatch,
        ANSINA_OPENCODE__SKILLS_DIR=str(checkout_root.parent),
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "opencode.skills_dir" in str(exc_info.value)
    assert "contains this running ansina checkout" in str(exc_info.value)


def test_opencode_skills_dir_checks_are_skipped_when_disabled(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_OPENCODE__SKILLS_DIR", str(tmp_cwd / "missing"))

    assert load_settings().opencode.skills_dir == tmp_cwd / "missing"


def test_opencode_valid_skills_dir_outside_workspace_and_checkout_loads(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_cwd / "skills").mkdir()
    _enable_opencode(
        tmp_cwd, monkeypatch, ANSINA_OPENCODE__SKILLS_DIR=str(tmp_cwd / "skills")
    )

    assert load_settings().opencode.skills_dir == tmp_cwd / "skills"


@pytest.mark.parametrize("raw", [None, ""])
def test_opencode_agents_md_path_unset_or_empty_means_none(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch, raw: str | None
) -> None:
    _enable_opencode(tmp_cwd, monkeypatch)
    if raw is not None:
        monkeypatch.setenv("ANSINA_OPENCODE__AGENTS_MD_PATH", raw)

    assert load_settings().opencode.agents_md_path is None


def test_opencode_agents_md_path_expands_user_home_and_resolves(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_cwd / "home"
    home.mkdir()
    (home / "rules.md").write_text("rules", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    _enable_opencode(tmp_cwd, monkeypatch, ANSINA_OPENCODE__AGENTS_MD_PATH="~/rules.md")

    assert load_settings().opencode.agents_md_path == (home / "rules.md").resolve()


def test_opencode_agents_md_path_accepts_a_path_object(tmp_cwd: Path) -> None:
    (tmp_cwd / "rules.md").write_text("rules", encoding="utf-8")

    settings = OpencodeSettings(agents_md_path=tmp_cwd / "rules.md")

    assert settings.agents_md_path == (tmp_cwd / "rules.md").resolve()


def test_opencode_agents_md_path_rejects_a_non_path_value() -> None:
    with pytest.raises(ValueError, match="must be a path"):
        OpencodeSettings(agents_md_path=5)  # type: ignore[arg-type]


@pytest.mark.parametrize("kind", ["missing", "directory"])
def test_opencode_agents_md_path_that_is_not_a_file_is_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    path = tmp_cwd / "rules"
    if kind == "directory":
        path.mkdir()
    _enable_opencode(tmp_cwd, monkeypatch, ANSINA_OPENCODE__AGENTS_MD_PATH=str(path))

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "opencode.agents_md_path" in str(exc_info.value)
    assert "is not a file" in str(exc_info.value)


def test_opencode_agents_md_path_inside_the_workspace_is_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_cwd / "workspace").mkdir()
    (tmp_cwd / "workspace" / "AGENTS.md").write_text("rules", encoding="utf-8")
    _enable_opencode(
        tmp_cwd,
        monkeypatch,
        ANSINA_OPENCODE__AGENTS_MD_PATH=str(tmp_cwd / "workspace" / "AGENTS.md"),
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "opencode.agents_md_path" in str(exc_info.value)
    assert "is inside opencode.workspace_dir" in str(exc_info.value)


def test_opencode_agents_md_path_inside_an_ansina_checkout_is_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_checkout = tmp_cwd / "fake-ansina"
    fake_checkout.mkdir()
    (fake_checkout / "pyproject.toml").write_text(
        '[project]\nname = "ansina"\n', encoding="utf-8"
    )
    (fake_checkout / "AGENTS.md").write_text("ansina's own", encoding="utf-8")
    _enable_opencode(
        tmp_cwd,
        monkeypatch,
        ANSINA_OPENCODE__AGENTS_MD_PATH=str(fake_checkout / "AGENTS.md"),
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "opencode.agents_md_path" in str(exc_info.value)
    assert "is, or is inside, an ansina checkout" in str(exc_info.value)


def test_opencode_agents_md_path_symlinked_into_the_checkout_is_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_checkout = tmp_cwd / "fake-ansina"
    fake_checkout.mkdir()
    (fake_checkout / "pyproject.toml").write_text(
        '[project]\nname = "ansina"\n', encoding="utf-8"
    )
    (fake_checkout / "AGENTS.md").write_text("ansina's own", encoding="utf-8")
    link = tmp_cwd / "innocent.md"
    link.symlink_to(fake_checkout / "AGENTS.md")
    _enable_opencode(tmp_cwd, monkeypatch, ANSINA_OPENCODE__AGENTS_MD_PATH=str(link))

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "is, or is inside, an ansina checkout" in str(exc_info.value)


def test_opencode_agents_md_path_checks_are_skipped_when_disabled(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_OPENCODE__AGENTS_MD_PATH", str(tmp_cwd / "missing"))

    assert load_settings().opencode.agents_md_path == tmp_cwd / "missing"


def test_opencode_valid_agents_md_path_outside_workspace_and_checkout_loads(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_cwd / "rules.md").write_text("rules", encoding="utf-8")
    _enable_opencode(
        tmp_cwd, monkeypatch, ANSINA_OPENCODE__AGENTS_MD_PATH=str(tmp_cwd / "rules.md")
    )

    assert load_settings().opencode.agents_md_path == tmp_cwd / "rules.md"


def test_opencode_enabled_without_telemetry_rejected(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`Settings._refuse_unobserved_executor` — the `OidcSettings`/
    `CorsSettings` fail-loudly posture, not `S3Settings`/`DevSettings`'s
    degrade-gracefully one: an unobserved executor is refused outright.
    """
    monkeypatch.setenv("ANSINA_OPENCODE__ENABLED", "true")
    monkeypatch.setenv(
        "ANSINA_OPENCODE__WORKSPACE_DIR", str(tmp_cwd / "opencode-workspace")
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "opencode.enabled" in str(exc_info.value)
    assert "telemetry.enabled" in str(exc_info.value)


def test_opencode_enabled_with_telemetry_enabled_loads_fine(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_TELEMETRY__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__ENABLED", "true")
    monkeypatch.setenv(
        "ANSINA_OPENCODE__WORKSPACE_DIR", str(tmp_cwd / "opencode-workspace")
    )

    settings = load_settings()

    assert settings.opencode.enabled is True
    assert settings.telemetry.enabled is True


def test_opencode_queue_max_depth_below_max_concurrent_runs_rejected() -> None:
    """`OpencodeSettings._validate_run_limits` — a backlog smaller than the
    concurrency it's meant to queue behind would make no call ever actually
    wait, silently turning `queue_max_depth` into a no-op. Checked
    unconditionally, the same `TelemetrySettings._validate_file_fits_in_spool`
    shape — not gated on `enabled`, since a nonsensical pair of limits is
    wrong regardless of whether the section is in use.
    """
    with pytest.raises(ConfigError) as exc_info:
        OpencodeSettings(max_concurrent_runs=4, queue_max_depth=2)

    assert "opencode.queue_max_depth" in str(exc_info.value)
    assert "opencode.max_concurrent_runs" in str(exc_info.value)


def test_opencode_max_event_bytes_above_max_run_output_bytes_rejected() -> None:
    """A single line allowed to exceed the whole-run cap would make that cap
    unenforceable on its very first oversized line.
    """
    with pytest.raises(ConfigError) as exc_info:
        OpencodeSettings(max_event_bytes=2048, max_run_output_bytes=1024)

    assert "opencode.max_event_bytes" in str(exc_info.value)
    assert "opencode.max_run_output_bytes" in str(exc_info.value)


def test_opencode_run_limits_accept_the_equal_boundary() -> None:
    """`queue_max_depth == max_concurrent_runs` and `max_event_bytes ==
    max_run_output_bytes` are both legitimate (every call always waits on the
    semaphore briefly; one line may consume the whole run's own cap) — only
    `<`/`>` are refused, not `<=`/`>=`.
    """
    settings = OpencodeSettings(
        max_concurrent_runs=2,
        queue_max_depth=2,
        max_event_bytes=1024,
        max_run_output_bytes=1024,
    )

    assert settings.queue_max_depth == settings.max_concurrent_runs
    assert settings.max_event_bytes == settings.max_run_output_bytes


def test_opencode_settings_disabled_accepts_direct_construction() -> None:
    """`OpencodeSettings`/`OpencodePermissionSettings` can be constructed
    directly with every field left at its default — the same "disabled
    accepts directly" shape `FaultInjectionSettings()`/`CorsSettings()`/
    `OidcSettings()` already exercise above, proving neither model's own
    validators require a `Settings` tree around them to run (`ansina.
    dev.vector`-style modules build `Settings(opencode=OpencodeSettings(...))`
    directly in their own unit tests, never through `load_settings()`).
    """
    settings = OpencodeSettings()

    assert settings.enabled is False
    assert isinstance(settings.permission, OpencodePermissionSettings)


def test_opencode_runner_setting_is_gone_and_refused() -> None:
    """The CLI runner was removed (issue #107), so a leftover `runner = ...` is an
    unknown key: a loud startup error rather than a silently ignored setting.
    """
    with pytest.raises(ValidationError, match="runner"):
        OpencodeSettings(runner="http")  # type: ignore[call-arg]


@pytest.mark.parametrize("port", [0, 80, 1023, 65536])
def test_opencode_server_port_out_of_range_rejected(port: int) -> None:
    with pytest.raises(ValidationError):
        OpencodeSettings(server_port=port)


def test_opencode_server_startup_timeout_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        OpencodeSettings(server_startup_timeout_seconds=0)


def test_opencode_server_settings_override_via_env(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANSINA_OPENCODE__SERVER_PORT", "5055")
    monkeypatch.setenv("ANSINA_OPENCODE__SERVER_STARTUP_TIMEOUT_SECONDS", "12.5")

    settings = load_settings()

    assert settings.opencode.server_port == 5055
    assert settings.opencode.server_startup_timeout_seconds == 12.5


# --- [opencode.mcp.<name>] / issue #92 ---------------------------------------------


def _opencode_with_mcp(mcp: dict[str, Any]) -> OpencodeSettings:
    """Raw-dict entry point, so tests can pass malformed servers."""
    return OpencodeSettings.model_validate({"mcp": mcp})


def test_opencode_mcp_defaults_to_none() -> None:
    assert OpencodeSettings().mcp == {}


def test_opencode_mcp_loads_from_toml(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        "[opencode.mcp.multica]\n"
        'type = "local"\n'
        'command = ["multica-mcp", "--stdio"]\n'
        'environment = { MULTICA_TOKEN = "{env:MULTICA_TOKEN}", LOG_LEVEL = "info" }\n'
        "[opencode.mcp.gh]\n"
        'type = "remote"\n'
        'url = "https://mcp.example.test/sse"\n'
        "enabled = false\n"
    )

    mcp = load_settings().opencode.mcp

    assert mcp["multica"].command == ("multica-mcp", "--stdio")
    assert mcp["multica"].enabled is True
    assert mcp["multica"].environment["MULTICA_TOKEN"] == "{env:MULTICA_TOKEN}"
    assert mcp["gh"].url == "https://mcp.example.test/sse"
    assert mcp["gh"].enabled is False


@pytest.mark.parametrize("name", ["*", "a*", "a b", "a.b", "-a", "a?", "", "a/b"])
def test_opencode_mcp_rejects_a_name_that_could_widen_the_allow_glob(
    name: str,
) -> None:
    with pytest.raises(ValueError, match="server names must match"):
        _opencode_with_mcp({name: {"type": "remote", "url": "https://x.test/"}})


@pytest.mark.parametrize("name", ["multica", "gh-2", "Multica_Board", "9lives"])
def test_opencode_mcp_accepts_a_plain_name(name: str) -> None:
    settings = _opencode_with_mcp({name: {"type": "remote", "url": "https://x.test/"}})

    assert name in settings.mcp


@pytest.mark.parametrize(
    ("server", "message"),
    [
        ({"type": "stdio"}, "local"),
        ({"type": "local"}, "non-empty command"),
        ({"type": "local", "command": ["  "]}, "non-empty command"),
        ({"type": "local", "command": ["x"], "url": "https://x.test/"}, "no url"),
        ({"type": "remote"}, "http:// or https://"),
        ({"type": "remote", "url": "ftp://x.test/"}, "http:// or https://"),
        (
            {"type": "remote", "url": "https://x.test/", "command": ["x"]},
            "no command",
        ),
        (
            {"type": "remote", "url": "https://x.test/", "environment": {"A": "b"}},
            "no environment",
        ),
        ({"type": "local", "command": ["x"], "extra": 1}, "extra"),
    ],
)
def test_opencode_mcp_rejects_a_malformed_server(
    server: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _opencode_with_mcp({"s": server})


@pytest.mark.parametrize(
    ("server", "message"),
    [
        (
            {"type": "local", "command": ["x"], "environment": {"MY_TOKEN": "abc"}},
            "secret-shaped name",
        ),
        (
            {"type": "local", "command": ["x"], "environment": {"A_API_KEY": "abc"}},
            "secret-shaped name",
        ),
        (
            {
                "type": "local",
                "command": ["x"],
                "environment": {"NOTE": "ghp_" + "a1B2c3D4e5F6g7H8i9"},
            },
            "environment.NOTE looks like a credential",
        ),
        (
            {"type": "local", "command": ["x", "--token=abc123def456"]},
            r"command\[1\] looks like a credential",
        ),
        (
            {"type": "remote", "url": "https://x.test/sse?api_key=abc123def456"},
            "url looks like a credential",
        ),
        (
            {"type": "remote", "url": "https://user:pw@x.test/sse"},
            "must not carry credentials",
        ),
    ],
)
def test_opencode_mcp_rejects_a_secret_shaped_value(
    server: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _opencode_with_mcp({"s": server})


def test_opencode_mcp_accepts_an_env_template_for_a_secret_shaped_name() -> None:
    settings = _opencode_with_mcp(
        {
            "s": {
                "type": "local",
                "command": ["x"],
                "environment": {"GH_TOKEN": "{env:GITHUB_TOKEN}"},
            }
        }
    )

    assert settings.mcp["s"].environment["GH_TOKEN"] == "{env:GITHUB_TOKEN}"


def test_opencode_mcp_secret_in_toml_is_a_startup_error(
    clean_env: None, tmp_cwd: Path
) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        "[opencode.mcp.s]\n"
        'type = "local"\n'
        'command = ["x"]\n'
        'environment = { GITHUB_TOKEN = "literal-value" }\n'
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    assert "opencode.mcp.s" in str(exc_info.value)
    assert "GITHUB_TOKEN" in str(exc_info.value)
    assert "literal-value" not in str(exc_info.value)
    assert "got '***'" in str(exc_info.value)


_REMOTE_URL = "https://mcp.example.test/sse"


def test_opencode_mcp_remote_accepts_headers_built_from_templates() -> None:
    settings = _opencode_with_mcp(
        {
            "s": {
                "type": "remote",
                "url": _REMOTE_URL,
                "headers": {
                    "Authorization": "Bearer {env:MULTICA_TOKEN}",
                    "X-Api-Key": "{env:OTHER_KEY}",
                    "X-Team": "ops",
                },
            }
        }
    )

    assert settings.mcp["s"].headers["X-Team"] == "ops"


def test_opencode_mcp_local_takes_no_headers() -> None:
    with pytest.raises(ValueError, match="no headers"):
        _opencode_with_mcp(
            {"s": {"type": "local", "command": ["x"], "headers": {"X-A": "b"}}}
        )


@pytest.mark.parametrize(
    ("headers", "message"),
    [
        ({"Authorization": "Bearer abc123def456ghi"}, "secret-shaped name"),
        ({"X-Api-Key": "abc"}, "secret-shaped name"),
        ({"Cookie": "a=b"}, "secret-shaped name"),
        ({"X-Note": "ghp_" + "a1B2c3D4e5F6g7H8i9"}, "looks like a credential"),
        (
            {"Authorization": "ghp_" + "a1B2c3D4e5F6g7H8i9 {env:T}"},
            "looks like a credential",
        ),
        ({"Authorization": "Bearer {env:ANSINA_SECURITY__API_TOKEN}"}, "ANSINA_"),
        ({"Authorization": "Bearer {env:ansina_x}"}, "ANSINA_"),
    ],
)
def test_opencode_mcp_rejects_an_unsafe_header(
    headers: dict[str, str], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _opencode_with_mcp(
            {"s": {"type": "remote", "url": _REMOTE_URL, "headers": headers}}
        )


def test_opencode_mcp_rejects_an_ansina_variable_in_environment() -> None:
    with pytest.raises(ValueError, match="ANSINA_"):
        _opencode_with_mcp(
            {
                "s": {
                    "type": "local",
                    "command": ["x"],
                    "environment": {"K": "{env:ANSINA_BRAIN__API_KEY}"},
                }
            }
        )


def test_opencode_mcp_secret_env_names_come_from_enabled_servers() -> None:
    settings = _opencode_with_mcp(
        {
            "a": {
                "type": "remote",
                "url": _REMOTE_URL,
                "headers": {"Authorization": "Bearer {env:B_TOKEN}"},
            },
            "b": {
                "type": "local",
                "command": ["x"],
                "environment": {"K": "{env:A_TOKEN}", "L": "{env:B_TOKEN}", "M": "lit"},
            },
            "off": {
                "type": "remote",
                "url": _REMOTE_URL,
                "enabled": False,
                "headers": {"Authorization": "Bearer {env:C_TOKEN}"},
            },
        }
    )

    assert settings.mcp_secret_env_names == ("A_TOKEN", "B_TOKEN")
    assert settings.mcp["off"].env_references == frozenset({"C_TOKEN"})


def test_opencode_mcp_default_has_no_secret_env_names() -> None:
    assert OpencodeSettings().mcp_secret_env_names == ()


# --- issue #96: [opencode] timezone -------------------------------------------------


def test_opencode_timezone_defaults_to_the_host_zone() -> None:
    settings = OpencodeSettings()

    assert settings.timezone == ""
    assert settings.zone is None


def test_opencode_timezone_resolves_an_iana_zone() -> None:
    settings = OpencodeSettings(timezone="Europe/Madrid")

    assert settings.zone is not None
    assert settings.zone.key == "Europe/Madrid"


@pytest.mark.parametrize("bogus", ["Not/AZone", "../etc/passwd", "UTC+3 please"])
def test_opencode_timezone_rejects_an_unknown_zone(bogus: str) -> None:
    with pytest.raises(ValueError, match="IANA zone name"):
        OpencodeSettings(timezone=bogus)


# --- issue #97: [opencode.agenda] ----------------------------------------------------


def _agenda(**overrides: object) -> OpencodeAgendaSettings:
    base: dict[str, object] = {
        "enabled": True,
        "kickoff_prompt": "Start {weekday} {date}.",
        "continue_prompt": "Carry on.",
        "handoff_prompt": "Wrap up {date}.",
    }
    return OpencodeAgendaSettings.model_validate({**base, **overrides})


def test_opencode_agenda_defaults_to_a_no_op() -> None:
    agenda = OpencodeSettings().agenda

    assert agenda.enabled is False
    assert agenda.work_days == ("mon", "tue", "wed", "thu", "fri")
    assert agenda.work_start == time(9, 0)
    assert agenda.work_end == time(18, 0)
    assert (agenda.kickoff_prompt, agenda.continue_prompt, agenda.handoff_prompt) == (
        "",
        "",
        "",
    )


def test_opencode_agenda_accepts_a_complete_enabled_block() -> None:
    agenda = _agenda(work_days=["sat", "sun"], work_start="08:30", work_end="23:59")

    assert agenda.work_days == ("sat", "sun")
    assert agenda.work_start == time(8, 30)
    assert agenda.work_end == time(23, 59)


@pytest.mark.parametrize("bad", ["9:00", "24:00", "09:60", "09:00:00", "noon", "", 900])
def test_opencode_agenda_rejects_an_invalid_time(bad: object) -> None:
    with pytest.raises(ValueError, match='"HH:MM"'):
        _agenda(work_start=bad)
    with pytest.raises(ValueError, match='"HH:MM"'):
        _agenda(work_end=bad)


@pytest.mark.parametrize("bad", ["monday", "mo", "xyz", "MON"])
def test_opencode_agenda_rejects_an_unknown_weekday(bad: str) -> None:
    with pytest.raises(ValueError, match="work_days"):
        _agenda(work_days=["mon", bad])


def test_opencode_agenda_rejects_no_work_days() -> None:
    with pytest.raises(ValueError, match="work_days"):
        _agenda(work_days=[])


@pytest.mark.parametrize(
    ("start", "end"), [("09:00", "09:00"), ("18:00", "09:00"), ("22:00", "02:00")]
)
def test_opencode_agenda_rejects_start_not_before_end(start: str, end: str) -> None:
    with pytest.raises(ConfigError, match=r"work_start.*earlier than"):
        _agenda(work_start=start, work_end=end)


@pytest.mark.parametrize(
    "name", ["kickoff_prompt", "continue_prompt", "handoff_prompt"]
)
@pytest.mark.parametrize("empty", ["", "  \n\t"])
def test_opencode_agenda_enabled_requires_every_prompt(name: str, empty: str) -> None:
    with pytest.raises(ConfigError, match=f"agenda.{name}: must not be empty"):
        _agenda(**{name: empty})


def test_opencode_agenda_disabled_allows_empty_prompts() -> None:
    assert _agenda(enabled=False, kickoff_prompt="").kickoff_prompt == ""


@pytest.mark.parametrize(
    "template",
    [
        "{dat}",
        "{Date}",
        "{}",
        "{0}",
        "{date:>20}",
        "{date!r}",
        "{date.year}",
        "{{date}}",
        "stray } brace",
        "stray { brace",
        '{"json": true}',
    ],
)
@pytest.mark.parametrize(
    "name", ["kickoff_prompt", "continue_prompt", "handoff_prompt"]
)
def test_opencode_agenda_rejects_unknown_placeholders(name: str, template: str) -> None:
    # Also checked while disabled: a typo must not wait for `enabled = true`.
    with pytest.raises(ValueError, match=r"\{date\} and \{weekday\}"):
        _agenda(enabled=False, **{name: template})


def test_opencode_agenda_accepts_both_placeholders_repeated() -> None:
    agenda = _agenda(kickoff_prompt="{date} {date} {weekday}")

    assert agenda.kickoff_prompt == "{date} {date} {weekday}"


def test_opencode_agenda_prompts_are_capped_by_max_prompt_chars() -> None:
    fits = _agenda(
        enabled=False, continue_prompt="x" * 90 + "{date}"
    )  # renders to exactly 100

    OpencodeSettings(max_prompt_chars=100, agenda=fits)

    with pytest.raises(ConfigError, match=r"agenda\.continue_prompt.*max_prompt_chars"):
        OpencodeSettings(
            max_prompt_chars=100,
            agenda=_agenda(enabled=False, continue_prompt="x" * 91 + "{date}"),
        )


def test_opencode_agenda_cap_counts_the_longest_weekday() -> None:
    template = "x" * 91 + "{weekday}"  # "Wednesday" (9) makes this 100

    agenda = _agenda(enabled=False, handoff_prompt=template)

    OpencodeSettings(max_prompt_chars=100, agenda=agenda)
    with pytest.raises(ConfigError, match="max_prompt_chars"):
        OpencodeSettings(max_prompt_chars=99, agenda=agenda)


def test_opencode_agenda_kickoff_cap_leaves_room_for_the_no_summary_note() -> None:
    room = len(AGENDA_NO_SUMMARY_NOTE) + 2  # the note and its blank-line separator
    kickoff = "x" * 90 + "{date}"  # renders to exactly 100

    OpencodeSettings(
        max_prompt_chars=100 + room, agenda=_agenda(kickoff_prompt=kickoff)
    )
    with pytest.raises(ConfigError, match=r"agenda\.kickoff_prompt.*max_prompt_chars"):
        OpencodeSettings(
            max_prompt_chars=99 + room, agenda=_agenda(kickoff_prompt=kickoff)
        )


def test_opencode_agenda_disabled_reserves_no_room_for_the_note() -> None:
    agenda = _agenda(enabled=False, kickoff_prompt="x" * 90 + "{date}")

    OpencodeSettings(max_prompt_chars=100, agenda=agenda)


def test_opencode_agenda_loads_from_toml(clean_env: None, tmp_cwd: Path) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        "[opencode.agenda]\n"
        "enabled = true\n"
        'work_days = ["mon", "wed"]\n'
        'work_start = "07:15"\n'
        'work_end = "12:00"\n'
        'kickoff_prompt = "Kick {date}"\n'
        'continue_prompt = "Again {weekday}"\n'
        'handoff_prompt = "Bye"\n'
    )

    agenda = load_settings().opencode.agenda

    assert agenda.work_days == ("mon", "wed")
    assert agenda.work_start == time(7, 15)
    assert agenda.work_end == time(12, 0)


def test_opencode_agenda_load_errors_are_config_errors(
    clean_env: None, tmp_cwd: Path
) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        '[opencode.agenda]\nkickoff_prompt = "{typo}"\nwork_start = "9am"\n'
    )

    with pytest.raises(ConfigError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert "opencode.agenda.kickoff_prompt" in message
    assert "opencode.agenda.work_start" in message


# --- issue #98: [opencode.agenda] daily budget ---------------------------------------


def test_opencode_agenda_budget_defaults() -> None:
    agenda = OpencodeSettings().agenda

    assert agenda.max_runs_per_day == 6
    assert agenda.max_run_minutes_per_day == 240
    assert agenda.min_gap_minutes == 15


def test_opencode_agenda_budget_accepts_explicit_values_and_a_zero_gap() -> None:
    agenda = _agenda(max_runs_per_day=1, max_run_minutes_per_day=1, min_gap_minutes=0)

    assert (
        agenda.max_runs_per_day,
        agenda.max_run_minutes_per_day,
        agenda.min_gap_minutes,
    ) == (1, 1, 0)


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("max_runs_per_day", 0),
        ("max_runs_per_day", -1),
        ("max_run_minutes_per_day", 0),
        ("max_run_minutes_per_day", -5),
        ("min_gap_minutes", -1),
    ],
)
def test_opencode_agenda_budget_rejects_out_of_range_values(key: str, bad: int) -> None:
    with pytest.raises(ValidationError):
        _agenda(**{key: bad})


def test_opencode_agenda_budget_loads_from_toml(clean_env: None, tmp_cwd: Path) -> None:
    (tmp_cwd / "ansina.toml").write_text(
        "[opencode.agenda]\n"
        "max_runs_per_day = 3\n"
        "max_run_minutes_per_day = 90\n"
        "min_gap_minutes = 20\n"
    )

    agenda = load_settings().opencode.agenda

    assert agenda.max_runs_per_day == 3
    assert agenda.max_run_minutes_per_day == 90
    assert agenda.min_gap_minutes == 20


def test_heart_tick_agenda_start_loads_from_toml(
    clean_env: None, tmp_cwd: Path
) -> None:
    (tmp_cwd / "ansina.toml").write_text("[heart.tick]\nagenda_start = true\n")

    assert load_settings().heart.tick.agenda_start is True
