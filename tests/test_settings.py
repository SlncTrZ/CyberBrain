# SPDX-License-Identifier: MPL-2.0

import pytest

from cyberbrain.core.errors import ConfigurationError
from cyberbrain.core.settings import Settings
from cyberbrain.tenancy import DeploymentMode


def test_require_auth_needs_token() -> None:
    settings = Settings(mcp_auth_token=None, require_auth=True)
    with pytest.raises(ConfigurationError):
        settings.validate_runtime()


def test_auth_can_be_explicitly_disabled_for_local_test_mode() -> None:
    settings = Settings(mcp_auth_token=None, require_auth=False, host="127.0.0.1")
    settings.validate_runtime()


@pytest.mark.parametrize(
    "mode",
    [DeploymentMode.AGENT_READY, DeploymentMode.MULTI_USER],
)
def test_broader_mode_requires_persisted_authenticated_principals(
    mode: DeploymentMode,
) -> None:
    settings = Settings(
        mcp_auth_token="secret",
        require_auth=True,
        deployment_mode=mode,
    )
    with pytest.raises(ConfigurationError, match="authenticated principal registry"):
        settings.validate_runtime()


def test_trusted_agent_identity_requires_authenticated_transport() -> None:
    with pytest.raises(ConfigurationError, match="requires authenticated MCP transport"):
        Settings(
            mcp_auth_token=None,
            require_auth=False,
            trusted_agent_id="agent-a",
        ).validate_runtime()


def test_trusted_agent_identity_rejects_wildcard_like_value() -> None:
    with pytest.raises(ConfigurationError, match="TRUSTED_AGENT_ID is invalid"):
        Settings(
            mcp_auth_token="secret",
            require_auth=True,
            trusted_agent_id="agent-*",
        ).validate_runtime()


def test_single_owner_can_configure_trusted_agent_identity_without_enabling_agent_ready() -> None:
    Settings(
        mcp_auth_token="secret",
        require_auth=True,
        trusted_agent_id="agent-a",
    ).validate_runtime()


def test_literal_shadow_bounds_must_be_positive() -> None:
    with pytest.raises(ConfigurationError, match="cache_ttl_seconds"):
        Settings(
            mcp_auth_token=None,
            require_auth=False,
            retrieval_literal_shadow_cache_ttl_seconds=0,
        ).validate_runtime()

    with pytest.raises(ConfigurationError, match="max_records"):
        Settings(
            mcp_auth_token=None,
            require_auth=False,
            retrieval_literal_shadow_max_records=0,
        ).validate_runtime()


def test_dream_mcp_wait_can_be_zero_but_not_negative() -> None:
    Settings(
        mcp_auth_token=None,
        require_auth=False, host="127.0.0.1",
        dream_mcp_wait_seconds=0,
    ).validate_runtime()

    with pytest.raises(ConfigurationError, match="dream_mcp_wait_seconds"):
        Settings(
            mcp_auth_token=None,
            require_auth=False, host="127.0.0.1",
            dream_mcp_wait_seconds=-1,
        ).validate_runtime()


def test_dream_mcp_poll_must_be_positive() -> None:
    with pytest.raises(ConfigurationError, match="dream_mcp_poll_seconds"):
        Settings(
            mcp_auth_token=None,
            require_auth=False,
            dream_mcp_poll_seconds=0,
        ).validate_runtime()


def test_active_cognition_bounds_are_validated() -> None:
    Settings(
        mcp_auth_token=None,
        require_auth=False, host="127.0.0.1",
        cognition_prefetch_multiplier=3,
        cognition_concept_evidence_limit=256,
    ).validate_runtime()

    with pytest.raises(ConfigurationError, match="prefetch_multiplier"):
        Settings(
            mcp_auth_token=None,
            require_auth=False, host="127.0.0.1",
            cognition_prefetch_multiplier=0,
        ).validate_runtime()
    with pytest.raises(ConfigurationError, match="concept_evidence_limit"):
        Settings(
            mcp_auth_token=None,
            require_auth=False, host="127.0.0.1",
            cognition_concept_evidence_limit=7,
        ).validate_runtime()


_DREAM_SCHEDULER_ENV = (
    "CYBERBRAIN_DREAM_SCHEDULER_PAGE_SIZE",
    "CYBERBRAIN_DREAM_SCHEDULER_MAX_POINTS",
    "CYBERBRAIN_DREAM_SCHEDULER_QUIET_MINUTES",
    "CYBERBRAIN_DREAM_SCHEDULER_TOPIC_LIMIT",
    "CYBERBRAIN_DREAM_SCHEDULER_MAX_JOBS",
    "CYBERBRAIN_DREAM_SCHEDULER_UTC",
    "CYBERBRAIN_DREAM_SCHEDULER_HEARTBEAT",
)


def test_dream_scheduler_defaults_are_owned_by_settings(monkeypatch) -> None:
    for name in _DREAM_SCHEDULER_ENV:
        monkeypatch.delenv(name, raising=False)

    settings = Settings()

    assert settings.dream_scheduler_page_size == 512
    assert settings.dream_scheduler_max_points == 20_000
    assert settings.dream_scheduler_quiet_minutes == 60
    assert settings.dream_scheduler_topic_limit == 3
    assert settings.dream_scheduler_max_jobs == 5
    assert settings.dream_scheduler_utc == "23:50"
    assert settings.dream_scheduler_heartbeat is None
    # No auth token/quota policy here on purpose: the scheduler container
    # carries neither, so this gate must not demand the full runtime contract.
    settings.validate_dream_scheduler()


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("dream_scheduler_page_size", 0, "DREAM_SCHEDULER_PAGE_SIZE"),
        ("dream_scheduler_max_points", 0, "DREAM_SCHEDULER_MAX_POINTS"),
        ("dream_scheduler_quiet_minutes", -1, "DREAM_SCHEDULER_QUIET_MINUTES"),
        ("dream_scheduler_topic_limit", -1, "DREAM_SCHEDULER_TOPIC_LIMIT"),
        ("dream_scheduler_max_jobs", 0, "DREAM_SCHEDULER_MAX_JOBS"),
    ],
)
def test_dream_scheduler_bounds_are_validated(field: str, value: int, match: str) -> None:
    with pytest.raises(ConfigurationError, match=match):
        Settings(**{field: value}).validate_dream_scheduler()


def test_dream_scheduler_allows_zero_quiet_minutes_and_topic_limit() -> None:
    Settings(
        dream_scheduler_quiet_minutes=0,
        dream_scheduler_topic_limit=0,
    ).validate_dream_scheduler()


@pytest.mark.parametrize("value", ["24:00", "23:60", "2350", "23:5", "ab:cd", ""])
def test_dream_scheduler_rejects_invalid_utc(value: str) -> None:
    with pytest.raises(ConfigurationError, match="DREAM_SCHEDULER_UTC"):
        Settings(dream_scheduler_utc=value).validate_dream_scheduler()


@pytest.mark.parametrize("value", ["00:00", "23:59", " 23:50 "])
def test_dream_scheduler_accepts_valid_utc(value: str) -> None:
    Settings(dream_scheduler_utc=value).validate_dream_scheduler()
